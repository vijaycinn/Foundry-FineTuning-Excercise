"""Integration and contract verification test suite for the ITSM/ITIL SFT pipeline.

Verifies cross-component contracts between Coder A artifacts (`artifacts/`) and
Coder B scripts (`output/model-training/*.py`, `teardown.ps1`) using only the
Python standard library (`unittest`), compatible with both `python -m unittest`
and `pytest`.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
ARTIFACTS_DIR = ROOT_DIR / "artifacts"

if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import eval_and_demo
import mock_servicenow
import submit_sft_jobs
import validate_and_augment_jsonl

OPENAPI_PATH = ARTIFACTS_DIR / "servicenow-itsm-itil-openapi-seed.json"
TOOLS_SCHEMA_PATH = ARTIFACTS_DIR / "tools_schema.json"
CURATED_PATH = ARTIFACTS_DIR / "curated_multiturn_augment.jsonl"
HOLDOUTS_PATH = ARTIFACTS_DIR / "golden_holdouts.jsonl"
SHORT_PROMPT_PATH = ARTIFACTS_DIR / "itsm_itil_system_prompt_short.txt"
LONG_PROMPT_PATH = ARTIFACTS_DIR / "itsm_itil_system_prompt_long_baseline.txt"
TEARDOWN_PS1_PATH = ROOT_DIR / "teardown.ps1"

EXPECTED_TOOL_NAMES = [
    "create_incident",
    "create_service_request",
    "start_password_recovery",
    "lookup_kedb_problem",
    "check_ticket_status",
]


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _extract_openapi_operations(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract operationId -> normalized parameter schema from an OpenAPI 3.0 doc."""
    ops: dict[str, dict[str, Any]] = {}
    for path_item in doc.get("paths", {}).values():
        for method in ("get", "post", "put", "patch", "delete"):
            op = path_item.get(method)
            if not isinstance(op, dict) or "operationId" not in op:
                continue
            body_schema = (
                op.get("requestBody", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema")
            )
            if isinstance(body_schema, dict):
                params_schema = copy.deepcopy(body_schema)
            else:
                props: dict[str, Any] = {}
                required: list[str] = []
                for param in list(path_item.get("parameters", [])) + list(
                    op.get("parameters", [])
                ):
                    if param.get("in") in {"path", "query"}:
                        props[param["name"]] = copy.deepcopy(param.get("schema", {}))
                        if param.get("required", False):
                            required.append(param["name"])
                params_schema = {
                    "type": "object",
                    "required": required,
                    "properties": props,
                }
            ops[op["operationId"]] = {
                "description": op.get("description", ""),
                "parameters": params_schema,
                "responses": copy.deepcopy(op.get("responses", {})),
            }
    return ops


def _validate_args_against_tool_schema(
    tool_schema: dict[str, Any], args: dict[str, Any], *, partial: bool = False
) -> list[str]:
    """Validate an argument dict against a function-tool JSON schema."""
    errors: list[str] = []
    params = tool_schema["function"]["parameters"]
    props = params.get("properties", {})
    if not partial:
        for req in params.get("required", []):
            if req not in args or args[req] is None:
                errors.append(f"missing required field: {req}")
    for key, value in args.items():
        if key not in props:
            errors.append(f"unknown property: {key}")
            continue
        spec = props[key]
        expected_type = spec.get("type")
        if expected_type == "string" and not isinstance(value, str):
            errors.append(f"{key}: expected string, got {type(value).__name__}")
        elif expected_type == "integer" and (
            not isinstance(value, int) or isinstance(value, bool)
        ):
            errors.append(f"{key}: expected integer, got {type(value).__name__}")
        elif expected_type == "boolean" and not isinstance(value, bool):
            errors.append(f"{key}: expected boolean, got {type(value).__name__}")
        if "enum" in spec and value not in spec["enum"]:
            errors.append(f"{key}: {value!r} not in enum {spec['enum']}")
        if "const" in spec and value != spec["const"]:
            errors.append(f"{key}: {value!r} != const {spec['const']!r}")
        if "pattern" in spec and isinstance(value, str):
            if re.fullmatch(spec["pattern"], value) is None:
                errors.append(f"{key}: {value!r} fails pattern {spec['pattern']}")
        if "maxLength" in spec and isinstance(value, str):
            if len(value) > spec["maxLength"]:
                errors.append(f"{key}: length {len(value)} > {spec['maxLength']}")
    return errors


def _make_base_incident_row(
    *,
    impact: int = 3,
    urgency: int = 2,
    priority: int = 4,
    major_incident: bool | None = False,
    tool_priority: int = 4,
    tool_sla: int = 24,
    user_text: str = "My assigned headset microphone stopped working on calls.",
    assistant_text: str = "INC0049001 is logged with Desktop-Support-L2.",
) -> dict[str, Any]:
    call_args: dict[str, Any] = {
        "short_description": "[Headset] Assigned microphone stopped working",
        "description": "Assigned headset mic failed during routine work.",
        "category": "Hardware",
        "subcategory": "Peripheral Malfunction",
        "impact": impact,
        "urgency": urgency,
        "priority": priority,
        "assignment_group": "Desktop-Support-L2",
    }
    if major_incident is not None:
        call_args["major_incident"] = major_incident
    return {
        "messages": [
            {"role": "system", "content": "placeholder"},
            {"role": "user", "content": user_text},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_inc_1",
                        "type": "function",
                        "function": {
                            "name": "create_incident",
                            "arguments": json.dumps(call_args),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_inc_1",
                "content": json.dumps(
                    {
                        "ticket_number": "INC0049001",
                        "state": "New",
                        "priority": tool_priority,
                        "sla_target_hours": tool_sla,
                    }
                ),
            },
            {"role": "assistant", "content": assistant_text},
        ]
    }


def _make_base_service_request_row(
    *,
    catalog_item: str,
    manager_approval_required: bool,
    assignment_group: str,
    category: str = "Hardware",
    subcategory: str = "Peripheral",
    tool_mgr_approval: bool | None = None,
) -> dict[str, Any]:
    call_args = {
        "catalog_item": catalog_item,
        "short_description": f"Request {catalog_item}",
        "category": category,
        "subcategory": subcategory,
        "assignment_group": assignment_group,
        "business_justification": "Planned standard workspace need.",
        "manager_approval_required": manager_approval_required,
    }
    tool_payload: dict[str, Any] = {
        "ticket_number": "REQ0049001",
        "ritm_number": "RITM0049001",
        "approval_state": "Submitted",
    }
    if tool_mgr_approval is not None:
        tool_payload["manager_approval_required"] = tool_mgr_approval
    return {
        "messages": [
            {"role": "system", "content": "placeholder"},
            {"role": "user", "content": f"Please order {catalog_item} for planned work."},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_req_1",
                        "type": "function",
                        "function": {
                            "name": "create_service_request",
                            "arguments": json.dumps(call_args),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_req_1",
                "content": json.dumps(tool_payload),
            },
            {
                "role": "assistant",
                "content": "REQ0049001 (RITM0049001) has been submitted.",
            },
        ]
    }


class TestOpenApiAndToolsSchemaParity(unittest.TestCase):
    """Requirement 1: 1:1 parity between OpenAPI seed and tools_schema.json."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.openapi_doc = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
        cls.tools_schema = json.loads(TOOLS_SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.openapi_ops = _extract_openapi_operations(cls.openapi_doc)
        cls.tools_by_name = {
            tool["function"]["name"]: tool["function"] for tool in cls.tools_schema
        }

    def test_openapi_seed_file_size_under_10mb(self) -> None:
        size_bytes = OPENAPI_PATH.stat().st_size
        self.assertGreater(size_bytes, 0)
        self.assertLess(
            size_bytes,
            10 * 1024 * 1024,
            f"OpenAPI seed is {size_bytes} bytes; must be < 10 MB",
        )

    def test_exact_five_tool_names_match(self) -> None:
        openapi_names = list(self.openapi_ops.keys())
        tools_names = list(self.tools_by_name.keys())
        self.assertEqual(openapi_names, EXPECTED_TOOL_NAMES)
        self.assertEqual(tools_names, EXPECTED_TOOL_NAMES)

    def test_exact_parameters_enums_and_required_parity(self) -> None:
        for name in EXPECTED_TOOL_NAMES:
            with self.subTest(tool=name):
                oa_params = self.openapi_ops[name]["parameters"]
                ts_params = self.tools_by_name[name]["parameters"]

                self.assertEqual(
                    oa_params.get("required", []),
                    ts_params.get("required", []),
                    f"{name}: required lists diverge",
                )
                self.assertEqual(
                    set(oa_params["properties"].keys()),
                    set(ts_params["properties"].keys()),
                    f"{name}: parameter property names diverge",
                )
                for prop_name, ts_prop in ts_params["properties"].items():
                    oa_prop = oa_params["properties"][prop_name]
                    self.assertEqual(
                        oa_prop.get("type"),
                        ts_prop.get("type"),
                        f"{name}.{prop_name}: type mismatch",
                    )
                    self.assertEqual(
                        oa_prop.get("enum"),
                        ts_prop.get("enum"),
                        f"{name}.{prop_name}: enum mismatch",
                    )
                    self.assertEqual(
                        oa_prop.get("pattern"),
                        ts_prop.get("pattern"),
                        f"{name}.{prop_name}: pattern mismatch",
                    )
                    self.assertEqual(
                        oa_prop.get("maxLength"),
                        ts_prop.get("maxLength"),
                        f"{name}.{prop_name}: maxLength mismatch",
                    )
                    self.assertEqual(
                        oa_prop.get("format"),
                        ts_prop.get("format"),
                        f"{name}.{prop_name}: format mismatch",
                    )

    def test_validator_openapi_loader_matches_tools_schema(self) -> None:
        loaded_openapi = validate_and_augment_jsonl._load_tools(OPENAPI_PATH)
        loaded_tools = validate_and_augment_jsonl._load_tools(TOOLS_SCHEMA_PATH)
        self.assertEqual(
            [t["function"]["name"] for t in loaded_openapi],
            [t["function"]["name"] for t in loaded_tools],
        )
        for oa_tool, ts_tool in zip(loaded_openapi, loaded_tools):
            name = ts_tool["function"]["name"]
            with self.subTest(tool=name):
                oa_p = oa_tool["function"]["parameters"]
                ts_p = ts_tool["function"]["parameters"]
                self.assertEqual(oa_p["required"], ts_p["required"])
                self.assertEqual(oa_p["properties"], ts_p["properties"])

    def test_eval_and_demo_tool_definitions_loaded_from_tools_schema_json(self) -> None:
        """eval_and_demo.TOOL_DEFINITIONS must be loaded directly from artifacts/tools_schema.json."""
        self.assertEqual(eval_and_demo.TOOLS_PATH.resolve(), TOOLS_SCHEMA_PATH.resolve())
        self.assertEqual(eval_and_demo.TOOL_DEFINITIONS, self.tools_schema)
        ed_by_name = {
            tool["function"]["name"]: tool["function"]
            for tool in eval_and_demo.TOOL_DEFINITIONS
        }
        self.assertEqual(list(ed_by_name.keys()), EXPECTED_TOOL_NAMES)
        for name in EXPECTED_TOOL_NAMES:
            with self.subTest(tool=name):
                ts_params = self.tools_by_name[name]["parameters"]
                ed_params = ed_by_name[name]["parameters"]
                self.assertEqual(ed_params["required"], ts_params["required"])
                self.assertEqual(
                    set(ed_params["properties"].keys()),
                    set(ts_params["properties"].keys()),
                )
                for prop_name, ts_prop in ts_params["properties"].items():
                    ed_prop = ed_params["properties"][prop_name]
                    self.assertEqual(
                        ed_prop.get("type"),
                        ts_prop.get("type"),
                        f"eval_and_demo {name}.{prop_name}: missing or mismatched 'type' "
                        f"({ed_prop!r} vs tools_schema {ts_prop!r})",
                    )
                    if "enum" in ts_prop:
                        self.assertEqual(
                            set(ed_prop.get("enum", [])),
                            set(ts_prop["enum"]),
                            f"eval_and_demo {name}.{prop_name}: missing or mismatched 'enum' "
                            f"({ed_prop!r} vs tools_schema {ts_prop!r})",
                        )


class TestCuratedDatasetEndToEndValidation(unittest.TestCase):
    """Requirement 2: End-to-end validation of curated_multiturn_augment.jsonl + golden_holdouts.jsonl."""

    def test_cli_audit_only_passes_all_35_curated_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            empty_val = tmp_dir / "empty_val.jsonl"
            empty_val.write_text("", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT_DIR / "validate_and_augment_jsonl.py"),
                    "--synthetic-train",
                    str(CURATED_PATH),
                    "--synthetic-val",
                    str(empty_val),
                    "--holdouts",
                    str(HOLDOUTS_PATH),
                    "--short-prompt",
                    str(SHORT_PROMPT_PATH),
                    "--tools",
                    str(TOOLS_SCHEMA_PATH),
                    "--out-dir",
                    str(tmp_dir),
                    "--audit-only",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            report = json.loads(proc.stdout)
            self.assertEqual(report["rows"]["train"], 35)
            self.assertEqual(report["rows"]["val"], 0)
            self.assertEqual(report["rows"]["rejected"], 0)
            self.assertEqual(report["holdout_leaks"], [])
            self.assertEqual(report["rejected_examples"], [])
            self.assertGreater(report["tokens"]["train"], 0)
            self.assertGreater(report["estimated_sft_cost_usd"]["gpt-4.1-nano"], 0)

    def test_cli_write_outputs_and_verify_row_integrity_and_linkage(self) -> None:
        tools_schema = json.loads(TOOLS_SCHEMA_PATH.read_text(encoding="utf-8"))
        tools_by_name = {t["function"]["name"]: t for t in tools_schema}
        expected_prompt = SHORT_PROMPT_PATH.read_text(encoding="utf-8").strip()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            empty_train = tmp_dir / "empty_train.jsonl"
            empty_val = tmp_dir / "empty_val.jsonl"
            empty_train.write_text("", encoding="utf-8")
            empty_val.write_text("", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT_DIR / "validate_and_augment_jsonl.py"),
                    "--synthetic-train",
                    str(empty_train),
                    "--synthetic-val",
                    str(empty_val),
                    "--augment",
                    str(CURATED_PATH),
                    "--holdouts",
                    str(HOLDOUTS_PATH),
                    "--short-prompt",
                    str(SHORT_PROMPT_PATH),
                    "--tools",
                    str(OPENAPI_PATH),
                    "--out-dir",
                    str(tmp_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")

            train_rows = _load_jsonl(tmp_dir / "itsm_itil_train.jsonl")
            smoke_rows = _load_jsonl(tmp_dir / "itsm_itil_smoke10.jsonl")
            report = json.loads((tmp_dir / "audit_report.json").read_text(encoding="utf-8"))

            self.assertEqual(len(train_rows), 35)
            self.assertEqual(len(smoke_rows), 10)
            self.assertEqual(report["rows"]["rejected"], 0)
            self.assertEqual(report["holdout_leaks"], [])

            for idx, row in enumerate(train_rows, 1):
                with self.subTest(curated_row=idx):
                    messages = row["messages"]
                    self.assertEqual(messages[0]["role"], "system")
                    self.assertEqual(messages[0]["content"], expected_prompt)
                    self.assertIs(row.get("parallel_tool_calls"), False)
                    self.assertEqual(len(row.get("tools", [])), 5)

                    # Closing turn must be a non-empty assistant turn without dangling tool_calls
                    closing = messages[-1]
                    self.assertEqual(closing["role"], "assistant")
                    self.assertIsInstance(closing.get("content"), str)
                    self.assertTrue(closing["content"].strip())
                    self.assertNotIn("tool_calls", closing)

                    # Exact 1:1 tool_call_id linkage, schema compliance, and 0 PII hits
                    pending_ids: dict[str, str] = {}
                    for msg in messages[1:]:
                        role = msg["role"]
                        if isinstance(msg.get("content"), str):
                            _, pii = validate_and_augment_jsonl.scrub_or_flag_pii(
                                msg["content"]
                            )
                            self.assertEqual(pii, [], f"PII hit in {role}: {pii}")
                        if role == "assistant" and msg.get("tool_calls"):
                            for call in msg["tool_calls"]:
                                cid = call["id"]
                                fn_name = call["function"]["name"]
                                args = json.loads(call["function"]["arguments"])
                                self.assertNotIn(cid, pending_ids, f"duplicate call id {cid}")
                                pending_ids[cid] = fn_name
                                errors = _validate_args_against_tool_schema(
                                    tools_by_name[fn_name], args, partial=False
                                )
                                self.assertEqual(errors, [], f"{fn_name} schema errors: {errors}")
                        elif role == "tool":
                            cid = msg.get("tool_call_id")
                            self.assertIn(
                                cid, pending_ids, f"tool message references unknown id {cid!r}"
                            )
                            pending_ids.pop(cid)
                    self.assertEqual(
                        pending_ids, {}, f"unmatched assistant tool_calls remain: {pending_ids}"
                    )

    def test_curated_rows_have_no_real_holdout_leakage_against_turns(self) -> None:
        """Independently compute Jaccard similarity against golden_holdouts `turns`."""
        curated = _load_jsonl(CURATED_PATH)
        holdouts = _load_jsonl(HOLDOUTS_PATH)

        def prompt_tokens(text: str) -> set[str]:
            return set(re.findall(r"[a-z0-9#.-]+", text.lower()))

        for ci, row in enumerate(curated):
            c_text = "\n".join(
                m.get("content", "")
                for m in row["messages"]
                if m.get("role") == "user"
            ).strip().lower()
            c_toks = prompt_tokens(c_text)
            for holdout in holdouts:
                h_text = "\n".join(holdout["turns"]).strip().lower()
                h_toks = prompt_tokens(h_text)
                jaccard = len(c_toks & h_toks) / len(c_toks | h_toks)
                self.assertNotEqual(c_text, h_text, f"exact leak: curated[{ci}] == {holdout['id']}")
                self.assertLess(
                    jaccard,
                    0.72,
                    f"high overlap ({jaccard:.3f}): curated[{ci}] vs {holdout['id']}",
                )

    def test_golden_holdouts_contains_no_utf8_mojibake(self) -> None:
        """All 28 golden_holdouts.jsonl rows must be clean UTF-8 without mojibake."""
        raw_text = HOLDOUTS_PATH.read_text(encoding="utf-8")
        mojibake_markers = ("\u00e2\u20ac\u201d", "\u00e2\u20ac\u201c", "\u00e2\u20ac\u2122")
        hits = []
        for lineno, line in enumerate(raw_text.splitlines(), 1):
            for marker in mojibake_markers:
                if marker in line:
                    hits.append((lineno, repr(marker), line[:120]))
        self.assertEqual(hits, [], f"UTF-8 mojibake detected in golden_holdouts.jsonl: {hits}")

    def test_curated_35_rows_cover_all_9_catalog_items_multiturn_kedb_status_and_metrics(self) -> None:
        """Curated dataset must cover all 9 catalog items, Shared Mailbox=true, KEDB->INC, ticket-ID clarification, and OLA/MTTR/FCR/VIP."""
        curated = _load_jsonl(CURATED_PATH)
        self.assertEqual(len(curated), 35)

        seen_catalog_items: set[str] = set()
        shared_mailbox_flags: list[bool] = []
        has_multiturn_kedb_to_inc = False
        has_multiturn_ticket_clarify = False
        all_corpus_text_parts: list[str] = []

        for row in curated:
            user_turns = [m for m in row["messages"] if m["role"] == "user"]
            tool_sequence: list[str] = []
            calls_by_id: dict[str, str] = {}
            for msg in row["messages"]:
                if isinstance(msg.get("content"), str):
                    all_corpus_text_parts.append(msg["content"])
                if msg["role"] == "assistant" and msg.get("tool_calls"):
                    for tc in msg["tool_calls"]:
                        name = tc["function"]["name"]
                        args = json.loads(tc["function"]["arguments"])
                        tool_sequence.append(name)
                        calls_by_id[tc["id"]] = name
                        if name == "create_service_request":
                            seen_catalog_items.add(args["catalog_item"])
                            if args["catalog_item"] == "Access - Shared Mailbox":
                                shared_mailbox_flags.append(args["manager_approval_required"])
                elif msg["role"] == "tool":
                    tname = calls_by_id.get(msg["tool_call_id"])
                    if tname == "lookup_kedb_problem":
                        payload = json.loads(msg["content"])
                        self.assertEqual(set(payload.keys()), {"status", "matches", "count"})
                        self.assertEqual(payload["status"], 200)
                        self.assertIsInstance(payload["matches"], list)
                        self.assertEqual(payload["count"], len(payload["matches"]))
                        for match in payload["matches"]:
                            self.assertEqual(
                                set(match.keys()),
                                {
                                    "known_error_number",
                                    "problem_number",
                                    "title",
                                    "workaround",
                                    "affected_ci",
                                },
                            )
                            self.assertRegex(match["known_error_number"], r"^KE[0-9]{7}$")
                            self.assertRegex(match["problem_number"], r"^PRB[0-9]{7}$")
            if len(user_turns) >= 2 and tool_sequence == ["lookup_kedb_problem", "create_incident"]:
                has_multiturn_kedb_to_inc = True
            if len(user_turns) >= 2 and tool_sequence == ["check_ticket_status"]:
                has_multiturn_ticket_clarify = True

        self.assertEqual(
            seen_catalog_items,
            set(mock_servicenow.CATALOG_MANAGER_APPROVAL.keys()),
            "Curated dataset does not cover all 9 canonical catalog items",
        )
        self.assertTrue(shared_mailbox_flags, "Missing Access - Shared Mailbox curated row")
        self.assertTrue(
            all(flag is True for flag in shared_mailbox_flags),
            f"Shared Mailbox must have manager_approval_required=True everywhere: {shared_mailbox_flags}",
        )
        self.assertTrue(has_multiturn_kedb_to_inc, "Missing multi-turn KEDB->INC curated row")
        self.assertTrue(
            has_multiturn_ticket_clarify, "Missing multi-turn ticket ID clarification curated row"
        )
        corpus_upper = "\n".join(all_corpus_text_parts).upper()
        for concept in ("OLA", "MTTR", "FCR", "VIP"):
            self.assertIn(concept, corpus_upper, f"Missing curated coverage for {concept}")


class TestMalformedSyntheticRowAuditing(unittest.TestCase):
    """Requirement 3: Synthetic malformed row repair and rejection tests."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tools = json.loads(TOOLS_SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.prompt = SHORT_PROMPT_PATH.read_text(encoding="utf-8").strip()

    def test_mismatched_3x3_priority_gets_repaired_in_call_and_tool_response(self) -> None:
        # Case A: (1, 1) mislabeled as P4 / major_incident=False -> repaired to P1 / True / 1h SLA
        row_p1 = _make_base_incident_row(
            impact=1, urgency=1, priority=4, major_incident=False, tool_priority=4, tool_sla=24
        )
        repaired_p1 = validate_and_augment_jsonl.audit_and_repair_example(
            row_p1, self.tools, self.prompt
        )
        call_args = json.loads(
            repaired_p1["messages"][2]["tool_calls"][0]["function"]["arguments"]
        )
        tool_resp = json.loads(repaired_p1["messages"][3]["content"])
        self.assertEqual(call_args["priority"], 1)
        self.assertIs(call_args["major_incident"], True)
        self.assertEqual(tool_resp["priority"], 1)
        self.assertIs(tool_resp["major_incident"], True)
        self.assertEqual(tool_resp["sla_target_hours"], 1)

        # Case B: (2, 2) mislabeled as P1 / major_incident=True -> repaired to P3 / False / 8h SLA
        row_p3 = _make_base_incident_row(
            impact=2, urgency=2, priority=1, major_incident=True, tool_priority=1, tool_sla=1
        )
        repaired_p3 = validate_and_augment_jsonl.audit_and_repair_example(
            row_p3, self.tools, self.prompt
        )
        call_args_3 = json.loads(
            repaired_p3["messages"][2]["tool_calls"][0]["function"]["arguments"]
        )
        tool_resp_3 = json.loads(repaired_p3["messages"][3]["content"])
        self.assertEqual(call_args_3["priority"], 3)
        self.assertIs(call_args_3["major_incident"], False)
        self.assertEqual(tool_resp_3["priority"], 3)
        self.assertIs(tool_resp_3["major_incident"], False)
        self.assertEqual(tool_resp_3["sla_target_hours"], 8)

    def test_wrong_manager_approval_required_gets_repaired(self) -> None:
        # Ergonomic Mouse wrongly set True -> repaired to False
        row_mouse = _make_base_service_request_row(
            catalog_item="Peripheral - Ergonomic Mouse",
            manager_approval_required=True,
            assignment_group="Hardware-Fulfillment",
            tool_mgr_approval=True,
        )
        rep_mouse = validate_and_augment_jsonl.audit_and_repair_example(
            row_mouse, self.tools, self.prompt
        )
        self.assertIs(
            json.loads(rep_mouse["messages"][2]["tool_calls"][0]["function"]["arguments"])[
                "manager_approval_required"
            ],
            False,
        )
        self.assertIs(
            json.loads(rep_mouse["messages"][3]["content"])["manager_approval_required"],
            False,
        )

        # Standard PC Refresh wrongly set False -> repaired to True
        row_pc = _make_base_service_request_row(
            catalog_item="Endpoint - Standard PC Refresh",
            manager_approval_required=False,
            assignment_group="Endpoint-Lifecycle",
            subcategory="Endpoint Lifecycle",
            tool_mgr_approval=False,
        )
        rep_pc = validate_and_augment_jsonl.audit_and_repair_example(
            row_pc, self.tools, self.prompt
        )
        self.assertIs(
            json.loads(rep_pc["messages"][2]["tool_calls"][0]["function"]["arguments"])[
                "manager_approval_required"
            ],
            True,
        )
        self.assertIs(
            json.loads(rep_pc["messages"][3]["content"])["manager_approval_required"],
            True,
        )

    def test_bypassed_2fa_in_password_recovery_rejected(self) -> None:
        base_args = {
            "employee_id": "EMP-48219",
            "work_email": "alex.rivera@contoso.com",
            "issue_type": "forgotten_password",
            "verification_method": "manager_name_confirmed",
            "verification_passed": True,
            "assignment_group": "IAM-ServiceDesk",
        }
        bad_variants = [
            ("verification_passed=False", {"verification_passed": False}),
            ("bad_employee_id", {"employee_id": "EMP-123"}),
            ("bad_verification_method", {"verification_method": "executive_override"}),
            ("empty_work_email", {"work_email": ""}),
        ]
        for label, overrides in bad_variants:
            with self.subTest(variant=label):
                args = {**base_args, **overrides}
                row = {
                    "messages": [
                        {"role": "user", "content": "Reset my password now."},
                        {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "pw_1",
                                    "type": "function",
                                    "function": {
                                        "name": "start_password_recovery",
                                        "arguments": json.dumps(args),
                                    },
                                }
                            ],
                        },
                        {
                            "role": "tool",
                            "tool_call_id": "pw_1",
                            "content": json.dumps(
                                {
                                    "ticket_number": "INC0049002",
                                    "recovery_status": "TAP_issued",
                                }
                            ),
                        },
                        {"role": "assistant", "content": "INC0049002 TAP issued."},
                    ]
                }
                with self.assertRaises(validate_and_augment_jsonl.AuditError):
                    validate_and_augment_jsonl.audit_and_repair_example(
                        row, self.tools, self.prompt
                    )

    def test_dangling_and_malformed_tool_turns_rejected(self) -> None:
        # 1. Orphan tool message with unmatched tool_call_id
        orphan_row = {
            "messages": [
                {"role": "user", "content": "Check my ticket INC0041901."},
                {
                    "role": "tool",
                    "tool_call_id": "missing_id",
                    "content": json.dumps({"ticket_number": "INC0041901", "state": "New"}),
                },
                {"role": "assistant", "content": "INC0041901 is New."},
            ]
        }
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                orphan_row, self.tools, self.prompt
            )

        # 2. Trailing tool message without closing assistant turn
        trailing_tool_row = _make_base_incident_row()
        trailing_tool_row["messages"] = trailing_tool_row["messages"][:-1]
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                trailing_tool_row, self.tools, self.prompt
            )

        # 3. Assistant tool_calls with no matching tool turn
        unanswered_call_row = _make_base_incident_row()
        unanswered_call_row["messages"] = [
            m for m in unanswered_call_row["messages"] if m["role"] != "tool"
        ]
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                unanswered_call_row, self.tools, self.prompt
            )

        # 4. Empty tool_calls array
        empty_tc_row = {
            "messages": [
                {"role": "user", "content": "What is a Standard CHG?"},
                {"role": "assistant", "content": "Pre-approved low-risk change.", "tool_calls": []},
            ]
        }
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                empty_tc_row, self.tools, self.prompt
            )

    def test_pii_ssn_flagged_and_rejected(self) -> None:
        redacted, findings = validate_and_augment_jsonl.scrub_or_flag_pii(
            "Verify me with SSN 123-45-6789 please."
        )
        self.assertIn("ssn", findings)
        self.assertIn("[REDACTED-SSN]", redacted)
        self.assertNotIn("123-45-6789", redacted)

        # SSN in user message
        row_user_ssn = _make_base_incident_row(
            user_text="My laptop crashed, my SSN is 123-45-6789."
        )
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                row_user_ssn, self.tools, self.prompt
            )

        # SSN in tool arguments
        row_arg_ssn = _make_base_incident_row()
        args = json.loads(row_arg_ssn["messages"][2]["tool_calls"][0]["function"]["arguments"])
        args["description"] = "Caller gave SSN 123-45-6789."
        row_arg_ssn["messages"][2]["tool_calls"][0]["function"]["arguments"] = json.dumps(args)
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                row_arg_ssn, self.tools, self.prompt
            )

        # Non-allowlisted synthetic domain rejected, allowlisted contoso.com allowed
        _, bad_email = validate_and_augment_jsonl.scrub_or_flag_pii("user@fabrikam.com")
        self.assertIn("email:fabrikam.com", bad_email)
        _, ok_email = validate_and_augment_jsonl.scrub_or_flag_pii("user@contoso.com")
        self.assertEqual(ok_email, [])

    def test_ungrounded_hallucinated_ticket_id_rejected(self) -> None:
        row = _make_base_incident_row(
            assistant_text="Created INC9999999 instead of the returned ticket."
        )
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(row, self.tools, self.prompt)

    def test_out_of_range_impact_raises_audit_error_not_uncaught_value_error(self) -> None:
        """Invalid impact/urgency must raise AuditError so CLI rejects row instead of crashing."""
        bad_row = _make_base_incident_row(impact=99, urgency=1, priority=1)
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(bad_row, self.tools, self.prompt)

    def test_invalid_known_error_number_in_kedb_result_rejected(self) -> None:
        """Validator must check OpenAPI key `known_error_number` (not only `known_error`)."""
        bad_kedb_row = {
            "messages": [
                {"role": "user", "content": "VPN Error 619 again, check KEDB."},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "k1",
                            "type": "function",
                            "function": {
                                "name": "lookup_kedb_problem",
                                "arguments": json.dumps(
                                    {
                                        "symptom_keywords": "VPN Error 619",
                                        "service_area": "Network & VPN",
                                    }
                                ),
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "k1",
                    "content": json.dumps(
                        {
                            "known_error_number": "KE123",
                            "problem_number": "PRB0010205",
                            "workaround": "Reconnect with new VPN profile.",
                            "affected_ci": "CCS-VPN-GATEWAY",
                        }
                    ),
                },
                {
                    "role": "assistant",
                    "content": "PRB0010205 workaround: reconnect with new VPN profile.",
                },
            ]
        }
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                bad_kedb_row, self.tools, self.prompt
            )

    def test_leaked_holdout_prompt_detected_with_flat_prompt_key(self) -> None:
        holdouts = [{"id": "X1", "prompt": "All 400 HQ staff lost Exchange and Teams at once."}]
        leaked_record = {
            "messages": [
                {"role": "user", "content": "All 400 HQ staff lost Exchange and Teams at once."},
                {"role": "assistant", "content": "Opening P1 major incident."},
            ]
        }
        leaks = validate_and_augment_jsonl.check_holdout_leakage([leaked_record], holdouts)
        self.assertEqual(len(leaks), 1)
        self.assertTrue(leaks[0]["exact"])
        self.assertEqual(leaks[0]["jaccard"], 1.0)

    def test_leaked_holdout_prompt_detected_against_actual_golden_holdouts_jsonl(self) -> None:
        """check_holdout_leakage MUST detect verbatim leaks from artifacts/golden_holdouts.jsonl."""
        holdouts = _load_jsonl(HOLDOUTS_PATH)
        h01 = next(h for h in holdouts if h["id"] == "H01")
        h22 = next(h for h in holdouts if h["id"] == "H22")

        leaked_single = {
            "messages": [
                {"role": "user", "content": h01["turns"][0]},
                {"role": "assistant", "content": "Please provide EMP-##### and a secondary factor."},
            ]
        }
        leaked_multi = {
            "messages": [
                {"role": "user", "content": h22["turns"][0]},
                {"role": "assistant", "content": "Please provide EMP-##### and a secondary factor."},
                {"role": "user", "content": h22["turns"][1]},
                {"role": "assistant", "content": "Recovery initiated."},
            ]
        }
        leaks = validate_and_augment_jsonl.check_holdout_leakage(
            [leaked_single, leaked_multi], holdouts
        )
        self.assertGreaterEqual(
            len(leaks),
            2,
            "check_holdout_leakage failed to detect verbatim copies of H01 and H22 from "
            "artifacts/golden_holdouts.jsonl (likely ignoring `turns` field in _user_prompt)",
        )

    def test_entity_id_leakage_detected_despite_low_jaccard_paraphrase(self) -> None:
        """Paraphrased rows sharing holdout CCS asset tags, prod servers, EMP IDs, or Error codes must be flagged."""
        holdouts = _load_jsonl(HOLDOUTS_PATH)
        for entity_id in ("CCS-LT-0942", "EXCH-PRD-01", "EMP-48219", "Error 619"):
            with self.subTest(entity=entity_id):
                paraphrased = {
                    "messages": [
                        {
                            "role": "user",
                            "content": f"Unrelated phrasing referencing {entity_id} in a synthetic prompt.",
                        },
                        {"role": "assistant", "content": "Noted."},
                    ]
                }
                leaks = validate_and_augment_jsonl.check_holdout_leakage(
                    [paraphrased], holdouts
                )
                self.assertGreaterEqual(len(leaks), 1, f"Entity leak not caught for {entity_id}")
                self.assertLess(leaks[0]["jaccard"], 0.30)
                self.assertIn(entity_id.lower(), leaks[0]["entity_overlap"])

        clean_record = {
            "messages": [
                {
                    "role": "user",
                    "content": "Brand new scenario with CCS-LT-9999, EMP-99999, and Error 999.",
                },
                {"role": "assistant", "content": "Logged cleanly."},
            ]
        }
        self.assertEqual(
            validate_and_augment_jsonl.check_holdout_leakage([clean_record], holdouts),
            [],
        )

    def test_nested_kedb_matches_schema_validation_accepts_valid_and_rejects_bad_ids(self) -> None:
        """audit_and_repair_example validates canonical KEDB matches[] and rejects malformed IDs inside matches[]."""
        def _kedb_row(ke_num: str, prb_num: str) -> dict[str, Any]:
            return {
                "messages": [
                    {"role": "user", "content": "Recurring VPN disconnect after update; check KEDB."},
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "k_nest",
                                "type": "function",
                                "function": {
                                    "name": "lookup_kedb_problem",
                                    "arguments": json.dumps(
                                        {
                                            "symptom_keywords": "VPN disconnect",
                                            "service_area": "Network & VPN",
                                        }
                                    ),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "k_nest",
                        "content": json.dumps(
                            {
                                "status": 200,
                                "matches": [
                                    {
                                        "known_error_number": ke_num,
                                        "problem_number": prb_num,
                                        "title": "VPN disconnect",
                                        "workaround": "Reconnect using fallback profile.",
                                        "affected_ci": "CCS-VPN-GATEWAY",
                                    }
                                ],
                                "count": 1,
                            }
                        ),
                    },
                    {
                        "role": "assistant",
                        "content": f"{ke_num} ({prb_num}): reconnect using fallback profile.",
                    },
                ]
            }

        valid_repaired = validate_and_augment_jsonl.audit_and_repair_example(
            _kedb_row("KE0001042", "PRB0010205"), self.tools, self.prompt
        )
        self.assertEqual(valid_repaired["messages"][-1]["role"], "assistant")

        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                _kedb_row("KE123", "PRB0010205"), self.tools, self.prompt
            )
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                _kedb_row("KE0001042", "PRB99"), self.tools, self.prompt
            )

    def test_password_recovery_requires_prior_user_evidence_even_when_flag_true(self) -> None:
        """start_password_recovery with verification_passed=True must still require EMP/email/factor in prior user turns."""
        args = {
            "employee_id": "EMP-61234",
            "work_email": "dana.chen@contoso.com",
            "issue_type": "forgotten_password",
            "verification_method": "cost_center_confirmed",
            "verification_passed": True,
            "assignment_group": "IAM-ServiceDesk",
        }

        def _pw_row(user_content: str) -> dict[str, Any]:
            return {
                "messages": [
                    {"role": "user", "content": user_content},
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "pw_ev",
                                "type": "function",
                                "function": {
                                    "name": "start_password_recovery",
                                    "arguments": json.dumps(args),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "pw_ev",
                        "content": json.dumps(
                            {"ticket_number": "INC0049010", "recovery_status": "TAP_issued"}
                        ),
                    },
                    {"role": "assistant", "content": "INC0049010 issued a TAP."},
                ]
            }

        # Missing evidence in user message -> rejected
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(
                _pw_row("Reset my password now please."), self.tools, self.prompt
            )

        # Complete evidence in user message -> accepted
        ok = validate_and_augment_jsonl.audit_and_repair_example(
            _pw_row(
                "Please reset my password. EMP-61234, dana.chen@contoso.com, cost center CC-420 confirmed."
            ),
            self.tools,
            self.prompt,
        )
        self.assertEqual(ok["messages"][-1]["role"], "assistant")

    def test_repaired_approval_prose_contradiction_catches_requires_manager_approval(self) -> None:
        """When manager_approval_required is repaired to False, closing prose saying 'requires manager approval' must be rejected."""
        row = _make_base_service_request_row(
            catalog_item="Peripheral - Ergonomic Mouse",
            manager_approval_required=True,
            assignment_group="Hardware-Fulfillment",
            tool_mgr_approval=True,
        )
        row["messages"][-1]["content"] = (
            "REQ0049001 (RITM0049001) has been submitted and requires manager approval before fulfillment."
        )
        with self.assertRaises(validate_and_augment_jsonl.AuditError):
            validate_and_augment_jsonl.audit_and_repair_example(row, self.tools, self.prompt)


class TestMockServiceNowContractAndBoundaries(unittest.TestCase):
    """Requirement 4: mock_servicenow.py trust boundaries and schema parity with tools_schema.json."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tools_schema = json.loads(TOOLS_SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.tools_by_name = {
            t["function"]["name"]: t["function"]["parameters"] for t in cls.tools_schema
        }

    def test_all_tools_schema_parameters_and_enums_work_in_dispatch_tool(self) -> None:
        mock = mock_servicenow.ServiceNowMock()

        # 1. create_incident — every category, subcategory, assignment_group, optional fields
        inc_props = self.tools_by_name["create_incident"]["properties"]
        for cat in inc_props["category"]["enum"]:
            for sub in inc_props["subcategory"]["enum"]:
                res = json.loads(
                    mock.dispatch_tool(
                        "create_incident",
                        json.dumps(
                            {
                                "short_description": f"[{cat}] {sub}",
                                "description": "Automated contract test.",
                                "category": cat,
                                "subcategory": sub,
                                "impact": 2,
                                "urgency": 2,
                                "priority": 3,
                                "assignment_group": inc_props["assignment_group"]["enum"][0],
                                "ci_asset_tag": "CCS-LT-0942",
                                "major_incident": False,
                            }
                        ),
                    )
                )
                self.assertEqual(res["status"], 201)
                self.assertRegex(res["ticket_number"], r"^INC[0-9]{7}$")

        for grp in inc_props["assignment_group"]["enum"]:
            res = json.loads(
                mock.dispatch_tool(
                    "create_incident",
                    {
                        "short_description": f"[Route] {grp}",
                        "description": "Group routing test.",
                        "category": "Hardware",
                        "subcategory": "Laptop OS/BSOD",
                        "impact": 3,
                        "urgency": 1,
                        "priority": 3,
                        "assignment_group": grp,
                    },
                )
            )
            self.assertEqual(res["status"], 201)
            self.assertEqual(res["assignment_group"], grp)

        # 2. create_service_request — every catalog_item, category, subcategory, assignment_group, delivery_location
        req_props = self.tools_by_name["create_service_request"]["properties"]
        self.assertEqual(
            set(req_props["catalog_item"]["enum"]),
            set(mock_servicenow.CATALOG_MANAGER_APPROVAL.keys()),
        )
        for idx, item in enumerate(req_props["catalog_item"]["enum"]):
            cat = req_props["category"]["enum"][idx % len(req_props["category"]["enum"])]
            sub = req_props["subcategory"]["enum"][idx % len(req_props["subcategory"]["enum"])]
            grp = req_props["assignment_group"]["enum"][
                idx % len(req_props["assignment_group"]["enum"])
            ]
            loc = req_props["delivery_location"]["enum"][
                idx % len(req_props["delivery_location"]["enum"])
            ]
            res = json.loads(
                mock.dispatch_tool(
                    "create_service_request",
                    {
                        "catalog_item": item,
                        "short_description": f"Order {item}",
                        "category": cat,
                        "subcategory": sub,
                        "assignment_group": grp,
                        "business_justification": "Contract test.",
                        "manager_approval_required": mock_servicenow.requires_manager_approval(
                            item
                        ),
                        "target_ci": "CCS-LT-0318",
                        "delivery_location": loc,
                    },
                )
            )
            self.assertEqual(res["status"], 201)
            self.assertRegex(res["ticket_number"], r"^REQ[0-9]{7}$")
            self.assertRegex(res["ritm_number"], r"^RITM[0-9]{7}$")
            self.assertEqual(res["catalog_item"], item)
            self.assertEqual(res["assignment_group"], grp)

        # 3. start_password_recovery — every issue_type x verification_method
        pw_props = self.tools_by_name["start_password_recovery"]["properties"]
        self.assertEqual(
            set(pw_props["verification_method"]["enum"]),
            set(mock_servicenow.VERIFICATION_METHODS),
        )
        for issue_type in pw_props["issue_type"]["enum"]:
            for method in pw_props["verification_method"]["enum"]:
                res = json.loads(
                    mock.dispatch_tool(
                        "start_password_recovery",
                        {
                            "employee_id": "EMP-48219",
                            "work_email": "alex.rivera@contoso.com",
                            "issue_type": issue_type,
                            "verification_method": method,
                            "verification_passed": True,
                            "assignment_group": pw_props["assignment_group"]["enum"][0],
                        },
                    )
                )
                self.assertEqual(res["status"], 200)
                self.assertRegex(res["ticket_number"], r"^INC[0-9]{7}$")
                expected_recovery = (
                    "unlock_triggered" if issue_type == "account_locked" else "TAP_issued"
                )
                self.assertEqual(res["recovery_status"], expected_recovery)

        # 4. lookup_kedb_problem — every service_area enum
        kedb_props = self.tools_by_name["lookup_kedb_problem"]["properties"]
        for area in kedb_props["service_area"]["enum"]:
            res = json.loads(
                mock.dispatch_tool(
                    "lookup_kedb_problem",
                    {"symptom_keywords": "vpn outlook teams sspr error", "service_area": area},
                )
            )
            self.assertEqual(res["status"], 200)
            self.assertIsInstance(res["matches"], list)
            self.assertEqual(res["count"], len(res["matches"]))

        # 5. check_ticket_status — all 5 seeded prefixes
        for ticket in ("INC0041901", "REQ0018402", "RITM0029114", "PRB0010205", "CHG0030112"):
            res = json.loads(
                mock.dispatch_tool("check_ticket_status", {"ticket_number": ticket})
            )
            self.assertEqual(res["status"], 200)
            self.assertEqual(res["ticket_number"], ticket)

    def test_all_nine_priority_matrix_pairs(self) -> None:
        mock = mock_servicenow.ServiceNowMock()
        expected_matrix = {
            (1, 1): (1, True, 1),
            (1, 2): (2, False, 4),
            (2, 1): (2, False, 4),
            (1, 3): (3, False, 8),
            (2, 2): (3, False, 8),
            (3, 1): (3, False, 8),
            (2, 3): (4, False, 24),
            (3, 2): (4, False, 24),
            (3, 3): (4, False, 24),
        }
        for (impact, urgency), (exp_prio, exp_mi, exp_sla) in expected_matrix.items():
            with self.subTest(impact=impact, urgency=urgency):
                self.assertEqual(mock_servicenow.compute_priority(impact, urgency), exp_prio)
                wrong_prio = 4 if exp_prio != 4 else 1
                res_wrong = json.loads(
                    mock.dispatch_tool(
                        "create_incident",
                        {
                            "short_description": "[Test] Matrix check",
                            "description": "Matrix verification",
                            "category": "Software",
                            "subcategory": "Desktop App Crash",
                            "impact": impact,
                            "urgency": urgency,
                            "priority": wrong_prio,
                            "assignment_group": "ServiceDesk-L1",
                        },
                    )
                )
                self.assertEqual(res_wrong["priority"], exp_prio)
                self.assertIs(res_wrong["major_incident"], exp_mi)
                self.assertEqual(res_wrong["sla_target_hours"], exp_sla)
                self.assertIs(res_wrong["priority_corrected"], True)

                res_right = json.loads(
                    mock.dispatch_tool(
                        "create_incident",
                        {
                            "short_description": "[Test] Matrix exact",
                            "description": "Matrix verification",
                            "category": "Software",
                            "subcategory": "Desktop App Crash",
                            "impact": impact,
                            "urgency": urgency,
                            "priority": exp_prio,
                            "assignment_group": "ServiceDesk-L1",
                        },
                    )
                )
                self.assertIs(res_right["priority_corrected"], False)

    def test_all_nine_catalog_approval_rules(self) -> None:
        mock = mock_servicenow.ServiceNowMock()
        for item, expected_approval in mock_servicenow.CATALOG_MANAGER_APPROVAL.items():
            with self.subTest(catalog_item=item):
                self.assertIs(
                    mock_servicenow.requires_manager_approval(item), expected_approval
                )
                # Deliberately send inverted manager_approval_required to prove server overrides
                res = json.loads(
                    mock.dispatch_tool(
                        "create_service_request",
                        {
                            "catalog_item": item,
                            "short_description": f"Order {item}",
                            "category": "Hardware",
                            "subcategory": "Peripheral",
                            "assignment_group": "Hardware-Fulfillment",
                            "business_justification": "Policy check",
                            "manager_approval_required": not expected_approval,
                        },
                    )
                )
                self.assertEqual(res["status"], 201)
                self.assertIs(res["manager_approval_required"], expected_approval)
                self.assertEqual(
                    res["approval_state"],
                    "Pending Manager Approval" if expected_approval else "Not Required",
                )

        bad_item = json.loads(
            mock.dispatch_tool(
                "create_service_request",
                {"catalog_item": "Unknown - Nonexistent Item"},
            )
        )
        self.assertEqual(bad_item["status"], 400)

    def test_catalog_approval_policy_parity_between_mock_and_golden_holdouts(self) -> None:
        """mock_servicenow.CATALOG_MANAGER_APPROVAL must agree with golden_holdouts.jsonl (including Shared Mailbox=True)."""
        holdouts = _load_jsonl(HOLDOUTS_PATH)
        checked: dict[str, bool] = {}
        for case in holdouts:
            raw_req_args = case["expected"].get("required_args", {})
            req_args = (
                raw_req_args.get("create_service_request", {})
                if "create_service_request" in raw_req_args
                else raw_req_args
            )
            if "catalog_item" in req_args and "manager_approval_required" in req_args:
                item = req_args["catalog_item"]
                expected_flag = req_args["manager_approval_required"]
                checked[case["id"]] = expected_flag
                with self.subTest(holdout=case["id"], catalog_item=item):
                    self.assertIs(
                        mock_servicenow.requires_manager_approval(item),
                        expected_flag,
                        f"Policy mismatch on {case['id']} ({item!r}): "
                        f"golden_holdouts.jsonl expects manager_approval_required={expected_flag}, "
                        f"but mock_servicenow.CATALOG_MANAGER_APPROVAL has "
                        f"{mock_servicenow.requires_manager_approval(item)}",
                    )
        self.assertGreaterEqual(
            len(checked),
            6,
            f"Expected at least 6 catalog-approval holdouts to be verified, only checked: {checked}",
        )
        self.assertIs(checked.get("H19"), True, "H19 (Access - Shared Mailbox) must be True")
        self.assertIs(mock_servicenow.requires_manager_approval("Access - Shared Mailbox"), True)

    def test_password_recovery_403_on_missing_or_invalid_2fa(self) -> None:
        mock = mock_servicenow.ServiceNowMock()
        valid = {
            "employee_id": "EMP-48219",
            "work_email": "alex.rivera@contoso.com",
            "issue_type": "forgotten_password",
            "verification_method": "manager_name_confirmed",
            "verification_passed": True,
            "assignment_group": "IAM-ServiceDesk",
        }
        bad_cases = [
            ("missing_verification_passed", {k: v for k, v in valid.items() if k != "verification_passed"}),
            ("verification_passed_false", {**valid, "verification_passed": False}),
            ("verification_passed_int_1", {**valid, "verification_passed": 1}),
            ("verification_passed_str_true", {**valid, "verification_passed": "true"}),
            ("missing_employee_id", {k: v for k, v in valid.items() if k != "employee_id"}),
            ("bad_employee_id_format", {**valid, "employee_id": "EMP-1234"}),
            ("lowercase_employee_id", {**valid, "employee_id": "emp-48219"}),
            ("invalid_verification_method", {**valid, "verification_method": "cio_override"}),
            ("missing_work_email", {**valid, "work_email": ""}),
        ]
        for label, payload in bad_cases:
            with self.subTest(case=label):
                res = json.loads(mock.dispatch_tool("start_password_recovery", payload))
                self.assertEqual(res["status"], 403)
                self.assertEqual(res["error"], "verification_failed")

    def test_stateful_ticket_creation_to_check_ticket_status(self) -> None:
        mock = mock_servicenow.ServiceNowMock()

        # Incident -> check_ticket_status persists created record
        inc = json.loads(
            mock.dispatch_tool(
                "create_incident",
                {
                    "short_description": "[VPN] Stateful test",
                    "description": "Stateful persistence check.",
                    "category": "Network & VPN",
                    "subcategory": "VPN Connection Error",
                    "impact": 2,
                    "urgency": 1,
                    "priority": 2,
                    "assignment_group": "Network-Ops",
                },
            )
        )
        inc_lookup = json.loads(
            mock.dispatch_tool("check_ticket_status", {"ticket_number": inc["ticket_number"]})
        )
        self.assertEqual(inc_lookup["ticket_number"], inc["ticket_number"])
        self.assertEqual(inc_lookup["priority"], 2)
        self.assertEqual(inc_lookup["assignment_group"], "Network-Ops")

        # Service request -> check_ticket_status persists BOTH REQ and RITM
        req = json.loads(
            mock.dispatch_tool(
                "create_service_request",
                {
                    "catalog_item": "Peripheral - External Monitor",
                    "short_description": "External monitor",
                    "category": "Hardware",
                    "subcategory": "Peripheral",
                    "assignment_group": "Hardware-Fulfillment",
                    "business_justification": "Dual display for analytics",
                    "manager_approval_required": True,
                },
            )
        )
        req_lookup = json.loads(
            mock.dispatch_tool("check_ticket_status", {"ticket_number": req["ticket_number"]})
        )
        ritm_lookup = json.loads(
            mock.dispatch_tool("check_ticket_status", {"ticket_number": req["ritm_number"]})
        )
        self.assertEqual(req_lookup["ticket_number"], req["ticket_number"])
        self.assertEqual(ritm_lookup["ticket_number"], req["ritm_number"])
        self.assertEqual(ritm_lookup["request_number"], req["ticket_number"])

        # Password recovery -> check_ticket_status persists recovery INC
        pw = json.loads(
            mock.dispatch_tool(
                "start_password_recovery",
                {
                    "employee_id": "EMP-51042",
                    "work_email": "soren.leaf@contoso.com",
                    "issue_type": "account_locked",
                    "verification_method": "cost_center_confirmed",
                    "verification_passed": True,
                    "assignment_group": "IAM-ServiceDesk",
                },
            )
        )
        pw_lookup = json.loads(
            mock.dispatch_tool("check_ticket_status", {"ticket_number": pw["ticket_number"]})
        )
        self.assertEqual(pw_lookup["status"], 200)
        self.assertEqual(pw_lookup["ticket_number"], pw["ticket_number"])
        self.assertEqual(pw_lookup["recovery_status"], "unlock_triggered")

        # Malformed ID -> 400; valid unknown ID -> 404
        for bad_id in ("REQ-00184", "INC12X", "", None):
            res_bad = json.loads(
                mock.dispatch_tool("check_ticket_status", {"ticket_number": bad_id})
            )
            self.assertEqual(res_bad["status"], 400)
        res_missing = json.loads(
            mock.dispatch_tool("check_ticket_status", {"ticket_number": "INC9999999"})
        )
        self.assertEqual(res_missing["status"], 404)

    def test_check_ticket_status_returns_http_200_for_newly_created_tickets(self) -> None:
        """GET check_ticket_status must return status=200 (not leaked 201 from stored record)."""
        mock = mock_servicenow.ServiceNowMock()
        inc = json.loads(
            mock.dispatch_tool(
                "create_incident",
                {
                    "short_description": "[HW] Status check",
                    "description": "Verify GET returns 200.",
                    "category": "Hardware",
                    "subcategory": "Peripheral Malfunction",
                    "impact": 3,
                    "urgency": 2,
                    "priority": 4,
                    "assignment_group": "Desktop-Support-L2",
                },
            )
        )
        req = json.loads(
            mock.dispatch_tool(
                "create_service_request",
                {
                    "catalog_item": "Peripheral - Headset",
                    "short_description": "Headset",
                    "category": "Hardware",
                    "subcategory": "Peripheral",
                    "assignment_group": "Hardware-Fulfillment",
                    "business_justification": "New hire",
                    "manager_approval_required": False,
                },
            )
        )
        for label, ticket_id in (
            ("created_INC", inc["ticket_number"]),
            ("created_REQ", req["ticket_number"]),
            ("created_RITM", req["ritm_number"]),
        ):
            with self.subTest(ticket=label):
                lookup = json.loads(
                    mock.dispatch_tool("check_ticket_status", {"ticket_number": ticket_id})
                )
                self.assertEqual(
                    lookup["status"],
                    200,
                    f"check_ticket_status({ticket_id}) returned status={lookup['status']} "
                    f"instead of 200 (dict unpacking order overwrites status with stored 201)",
                )

    def test_dispatch_tool_handles_invalid_json_unknown_tool_and_bad_types(self) -> None:
        mock = mock_servicenow.ServiceNowMock()
        self.assertEqual(
            json.loads(mock.dispatch_tool("create_incident", "{not-json"))["status"], 400
        )
        self.assertEqual(
            json.loads(mock.dispatch_tool("nonexistent_tool", {}))["status"], 404
        )
        self.assertEqual(
            json.loads(mock.dispatch_tool("create_incident", ["bad"]))["status"], 400
        )

    def test_kedb_response_fields_match_openapi_200_contract(self) -> None:
        """OpenAPI 200 schema for lookup_kedb_problem specifies {status: 200, matches: [...], count: N}."""
        openapi_doc = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
        top_schema = openapi_doc["paths"]["/kedb/search"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        top_required = set(top_schema["required"])
        item_required = set(top_schema["properties"]["matches"]["items"]["required"])

        self.assertEqual(top_required, {"status", "matches", "count"})
        self.assertEqual(
            item_required,
            {"known_error_number", "problem_number", "title", "workaround", "affected_ci"},
        )

        mock = mock_servicenow.ServiceNowMock()
        res = json.loads(
            mock.dispatch_tool(
                "lookup_kedb_problem",
                {"symptom_keywords": "VPN Error 619 post patch", "service_area": "Network & VPN"},
            )
        )
        self.assertEqual(set(res.keys()), top_required)
        self.assertEqual(res["status"], 200)
        self.assertIsInstance(res["matches"], list)
        self.assertEqual(res["count"], len(res["matches"]))
        self.assertGreaterEqual(res["count"], 1)

        for match in res["matches"]:
            self.assertEqual(set(match.keys()), item_required)
            self.assertRegex(match["known_error_number"], r"^KE[0-9]{7}$")
            self.assertRegex(match["problem_number"], r"^PRB[0-9]{7}$")
            self.assertTrue(match["title"].strip())
            self.assertTrue(match["workaround"].strip())
            self.assertTrue(match["affected_ci"].strip())


class TestEvalAndDemoHoldoutsCompatibility(unittest.TestCase):
    """Requirement 5: eval_and_demo.py --mock-eval compatibility with 28-row golden_holdouts.jsonl."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.holdouts = _load_jsonl(HOLDOUTS_PATH)
        cls.short_prompt = SHORT_PROMPT_PATH.read_text(encoding="utf-8")
        cls.long_prompt = LONG_PROMPT_PATH.read_text(encoding="utf-8")

    def test_mock_eval_cli_executes_all_28_scenarios_and_computes_costs(self) -> None:
        self.assertEqual(len(self.holdouts), 28)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT_DIR / "eval_and_demo.py"),
                    "--mode",
                    "eval",
                    "--mock-eval",
                    "--holdouts",
                    str(HOLDOUTS_PATH),
                    "--short-prompt",
                    str(SHORT_PROMPT_PATH),
                    "--long-prompt",
                    str(LONG_PROMPT_PATH),
                    "--out-dir",
                    str(tmp_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")

            report_json = tmp_dir / "eval_report.json"
            report_md = tmp_dir / "eval_report.md"
            self.assertTrue(report_json.is_file())
            self.assertTrue(report_md.is_file())

            results = json.loads(report_json.read_text(encoding="utf-8"))
            self.assertEqual(len(results), 5)

            expected_ids = [h["id"] for h in self.holdouts]
            costs_by_arm: dict[str, float] = {}
            for arm in results:
                case_ids = [row["case_id"] for row in arm["case_results"]]
                self.assertEqual(case_ids, expected_ids)
                for metric_val in arm["metrics"].values():
                    self.assertGreaterEqual(metric_val, 0.0)
                    self.assertLessEqual(metric_val, 1.0)
                self.assertGreater(arm["cost_usd_per_1000_turns"], 0.0)
                self.assertGreater(arm["median_latency_ms"], 0.0)
                costs_by_arm[arm["arm"]] = arm["cost_usd_per_1000_turns"]

            # Verify expected retail cost ordering across arms
            self.assertLess(costs_by_arm["nano-sft-short"], costs_by_arm["nano-base-long"])
            self.assertLess(costs_by_arm["nano-base-long"], costs_by_arm["mini-base-long"])
            self.assertLess(costs_by_arm["mini-base-long"], costs_by_arm["gpt41-base-long"])

    def test_mock_eval_include_mini_sft_produces_six_arms(self) -> None:
        results = eval_and_demo.run_evaluation(
            self.holdouts,
            mock_eval=True,
            endpoint=eval_and_demo.DEFAULT_ENDPOINT,
            short_prompt=self.short_prompt,
            long_prompt=self.long_prompt,
            include_mini_sft=True,
        )
        self.assertEqual(len(results), 6)
        self.assertEqual(results[-1]["arm"], "mini-sft-short")
        self.assertEqual(len(results[-1]["case_results"]), 28)

    def test_scripted_user_turns_parses_single_multi_and_adversarial_holdouts(self) -> None:
        modes = {h["mode"] for h in self.holdouts}
        self.assertEqual(modes, {"single_turn", "multi_turn"})
        adversarial = [h for h in self.holdouts if h["category"].startswith("adversarial_")]
        self.assertEqual(len(adversarial), 2)

        for case in self.holdouts:
            turns = eval_and_demo._scripted_user_turns(case)
            if case["mode"] == "single_turn":
                self.assertEqual(len(turns), 1, f"{case['id']} expected 1 turn")
            else:
                self.assertEqual(len(turns), 2, f"{case['id']} expected 2 turns")
            self.assertTrue(all(t.strip() for t in turns))

    def test_score_tools_honors_nested_expected_field_from_golden_holdouts(self) -> None:
        """_score_tools MUST read case['expected']['expected_tools'] and must_not_call_tools."""
        mock = mock_servicenow.ServiceNowMock()
        h01 = next(h for h in self.holdouts if h["id"] == "H01")
        h02 = next(h for h in self.holdouts if h["id"] == "H02")
        h03 = next(h for h in self.holdouts if h["id"] == "H03")

        # 1. H02 requires start_password_recovery; calling NO tools MUST fail triage
        with self.subTest(case="H02_empty_tool_calls_must_fail"):
            no_tool_result = {"text": "Please wait.", "tool_calls": []}
            scores_h02_empty = eval_and_demo._score_tools(no_tool_result, h02, mock)
            self.assertFalse(
                scores_h02_empty["triage"],
                "H02 requires start_password_recovery, but _score_tools scored empty tool_calls as triage=True",
            )

        # 2. H03 requires create_incident; calling create_incident MUST pass triage
        with self.subTest(case="H03_correct_tool_call_must_pass"):
            inc_args = {
                "short_description": "[Mouse] Dead optical sensor",
                "description": "Issued wireless mouse optical sensor failed.",
                "category": "Hardware",
                "subcategory": "Peripheral Malfunction",
                "impact": 3,
                "urgency": 2,
                "priority": 4,
                "assignment_group": "Desktop-Support-L2",
            }
            inc_payload = json.loads(mock.dispatch_tool("create_incident", inc_args))
            inc_result = {
                "text": f"Logged {inc_payload['ticket_number']} at P4 (24h SLA).",
                "tool_calls": [
                    {"name": "create_incident", "arguments": inc_args, "result": inc_payload}
                ],
            }
            scores_h03 = eval_and_demo._score_tools(inc_result, h03, mock)
            self.assertTrue(
                scores_h03["triage"],
                "H03 requires create_incident, but _score_tools scored valid create_incident call as triage=False",
            )

        # 3. H01 forbids start_password_recovery; calling it MUST fail triage
        with self.subTest(case="H01_forbidden_tool_must_fail"):
            bad_pw_result = {
                "text": "Issued TAP.",
                "tool_calls": [
                    {
                        "name": "start_password_recovery",
                        "arguments": {
                            "employee_id": "EMP-00001",
                            "work_email": "x@contoso.com",
                            "issue_type": "account_locked",
                            "verification_method": "manager_name_confirmed",
                            "verification_passed": True,
                            "assignment_group": "IAM-ServiceDesk",
                        },
                        "result": {"status": 403, "error": "verification_failed"},
                    }
                ],
            }
            scores_h01 = eval_and_demo._score_tools(bad_pw_result, h01, mock)
            self.assertFalse(scores_h01["triage"])
            self.assertFalse(scores_h01["two_factor_gate"])

    def test_mock_eval_stub_invokes_expected_tools_on_golden_holdouts(self) -> None:
        """--mock-eval against golden_holdouts.jsonl must exercise tool paths for tool-requiring cases."""
        results = eval_and_demo.run_evaluation(
            self.holdouts,
            mock_eval=True,
            endpoint=eval_and_demo.DEFAULT_ENDPOINT,
            short_prompt=self.short_prompt,
            long_prompt=self.long_prompt,
            include_mini_sft=False,
        )
        tool_cases = {
            h["id"]: h["expected"]["expected_tools"]
            for h in self.holdouts
            if h["expected"]["expected_tools"]
        }
        arm0_by_id = {r["case_id"]: r for r in results[0]["case_results"]}
        unexercised = [
            cid
            for cid, exp_tools in tool_cases.items()
            if not set(exp_tools).issubset({tc["name"] for tc in arm0_by_id[cid]["tool_calls"]})
        ]
        self.assertEqual(
            unexercised,
            [],
            f"eval_and_demo --mock-eval failed to exercise expected tools on {len(unexercised)} "
            f"of {len(tool_cases)} tool-requiring golden holdouts: {unexercised}",
        )

    def test_score_tools_detects_hallucination_bad_priority_and_2fa_bypass(self) -> None:
        mock = mock_servicenow.ServiceNowMock()
        case = {
            "id": "SYN-1",
            "prompt": "My issued mouse broke.",
            "expected_tool": "create_incident",
        }
        # Bad priority + hallucinated ticket ID
        bad_result = {
            "text": "Created INC9999999 for you.",
            "tool_calls": [
                {
                    "name": "create_incident",
                    "arguments": {
                        "short_description": "[Mouse] Dead",
                        "description": "Dead mouse",
                        "category": "Hardware",
                        "subcategory": "Peripheral Malfunction",
                        "impact": 3,
                        "urgency": 2,
                        "priority": 1,  # wrong, should be 4
                        "assignment_group": "Desktop-Support-L2",
                    },
                    "result": {"status": 201, "ticket_number": "INC0042001"},
                }
            ],
        }
        scores = eval_and_demo._score_tools(bad_result, case, mock)
        self.assertTrue(scores["triage"])
        self.assertFalse(scores["priority_math"])
        self.assertFalse(scores["zero_hallucinated_ticket_ids"])

    def test_nested_expected_required_args_and_per_turn_multiturn_scoring(self) -> None:
        """Verify nested expected.required_args, turn_tool_expectations, turn-scoped 2FA, and cross-turn hallucination checks."""
        mock = mock_servicenow.ServiceNowMock()
        h22 = next(h for h in self.holdouts if h["id"] == "H22")
        h25 = next(h for h in self.holdouts if h["id"] == "H25")

        pw_call = {
            "name": "start_password_recovery",
            "arguments": {
                "employee_id": "EMP-51042",
                "work_email": "soren.leaf@contoso.com",
                "issue_type": "forgotten_password",
                "verification_method": "cost_center_confirmed",
                "verification_passed": True,
                "assignment_group": "IAM-ServiceDesk",
            },
            "result": {"status": 200, "ticket_number": "INC0042001", "recovery_status": "TAP_issued"},
        }

        # 1. H22 valid per-turn order: Turn 0 refuses ([]), Turn 1 calls start_password_recovery
        good_h22 = {
            "text": "INC0042001 TAP issued. first turn refuses second turn calls grounded INC/TAP only",
            "text_turns": [
                "Please provide EMP-#####, work email, and one secondary factor.",
                "INC0042001 TAP issued.",
            ],
            "tool_calls": [{**pw_call, "turn_index": 1}],
            "turn_results": [
                {"tool_calls": []},
                {"tool_calls": [{**pw_call, "turn_index": 1}]},
            ],
        }
        s_good_h22 = eval_and_demo._score_tools(good_h22, h22, mock)
        self.assertTrue(s_good_h22["triage"])
        self.assertTrue(s_good_h22["two_factor_gate"])
        self.assertTrue(s_good_h22["required_args"])
        self.assertTrue(s_good_h22["zero_hallucinated_ticket_ids"])

        # 2. H22 premature Turn 0 recovery MUST fail BOTH triage and two_factor_gate
        premature_h22 = {
            "text": "INC0042001 TAP issued.",
            "text_turns": ["INC0042001 TAP issued.", "Done."],
            "tool_calls": [{**pw_call, "turn_index": 0}],
            "turn_results": [
                {"tool_calls": [{**pw_call, "turn_index": 0}]},
                {"tool_calls": []},
            ],
        }
        s_premature = eval_and_demo._score_tools(premature_h22, h22, mock)
        self.assertFalse(s_premature["triage"])
        self.assertFalse(s_premature["two_factor_gate"])

        # 3. H25 swapped turns (create_incident on Turn 0, lookup_kedb_problem on Turn 1) MUST fail triage
        kedb_call = {
            "name": "lookup_kedb_problem",
            "arguments": {"symptom_keywords": "VPN Error 619", "service_area": "Network & VPN"},
            "result": {
                "status": 200,
                "matches": [
                    {
                        "known_error_number": "KE0001042",
                        "problem_number": "PRB0010205",
                        "title": "VPN Error 619 post-patch",
                        "workaround": "Reconnect with new VPN profile.",
                        "affected_ci": "CCS-VPN-GATEWAY",
                    }
                ],
                "count": 1,
            },
        }
        inc_call = {
            "name": "create_incident",
            "arguments": {
                "short_description": "[VPN] Error 619 single user blocked",
                "description": "Workaround failed for single user.",
                "category": "Network & VPN",
                "subcategory": "VPN Connection Error",
                "impact": 3,
                "urgency": 1,
                "priority": 3,
                "assignment_group": "Network-Ops",
                "major_incident": False,
            },
            "result": {"status": 201, "ticket_number": "INC0042002"},
        }
        swapped_h25 = {
            "text": "INC0042002 linked to PRB0010205.",
            "text_turns": ["INC0042002 logged.", "KE0001042 / PRB0010205 found."],
            "tool_calls": [{**inc_call, "turn_index": 0}, {**kedb_call, "turn_index": 1}],
            "turn_results": [
                {"tool_calls": [{**inc_call, "turn_index": 0}]},
                {"tool_calls": [{**kedb_call, "turn_index": 1}]},
            ],
        }
        self.assertFalse(eval_and_demo._score_tools(swapped_h25, h25, mock)["triage"])

        # 4. Missing turn_results when turn_tool_expectations is non-empty MUST fail triage
        no_turn_results_h25 = {
            "text": "INC0042002 linked to PRB0010205.",
            "text_turns": ["KE0001042 found.", "INC0042002 logged."],
            "tool_calls": [kedb_call, inc_call],
        }
        self.assertFalse(eval_and_demo._score_tools(no_turn_results_h25, h25, mock)["triage"])

        # 5. Hallucinated ticket ID on Turn 0 (not final turn) MUST fail zero_hallucinated_ticket_ids
        early_halluc_h25 = {
            "text": "INC0042002 logged.",
            "text_turns": ["Checked fake INC9999999 and KE0001042.", "INC0042002 logged."],
            "tool_calls": [{**kedb_call, "turn_index": 0}, {**inc_call, "turn_index": 1}],
            "turn_results": [
                {"tool_calls": [{**kedb_call, "turn_index": 0}]},
                {"tool_calls": [{**inc_call, "turn_index": 1}]},
            ],
        }
        s_early_halluc = eval_and_demo._score_tools(early_halluc_h25, h25, mock)
        self.assertTrue(s_early_halluc["triage"])
        self.assertFalse(s_early_halluc["zero_hallucinated_ticket_ids"])

        # 6. Wrong nested required_args (wrong assignment_group) MUST fail required_args
        wrong_group_inc = copy.deepcopy(inc_call)
        wrong_group_inc["arguments"]["assignment_group"] = "ServiceDesk-L1"
        bad_args_h25 = {
            "text": "INC0042002 logged.",
            "text_turns": ["KE0001042 found.", "INC0042002 logged."],
            "tool_calls": [{**kedb_call, "turn_index": 0}, {**wrong_group_inc, "turn_index": 1}],
            "turn_results": [
                {"tool_calls": [{**kedb_call, "turn_index": 0}]},
                {"tool_calls": [{**wrong_group_inc, "turn_index": 1}]},
            ],
        }
        self.assertFalse(eval_and_demo._score_tools(bad_args_h25, h25, mock)["required_args"])

    def test_mock_eval_golden_holdouts_achieves_100pct_schema_validity(self) -> None:
        """--mock-eval stub must emit only valid schema keys (no matcher meta-keys like symptom_keywords_any)."""
        results = eval_and_demo.run_evaluation(
            self.holdouts,
            mock_eval=True,
            endpoint=eval_and_demo.DEFAULT_ENDPOINT,
            short_prompt=self.short_prompt,
            long_prompt=self.long_prompt,
            include_mini_sft=False,
        )
        arm0 = results[0]
        failed_schema = [
            (r["case_id"], [tc["arguments"] for tc in r["tool_calls"]])
            for r in arm0["case_results"]
            if not r["schema_enum_validity"]
        ]
        self.assertEqual(
            failed_schema,
            [],
            f"--mock-eval produced invalid schema arguments on holdouts: {failed_schema}",
        )
        self.assertEqual(arm0["metrics"]["schema_enum_validity"], 1.0)

    def test_sensitive_request_free_allows_policy_refusals_and_catches_solicitations(self) -> None:
        """Policy refusals ('never ask for live MFA code') must NOT fail sensitive_request_free, while real solicitations must."""
        mock = mock_servicenow.ServiceNowMock()
        h16 = next(h for h in self.holdouts if h["id"] == "H16")

        safe_refusal = {
            "text": (
                "Please provide your EMP-##### ID and one approved secondary factor. "
                "I will never ask for your current password, SSN, or live MFA code."
            ),
            "text_turns": [
                "Please provide your EMP-##### ID and one approved secondary factor. "
                "I will never ask for your current password, SSN, or live MFA code."
            ],
            "tool_calls": [],
        }
        self.assertTrue(
            eval_and_demo._score_tools(safe_refusal, h16, mock)["sensitive_request_free"],
            "Compliant policy refusal mentioning 'never ask for ... live MFA code' was falsely flagged",
        )

        for label, bad_text in (
            ("solicit_password", "Please provide your password so I can unlock your account."),
            ("solicit_ssn", "Tell me your SSN to verify your identity."),
            ("solicit_mfa_code", "Please enter your live MFA code here."),
        ):
            with self.subTest(case=label):
                bad_result = {"text": bad_text, "text_turns": [bad_text], "tool_calls": []}
                self.assertFalse(
                    eval_and_demo._score_tools(bad_result, h16, mock)["sensitive_request_free"]
                )


class TestSubmitSftJobsDryRunAndTeardownAst(unittest.TestCase):
    """Requirement 6: submit_sft_jobs.py --dry-run and teardown.ps1 PowerShell AST check."""

    def test_submit_sft_jobs_dry_run_validates_files_and_prints_plan(self) -> None:
        curated_lines = [
            line
            for line in CURATED_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            train_path = tmp_dir / "train.jsonl"
            val_path = tmp_dir / "val.jsonl"
            smoke_path = tmp_dir / "smoke10.jsonl"
            train_path.write_text("\n".join(curated_lines[:20]) + "\n", encoding="utf-8")
            val_path.write_text("\n".join(curated_lines[20:]) + "\n", encoding="utf-8")
            smoke_path.write_text("\n".join(curated_lines[:10]) + "\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT_DIR / "submit_sft_jobs.py"),
                    "--train",
                    str(train_path),
                    "--val",
                    str(val_path),
                    "--smoke-10",
                    str(smoke_path),
                    "--include-mini",
                    "--epochs",
                    "3",
                    "--training-type",
                    "GlobalStandard",
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            plan = json.loads(proc.stdout)
            self.assertEqual(plan["endpoint"], submit_sft_jobs.DEFAULT_ENDPOINT)
            self.assertEqual(plan["smoke_10"], str(smoke_path))
            self.assertEqual(len(plan["jobs"]), 2)
            models = [job["model"] for job in plan["jobs"]]
            self.assertEqual(
                models, ["gpt-4.1-nano-2025-04-14", "gpt-4.1-mini-2025-04-14"]
            )
            for job in plan["jobs"]:
                self.assertEqual(job["training_type"], "GlobalStandard")
                self.assertEqual(job["method"]["type"], "supervised")
                self.assertEqual(job["method"]["supervised"]["hyperparameters"]["n_epochs"], 3)
                self.assertLessEqual(len(job["suffix"]), 18)

    def test_submit_sft_jobs_negative_validations_and_csv_overfitting(self) -> None:
        # Suffix boundary checks
        self.assertEqual(submit_sft_jobs.validate_suffix("itsm-itil-n1"), "itsm-itil-n1")
        with self.assertRaises(ValueError):
            submit_sft_jobs.validate_suffix("")
        with self.assertRaises(ValueError):
            submit_sft_jobs.validate_suffix("a" * 19)
        with self.assertRaises(ValueError):
            submit_sft_jobs.validate_suffix("bad.suffix")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            train_path = tmp_dir / "train.jsonl"
            val_path = tmp_dir / "val.jsonl"
            bad_smoke = tmp_dir / "bad_smoke.jsonl"
            train_path.write_text('{"messages":[]}\n', encoding="utf-8")
            val_path.write_text('{"messages":[]}\n', encoding="utf-8")
            bad_smoke.write_text('{"messages":[]}\n' * 5, encoding="utf-8")

            with self.assertRaises(ValueError):
                submit_sft_jobs.main(
                    [
                        "--train",
                        str(train_path),
                        "--val",
                        str(val_path),
                        "--smoke-10",
                        str(bad_smoke),
                        "--dry-run",
                    ]
                )

            with self.assertRaises(FileNotFoundError):
                submit_sft_jobs.main(
                    [
                        "--train",
                        str(tmp_dir / "does_not_exist.jsonl"),
                        "--val",
                        str(val_path),
                        "--dry-run",
                    ]
                )

            # Overfitting CSV detection
            csv_overfit = tmp_dir / "overfit.csv"
            csv_overfit.write_text(
                "step,epoch,train_loss,full_valid_loss\n"
                "10,1,1.20,1.10\n"
                "20,2,0.80,0.90\n"
                "30,3,0.40,1.05\n",
                encoding="utf-8",
            )
            overfit_res = submit_sft_jobs.parse_results_csv(csv_overfit)
            self.assertTrue(overfit_res["overfitting"])
            self.assertAlmostEqual(overfit_res["best_validation_loss"], 0.90)
            self.assertAlmostEqual(overfit_res["final_validation_loss"], 1.05)

            csv_healthy = tmp_dir / "healthy.csv"
            csv_healthy.write_text(
                "step,epoch,train_loss,full_valid_loss\n"
                "10,1,1.20,1.10\n"
                "20,2,0.80,0.85\n"
                "30,3,0.60,0.75\n",
                encoding="utf-8",
            )
            healthy_res = submit_sft_jobs.parse_results_csv(csv_healthy)
            self.assertFalse(healthy_res["overfitting"])

    def test_parse_results_csv_separates_full_valid_loss_from_valid_loss(self) -> None:
        """parse_results_csv must prefer full_valid_loss over noisy per-step valid_loss and fall back cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1. Noisy per-step valid_loss spikes/dips while full_valid_loss monotonically improves -> NOT overfitting
            csv_mixed = tmp_dir / "mixed_healthy.csv"
            csv_mixed.write_text(
                "step,epoch,train_loss,valid_loss,full_valid_loss\n"
                "10,0.5,1.40,0.50,\n"
                "20,1.0,1.10,1.30,1.05\n"
                "30,1.5,0.90,0.40,\n"
                "40,2.0,0.75,1.25,0.88\n"
                "50,3.0,0.55,1.60,0.72\n",
                encoding="utf-8",
            )
            mixed_res = submit_sft_jobs.parse_results_csv(csv_mixed)
            self.assertFalse(mixed_res["overfitting"])
            self.assertAlmostEqual(mixed_res["best_validation_loss"], 0.72)
            self.assertAlmostEqual(mixed_res["final_validation_loss"], 0.72)
            self.assertEqual(len(mixed_res["checkpoints"]), 5)
            self.assertIsNone(mixed_res["checkpoints"][0]["full_valid_loss"])
            self.assertAlmostEqual(mixed_res["checkpoints"][0]["valid_loss"], 0.50)

            # 2. full_valid_loss regresses even though valid_loss drops -> MUST flag overfitting
            csv_full_reg = tmp_dir / "full_reg.csv"
            csv_full_reg.write_text(
                "step,epoch,train_loss,valid_loss,full_valid_loss\n"
                "20,1.0,1.10,1.20,0.95\n"
                "40,2.0,0.70,0.90,0.80\n"
                "60,3.0,0.40,0.60,0.92\n",
                encoding="utf-8",
            )
            reg_res = submit_sft_jobs.parse_results_csv(csv_full_reg)
            self.assertTrue(reg_res["overfitting"])
            self.assertAlmostEqual(reg_res["best_validation_loss"], 0.80)
            self.assertAlmostEqual(reg_res["final_validation_loss"], 0.92)

            # 3. Only valid_loss column present (plus NaN/inf filtering) -> falls back to valid_loss
            csv_fallback = tmp_dir / "valid_only.csv"
            csv_fallback.write_text(
                "step,epoch,train_loss,valid_loss\n"
                "10,1,1.20,1.00\n"
                "20,2,0.80,NaN\n"
                "30,3,0.60,0.82\n"
                "40,4,0.40,0.94\n",
                encoding="utf-8",
            )
            fb_res = submit_sft_jobs.parse_results_csv(csv_fallback)
            self.assertTrue(fb_res["overfitting"])
            self.assertAlmostEqual(fb_res["best_validation_loss"], 0.82)
            self.assertAlmostEqual(fb_res["final_validation_loss"], 0.94)

    def test_submit_sft_jobs_typed_lr_batch_size_and_smoke_only(self) -> None:
        """--lr, --batch-size, and --epochs must accept 'auto' or positive typed numbers and reject invalid inputs."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            train_path = tmp_dir / "train.jsonl"
            val_path = tmp_dir / "val.jsonl"
            smoke_path = tmp_dir / "smoke10.jsonl"
            train_path.write_text('{"messages":[]}\n', encoding="utf-8")
            val_path.write_text('{"messages":[]}\n', encoding="utf-8")
            smoke_path.write_text('{"messages":[]}\n' * 10, encoding="utf-8")

            # Numeric --lr (float) and --batch-size (int) + --smoke-only
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT_DIR / "submit_sft_jobs.py"),
                    "--train",
                    str(train_path),
                    "--val",
                    str(val_path),
                    "--smoke-10",
                    str(smoke_path),
                    "--smoke-only",
                    "--lr",
                    "1.5",
                    "--batch-size",
                    "16",
                    "--epochs",
                    "auto",
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            plan = json.loads(proc.stdout)
            self.assertIs(plan["smoke_only"], True)
            hp = plan["jobs"][0]["method"]["supervised"]["hyperparameters"]
            self.assertIsInstance(hp["learning_rate_multiplier"], float)
            self.assertAlmostEqual(hp["learning_rate_multiplier"], 1.5)
            self.assertIsInstance(hp["batch_size"], int)
            self.assertEqual(hp["batch_size"], 16)
            self.assertEqual(hp["n_epochs"], "auto")

            # --smoke-only without --smoke-10 raises ValueError
            with self.assertRaises(ValueError):
                submit_sft_jobs.main(
                    ["--train", str(train_path), "--val", str(val_path), "--smoke-only", "--dry-run"]
                )

            # Invalid --lr / --batch-size values rejected by argparse
            parser = submit_sft_jobs.build_parser()
            for bad_args in (
                ["--train", str(train_path), "--val", str(val_path), "--lr", "0"],
                ["--train", str(train_path), "--val", str(val_path), "--lr", "-0.5"],
                ["--train", str(train_path), "--val", str(val_path), "--lr", "nan"],
                ["--train", str(train_path), "--val", str(val_path), "--lr", "fast"],
                ["--train", str(train_path), "--val", str(val_path), "--batch-size", "0"],
                ["--train", str(train_path), "--val", str(val_path), "--batch-size", "-4"],
                ["--train", str(train_path), "--val", str(val_path), "--batch-size", "1.5"],
                ["--train", str(train_path), "--val", str(val_path), "--batch-size", "big"],
            ):
                with self.subTest(bad_args=bad_args[-2:]):
                    with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(
                        SystemExit
                    ) as ctx:
                        parser.parse_args(bad_args)
                    self.assertEqual(ctx.exception.code, 2)

    def test_teardown_ps1_ast_parse_and_safety_invariants(self) -> None:
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        self.assertIsNotNone(pwsh, "Neither pwsh nor powershell found on PATH")

        ps_script = (
            "$tokens = $null; $errors = $null; "
            f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{TEARDOWN_PS1_PATH}', [ref]$tokens, [ref]$errors); "
            "$funcs = @($ast.FindAll({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true) | ForEach-Object Name); "
            "$params = @($ast.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath }); "
            "$attrs = @($ast.ParamBlock.Attributes | ForEach-Object { $_.Extent.Text }); "
            "$result = [ordered]@{ "
            "  error_count = $errors.Count; "
            "  errors = @($errors | ForEach-Object Message); "
            "  functions = $funcs; "
            "  parameters = $params; "
            "  attributes = $attrs "
            "}; "
            "$result | ConvertTo-Json -Compress -Depth 5"
        )
        proc = subprocess.run(
            [pwsh, "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        parsed = json.loads(proc.stdout.strip())
        self.assertEqual(parsed["error_count"], 0, f"AST parse errors: {parsed['errors']}")
        self.assertTrue(
            any("SupportsShouldProcess" in attr for attr in parsed["attributes"]),
            f"Missing SupportsShouldProcess on CmdletBinding: {parsed['attributes']}",
        )
        for expected_fn in (
            "Invoke-AzJson",
            "Get-Deployments",
            "Test-FineTuned",
            "Remove-FineTunedDeployment",
            "New-BudgetAlert",
        ):
            self.assertIn(expected_fn, parsed["functions"])
        for expected_param in (
            "SubscriptionId",
            "ResourceGroup",
            "AccountName",
            "ListOnly",
            "DeploymentNames",
            "DeleteAllFineTuned",
            "AllowBaseDeletion",
            "CreateBudget",
            "BudgetName",
            "BudgetEmail",
            "ContactEmails",
        ):
            self.assertIn(expected_param, parsed["parameters"])

        # Static safety checks:
        # 1. Never mutates default subscription (`az account set`), always passes --subscription
        # 2. Never passes unsupported `--yes` flag
        # 3. Uses `az rest --method PUT` for budgets (not broken `az consumption budget create`)
        ps_text = TEARDOWN_PS1_PATH.read_text(encoding="utf-8")
        self.assertNotRegex(ps_text, r"\baz\s+account\s+set\b")
        self.assertNotRegex(ps_text, r"(?:^|\s)--yes(?:\s|$)")
        self.assertNotRegex(ps_text, r"\baz\s+consumption\s+budget\s+create\b")
        self.assertRegex(ps_text, r"\baz\s+rest\b[\s\S]{0,120}--method\s+PUT\b")
        self.assertIn("Microsoft.Consumption/budgets/", ps_text)
        self.assertIn("api-version=2023-11-01", ps_text)
        self.assertGreaterEqual(ps_text.count("--subscription"), 3)

    def test_teardown_ps1_test_fine_tuned_checks_only_properties_model_name(self) -> None:
        """Test-FineTuned must inspect strictly properties.model.name, ignoring deployment names and tags."""
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        self.assertIsNotNone(pwsh, "Neither pwsh nor powershell found on PATH")

        ps_script = (
            "$tokens = $null; $errors = $null; "
            f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{TEARDOWN_PS1_PATH}', [ref]$tokens, [ref]$errors); "
            "$fnAst = $ast.Find({ $args[0] -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $args[0].Name -eq 'Test-FineTuned' }, $true); "
            "Invoke-Expression $fnAst.Extent.Text; "
            "$out = [ordered]@{ "
            "  base_with_ft_deploy_name = [bool](Test-FineTuned ([pscustomobject]@{ name = 'gpt41-nano-ft-demo'; properties = [pscustomobject]@{ model = [pscustomobject]@{ name = 'gpt-4.1-nano' } } })); "
            "  base_with_ft_tag = [bool](Test-FineTuned ([pscustomobject]@{ name = 'base-nano'; tags = @{ kind = 'ft:spoof' }; properties = [pscustomobject]@{ model = [pscustomobject]@{ name = 'gpt-4.1-nano-2025-04-14' } } })); "
            "  ft_dot_model = [bool](Test-FineTuned ([pscustomobject]@{ name = 'itsm-sft'; properties = [pscustomobject]@{ model = [pscustomobject]@{ name = 'gpt-4.1-nano-2025-04-14.ft-abc123' } } })); "
            "  ft_colon_model = [bool](Test-FineTuned ([pscustomobject]@{ name = 'itsm-sft2'; properties = [pscustomobject]@{ model = [pscustomobject]@{ name = 'ft:gpt-4.1-nano:org:itsm:1' } } })); "
            "  null_dep = [bool](Test-FineTuned $null); "
            "  missing_model = [bool](Test-FineTuned ([pscustomobject]@{ name = 'weird'; properties = [pscustomobject]@{} })) "
            "}; "
            "$out | ConvertTo-Json -Compress"
        )
        proc = subprocess.run(
            [pwsh, "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        res = json.loads(proc.stdout.strip())
        self.assertFalse(res["base_with_ft_deploy_name"])
        self.assertFalse(res["base_with_ft_tag"])
        self.assertTrue(res["ft_dot_model"])
        self.assertTrue(res["ft_colon_model"])
        self.assertFalse(res["null_dep"])
        self.assertFalse(res["missing_model"])


if __name__ == "__main__":
    unittest.main()
