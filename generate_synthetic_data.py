"""Launch and download Microsoft Foundry Synthetic Data Generation for SFT (Tool Use)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from azure.ai.projects import AIProjectClient
from azure.ai.projects.models import (
    DataGenerationModelOptions,
    FileDataGenerationJobSource,
    SupervisedFineTuningDataGenerationJobInputs,
    SupervisedFineTuningDataGenerationJobOutputConfiguration,
    ToolUseFineTuningDataGenerationJobConfiguration,
)
from azure.identity import AzureCliCredential, DefaultAzureCredential

DEFAULT_ENDPOINT = (
    "https://<your-foundry-account>.services.ai.azure.com/api/projects/<your-project>"
)
DEFAULT_TENANT_ID = ""
SEED_DESCRIPTION = (
    "Contoso Civic Systems (CCS) ServiceNow ITSM and ITIL v4 OpenAPI 3.0.1 specification "
    "covering Incidents (INC), Service Requests (REQ/RITM), Password/SSPR/MFA/TAP recovery "
    "with mandatory 2-factor identity verification, Known Error Database / Problem (KEDB/PRB) "
    "lookups, and Ticket Status lookups. Follow all ITIL v4 acronym, 3x3 priority matrix, "
    "catalog manager-approval, and zero-hallucinated-ticket-ID rules."
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Foundry Synthetic Data Generation (SFT Tool Use) and download JSONL outputs."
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
    parser.add_argument(
        "--seed-file",
        type=Path,
        default=Path(__file__).resolve().parent
        / "artifacts"
        / "servicenow-itsm-itil-openapi-seed.json",
    )
    parser.add_argument("--job-name", default="itsm-itil-tooluse-pilot-50")
    parser.add_argument("--output-name", default="itsm-itil-synth-pilot.jsonl")
    parser.add_argument("--model", default="gpt-4.1-base")
    parser.add_argument("--max-samples", type=int, default=50)
    parser.add_argument("--train-split", type=float, default=0.8)
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "artifacts" / "synthetic_pilot",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.seed_file.is_file():
        raise SystemExit(f"Seed file not found: {args.seed_file}")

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

    with AIProjectClient(endpoint=args.endpoint, credential=credential) as project:
        oai = project.get_openai_client()
        print(f"Uploading seed file: {args.seed_file} ({args.seed_file.stat().st_size} bytes)", flush=True)
        with args.seed_file.open("rb") as handle:
            uploaded = oai.files.create(file=handle, purpose="user_data")
        print(f"Uploaded OpenAI file ID: {uploaded.id} — waiting for processing...", flush=True)
        oai.files.wait_for_processing(uploaded.id)

        job_inputs = SupervisedFineTuningDataGenerationJobInputs(
            name=args.job_name,
            sources=[
                FileDataGenerationJobSource(
                    id=uploaded.id,
                    description=SEED_DESCRIPTION,
                )
            ],
            generation_configuration=ToolUseFineTuningDataGenerationJobConfiguration(
                max_samples=args.max_samples,
                train_split=args.train_split,
                model_options=DataGenerationModelOptions(model=args.model),
            ),
            output_configuration=SupervisedFineTuningDataGenerationJobOutputConfiguration(
                name=args.output_name,
            ),
        )

        print(
            f"Starting Foundry Data Generation job '{args.job_name}' "
            f"(model={args.model}, max_samples={args.max_samples}, train_split={args.train_split})...",
            flush=True,
        )
        poller = project.datasets.begin_create_generation_job(job=job_inputs)
        print("Job submitted. Waiting for completion...", flush=True)
        result = poller.result()

        summary: dict[str, object] = {
            "job_name": args.job_name,
            "seed_file_id": uploaded.id,
            "status": str(getattr(result, "status", None)),
            "generated_samples": getattr(result, "generated_samples", None),
            "warnings": [str(w) for w in (getattr(result, "warnings", None) or [])],
            "outputs": [],
        }
        token_usage = getattr(result, "token_usage", None)
        if token_usage is not None:
            summary["token_usage"] = {
                "prompt_tokens": getattr(token_usage, "prompt_tokens", None),
                "completion_tokens": getattr(token_usage, "completion_tokens", None),
                "total_tokens": getattr(token_usage, "total_tokens", None),
            }

        outputs = getattr(result, "outputs", None) or []
        downloaded_entries = []
        for idx, out in enumerate(outputs):
            file_id = getattr(out, "id", None)
            filename = getattr(out, "filename", None) or f"output_{idx}.jsonl"
            out_type = str(getattr(out, "type", None))
            local_path = args.out_dir / Path(filename).name
            entry = {
                "index": idx,
                "type": out_type,
                "id": file_id,
                "filename": filename,
                "local_path": str(local_path),
            }
            if file_id:
                raw_bytes = oai.files.content(file_id).read()
                local_path.write_bytes(raw_bytes)
                line_count = sum(1 for ln in raw_bytes.decode("utf-8", errors="replace").splitlines() if ln.strip())
                entry["bytes"] = len(raw_bytes)
                entry["lines"] = line_count
                print(f"Downloaded {filename} ({file_id}) -> {local_path} ({line_count} lines)", flush=True)
            downloaded_entries.append(entry)
        summary["outputs"] = downloaded_entries

        manifest_path = args.out_dir / "generation_manifest.json"
        manifest_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(json.dumps(summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
