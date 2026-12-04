# AGENTS.md — Autonomous Replication Contract for AI Coding Agents

> **Purpose:** This file is a deterministic, machine-readable playbook so **another AI coding agent** (GitHub Copilot CLI, Claude Code, Codex, etc.) can replicate this Microsoft Foundry Serverless SFT exercise end-to-end in a peer's own Azure subscription with zero guesswork and strict cost guardrails.

---

## 1. Mandatory Pre-Flight & Safety Guardrails (Read First)

Before executing ANY Azure or Foundry command, the replicating agent MUST:

1. **Collect Target Environment Variables From the User** (never invent or hardcode IDs):
   - `AZURE_SUBSCRIPTION_ID` — target Azure subscription GUID (must pass `--subscription` explicitly on every `az` command; **never** run `az account set` to mutate the user's default CLI context).
   - `AZURE_TENANT_ID` — Entra ID tenant GUID matching that subscription (prevents `AADSTS90072` when multiple `az` accounts are signed in).
   - `AZURE_RESOURCE_GROUP` — resource group hosting the Foundry (`AIServices`) account.
   - `FOUNDRY_ACCOUNT_NAME` — Foundry `AIServices` account name (recommended region: **`eastus2`**, **`northcentralus`**, or **`swedencentral`** — regions supporting `gpt-4.1-nano` `GlobalStandard` & `DeveloperTier` fine-tuning).
   - `FOUNDRY_PROJECT_NAME` — Foundry project name.
   - `FOUNDRY_PROJECT_ENDPOINT` — `https://<FOUNDRY_ACCOUNT_NAME>.services.ai.azure.com/api/projects/<FOUNDRY_PROJECT_NAME>`.
   - `BUDGET_ALERT_EMAIL` — optional email for `$50`/`$100` cost alert.
   - Save locally in `.env` (already gitignored in `.gitignore`). **Never commit `.env`.**

2. **Enforce 3 Mandatory Human Approval Gates:**
   - **Gate 1 (Before Base Deployments & Distillation):** Confirm user approves deploying `$0/hr` pay-per-token base models (`gpt-4.1-base`, `gpt-4.1-nano-base`, `gpt-4.1-mini`) and spending `~$1–$2` in teacher inference tokens (if using Option A distillation).
   - **Gate 2 (Before Submitting SFT Training):** Confirm user approves uploading validated JSONL (`purpose="fine-tune"`) and submitting `GlobalStandard` SFT on `gpt-4.1-nano-2025-04-14` (`~$2.50–$3.00` total for ~185 rows × 3 epochs).
   - **Gate 3 (Before ANY `GlobalStandard` Fine-Tuned Deployment):** **Default to `$0/hr` `DeveloperTier` (24h auto-expiry) for ALL testing and benchmarking.** NEVER deploy a fine-tuned model to `GlobalStandard` (`$1.70/hr` = `$40.80/day` continuous hosting even at zero traffic) unless the user explicitly approves it AND schedules immediate post-demo `teardown.ps1` cleanup. Remind the user that **storing an undeployed fine-tuned model in Foundry costs `$0/hr`**.

3. **Verify Prerequisites (Read-Only):**
   - Azure CLI signed into the target tenant/subscription (`az account show --subscription $env:AZURE_SUBSCRIPTION_ID`).
   - RBAC: User has **`Foundry User`** on the account/resource group (training + Entra inference) AND **`Foundry Owner`** or **`Cognitive Services Contributor`** (deployments).
   - Quotas in region (`az cognitiveservices usage list --location eastus2 --subscription $env:AZURE_SUBSCRIPTION_ID`): confirm nonzero quota for `OpenAI.GlobalStandard.gpt4.1`, `OpenAI.GlobalStandard.gpt4.1-nano`, `OpenAI.DeveloperTier.gpt4.1-nano-finetune`, and `OpenAI.FineTuned.Deployments`.

---

## 2. Deterministic Phase-by-Phase Execution Plan

### Phase 0 — Local Setup & Offline Contract Verification (`$0` cost)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\pytest.exe test_pipeline.py -v
```

**Exit Criterion:** **100% of tests in `test_pipeline.py` pass** (`48 passed`, 0 failures) AND `eval_and_demo.py --mode eval --mock-eval --out-dir $env:TEMP\mock_check` exits `0` with `100.0%` schema validity across all 5 arms. Do NOT proceed to cloud steps if local tests fail.

---

### Phase 1 — Deploy `$0/hr` Base Models & Generate Audited SFT JSONL

1. **Deploy `$0/hr` base models sequentially** (Cognitive Services returns `RequestConflict` if two deployment creates run concurrently on the same account!):
   ```powershell
   az cognitiveservices account deployment create `
     --subscription $env:AZURE_SUBSCRIPTION_ID --resource-group $env:AZURE_RESOURCE_GROUP `
     --name $env:FOUNDRY_ACCOUNT_NAME --deployment-name gpt-4.1-base `
     --model-name gpt-4.1 --model-version 2025-04-14 --model-format OpenAI `
     --sku-name GlobalStandard --sku-capacity 250

   az cognitiveservices account deployment create `
     --subscription $env:AZURE_SUBSCRIPTION_ID --resource-group $env:AZURE_RESOURCE_GROUP `
     --name $env:FOUNDRY_ACCOUNT_NAME --deployment-name gpt-4.1-nano-base `
     --model-name gpt-4.1-nano --model-version 2025-04-14 --model-format OpenAI `
     --sku-name GlobalStandard --sku-capacity 250

   # Also ensure gpt-4.1-mini exists if running all 5 benchmark arms:
   az cognitiveservices account deployment create `
     --subscription $env:AZURE_SUBSCRIPTION_ID --resource-group $env:AZURE_RESOURCE_GROUP `
     --name $env:FOUNDRY_ACCOUNT_NAME --deployment-name gpt-4.1-mini `
     --model-name gpt-4.1-mini --model-version 2025-04-14 --model-format OpenAI `
     --sku-name GlobalStandard --sku-capacity 250
   ```

2. **Generate Synthetic SFT Data (Two Supported Paths):**
   - **Path 1A — Native Microsoft Foundry Preview Synthetic Data Generation (Try First if Desired):**
     ```powershell
     .\.venv\Scripts\python.exe generate_synthetic_data.py `
       --endpoint $env:FOUNDRY_PROJECT_ENDPOINT `
       --tenant-id $env:AZURE_TENANT_ID `
       --model gpt-4.1-base --max-samples 200 --train-split 0.8 `
       --out-dir .\artifacts\synthetic_pilot
     ```
     *Known Live Gotcha:* On some `AIServices` resources (especially with `disableLocalAuth: true`), the preview `purpose="user_data"` Files upload endpoint can return `HTTP 500 InternalServerError` in both the SDK and Portal UI. **If `HTTP 500` occurs, immediately pivot to Path 1B.**
   - **Path 1B — Teacher-Distillation Synthetic Generator (`distill_synthetic_data.py`, Verified Reliable):**
     ```powershell
     .\.venv\Scripts\python.exe distill_synthetic_data.py `
       --endpoint $env:FOUNDRY_PROJECT_ENDPOINT `
       --tenant-id $env:AZURE_TENANT_ID `
       --teacher-deployment gpt-4.1-base --workers 3 --train-split 0.8
     ```
     *Known Live Gotcha:* Keep `--workers 3` (not 8+) on a `250K TPM` deployment; script includes exponential 429 backoff. Expect ~200–220 multi-turn traces in ~5–8 minutes.

3. **Run Deterministic Audit, Policy Repair, PII Scrub & Leakage Guard:**
   ```powershell
   .\.venv\Scripts\python.exe validate_and_augment_jsonl.py `
     --synthetic-train .\artifacts\synthetic_distilled\synthetic_train.jsonl `
     --synthetic-val .\artifacts\synthetic_distilled\synthetic_val.jsonl `
     --augment .\artifacts\curated_multiturn_augment.jsonl `
     --holdouts .\artifacts\golden_holdouts.jsonl `
     --short-prompt .\artifacts\itsm_itil_system_prompt_short.txt `
     --tools .\artifacts\tools_schema.json `
     --out-dir .\artifacts\packaged --epochs 3
   ```
   **Exit Criterion:** Inspect `artifacts\packaged\audit_report.json`:
   - `holdout_leaks` MUST be `[]` (empty).
   - `rows.train` should be `>= 150` and `rows.val >= 25`.
   - Confirm estimated SFT cost (~`$2–$3` for `gpt-4.1-nano`).

---

### Phase 2 — Submit SFT Managed Training Job (`gpt-4.1-nano-2025-04-14`)

*(Pause at **Gate 2** for user approval before running!)*

```powershell
.\.venv\Scripts\python.exe submit_sft_jobs.py `
  --endpoint $env:FOUNDRY_PROJECT_ENDPOINT `
  --train .\artifacts\packaged\itsm_itil_train.jsonl `
  --val .\artifacts\packaged\itsm_itil_val.jsonl `
  --models gpt-4.1-nano-2025-04-14 `
  --epochs 3 --batch-size 2 --lr 1.0 `
  --training-type GlobalStandard --suffix itsm-itil-n1 --poll
```

- **Known Live Gotcha #1:** Pass explicit `--batch-size 2 --lr 1.0` — Foundry's `/fine_tuning/jobs` API rejects `"batch_size": "auto"` with `HTTP 400` on `gpt-4.1-nano-2025-04-14`.
- **Known Live Gotcha #2:** If the Foundry Portal shows `"Failed to load file metadata: Unexpected Server Error"` on the job page when `disableLocalAuth: true`, it is purely cosmetic (portal key-auth helper). Verify real progress via `oai.fine_tuning.jobs.list_events(job_id)`.
- **Expected Duration:** ~35–75 minutes (queue + ~278 training steps + post-training safety evaluation).
- **Exit Criterion:** Status = `succeeded`; `fine_tuned_model` ID captured (e.g., `gpt-4.1-nano-2025-04-14.ft-<id>-itsm-itil-n1`); `full_valid_loss` in `results.csv` decreased cleanly across epochs without severe overfitting.

---

### Phase 2.5 — Zero-Hosting-Cost Evaluation on `DeveloperTier` (`$0/hr`, 24h)

1. **Deploy fine-tuned model to `DeveloperTier` (`$0/hr` hosting — NOT `GlobalStandard`!):**
   ```powershell
   az cognitiveservices account deployment create `
     --subscription $env:AZURE_SUBSCRIPTION_ID --resource-group $env:AZURE_RESOURCE_GROUP `
     --name $env:FOUNDRY_ACCOUNT_NAME --deployment-name gpt-4.1-nano-itsm-sft `
     --model-name "<FINE_TUNED_MODEL_ID>" --model-version "1" --model-format OpenAI `
     --sku-name DeveloperTier --sku-capacity 50
   ```
   Wait until `provisioningState == "Succeeded"` (~3–5 min).

2. **Verify Responses API compatibility** (`oai.responses.create(model="gpt-4.1-nano-itsm-sft", input=...)`).

3. **Run the Live 5-Arm Benchmark Across All 28 Golden Holdouts:**
   ```powershell
   .\.venv\Scripts\python.exe eval_and_demo.py `
     --mode eval `
     --endpoint $env:FOUNDRY_PROJECT_ENDPOINT `
     --holdouts .\artifacts\golden_holdouts.jsonl `
     --short-prompt .\artifacts\itsm_itil_system_prompt_short.txt `
     --long-prompt .\artifacts\itsm_itil_system_prompt_long_baseline.txt `
     --out-dir .\artifacts\eval_live
   ```
   Review `artifacts\eval_live\eval_report.md` and `eval_report.json` with the user. Confirm Schema Validity, Priority Math, Exact Required Args, 2FA Gate, 0 Hallucinated IDs, Latency, and `$/1,000 Turns` vs baselines.

---

### Phase 3 — Interactive Demo & Optional `GlobalStandard` Promotion

- **Interactive Zero-Infra Chat Demo (works on `DeveloperTier` at `$0/hr`!):**
  ```powershell
  .\.venv\Scripts\python.exe eval_and_demo.py `
    --mode chat --endpoint $env:FOUNDRY_PROJECT_ENDPOINT `
    --compare gpt-4.1-nano-base,gpt-4.1-nano-itsm-sft,gpt-4.1-base
  ```
- **Model Persistence:** Remind the user that when `DeveloperTier` expires after 24 hours (or is deleted), the trained model `<FINE_TUNED_MODEL_ID>` remains permanently saved in Foundry at **`$0/hr`** and can be redeployed in ~2–3 minutes before any future demo.
- **Only if User Explicitly Requests Multi-Day Persistent Demo (Gate 3):** Deploy to `GlobalStandard` (`$1.70/hr`), set the budget alert (`.\teardown.ps1 -CreateBudget`), and run `.\teardown.ps1 -DeleteAllFineTuned` immediately after the demo.

---

### Phase 4 — Cost Hygiene & Teardown

```powershell
# Inspect active deployments (read-only)
.\teardown.ps1 -ListOnly

# Preview deletion of all fine-tuned deployments (base models are protected!)
.\teardown.ps1 -DeleteAllFineTuned -WhatIf

# Delete fine-tuned deployments to stop any hourly hosting charges (keeps trained model at $0/hr)
.\teardown.ps1 -DeleteAllFineTuned
```

---

## 3. Domain Customization Guide (Adapting to Another Customer Use Case)

To adapt this exact pipeline to a different enterprise domain (e.g., HR, Healthcare Claims, Public Sector Permitting, Finance):
1. Replace `artifacts/servicenow-itsm-itil-openapi-seed.json` and `artifacts/tools_schema.json` with your 3–6 single-purpose tool schemas (`additionalProperties: false`).
2. Update `artifacts/itsm_itil_system_prompt_short.txt` (~200 tokens) and `artifacts/itsm_itil_system_prompt_long_baseline.txt` (~2,400 tokens).
3. Update deterministic business rules in `mock_servicenow.py` and `validate_and_augment_jsonl.py`.
4. Replace `artifacts/curated_multiturn_augment.jsonl` (30–40 curated rows) and `artifacts/golden_holdouts.jsonl` (25–30 strictly disjoint holdouts) and re-run `pytest test_pipeline.py` before launching Phase 1.
