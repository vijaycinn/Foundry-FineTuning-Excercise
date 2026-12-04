"""Submit validated ITSM JSONL to Microsoft Foundry supervised fine-tuning."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any


DEFAULT_ENDPOINT = (
    "https://<your-foundry-account>.services.ai.azure.com/api/projects/<your-project>"
)
TERMINAL_STATES = {"succeeded", "failed", "cancelled", "canceled"}


def _project_client(endpoint: str):
    if "<your-foundry-account>" in endpoint or not endpoint:
        raise ValueError(
            "Set FOUNDRY_PROJECT_ENDPOINT (or pass --endpoint) to your Foundry project URL."
        )
    try:
        from azure.ai.projects import AIProjectClient
        from azure.identity import AzureCliCredential, DefaultAzureCredential
    except ImportError as exc:  # pragma: no cover - py_compile must not require SDK
        raise RuntimeError(
            "Install requirements.txt before submitting jobs "
            "(azure-ai-projects and azure-identity are required)."
        ) from exc
    tenant_id = os.environ.get("AZURE_TENANT_ID", "").strip()
    cred = AzureCliCredential(tenant_id=tenant_id) if tenant_id else DefaultAzureCredential()
    return AIProjectClient(endpoint=endpoint, credential=cred)


def validate_suffix(suffix: str) -> str:
    if not 1 <= len(suffix) <= 18:
        raise ValueError("suffix must contain between 1 and 18 characters")
    if not all(character.isalnum() or character in "-_" for character in suffix):
        raise ValueError("suffix may contain only letters, digits, '-' and '_'")
    return suffix


def parse_models(values: list[str]) -> list[str]:
    models: list[str] = []
    for value in values:
        for model in value.split(","):
            model = model.strip()
            if model and model not in models:
                models.append(model)
    return models


def _upload(client: Any, path: Path) -> Any:
    with path.open("rb") as handle:
        uploaded = client.files.create(file=handle, purpose="fine-tune")
    client.files.wait_for_processing(uploaded.id)
    return uploaded


def _poll_job(
    client: Any,
    job_id: str,
    sleep_seconds: int = 15,
    *,
    timeout_seconds: int = 14_400,
) -> Any:
    started = time.monotonic()
    delay = sleep_seconds
    while True:
        try:
            job = client.fine_tuning.jobs.retrieve(job_id)
        except Exception:
            if time.monotonic() - started >= timeout_seconds:
                raise TimeoutError(f"timed out polling job {job_id} after {timeout_seconds}s")
            time.sleep(delay)
            delay = min(delay * 2, 120)
            continue
        status = str(getattr(job, "status", "")).lower()
        print(f"{job_id}: {status}", flush=True)
        if status in TERMINAL_STATES:
            return job
        if time.monotonic() - started >= timeout_seconds:
            raise TimeoutError(f"timed out polling job {job_id} after {timeout_seconds}s")
        time.sleep(delay)
        delay = min(delay * 2, 120)


def _result_ids(job: Any) -> list[str]:
    ids = []
    for attribute in ("result_files", "result_file_ids"):
        value = getattr(job, attribute, None)
        if value:
            ids.extend(str(item.id if hasattr(item, "id") else item) for item in value)
    return list(dict.fromkeys(ids))


def _download_result(client: Any, file_id: str, destination: Path) -> Path:
    path = destination / f"{file_id}.csv"
    response = client.files.content(file_id)
    content = response.read() if hasattr(response, "read") else bytes(response)
    path.write_bytes(content)
    return path


def parse_results_csv(path: Path) -> dict[str, Any]:
    """Parse results.csv and flag validation loss overfitting."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    def number(value: Any) -> float | None:
        if value in (None, ""):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if math.isfinite(parsed) else None

    checkpoints = []
    for row in rows:
        train = row.get("train_loss") or row.get("training_loss")
        full_valid = number(row.get("full_valid_loss"))
        valid = number(row.get("valid_loss"))
        train_value = number(train)
        if train_value is None and full_valid is None and valid is None:
            continue
        checkpoints.append(
            {
                "step": row.get("step"),
                "epoch": row.get("epoch"),
                "train_loss": train_value,
                "full_valid_loss": full_valid,
                "valid_loss": valid,
            }
        )
    full_val_points = [
        point["full_valid_loss"]
        for point in checkpoints
        if point["full_valid_loss"] is not None
    ]
    mini_val_points = [
        point["valid_loss"] for point in checkpoints if point["valid_loss"] is not None
    ]
    val_points = full_val_points or mini_val_points
    overfitting = bool(
        len(val_points) >= 2 and val_points[-1] > min(val_points[:-1])
    )
    return {
        "checkpoints": checkpoints,
        "overfitting": overfitting,
        "best_validation_loss": min(val_points) if val_points else None,
        "final_validation_loss": val_points[-1] if val_points else None,
    }


def _auto_float(value: str) -> str | float:
    if value == "auto":
        return value
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be 'auto' or a number") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("numeric value must be finite and positive")
    return parsed


def _auto_int(value: str) -> str | int:
    if value == "auto":
        return value
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be 'auto' or a positive integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("numeric value must be positive")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default=os.getenv("FOUNDRY_PROJECT_ENDPOINT", DEFAULT_ENDPOINT))
    parser.add_argument("--train", required=True, type=Path)
    parser.add_argument("--val", required=True, type=Path)
    parser.add_argument("--smoke-10", type=Path)
    parser.add_argument(
        "--smoke-only",
        action="store_true",
        help="Upload and submit only --smoke-10 for pre-flight validation.",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        default=["gpt-4.1-nano-2025-04-14"],
        help="Base model name(s), separated by spaces or commas.",
    )
    parser.add_argument("--include-mini", action="store_true")
    parser.add_argument("--epochs", type=_auto_int, default=3)
    parser.add_argument("--lr", type=_auto_float, default="auto")
    parser.add_argument("--batch-size", type=_auto_int, default="auto")
    parser.add_argument("--training-type", default="GlobalStandard")
    parser.add_argument("--poll", action="store_true")
    parser.add_argument("--poll-timeout", type=int, default=14_400)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--training-file-id", help="Reuse an already uploaded training file ID.")
    parser.add_argument("--validation-file-id", help="Reuse an already uploaded validation file ID.")
    parser.add_argument("--suffix", help="Optional shared suffix prefix, maximum 18 characters.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.poll_timeout <= 0:
        raise ValueError("--poll-timeout must be positive")
    if args.smoke_only and args.smoke_10 is None:
        raise ValueError("--smoke-only requires --smoke-10")
    for path in (args.train, args.val, args.smoke_10):
        if path is not None and not path.is_file():
            raise FileNotFoundError(path)
    models = parse_models(args.models)
    if args.include_mini:
        mini = "gpt-4.1-mini-2025-04-14"
        if mini not in models:
            models.append(mini)
    if not models:
        raise ValueError("at least one model is required")

    if args.smoke_10:
        nonempty = [
            line for line in args.smoke_10.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        if len(nonempty) != 10:
            raise ValueError("--smoke-10 must contain exactly 10 JSONL rows")

    plans = []
    for model in models:
        family = "n1" if "nano" in model else ("m1" if "mini" in model else "ft1")
        suffix = args.suffix or f"itsm-itil-{family}"
        if args.suffix and len(models) > 1:
            suffix = f"{suffix}-{family}"
        suffix = validate_suffix(suffix)
        plans.append(
            {
                "model": model,
                "suffix": suffix,
                "method": {
                    "type": "supervised",
                    "supervised": {
                        "hyperparameters": {
                            "n_epochs": args.epochs,
                            "batch_size": args.batch_size,
                            "learning_rate_multiplier": args.lr,
                        }
                    },
                },
                "training_type": args.training_type,
            }
        )

    if args.dry_run:
        print(
            json.dumps(
                {
                    "endpoint": args.endpoint,
                    "train": str(args.train),
                    "validation": str(args.val),
                    "smoke_10": str(args.smoke_10) if args.smoke_10 else None,
                    "smoke_only": args.smoke_only,
                    "jobs": plans,
                },
                indent=2,
            )
        )
        return 0

    with _project_client(args.endpoint) as project:
        client = project.get_openai_client()
        train_path = args.smoke_10 if args.smoke_only else args.train
        if args.training_file_id:
            train_file_id = args.training_file_id
        else:
            train_file_id = _upload(client, train_path).id
        if args.smoke_only:
            val_file_id = None
        elif args.validation_file_id:
            val_file_id = args.validation_file_id
        else:
            val_file_id = _upload(client, args.val).id
        print(f"training_file={train_file_id}")
        if val_file_id is not None:
            print(f"validation_file={val_file_id}")
        result_dir = args.train.parent
        submitted: list[dict[str, Any]] = []
        for plan in plans:
            create_args = {
                "model": plan["model"],
                "training_file": train_file_id,
                "suffix": plan["suffix"],
                "method": plan["method"],
                "extra_body": {"trainingType": plan["training_type"]},
            }
            if val_file_id is not None:
                create_args["validation_file"] = val_file_id
            job = client.fine_tuning.jobs.create(**create_args)
            submitted.append(
                {
                    "model": plan["model"],
                    "job_id": job.id,
                    "suffix": plan["suffix"],
                    "status": getattr(job, "status", None),
                }
            )
            print(json.dumps(submitted[-1]))

        jobs_path = result_dir / "submitted_jobs.json"
        jobs_path.write_text(json.dumps(submitted, indent=2), encoding="utf-8")
        failed = False
        if args.poll:
            for submitted_job in submitted:
                try:
                    final = _poll_job(
                        client,
                        submitted_job["job_id"],
                        timeout_seconds=args.poll_timeout,
                    )
                except Exception as exc:
                    submitted_job["status"] = "failed"
                    submitted_job["error"] = str(exc)
                    print(f"FAILED {submitted_job['job_id']}: {exc}", file=sys.stderr)
                    failed = True
                    continue
                status = str(getattr(final, "status", "")).lower()
                submitted_job["status"] = status
                submitted_job["fine_tuned_model"] = getattr(
                    final, "fine_tuned_model", None
                )
                print(
                    json.dumps(
                        {
                            "job_id": submitted_job["job_id"],
                            "final.fine_tuned_model": submitted_job["fine_tuned_model"],
                            "status": status,
                        }
                    )
                )
                if status != "succeeded":
                    submitted_job["error"] = str(getattr(final, "error", None))
                    print(
                        f"FAILED {submitted_job['job_id']}: {submitted_job['error']}",
                        file=sys.stderr,
                    )
                    failed = True
                    continue
                for file_id in _result_ids(final):
                    try:
                        result_path = _download_result(client, file_id, result_dir)
                    except Exception as exc:
                        print(
                            f"ERROR downloading {file_id} for "
                            f"{submitted_job['job_id']}: {exc}",
                            file=sys.stderr,
                        )
                        continue
                    if result_path.suffix.lower() == ".csv":
                        analysis = parse_results_csv(result_path)
                        print(
                            json.dumps(
                                {"job_id": submitted_job["job_id"], **analysis},
                                indent=2,
                            )
                        )
        jobs_path.write_text(json.dumps(submitted, indent=2), encoding="utf-8")
        return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
