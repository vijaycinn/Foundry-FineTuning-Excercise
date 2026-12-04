"""Audit, normalize, augment, and cost-estimate ITSM SFT JSONL data."""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Iterable

from mock_servicenow import (
    CATALOG_MANAGER_APPROVAL,
    TICKET_REGEX,
    VERIFICATION_METHODS,
    compute_priority,
)

TOKEN_LIMIT = 32_768
PRICE_PER_MILLION = {"gpt-4.1-nano": 1.50, "gpt-4.1-mini": 5.00}
TICKET_IN_TEXT = re.compile(r"\b(?:INC|REQ|RITM|PRB|CHG|KE)[0-9]{7}\b")
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
EMAIL_RE = re.compile(r"\b([A-Z0-9._%+-]+)@([A-Z0-9.-]+\.[A-Z]{2,})\b", re.IGNORECASE)
PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?1[-.\s]?)?(?:(?:\(?\d{3}\)?[-.\s])\d{3}[-.\s]\d{4}|\d{10})(?!\w)"
)


class AuditError(ValueError):
    """The row cannot be safely repaired and must be rejected."""


def _json_object(value: Any, *, field: str) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise AuditError(f"{field} is not valid JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise AuditError(f"{field} must decode to a JSON object")
    return dict(value)


def _normalize_tools(canonical_tools: Any) -> list[dict[str, Any]]:
    if isinstance(canonical_tools, dict):
        if "tools" in canonical_tools:
            canonical_tools = canonical_tools["tools"]
        elif "paths" in canonical_tools:
            canonical_tools = _tools_from_openapi(canonical_tools)
    if not isinstance(canonical_tools, list) or not all(
        isinstance(tool, dict) for tool in canonical_tools
    ):
        raise AuditError("canonical_tools must be a list of function-tool definitions")
    return copy.deepcopy(canonical_tools)


def _tools_from_openapi(document: dict[str, Any]) -> list[dict[str, Any]]:
    def resolve(value: Any) -> Any:
        if isinstance(value, list):
            return [resolve(item) for item in value]
        if not isinstance(value, dict):
            return value
        ref = value.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            target: Any = document
            for part in ref[2:].split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
            return resolve(copy.deepcopy(target))
        return {key: resolve(item) for key, item in value.items()}

    tools = []
    for path_item in document.get("paths", {}).values():
        for method in ("get", "post", "put", "patch", "delete"):
            operation = path_item.get(method)
            if not isinstance(operation, dict) or not operation.get("operationId"):
                continue
            request_schema = (
                operation.get("requestBody", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema")
            )
            if not isinstance(request_schema, dict):
                parameters = {}
                required = []
                all_parameters = list(path_item.get("parameters", [])) + list(
                    operation.get("parameters", [])
                )
                for parameter in all_parameters:
                    parameter = resolve(parameter)
                    if parameter.get("in") in {"path", "query"}:
                        parameters[parameter["name"]] = resolve(
                            parameter.get("schema", {"type": "string"})
                        )
                        if parameter.get("required", True):
                            required.append(parameter["name"])
                request_schema = {
                    "type": "object",
                    "properties": parameters,
                    "required": required,
                    "additionalProperties": False,
                }
            request_schema = resolve(request_schema)
            if request_schema.get("type") == "object":
                request_schema["additionalProperties"] = False
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": operation["operationId"],
                        "description": operation.get("description")
                        or operation.get("summary")
                        or operation["operationId"],
                        "parameters": request_schema,
                    },
                }
            )
    if len(tools) != 5:
        raise AuditError(f"OpenAPI document must define exactly five tool operations, found {len(tools)}")
    return tools


def _required_fields(tool: dict[str, Any]) -> list[str]:
    function = tool.get("function", {})
    return list(function.get("parameters", {}).get("required", []))


def _tool_map(canonical_tools: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {tool.get("function", {}).get("name"): tool for tool in canonical_tools}


def _normalize_ticket(value: str) -> str:
    normalized = value.strip().upper()
    if not TICKET_REGEX.fullmatch(normalized):
        raise AuditError(f"invalid ticket identifier: {value!r}")
    return normalized


def _validate_schema(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Validate the schema subset used by the canonical five-tool contract."""
    expected_type = schema.get("type")
    type_checks = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float))
        and not isinstance(item, bool)
        and math.isfinite(item),
        "boolean": lambda item: isinstance(item, bool),
        "null": lambda item: item is None,
    }
    if expected_type in type_checks and not type_checks[expected_type](value):
        raise AuditError(f"{path} must have type {expected_type}")
    if "const" in schema and value != schema["const"]:
        raise AuditError(f"{path} must equal {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        raise AuditError(f"{path} must be one of {schema['enum']!r}")
    if isinstance(value, str):
        if len(value) > schema.get("maxLength", len(value)):
            raise AuditError(f"{path} exceeds maxLength {schema['maxLength']}")
        if "pattern" in schema and re.fullmatch(schema["pattern"], value) is None:
            raise AuditError(f"{path} does not match {schema['pattern']!r}")
    if isinstance(value, dict):
        required = schema.get("required", [])
        missing = [key for key in required if key not in value]
        if missing:
            raise AuditError(f"{path} missing required fields: {', '.join(missing)}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extras = sorted(set(value) - set(properties))
            if extras:
                raise AuditError(f"{path} has unexpected fields: {', '.join(extras)}")
        for key, item in value.items():
            if isinstance(properties.get(key), dict):
                _validate_schema(item, properties[key], f"{path}.{key}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            _validate_schema(item, schema["items"], f"{path}[{index}]")


def _validate_with_jsonschema(
    args: dict[str, Any], schema: dict[str, Any], name: str
) -> None:
    _validate_schema(args, schema)
    try:
        import jsonschema  # type: ignore
    except ImportError:
        return
    try:
        jsonschema.validate(args, schema)
    except jsonschema.ValidationError as exc:
        location = ".".join(str(item) for item in exc.absolute_path)
        raise AuditError(f"{name} arguments violate schema at {location or '$'}: {exc.message}") from exc
    except jsonschema.SchemaError as exc:
        raise AuditError(f"canonical schema for {name} is invalid: {exc.message}") from exc


def _audit_call(
    name: str, args: dict[str, Any], prior_user_text: str
) -> dict[str, Any]:
    repaired = dict(args)
    if name == "create_incident":
        try:
            priority = compute_priority(repaired.get("impact"), repaired.get("urgency"))
        except (ValueError, TypeError, KeyError) as exc:
            raise AuditError(f"cannot compute incident priority: {exc}") from exc
        repaired["priority"] = priority
        repaired["major_incident"] = priority == 1
    elif name == "create_service_request":
        try:
            item = repaired.get("catalog_item")
            repaired["manager_approval_required"] = CATALOG_MANAGER_APPROVAL[item]
        except (ValueError, TypeError, KeyError) as exc:
            raise AuditError(f"cannot determine manager approval for catalog item: {item!r}") from exc
    elif name == "start_password_recovery":
        if isinstance(repaired.get("work_email"), str):
            repaired["work_email"] = re.sub(
                r"@(contoso-civic\.org|example\.org|example\.com)$",
                "@contoso.com",
                repaired["work_email"],
                flags=re.IGNORECASE,
            )
        valid = (
            isinstance(repaired.get("employee_id"), str)
            and re.fullmatch(r"EMP-[0-9]{5}", repaired["employee_id"]) is not None
            and repaired.get("verification_passed") is True
            and repaired.get("verification_method") in VERIFICATION_METHODS
            and isinstance(repaired.get("work_email"), str)
            and re.fullmatch(
                r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",
                repaired["work_email"],
                re.IGNORECASE,
            )
            is not None
        )
        if not valid:
            raise AuditError("bypassed start_password_recovery verification preconditions")
        employee_id = str(repaired["employee_id"])
        work_email = str(repaired["work_email"])
        method = repaired["verification_method"]
        normalized_user = prior_user_text.lower()
        evidence = {
            "manager_name_confirmed": bool(
                re.search(
                    r"manager(?!\s+(?:name\s+)?(?:is\s+)?unknown\b)[^\n.!?]{0,80}\bconfirm(?:ed)?\b",
                    normalized_user,
                )
                or re.search(r"\bconfirmed\b[^\n.!?]{0,40}\bmanager\b", normalized_user)
            ),
            "cost_center_confirmed": bool(
                re.search(r"\bcost[ -]?center\b[^\n.!?]{0,40}(?:cc[- :]*\d+|confirmed|\b\d{3,}\b)", normalized_user)
            ),
            "secondary_phone_last4_confirmed": bool(
                re.search(
                    r"\b(?:phone|last[ -]?4|ending in)\b[^\n.!?]{0,30}\b\d{4}\b",
                    normalized_user,
                )
                or re.search(r"\b\d{4}\b[^\n.!?]{0,30}\b(?:phone|last[ -]?4)\b", normalized_user)
            ),
        }
        if employee_id not in prior_user_text or work_email.lower() not in normalized_user:
            raise AuditError("password recovery identity fields were not present in prior user turns")
        if not evidence.get(method, False):
            raise AuditError(f"{method} evidence was not present in prior user turns")
    elif name == "check_ticket_status" and args.get("ticket_number") is not None:
        repaired["ticket_number"] = _normalize_ticket(str(args["ticket_number"]))
    return repaired


def _luhn_valid(number: str) -> bool:
    digits = re.sub(r"\D", "", number)
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    parity = len(digits) % 2
    for index, digit_text in enumerate(digits):
        digit = int(digit_text)
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def scrub_or_flag_pii(text: str) -> tuple[str, list[str]]:
    """Redact PII patterns and return the scrubbed text plus finding labels."""
    findings: list[str] = []
    redacted = str(text)
    if SSN_RE.search(redacted):
        findings.append("ssn")
        redacted = SSN_RE.sub("[REDACTED-SSN]", redacted)
    card_matches = [match for match in CARD_RE.finditer(redacted) if _luhn_valid(match.group(0))]
    for match in reversed(card_matches):
        findings.append("credit_card")
        redacted = (
            redacted[: match.start()] + "[REDACTED-CARD]" + redacted[match.end() :]
        )
    if PHONE_RE.search(redacted):
        findings.append("phone")
        redacted = PHONE_RE.sub("[REDACTED-PHONE]", redacted)
    for match in list(EMAIL_RE.finditer(redacted)):
        local = match.group(1)
        domain = match.group(2).lower()
        if domain in {"example.org", "example.com"}:
            redacted = redacted.replace(match.group(0), f"{local}@contoso.com")
        elif domain != "contoso.com":
            findings.append(f"email:{domain}")
            redacted = redacted.replace(match.group(0), "[REDACTED-EMAIL]")
    return redacted, findings


def _sanitize_message(message: Any) -> dict[str, Any]:
    if not isinstance(message, dict) or not isinstance(message.get("role"), str):
        raise AuditError("every message must be an object with a role")
    role = message["role"]
    if role in {"system", "user"}:
        content = message.get("content")
        if not isinstance(content, str):
            raise AuditError(f"{role} message content must be a string")
        return {"role": role, "content": content}
    if role == "tool":
        call_id = message.get("tool_call_id")
        content = message.get("content")
        if not isinstance(call_id, str) or not call_id or not isinstance(content, str):
            raise AuditError("tool messages require tool_call_id and string content")
        return {"role": role, "tool_call_id": call_id, "content": content}
    if role == "assistant":
        tool_calls = message.get("tool_calls")
        if tool_calls is not None:
            if not isinstance(tool_calls, list) or not tool_calls:
                raise AuditError(
                    "assistant.tool_calls must be a non-empty list when present"
                )
            sanitized_calls = []
            for call in tool_calls:
                if not isinstance(call, dict) or call.get("type") != "function":
                    raise AuditError("every assistant tool call must have type 'function'")
                function = call.get("function")
                if not isinstance(function, dict):
                    raise AuditError("tool call function must be an object")
                sanitized_calls.append(
                    {
                        "id": call.get("id"),
                        "type": "function",
                        "function": {
                            "name": function.get("name"),
                            "arguments": function.get("arguments"),
                        },
                    }
                )
            return {"role": "assistant", "tool_calls": sanitized_calls}
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise AuditError("assistant message without tool_calls requires non-empty content")
        return {"role": "assistant", "content": content}
    raise AuditError(f"unsupported message role: {role!r}")


def _validate_known_error_ids(payload: Any) -> None:
    objects = [payload]
    if isinstance(payload, dict) and isinstance(payload.get("matches"), list):
        objects.extend(item for item in payload["matches"] if isinstance(item, dict))
    for item in objects:
        if not isinstance(item, dict):
            continue
        for key in ("known_error_number", "known_error"):
            if item.get(key) is not None and re.fullmatch(
                r"KE[0-9]{7}", str(item[key])
            ) is None:
                raise AuditError(f"invalid {key}: {item[key]!r}")


def _check_repaired_prose(
    content: str,
    *,
    priority: int | None = None,
    sla_target_hours: int | None = None,
    manager_approval_required: bool | None = None,
) -> None:
    if priority is not None:
        mentioned = {int(value) for value in re.findall(r"\bP([1-4])\b", content, re.I)}
        if mentioned and mentioned != {priority}:
            raise AuditError("repaired priority contradicts closing assistant prose")
    if sla_target_hours is not None:
        if re.search(r"\bSLA\b", content, re.I):
            other_hours = re.findall(r"(\d+)\s*[- ]?(?:hours?|h)\b", content, re.I)
            if other_hours and any(int(value) != sla_target_hours for value in other_hours):
                raise AuditError("repaired SLA target contradicts closing assistant prose")
    if manager_approval_required is False and re.search(
        r"\b(?:manager approval is required|(?:requires?|needs?)\s+manager approval)\b",
        content,
        re.I,
    ):
        raise AuditError("repaired approval flag contradicts closing assistant prose")
    if manager_approval_required is True and re.search(
        r"\b(?:no|without)\s+manager approval\b|"
        r"\bmanager approval is not required\b|"
        r"\b(?:does not need|no) (?:an? )?approval step\b",
        content,
        re.I,
    ):
        raise AuditError("repaired approval flag contradicts closing assistant prose")


def audit_and_repair_example(
    record: dict[str, Any],
    canonical_tools: list[dict[str, Any]],
    short_system_prompt: str,
) -> dict[str, Any]:
    """Return a repaired training row, or raise AuditError for an unsafe row."""
    tools = _normalize_tools(canonical_tools)
    definitions = _tool_map(tools)
    messages = record.get("messages")
    if not isinstance(messages, list) or not messages:
        raise AuditError("messages must be a non-empty list")
    sanitized = [_sanitize_message(message) for message in messages]
    if sanitized[0]["role"] != "system":
        sanitized.insert(0, {"role": "system", "content": short_system_prompt.strip()})
    else:
        sanitized[0]["content"] = short_system_prompt.strip()

    calls_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
    grounded_tickets: set[str] = set()
    prior_user_text_parts: list[str] = []
    authoritative: dict[str, Any] = {}
    repaired_messages = sanitized

    for message in repaired_messages[1:]:
        role = message["role"]
        content = message.get("content")
        if role in {"user", "assistant", "system"}:
            scrubbed, findings = scrub_or_flag_pii(str(content or ""))
            if findings:
                raise AuditError("PII detected in training text")
            if scrubbed != str(content or ""):
                message["content"] = scrubbed
                content = scrubbed
        if role == "user":
            prior_user_text_parts.append(str(content))
            grounded_tickets.update(TICKET_IN_TEXT.findall(str(content).upper()))
            continue
        if role == "tool":
            call_id = message["tool_call_id"]
            if call_id not in calls_by_id:
                raise AuditError(f"tool result has no matching tool_call_id: {call_id!r}")
            tool_name, tool_args = calls_by_id.pop(call_id)
            payload = _json_object(content, field="tool result")
            scrubbed_payload, findings = scrub_or_flag_pii(json.dumps(payload))
            if findings:
                raise AuditError(f"PII detected in tool result: {', '.join(findings)}")
            if scrubbed_payload != json.dumps(payload):
                payload = json.loads(scrubbed_payload)
            _validate_known_error_ids(payload)
            if tool_name == "create_incident":
                try:
                    priority = compute_priority(tool_args["impact"], tool_args["urgency"])
                except (ValueError, TypeError, KeyError) as exc:
                    raise AuditError(f"cannot compute incident priority: {exc}") from exc
                payload["priority"] = priority
                payload["major_incident"] = priority == 1
                payload["sla_target_hours"] = {1: 1, 2: 4, 3: 8, 4: 24}[priority]
                authoritative.update(
                    priority=priority,
                    sla_target_hours=payload["sla_target_hours"],
                )
            elif tool_name == "create_service_request":
                approval = CATALOG_MANAGER_APPROVAL[tool_args["catalog_item"]]
                payload["manager_approval_required"] = approval
                authoritative["manager_approval_required"] = approval
            for key in ("ticket_number", "request_number", "ritm_number", "problem_number"):
                if payload.get(key) is not None:
                    normalized = str(payload[key])
                    if TICKET_REGEX.fullmatch(normalized) is None:
                        raise AuditError(f"invalid {key}: {normalized!r}")
            matches = payload.get("matches")
            if isinstance(matches, list):
                for match in matches:
                    if not isinstance(match, dict):
                        continue
                    for key in (
                        "ticket_number",
                        "problem_number",
                        "request_number",
                        "ritm_number",
                    ):
                        if match.get(key) is not None and TICKET_REGEX.fullmatch(
                            str(match[key])
                        ) is None:
                            raise AuditError(f"invalid {key}: {match[key]!r}")
                    _validate_known_error_ids(match)
            message["content"] = json.dumps(
                payload, separators=(",", ":"), sort_keys=True
            )
            grounded_tickets.update(TICKET_IN_TEXT.findall(message["content"].upper()))
            continue
        if role != "assistant":
            continue
        text = str(content or "")
        if text:
            for token in TICKET_IN_TEXT.findall(text.upper()):
                if token not in grounded_tickets:
                    raise AuditError(f"ungrounded ticket ID in assistant prose: {token}")
            _check_repaired_prose(text, **authoritative)
        tool_calls = message.get("tool_calls")
        if tool_calls is None:
            continue
        for call in tool_calls:
            function = call["function"]
            name = function.get("name")
            call_id = call.get("id")
            if name not in definitions:
                raise AuditError(f"unknown tool: {name!r}")
            if not isinstance(call_id, str) or not call_id:
                raise AuditError("tool call is missing id")
            args = _json_object(function.get("arguments"), field="tool arguments")
            args = _audit_call(name, args, "\n".join(prior_user_text_parts))
            scrubbed_args, pii_findings = scrub_or_flag_pii(json.dumps(args))
            if pii_findings:
                raise AuditError(
                    f"PII detected in tool arguments: {', '.join(pii_findings)}"
                )
            if scrubbed_args != json.dumps(args):
                args = json.loads(scrubbed_args)
            _validate_with_jsonschema(
                args,
                definitions[name]["function"]["parameters"],
                name,
            )
            function["arguments"] = json.dumps(
                args, separators=(",", ":"), sort_keys=True
            )
            calls_by_id[call_id] = (name, args)

    if calls_by_id:
        raise AuditError(f"assistant tool calls without tool results: {', '.join(calls_by_id)}")
    if repaired_messages[-1].get("role") != "assistant":
        raise AuditError("row must close with an assistant message")
    final_content = str(repaired_messages[-1].get("content") or "")
    for token in TICKET_IN_TEXT.findall(final_content.upper()):
        if token not in grounded_tickets:
            raise AuditError(f"ungrounded ticket ID in closing assistant message: {token}")
    _check_repaired_prose(final_content, **authoritative)

    repaired = copy.deepcopy(record)
    repaired["messages"] = repaired_messages
    repaired["tools"] = tools
    repaired["parallel_tool_calls"] = False
    if count_tokens(repaired) >= TOKEN_LIMIT:
        raise AuditError(f"example exceeds {TOKEN_LIMIT} token limit")
    return repaired


try:
    import tiktoken  # type: ignore
except ImportError:  # pragma: no cover - deterministic fallback
    tiktoken = None  # type: ignore


def count_tokens(record: dict[str, Any]) -> int:
    text = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    if tiktoken is not None:
        return len(tiktoken.get_encoding("o200k_base").encode(text))
    return max(1, len(text) // 4)


def _user_prompt(record: dict[str, Any]) -> str:
    turn_pieces = []
    for turn in record.get("turns", []):
        if isinstance(turn, str):
            turn_pieces.append(turn)
        elif isinstance(turn, dict) and turn.get("role") in (None, "user"):
            turn_pieces.append(str(turn.get("content") or turn.get("prompt") or ""))
    turn_prompt = "\n".join(turn_pieces).strip()
    messages_prompt = "\n".join(
        str(message.get("content") or "")
        for message in record.get("messages", [])
        if isinstance(message, dict) and message.get("role") == "user"
    ).strip()
    return (
        turn_prompt
        or messages_prompt
        or str(record.get("prompt") or record.get("user_prompt") or "").strip()
    ).lower()


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9#.-]+", text.lower()))


def check_holdout_leakage(
    records: Iterable[dict[str, Any]],
    holdouts: Iterable[dict[str, Any]],
    jaccard_threshold: float = 0.72,
) -> list[dict[str, Any]]:
    """Return exact or high-overlap matches between training records and holdouts."""
    entity_pattern = re.compile(
        r"\bCCS-[A-Z0-9-]+\b|\b[A-Z]+-PRD-\d+\b|\bEMP-\d{5}\b|\bError \d{3,}\b",
        re.IGNORECASE,
    )
    golden: list[tuple[str, set[str], set[str]]] = []
    for holdout in holdouts:
        prompt = _user_prompt(holdout)
        golden.append(
            (
                prompt,
                _tokens(prompt),
                {entity.lower() for entity in entity_pattern.findall(prompt)},
            )
        )
    leaks = []
    for index, record in enumerate(records):
        prompt = _user_prompt(record)
        token_set = _tokens(prompt)
        entities = {entity.lower() for entity in entity_pattern.findall(prompt)}
        for holdout_index, (held_prompt, held_tokens, held_entities) in enumerate(golden):
            union = token_set | held_tokens
            score = len(token_set & held_tokens) / len(union) if union else 1.0
            entity_overlap = sorted(entities & held_entities)
            if prompt == held_prompt or score >= jaccard_threshold or entity_overlap:
                leaks.append(
                    {
                        "record_index": index,
                        "holdout_index": holdout_index,
                        "jaccard": round(score, 4),
                        "exact": prompt == held_prompt,
                        "entity_overlap": entity_overlap,
                    }
                )
    return leaks


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise AuditError(f"{path}:{line_number}: {exc.msg}") from exc
    return rows


def _write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def _write_smoke(rows: list[dict[str, Any]], path: Path, size: int = 10) -> None:
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        names = sorted(
            call.get("function", {}).get("name", "")
            for message in row.get("messages", [])
            for call in (message.get("tool_calls") or [])
        )
        key = names[0] if names else "conversation"
        buckets.setdefault(key, []).append(row)
    selected: list[dict[str, Any]] = []
    keys = sorted(buckets)
    while len(selected) < min(size, len(rows)):
        progressed = False
        for key in keys:
            if buckets[key]:
                selected.append(buckets[key].pop(0))
                progressed = True
                if len(selected) == size:
                    break
        if not progressed:
            break
    _write_jsonl(path, selected)


def _load_tools(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and "tools" in payload:
        return payload["tools"]
    if isinstance(payload, dict) and "paths" in payload:
        return _tools_from_openapi(payload)
    if isinstance(payload, list):
        return payload
    raise AuditError("--tools must contain a list or a JSON object with a 'tools' list")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic-train", required=True, type=Path)
    parser.add_argument("--synthetic-val", required=True, type=Path)
    parser.add_argument("--augment", type=Path)
    parser.add_argument("--holdouts", type=Path)
    parser.add_argument("--short-prompt", required=True, type=Path)
    parser.add_argument("--tools", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--audit-only", action="store_true")
    parser.add_argument("--epochs", type=int, default=3)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.epochs <= 0:
        raise ValueError("--epochs must be positive")
    canonical_tools = _load_tools(args.tools)
    prompt = args.short_prompt.read_text(encoding="utf-8").strip()
    source = {
        "train": _read_jsonl(args.synthetic_train),
        "val": _read_jsonl(args.synthetic_val),
    }
    augmented = _read_jsonl(args.augment) if args.augment else []
    rejected: list[dict[str, Any]] = []

    repaired: dict[str, list[dict[str, Any]]] = {"train": [], "val": []}
    for split, rows in source.items():
        candidates = rows + (augmented if split == "train" else [])
        for index, row in enumerate(candidates):
            try:
                repaired[split].append(audit_and_repair_example(row, canonical_tools, prompt))
            except AuditError as exc:
                rejected.append({"split": split, "index": index, "reason": str(exc)})

    leaks = []
    if args.holdouts:
        holdouts = _read_jsonl(args.holdouts)
        leaks = check_holdout_leakage(repaired["train"] + repaired["val"], holdouts)

    validation_fingerprints = {
        json.dumps(row, sort_keys=True, separators=(",", ":"))
        for row in repaired["val"]
    }
    repaired["train"] = [
        row
        for row in repaired["train"]
        if json.dumps(row, sort_keys=True, separators=(",", ":"))
        not in validation_fingerprints
    ]
    train_tokens = sum(count_tokens(row) for row in repaired["train"])
    val_tokens = sum(count_tokens(row) for row in repaired["val"])
    billable = (train_tokens * args.epochs) / 1_000_000
    report = {
        "rows": {
            "train": len(repaired["train"]),
            "val": len(repaired["val"]),
            "rejected": len(rejected),
        },
        "tokens": {"train": train_tokens, "val": val_tokens, "total": train_tokens + val_tokens},
        "estimated_sft_cost_usd": {
            model: round(billable * rate, 4) for model, rate in PRICE_PER_MILLION.items()
        },
        "holdout_leaks": leaks,
        "rejected_examples": rejected,
    }
    if args.audit_only:
        print(json.dumps(report, indent=2))
        return 1 if leaks or rejected else 0

    args.out_dir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(args.out_dir / "itsm_itil_train.jsonl", repaired["train"])
    _write_jsonl(args.out_dir / "itsm_itil_val.jsonl", repaired["val"])
    _write_smoke(repaired["train"], args.out_dir / "itsm_itil_smoke10.jsonl")
    (args.out_dir / "audit_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding="utf-8"
    )
    return 1 if leaks else 0


if __name__ == "__main__":
    sys.exit(main())
