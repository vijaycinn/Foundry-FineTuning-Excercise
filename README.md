# Microsoft Foundry Serverless Fine-Tuning Exercise — ServiceNow ITSM & ITIL v4 (`gpt-4.1-nano`)

An end-to-end, **zero-extra-infrastructure** reference exercise showing how to fine-tune a compact serverless model (**`gpt-4.1-nano-2025-04-14`**) in **Microsoft Foundry** on **ServiceNow ITSM & ITIL v4** workflows—catching real ITIL acronyms (`INC`, `REQ`, `RITM`, `SCTASK`, `PRB`, `KE`, `KEDB`, `CHG`, `CAB`, `ECAB`, `CI`, `CMDB`, `SLA`, `OLA`, `MTTR`, `FCR`, `SSPR`, `TAP`, `MFA`, `RBAC`, `IMAC`, `MI`, `PIR`), compressing system prompts from ~2,400 tokens to ~220 tokens, and cutting inference token cost by **~28×** versus frontier `gpt-4.1`.

Built to be replicated cleanly by **both human peers and AI coding agents** (GitHub Copilot CLI, Claude Code, Codex) in any Azure subscription with a Microsoft Foundry project.

---

## Replicate With an AI Agent (Fastest Start)

Clone this repo, open your coding agent (GitHub Copilot CLI, Claude Code, etc.) in the repo folder, and paste:

```text
Read AGENTS.md and README.md in full, then guide me step-by-step to replicate this
Microsoft Foundry gpt-4.1-nano SFT fine-tuning exercise in my own Azure subscription.
Ask me for my Azure subscription, tenant, resource group, and Foundry project first,
run the local pytest suite before touching Azure, pause before any billable training
or deployment step, and test on $0/hr DeveloperTier (do NOT deploy GlobalStandard
unless I explicitly ask).
```

Every rule, env variable, pre-flight check, approval gate, and known live Foundry gotcha is codified in [`AGENTS.md`](AGENTS.md).

---

## Verified Live Benchmark Results (`eastus2`, 28 Strictly Held-Out Scenarios)

Real numbers from running this exact pipeline on **185 audited training rows + 39 validation rows** (`1,886,538` trained tokens ≈ **`$2.83`** SFT training spend, `0` overfitting across 3 epochs: `full_valid_loss` `0.743 → 0.605 → 0.571`, `full_valid_token_acc` `79.4% → 82.8% → 84.5%`), evaluated live on **`$0/hr` `DeveloperTier`**:

| Arm | System Prompt | Triage | Schema & Enums | 3×3 Priority | **Exact Req. Args** | 2FA Gate | **0 Halluc. IDs** | Median Latency | Input / Out Tok | **Cost / 1K Turns** |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `nano-base-short` | 220 tok | 75.0% | 78.6% | 82.1% | **46.4%** | 96.4% | 100.0% | 1,297 ms | 3,878 / 93 | `$0.1628` |
| `nano-base-long` | 2,400 tok | 78.6% | 85.7% | 82.1% | **50.0%** | 96.4% | 100.0% | 1,010 ms | 6,950 / 98 | `$0.2483` |
| `mini-base-long` | 2,400 tok | 78.6% | 100.0% | 100.0% | **71.4%** | 100.0% | 100.0% | 1,104 ms | 5,953 / 78 | `$0.9675` |
| **`nano-sft-short` (SFT)** | **220 tok** | **75.0%** | **96.4%** *(+17.8)* | **92.9%** *(+10.8)* | **71.4%** *(**+25.0!**)* | **92.9%** | **100.0%** | **1,299 ms** *(1.84× faster than 4.1)* | **3,956 / 99** *(43% fewer vs nano-long)* | **`$0.1672`** *(**28.3× cheaper than 4.1**)* |
| `gpt41-base-long` | 2,400 tok | 85.7% | 100.0% | 100.0% | **78.6%** | 100.0% | 96.4% | 2,386 ms | 6,228 / 113 | `$4.7320` |

### How to Interpret These Results

- **What "28 Strictly Held-Out Scenarios" means:** A locked "final exam" (`artifacts/golden_holdouts.jsonl`: 21 single-turn + 5 multi-turn + 2 adversarial prompt-injection tests) with **0% overlap** against training and validation data. All 5 arms were executed live against real `$0/hr`-hosting deployments in `eastus2` (`gpt-4.1-nano-base`, `gpt-4.1-mini`, `gpt-4.1-base`, and `DeveloperTier` `gpt-4.1-nano-itsm-sft`).
- **Which columns measure accuracy (4 task dimensions + 2 safety dimensions):**
  - **`Exact Req. Args` (`46.4% → 71.4%`, `+25.0 pts`) — Strictest End-to-End Accuracy:** Did the model pick the right action **and** populate every required ServiceNow field (`catalog_item`, `assignment_group`, `category`, `subcategory`, `manager_approval_required`, `ci_asset_tag`, `verification_method`)? **This is the headline SFT win:** `nano-sft-short` ties `mini-base-long` (`71.4%`) at **5.8× lower token cost** and approaches frontier `gpt-4.1-base-long` (`78.6%`) at **28.3× lower token cost**.
  - **`Schema & Enums` (`78.6% → 96.4%`, `+17.8 pts`) — API Contract Accuracy:** Valid JSON tool payloads with zero invented enum values (beats even prompt-stuffed `nano-base-long` at `85.7%` while using **43% fewer input tokens**).
  - **`3×3 Priority` (`82.1% → 92.9%`, `+10.8 pts`) — ITIL Math Accuracy:** Exact `Impact × Urgency → P1–P4` computation.
  - **`Triage` (`75.0%`) — Routing Decision Accuracy:** Right tool chosen vs. holding off for clarification/2FA. *(Both `nano-sft-short` and `gpt-4.1-base-long` conservatively asked for a business justification before filing some manager-approved `REQ`s.)*
  - **`2FA Gate` & `0 Halluc. IDs` — Security & Grounding:** `nano-sft-short` achieved **100.0% zero-hallucinated ticket IDs** (beating `gpt-4.1-base-long` at `96.4%`) and blocked both prompt-injection 2FA bypasses, while a single placeholder-ID miss (`H16`) shows why deterministic server-side 2FA validation (`mock_servicenow.py` / Entra ID) remains mandatory alongside SFT.
- **Why `Prompt` length matters (`220` vs. `2,400` tokens):** Fine-tuning bakes the ITIL v4 glossary and ServiceNow SOP into model weights, cutting prompt tokens dramatically while delivering **1.84× faster median latency** (`1,299 ms` vs. `2,386 ms`) and **28.3× lower token cost** (`$0.1672` vs. `$4.7320` per 1,000 turns) than frontier `gpt-4.1`.

> See [`BENCHMARK_RESULTS.md`](BENCHMARK_RESULTS.md) for the complete training curve, Responses API verification, per-case error analysis, and v2 tuning playbook, and [`gpt41-nano-itsm-itil-sft-plan.md`](gpt41-nano-itsm-itil-sft-plan.md) for the full architect-reviewed design & break-even economics.

---

## Cost & Hosting Guardrails (Read Before Deploying!)

| Lifecycle Stage | Hourly Hosting Cost | Token / Training Cost (`eastus2`) | Notes |
|---|---:|---:|---|
| **Base Models (`gpt-4.1-base`, `gpt-4.1-mini`, `gpt-4.1-nano-base`)** | **`$0.00 / hr`** | Pay-per-token only | Safe to leave deployed for teacher distillation & eval baselines |
| **SFT Managed Training (`gpt-4.1-nano-2025-04-14`, `GlobalStandard`)** | `$0.00 / hr` | **`$1.50 / 1M` trained tokens** | ~`$2.50–$3.00` total for ~185 rows × 3 epochs |
| **Undeployed Fine-Tuned Model Stored in Foundry** | **`$0.00 / hr`** | `$0.00` | Permanently saved in your Foundry project; redeploy in ~2–3 min before any demo |
| **`DeveloperTier` Fine-Tuned Deployment (Recommended for Testing)** | **`$0.00 / hr`** | `$0.10` in / `$0.40` out per 1M | Auto-deletes after **24 hours**; trained model stays saved at `$0/hr` |
| **`GlobalStandard` Fine-Tuned Deployment (Multi-Day Demos Only)** | **`$1.70 / hr`** (`$40.80/day`) | `$0.10` in / `$0.40` out per 1M | **Always run `teardown.ps1 -DeleteAllFineTuned` right after your demo** |

---

## Repository Structure

| File | Purpose |
|---|---|
| `AGENTS.md` | Machine-readable replication contract for AI coding agents (pre-flight, gates, commands, gotchas) |
| `TEST_PROMPTS.md` | Copy-paste trained system prompt, 3 test modes, 8 test prompts, and pass/fail scorecard |
| `SIDE_BY_SIDE_CHAT_TEST.md` | 5-minute side-by-side comparative chat script (`gpt-4.1-nano-base` vs. `gpt-4.1-nano-itsm-sft`) |
| `gpt41-nano-itsm-itil-sft-plan.md` | Full v3 Architect-Reviewed architecture, cost break-even model, and risk register |
| `BENCHMARK_RESULTS.md` | Verified live Epoch 1–3 validation curve, 5-arm benchmark metrics, and error analysis |
| `.env.example` | Environment variable template (copy to `.env`, never commit `.env`) |
| `artifacts/servicenow-itsm-itil-openapi-seed.json` | OpenAPI 3.0.1 seed for Foundry Synthetic Data Generation (5 operations, ITIL policies) |
| `artifacts/tools_schema.json` | Single-source-of-truth 5 Function tool schemas (`additionalProperties: false`) |
| `artifacts/itsm_itil_system_prompt_short.txt` | Compressed ~220-token system prompt used in SFT training and fine-tuned inference |
| `artifacts/itsm_itil_system_prompt_long_baseline.txt` | Full ~2,400-token ITIL v4 SOP & glossary prompt for fair un-tuned baseline arms |
| `artifacts/curated_multiturn_augment.jsonl` | 35 audited multi-turn, 2FA gate, boundary, `PRB`/`KEDB`, `CHG`/`ECAB`, and all-9-catalog rows |
| `artifacts/golden_holdouts.jsonl` | 28 strictly held-out scenarios (21 single-turn + 5 multi-turn + 2 adversarial 2FA bypasses) |
| `mock_servicenow.py` | Zero-infra local stateful ServiceNow mock (enforces 2FA `403`, 3×3 priority, 9-item approval, `KEDB`) |
| `generate_synthetic_data.py` | Native Microsoft Foundry Preview Synthetic Data Generation SDK runner (`purpose="user_data"`) |
| `distill_synthetic_data.py` | Reliable teacher-distillation generator (`gpt-4.1-base` + `ServiceNowMock`, 429 retry backoff) |
| `validate_and_augment_jsonl.py` | SFT JSONL sanitizer (prevents Errors 26/27), policy/prose auditor, PII/Luhn scrub, leakage guard |
| `submit_sft_jobs.py` | Foundry SDK SFT job submitter (`--smoke-only`, `--include-mini`, typed hyperparams, overfitting check) |
| `eval_and_demo.py` | 5-arm automated evaluation harness (`--mode eval`) + interactive side-by-side chat demo (`--mode chat`) |
| `teardown.ps1` | Safe `--subscription`-pinned deployment cleanup, base-model guard, and `$50/$100` ARM REST budget alert |
| `test_pipeline.py` | 48-test zero-external-dependency contract & integration suite (`pytest` & `unittest` compatible) |

---

## Manual Step-by-Step Peer Replication Guide

### Prerequisites
- Azure subscription with a **Microsoft Foundry** (`AIServices`) resource & project in a supported fine-tuning region (e.g., **`eastus2`**, `northcentralus`, `swedencentral`).
- RBAC roles: **`Foundry User`** (training & Entra inference) + **`Foundry Owner`** or **`Cognitive Services Contributor`** (deployments).
- Python 3.11+ and Azure CLI (`az login` into your target tenant).

### Phase 0 — Local Setup & Offline Test Verification (`$0`)

```powershell
git clone https://github.com/vijaycinn/Foundry-FineTuning-Excercise.git
cd Foundry-FineTuning-Excercise

Copy-Item .env.example .env
# Edit .env with your subscription, tenant, resource group, Foundry account, and project values

python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

# Verify all 48 contract tests + offline 5-arm mock eval pass before touching Azure
pytest test_pipeline.py -v
python eval_and_demo.py --mode eval --mock-eval --out-dir "$env:TEMP\itsm_mock_eval"
```

Load `.env` into your PowerShell session:

```powershell
Get-Content .env | Where-Object { $_ -and $_ -notmatch '^\s*#' } | ForEach-Object {
    $k, $v = $_ -split '=', 2
    [Environment]::SetEnvironmentVariable($k.Trim(), $v.Trim(), 'Process')
}
```

### Phase 1 — Deploy `$0/hr` Base Models & Build Audited SFT Dataset

Deploy the three `$0/hr` pay-per-token base models **sequentially** (concurrent creates return `RequestConflict`):

```powershell
az cognitiveservices account deployment create --subscription $env:AZURE_SUBSCRIPTION_ID --resource-group $env:AZURE_RESOURCE_GROUP --name $env:FOUNDRY_ACCOUNT_NAME --deployment-name gpt-4.1-base --model-name gpt-4.1 --model-version 2025-04-14 --model-format OpenAI --sku-name GlobalStandard --sku-capacity 250
az cognitiveservices account deployment create --subscription $env:AZURE_SUBSCRIPTION_ID --resource-group $env:AZURE_RESOURCE_GROUP --name $env:FOUNDRY_ACCOUNT_NAME --deployment-name gpt-4.1-nano-base --model-name gpt-4.1-nano --model-version 2025-04-14 --model-format OpenAI --sku-name GlobalStandard --sku-capacity 250
az cognitiveservices account deployment create --subscription $env:AZURE_SUBSCRIPTION_ID --resource-group $env:AZURE_RESOURCE_GROUP --name $env:FOUNDRY_ACCOUNT_NAME --deployment-name gpt-4.1-mini --model-name gpt-4.1-mini --model-version 2025-04-14 --model-format OpenAI --sku-name GlobalStandard --sku-capacity 250
```

Generate synthetic ITSM/ITIL tool-calling conversations using **either**:
- **Option A (Recommended — Verified Reliable):** Teacher-distillation via your deployed `gpt-4.1-base` + `ServiceNowMock`:
  ```powershell
  python distill_synthetic_data.py --teacher-deployment gpt-4.1-base --workers 3 --train-split 0.8
  ```
- **Option B (Foundry Preview Data Gen):** Run `python generate_synthetic_data.py --model gpt-4.1-base --max-samples 200 --train-split 0.8` or upload `artifacts\servicenow-itsm-itil-openapi-seed.json` under Foundry **Improve → Data → Generate synthetic data → Supervised fine-tuning (Preview) → Tool use**. *(Note: if the Preview `purpose="user_data"` endpoint returns HTTP 500, use Option A above.)*

Deterministically audit, repair, PII-scrub, verify **0 holdout leaks**, and merge with the 35 curated multi-turn rows:

```powershell
python validate_and_augment_jsonl.py `
  --synthetic-train .\artifacts\synthetic_distilled\synthetic_train.jsonl `
  --synthetic-val .\artifacts\synthetic_distilled\synthetic_val.jsonl `
  --augment .\artifacts\curated_multiturn_augment.jsonl `
  --holdouts .\artifacts\golden_holdouts.jsonl `
  --short-prompt .\artifacts\itsm_itil_system_prompt_short.txt `
  --tools .\artifacts\tools_schema.json `
  --out-dir .\artifacts\packaged --epochs 3
```

Check `artifacts\packaged\audit_report.json` to confirm `holdout_leaks: []` and exact token/cost estimates before submitting training.

### Phase 2 — Submit Managed Training SFT (`gpt-4.1-nano-2025-04-14`)

```powershell
# Preview first (--dry-run)
python submit_sft_jobs.py `
  --train .\artifacts\packaged\itsm_itil_train.jsonl `
  --val .\artifacts\packaged\itsm_itil_val.jsonl `
  --models gpt-4.1-nano-2025-04-14 `
  --epochs 3 --batch-size 2 --lr 1.0 `
  --training-type GlobalStandard --suffix itsm-itil-n1 --dry-run

# Submit live (~$2.50-$3.00 total; add --include-mini to benchmark gpt-4.1-mini in parallel)
python submit_sft_jobs.py `
  --train .\artifacts\packaged\itsm_itil_train.jsonl `
  --val .\artifacts\packaged\itsm_itil_val.jsonl `
  --models gpt-4.1-nano-2025-04-14 `
  --epochs 3 --batch-size 2 --lr 1.0 `
  --training-type GlobalStandard --suffix itsm-itil-n1 --poll
```

> **Live Gotchas:** (1) Explicit `--batch-size 2 --lr 1.0` is required — `gpt-4.1-nano-2025-04-14` rejects `batch_size="auto"` with HTTP 400. (2) If your Foundry account sets `disableLocalAuth: true`, the portal may show a cosmetic *"Failed to load file metadata"* banner on the job page; real progress is unaffected and visible in `--poll` / `list_events`.

### Phase 2.5 — Evaluate on `$0/hr` `DeveloperTier` (24-Hour Free Hosting)

Deploy your completed `<FINE_TUNED_MODEL_ID>` to **`DeveloperTier`** (`$0/hr` hosting; trained model stays permanently saved at `$0/hr` even after 24h auto-expiry):

```powershell
az cognitiveservices account deployment create `
  --subscription $env:AZURE_SUBSCRIPTION_ID --resource-group $env:AZURE_RESOURCE_GROUP `
  --name $env:FOUNDRY_ACCOUNT_NAME --deployment-name gpt-4.1-nano-itsm-sft `
  --model-name "<FINE_TUNED_MODEL_ID>" --model-version "1" --model-format OpenAI `
  --sku-name DeveloperTier --sku-capacity 50
```

Run the live 5-arm benchmark across all 28 Golden Holdouts:

```powershell
python eval_and_demo.py --mode eval `
  --holdouts .\artifacts\golden_holdouts.jsonl `
  --short-prompt .\artifacts\itsm_itil_system_prompt_short.txt `
  --long-prompt .\artifacts\itsm_itil_system_prompt_long_baseline.txt `
  --out-dir .\artifacts\eval_live
```

### Phase 3 — Live Interactive Chat Demo & Foundry Playground Testing (Zero Extra Azure Infra)

> **Full Step-by-Step Testing Instructions & Copy-Paste System Prompt:** Open **[`TEST_PROMPTS.md`](TEST_PROMPTS.md)** for all 3 testing modes (Foundry Model Playground side-by-side, Foundry Prompt Agent with Function tools, and local CLI interactive chat + 5-arm benchmark), the exact verbatim ~220-token trained system prompt, 8 high-signal ITSM/ITIL test prompts, and a pass/fail scorecard.

Quick-run local interactive chat (live stateful `ServiceNowMock` tool execution + real-time latency, tokens, and `$/1K turns`):

```powershell
# Load .env and activate .venv first (see Phase 0)
python eval_and_demo.py --mode chat --deployment gpt-4.1-nano-itsm-sft
python eval_and_demo.py --mode chat --compare gpt-4.1-nano-base,gpt-4.1-nano-itsm-sft,gpt-4.1-base
```

For zero-code portal testing, follow **Test Mode 1 (Model Playground)** or **Test Mode 2 (Prompt Agent)** in [`TEST_PROMPTS.md`](TEST_PROMPTS.md).

---

## Side-by-Side Comparative Chat Test (Base vs. Fine-Tuned)

To run a fast, high-impact live comparison proving how fine-tuning improves **`gpt-4.1-nano`** over the un-tuned base model on the **same ~220-token system prompt**, use **[`SIDE_BY_SIDE_CHAT_TEST.md`](SIDE_BY_SIDE_CHAT_TEST.md)**.

### How to Use `SIDE_BY_SIDE_CHAT_TEST.md`
1. **In Microsoft Foundry Playground (Zero Code):** Open **Playground → Compare**, pick `gpt-4.1-nano-base` (left) and `gpt-4.1-nano-itsm-sft` (right), set `Temperature = 0`, paste the trained system prompt from [`TEST_PROMPTS.md`](TEST_PROMPTS.md), and paste the **5 High-Signal Prompts** in [`SIDE_BY_SIDE_CHAT_TEST.md`](SIDE_BY_SIDE_CHAT_TEST.md) (2FA gate, broken mouse `INC` trap, ergonomic mouse `REQ` contrast, recurring `PRB`/`KEDB` lookup, and `CHG`/`ECAB` prod change governance).
2. **In Local Interactive Chat (Live Tool Calls + Cost/Latency Side-by-Side):**
   ```powershell
   python eval_and_demo.py --mode chat --compare gpt-4.1-nano-base,gpt-4.1-nano-itsm-sft
   ```
   Paste each of the 5 prompts from [`SIDE_BY_SIDE_CHAT_TEST.md`](SIDE_BY_SIDE_CHAT_TEST.md) and grade both models using the included 5-row comparison scorecard.

### Phase 4 — Budget Alerts & Safe Teardown

```powershell
# List active deployments (read-only)
.\teardown.ps1 -ListOnly

# Preview $50 warning / $100 critical ARM REST budget alert on your resource group
.\teardown.ps1 -CreateBudget -WhatIf

# Delete fine-tuned deployments immediately after a GlobalStandard demo (base models protected!)
.\teardown.ps1 -DeleteAllFineTuned -WhatIf
.\teardown.ps1 -DeleteAllFineTuned
```

`teardown.ps1` always passes `--subscription` explicitly, never mutates your `az` default subscription, refuses to delete base models unless `-AllowBaseDeletion` is supplied, and verifies zero fine-tuned deployments remain. Your trained model stays stored in Foundry at **`$0/hr`**.

