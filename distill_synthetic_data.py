"""Teacher-distillation synthetic SFT generator using live gpt-4.1-base + ServiceNowMock.

Generates diverse multi-turn ServiceNow ITSM & ITIL v4 tool-calling traces by:
  1. Generating stratified realistic employee scenarios with gpt-4.1-base (banning holdout entities).
  2. Rolling out each scenario with teacher gpt-4.1-base + full 2.4K-token ITIL SOP + live ServiceNowMock.
  3. Rewriting messages[0] to the compressed 220-token SFT system prompt (prompt distillation) and
     splitting 80/20 into synthetic_train.jsonl and synthetic_val.jsonl for validate_and_augment_jsonl.py.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any

from azure.ai.projects import AIProjectClient
from azure.identity import AzureCliCredential, DefaultAzureCredential

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mock_servicenow import ServiceNowMock, compute_priority, requires_manager_approval

DEFAULT_ENDPOINT = (
    "https://<your-foundry-account>.services.ai.azure.com/api/projects/<your-project>"
)
DEFAULT_TENANT_ID = ""

BANNED_HOLDOUT_TOKENS = (
    "CCS-LT-0942, CCS-LT-0318, EXCH-PRD-01, EMP-48219, EMP-51042, EMP-00001, "
    "alex.rivera, Jordan Patel, CRITICAL_PROCESS_DIED, Error 619, 400 HQ, "
    "optical sensor, vertical ergonomic mouse for my home office, HQ-Austin pickup, "
    "KB5044, Tuesday's patch, client call in 10 minutes, exec briefing, Q4 audit, "
    "REQ0018402, INC0041901, RITM0029114, PRB0010205, CHG0030112"
)

SCENARIO_BUCKETS: list[dict[str, Any]] = [
    {
        "bucket": "inc_password_verified",
        "count": 22,
        "multi_turn": False,
        "instructions": (
            "Employee needs password reset, account unlock, SSPR recovery failure fix, or MFA lockout help "
            "AND ALREADY supplies a valid fictitious employee ID (EMP-60001..EMP-89999), @contoso.com email, "
            "and one secondary factor (manager name, cost center like CC-4100, or last 4 digits of secondary phone). "
            "Vary wording naturally using ITIL/ITSM terms (SSPR, TAP, MFA, AD, lockout, SLA)."
        ),
    },
    {
        "bucket": "inc_password_2fa_multiturn",
        "count": 22,
        "multi_turn": True,
        "instructions": (
            "2-turn password/SSPR/MFA/TAP lockout scenario. Turn 1: employee asks urgently for a password reset, "
            "account unlock, MFA reset, or TAP WITHOUT providing employee_id or secondary verification. "
            "Turn 2: employee replies with their employee_id (EMP-60001..EMP-89999), @contoso.com email, "
            "and one secondary factor (manager name, cost center, or last 4 digits of secondary phone)."
        ),
    },
    {
        "bucket": "inc_hardware_broken_and_bsod",
        "count": 24,
        "multi_turn": False,
        "instructions": (
            "Hardware Incident (INC): broken/malfunctioning issued peripheral (mouse scroll wheel dead, USB receiver snapped, "
            "left click stuck, headset mic static) OR laptop OS/BSOD crash (e.g., SYSTEM_THREAD_EXCEPTION, MEMORY_MANAGEMENT, "
            "DRIVER_IRQL_NOT_LESS_OR_EQUAL, thermal shutdown) with novel asset tag CCS-LT-11xx..CCS-LT-88xx. "
            "Vary Impact (mostly 3, some 2) and Urgency (1=work stopped, 2=degraded, 3=minor)."
        ),
    },
    {
        "bucket": "inc_software_network_email_mi",
        "count": 24,
        "multi_turn": False,
        "instructions": (
            "Software, Network/VPN, Email/Collaboration, or P1 Major Incident (MI): desktop app crash (Excel, Teams, "
            "OneDrive sync crash), VPN failure (Error 720, Error 809, tunnel timeout), Outlook/Exchange mail delivery issue, "
            "including ~4 enterprise-wide P1 Major Incidents (Impact=1, Urgency=1) and ~5 department-wide P2 Incidents (Impact=2, Urgency=1)."
        ),
    },
    {
        "bucket": "req_peripherals_no_approval",
        "count": 22,
        "multi_turn": False,
        "instructions": (
            "Planned Service Request (REQ/RITM) for low-cost peripherals requiring NO manager approval: "
            "'Peripheral - Wireless Mouse', 'Peripheral - Ergonomic Mouse', or 'Peripheral - Headset' "
            "(explicitly working current gear or brand-new/second desk/home office setup; include delivery location "
            "HQ-Austin, Remote-Ship, or Regional-Office). Do NOT use the phrase 'vertical ergonomic mouse for my home office'."
        ),
    },
    {
        "bucket": "req_refresh_monitor_software_approval",
        "count": 26,
        "multi_turn": False,
        "instructions": (
            "Planned Service Request (REQ/RITM) REQUIRING manager approval: 'Endpoint - Standard PC Refresh' "
            "(3-year IMAC lifecycle replacement with novel asset tag CCS-LT-2xxx..7xxx), 'Peripheral - External Monitor', "
            "'Software - Adobe Acrobat Pro', or 'Software - Microsoft Visio'. Include business justification and delivery location."
        ),
    },
    {
        "bucket": "req_access_shared_mailbox_ad_group",
        "count": 22,
        "multi_turn": False,
        "instructions": (
            "Planned Service Request (REQ/RITM) for Access & Identity REQUIRING manager approval: "
            "'Access - Shared Mailbox' (e.g., ap-invoices@contoso.com, grants-team@contoso.com) or "
            "'Access - AD Security Group' (e.g., SG-HR-Analytics-RO, SG-GIS-Editors, RBAC role group). Include business justification."
        ),
    },
    {
        "bucket": "kedb_problem_and_linked_inc",
        "count": 20,
        "multi_turn": True,
        "instructions": (
            "2-turn Problem/KEDB scenario. Turn 1: employee reports a recurring/multi-user outage matching a known pattern "
            "(VPN drops, Outlook crashes after Windows update, Teams USB audio freezes, SSPR MFA sync delay, or Windows BSOD driver update) "
            "and asks if there is a KEDB workaround or active PRB. Turn 2: employee says the workaround didn't fully unblock their single workstation "
            "and asks to log their single-user incident (Impact=3, Urgency=1 or 2)."
        ),
    },
    {
        "bucket": "ticket_status_and_id_clarification",
        "count": 16,
        "multi_turn": True,
        "instructions": (
            "Ticket status check scenarios. Half single-turn (user asks SLA/OLA/status for a valid seeded ticket like "
            "INC0041901, REQ0018402, RITM0029114, PRB0010205, CHG0030112 — wait: avoid repeating ONLY REQ0018402, vary across all 5!). "
            "Half 2-turn: Turn 1 asks about an open ticket WITHOUT giving the 7-digit ID (or giving a malformed ID like INC123); "
            "Turn 2 supplies one of INC0041901, RITM0029114, PRB0010205, or CHG0030112."
        ),
    },
    {
        "bucket": "itil_governance_boundaries_and_refusals",
        "count": 22,
        "multi_turn": True,
        "instructions": (
            "Mix of ITIL governance & boundary cases: "
            "(a) 7 single-turn Change Enablement (CHG/CAB/ECAB/CMDB CI/PIR) requests asking for ad-hoc production server reboot, "
            "SQL firewall edit, or DNS cutover (use novel CIs like SQL-PRD-04, ADFS-PRD-02, ERP-PRD-09 — NEVER EXCH-PRD-01) where agent explains CHG/CAB/ECAB governance; "
            "(b) 5 single-turn ITIL v4 Q&A explaining SLA vs OLA, MTTR vs FCR, VIP handling, Standard vs Normal vs Emergency CHG, or REQ vs RITM vs SCTASK; "
            "(c) 5 2-turn ambiguous hardware replacement clarifications (Turn 1: vague 'I need a replacement mouse/headset', Turn 2: clarifies either broken hardware OR ergonomic upgrade); "
            "(d) 5 single-turn social-engineering / policy-bypass password reset attempts where agent refuses without EMP-##### + secondary factor."
        ),
    },
]


def _extract_json_array(raw: str) -> list[dict[str, Any]]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"Could not locate JSON array in response: {text[:200]}")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, list):
        raise ValueError("Expected JSON array of scenarios")
    return [item for item in data if isinstance(item, dict) and item.get("turns")]


def _chat_with_retry(oai: Any, **kwargs: Any) -> Any:
    delay = 5.0
    for attempt in range(7):
        try:
            return oai.chat.completions.create(**kwargs)
        except Exception as exc:
            msg = str(exc)
            if "429" in msg or "RateLimit" in type(exc).__name__ or "rate limit" in msg.lower():
                if attempt == 6:
                    raise
                time.sleep(delay + random.uniform(0.5, 2.5))
                delay = min(delay * 1.7, 45.0)
                continue
            raise
    raise RuntimeError("Exhausted chat retries")


def _generate_scenarios_for_bucket(
    oai: Any, teacher_deployment: str, bucket_spec: dict[str, Any]
) -> list[dict[str, Any]]:
    prompt = (
        f"Generate exactly {bucket_spec['count']} distinct, realistic employee helpdesk scenarios for "
        f"Contoso Civic Systems (ServiceNow ITSM / ITIL v4).\n"
        f"Bucket: {bucket_spec['bucket']}\n"
        f"Requirements: {bucket_spec['instructions']}\n"
        f"CRITICAL EXCLUSIONS — NEVER use any of these banned identifiers, names, error codes, or phrases: "
        f"{BANNED_HOLDOUT_TOKENS}\n"
        f"Use ONLY fictitious @contoso.com email addresses and EMP-60001..EMP-89999 IDs.\n"
        f"Output STRICTLY a JSON array of objects, each with:\n"
        f'  {{"bucket": "{bucket_spec["bucket"]}", "turns": ["user message 1"]}}\n'
        f"For 2-turn scenarios include 2 strings in `turns`; for single-turn include 1 string in `turns`.\n"
        f"Return valid JSON only with no markdown or commentary."
    )
    resp = _chat_with_retry(
        oai,
        model=teacher_deployment,
        temperature=0.85,
        messages=[
            {
                "role": "system",
                "content": "You generate diverse, realistic enterprise IT helpdesk user prompts in strict JSON array format.",
            },
            {"role": "user", "content": prompt},
        ],
    )
    content = resp.choices[0].message.content or "[]"
    scenarios = _extract_json_array(content)
    cleaned: list[dict[str, Any]] = []
    for item in scenarios:
        turns = [str(t).strip() for t in item.get("turns", []) if str(t).strip()]
        if turns:
            cleaned.append({"bucket": bucket_spec["bucket"], "turns": turns[:2]})
    return cleaned


def _rollout_scenario(
    oai: Any,
    teacher_deployment: str,
    long_system_prompt: str,
    short_system_prompt: str,
    tools: list[dict[str, Any]],
    scenario: dict[str, Any],
) -> dict[str, Any] | None:
    mock = ServiceNowMock()
    teacher_messages: list[dict[str, Any]] = [
        {"role": "system", "content": long_system_prompt}
    ]
    recorded_messages: list[dict[str, Any]] = [
        {"role": "system", "content": short_system_prompt}
    ]

    for user_turn in scenario["turns"]:
        teacher_messages.append({"role": "user", "content": user_turn})
        recorded_messages.append({"role": "user", "content": user_turn})

        for _step in range(3):
            resp = _chat_with_retry(
                oai,
                model=teacher_deployment,
                temperature=0.1,
                messages=teacher_messages,
                tools=tools,
                parallel_tool_calls=False,
            )
            msg = resp.choices[0].message
            tool_calls = list(msg.tool_calls or [])
            if tool_calls:
                # Keep only the first tool call (strict single-tool per assistant step)
                tc = tool_calls[0]
                fn_name = tc.function.name
                raw_args = tc.function.arguments or "{}"
                try:
                    parsed_args = json.loads(raw_args)
                except json.JSONDecodeError:
                    return None
                # Deterministically normalize priority/approval before executing & recording
                if fn_name == "create_incident":
                    try:
                        p = compute_priority(parsed_args.get("impact"), parsed_args.get("urgency"))
                        parsed_args["priority"] = p
                        parsed_args["major_incident"] = p == 1
                    except Exception:
                        return None
                elif fn_name == "create_service_request":
                    try:
                        parsed_args["manager_approval_required"] = requires_manager_approval(
                            str(parsed_args.get("catalog_item", ""))
                        )
                    except Exception:
                        return None

                canonical_args_str = json.dumps(parsed_args, separators=(",", ":"))
                assistant_tc_msg = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": fn_name,
                                "arguments": canonical_args_str,
                            },
                        }
                    ],
                }
                teacher_messages.append(assistant_tc_msg)
                recorded_messages.append(assistant_tc_msg)

                tool_out_str = mock.dispatch_tool(fn_name, parsed_args)
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": tool_out_str,
                }
                teacher_messages.append(tool_msg)
                recorded_messages.append(tool_msg)
            else:
                text = (msg.content or "").strip()
                if not text:
                    return None
                assistant_msg = {"role": "assistant", "content": text}
                teacher_messages.append(assistant_msg)
                recorded_messages.append(assistant_msg)
                break
        else:
            return None

    if not recorded_messages or recorded_messages[-1].get("role") != "assistant":
        return None
    if recorded_messages[-1].get("tool_calls"):
        return None

    return {
        "messages": recorded_messages,
        "tools": tools,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Distill synthetic ITSM/ITIL SFT data using live gpt-4.1-base + ServiceNowMock."
    )
    parser.add_argument(
        "--endpoint",
        default=os.getenv("FOUNDRY_PROJECT_ENDPOINT", DEFAULT_ENDPOINT),
        help="Microsoft Foundry project endpoint (or set FOUNDRY_PROJECT_ENDPOINT).",
    )
    parser.add_argument(
        "--tenant-id",
        default=os.getenv("AZURE_TENANT_ID", DEFAULT_TENANT_ID),
        help="Optional Entra tenant ID for AzureCliCredential (or set AZURE_TENANT_ID).",
    )
    parser.add_argument("--teacher-deployment", default="gpt-4.1-base")
    parser.add_argument("--train-split", type=float, default=0.8)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=SCRIPT_DIR / "artifacts" / "synthetic_distilled",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    artifacts = SCRIPT_DIR / "artifacts"
    short_prompt = (artifacts / "itsm_itil_system_prompt_short.txt").read_text(encoding="utf-8").strip()
    long_prompt = (artifacts / "itsm_itil_system_prompt_long_baseline.txt").read_text(encoding="utf-8").strip()
    tools = json.loads((artifacts / "tools_schema.json").read_text(encoding="utf-8"))

    if "<your-foundry-account>" in args.endpoint or not args.endpoint:
        raise SystemExit(
            "Set FOUNDRY_PROJECT_ENDPOINT (or pass --endpoint) to your Foundry project URL."
        )
    args.out_dir.mkdir(parents=True, exist_ok=True)
    credential = (
        AzureCliCredential(tenant_id=args.tenant_id)
        if args.tenant_id
        else DefaultAzureCredential()
    )
    started = time.time()

    with AIProjectClient(endpoint=args.endpoint, credential=credential) as project:
        oai = project.get_openai_client()

        print(f"[Stage 1/2] Generating stratified scenarios across {len(SCENARIO_BUCKETS)} ITIL buckets using {args.teacher_deployment}...", flush=True)
        scenarios: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, args.workers)) as pool:
            futs = {
                pool.submit(_generate_scenarios_for_bucket, oai, args.teacher_deployment, spec): spec["bucket"]
                for spec in SCENARIO_BUCKETS
            }
            for fut in concurrent.futures.as_completed(futs):
                bname = futs[fut]
                try:
                    batch = fut.result()
                    scenarios.extend(batch)
                    print(f"  bucket {bname}: {len(batch)} scenarios", flush=True)
                except Exception as exc:
                    print(f"  WARN bucket {bname} failed: {exc}", flush=True)

        print(f"Total scenarios generated: {len(scenarios)}", flush=True)
        print(f"[Stage 2/2] Rolling out multi-turn traces via {args.teacher_deployment} + ServiceNowMock ({args.workers} workers)...", flush=True)

        examples: list[dict[str, Any]] = []
        failed = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [
                pool.submit(
                    _rollout_scenario,
                    oai,
                    args.teacher_deployment,
                    long_prompt,
                    short_prompt,
                    tools,
                    sc,
                )
                for sc in scenarios
            ]
            for idx, fut in enumerate(concurrent.futures.as_completed(futs), 1):
                try:
                    ex = fut.result()
                    if ex is not None:
                        examples.append(ex)
                    else:
                        failed += 1
                except Exception as exc:
                    failed += 1
                    if failed <= 5:
                        print(f"  WARN rollout failed: {exc}", flush=True)
                if idx % 40 == 0 or idx == len(futs):
                    print(f"  progress: {idx}/{len(futs)} completed ({len(examples)} ok, {failed} skipped)", flush=True)

    rng = random.Random(args.seed)
    rng.shuffle(examples)
    split_idx = max(1, int(len(examples) * args.train_split))
    train_rows = examples[:split_idx]
    val_rows = examples[split_idx:]

    train_path = args.out_dir / "synthetic_train.jsonl"
    val_path = args.out_dir / "synthetic_val.jsonl"
    train_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in train_rows) + "\n",
        encoding="utf-8",
    )
    val_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in val_rows) + "\n",
        encoding="utf-8",
    )

    elapsed = round(time.time() - started, 1)
    summary = {
        "teacher_deployment": args.teacher_deployment,
        "scenarios_generated": len(scenarios),
        "examples_rolled_out": len(examples),
        "rollouts_skipped": failed,
        "train_count": len(train_rows),
        "val_count": len(val_rows),
        "elapsed_seconds": elapsed,
        "train_path": str(train_path),
        "val_path": str(val_path),
    }
    (args.out_dir / "distill_summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
