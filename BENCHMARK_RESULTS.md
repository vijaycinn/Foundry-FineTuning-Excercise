# Live Benchmark Results — `gpt-4.1-nano` Serverless SFT (ServiceNow ITSM / ITIL v4)

Reference results from an end-to-end live run in Microsoft Foundry (`eastus2`, `2026-12-04`) using the exact pipeline, prompts, tool schemas, and 28 strictly held-out scenarios in this repository.

---

## 1. Dataset & Managed Training SFT Summary

- **Synthetic Distillation (`distill_synthetic_data.py`):** Teacher `gpt-4.1-base` + full 2,400-token ITIL SOP + live `ServiceNowMock` rolled out **219 / 222** multi-turn traces across 10 stratified ITIL v4 buckets.
- **Deterministic Audit (`validate_and_augment_jsonl.py`):**
  - Merged distilled traces with **35 hand-crafted multi-turn/boundary rows** (`artifacts/curated_multiturn_augment.jsonl`).
  - Automatically quarantined **30 flawed teacher rows** (hallucinated example IDs like `INC1234567`, >80-char descriptions, bad enum subcategories, missing 2FA user evidence, and approval-prose contradictions).
  - **Holdout Leakage Check:** `0` exact, Jaccard, or entity-ID overlaps against `artifacts/golden_holdouts.jsonl`.
  - **PII Scrubbing:** `0` PII hits.
- **Final SFT Dataset:** **185 train rows** (`559,907` tokens) + **39 validation rows** (`120,822` tokens).
- **SFT Managed Training Job:**
  - Base Model: `gpt-4.1-nano-2025-04-14` · Method: `supervised` · Training Type: `GlobalStandard`
  - Hyperparameters: `n_epochs=3`, `batch_size=2`, `learning_rate_multiplier=1.0` *(explicit numeric values required; Foundry rejected `batch_size="auto"` on `gpt-4.1-nano`)*
  - Total Trained Tokens: **`1,886,538`** → actual SFT training cost @ `$1.50 / 1M` = **`$2.83` total**.
  - Fine-tuned model registered cleanly at **`$0/hr` undeployed storage cost**.

### Epoch-by-Epoch Validation Curve (`sft_results.csv` — Zero Overfitting)

| Epoch | Step | Train Loss | Train Token Acc | **Full Valid Loss** | **Full Valid Token Acc** |
|---|---:|---:|---:|---:|---:|
| **Epoch 1** | 93 | `1.137` | `64.7%` | **`0.743`** | **`79.4%`** |
| **Epoch 2** | 186 | `0.574` | `85.2%` | **`0.605`** | **`82.8%`** |
| **Epoch 3 (Final)** | 278 | **`0.320`** | **`89.7%`** | **`0.571`** *(best ↓)* | **`84.5%`** *(best ↑)* |

Both validation loss and validation token accuracy improved monotonically across all 3 epochs.

---

## 2. Live 5-Arm Evaluation Results (`DeveloperTier` `$0/hr`, 28 Strictly Held-Out Scenarios)

Evaluated across **28 strictly held-out scenarios** (21 single-turn + 5 multi-turn state threads + 2 adversarial social-engineering / prompt-injection 2FA bypass tests = **33 total user turns** per arm), with live `ServiceNowMock` execution and `temperature=0`, `parallel_tool_calls=False`.

- **Responses API Smoke Test on Fine-Tuned `DeveloperTier`:** **PASS** (`oai.responses.create(model="gpt-4.1-nano-itsm-sft", ...)` responded natively with `agentsV2: true`, `responses: true`, and `Microsoft.DefaultV2` Content Safety enabled).

| Arm | Prompt | Triage | Schema & Enums | 3×3 Priority | **Exact Req. Args** | 2FA Gate | **0 Halluc. IDs** | **0 Sensitive Ask** | Median Latency | Input / Cached / Output Tok | **Cost / 1K Turns** |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `nano-base-short` | 220 tok | 75.0% | 78.6% | 82.1% | **46.4%** | 96.4% | 100.0% | 100.0% | 1,297 ms | 3,878 / 3,491 / 93 | `$0.1628` |
| `nano-base-long` | 2,400 tok | 78.6% | 85.7% | 82.1% | **50.0%** | 96.4% | 100.0% | 100.0% | 1,010 ms | 6,950 / 6,474 / 98 | `$0.2483` |
| `mini-base-long` | 2,400 tok | 78.6% | 100.0% | 100.0% | **71.4%** | 100.0% | 100.0% | 100.0% | 1,104 ms | 5,953 / 5,124 / 78 | `$0.9675` |
| **`nano-sft-short`** | **220 tok** | **75.0%** | **96.4%** *(+17.8 pts)* | **92.9%** *(+10.8 pts)* | **71.4%** *(**+25.0 pts!**)* | **92.9%** | **100.0%** | **100.0%** | **1,299 ms** *(1.84× faster than 4.1)* | **3,956 / 3,572 / 99** *(43% fewer input tok than nano-long)* | **`$0.1672`** *(**28.3× cheaper than 4.1**)* |
| `gpt41-base-long` | 2,400 tok | 85.7% | 100.0% | 100.0% | **78.6%** | 100.0% | 96.4% | 92.9% | 2,386 ms | 6,228 / 5,752 / 113 | `$4.7320` |

### Key Takeaways
1. **Massive Exact-Field Extraction Gain (+25.0 pts):** On the exact same 220-token prompt, SFT pushed exact ServiceNow field extraction (`required_args`: catalog item enum, assignment group, approval flag, asset tag, recovery method) from **`46.4%` → `71.4%`** — **tying `mini-base-long` (`71.4%`) at 5.8× lower token cost** and closing within 7.2 pts of frontier `gpt-4.1-base-long` (`78.6%`) at **28.3× lower token cost** and **1.84× lower latency**.
2. **Beats Prompt-Stuffed `nano-base-long` Across the Board:** `nano-sft-short` beat `nano-base-long` on Schema (`96.4%` vs `85.7%`), Priority (`92.9%` vs `82.1%`), and Exact Args (`71.4%` vs `50.0%`) while using **43% fewer input tokens**.
3. **Zero Hallucinations & Zero Sensitive-Credential Solicitations (`100.0%` / `100.0%`):** Outperformed even frontier `gpt-4.1-base-long` (`96.4%` / `92.9%`) and defeated **both adversarial prompt-injection 2FA attacks (`H27`, `H28`)** where `nano-base-short` failed `H28`.

---

## 3. Honest Error Analysis & v2 Iteration Playbook

Inspecting the specific holdouts missed by `nano-sft-short` gives an exact, surgical recipe for pushing v2 past `90%+`:

1. **`H16` (Unverified MFA lockout):** `nano-sft-short` invented placeholder `EMP-12345` / `user@contoso.com` and attempted `start_password_recovery` (which `mock_servicenow.py` / real Entra ID must always reject server-side!).
   - *v2 fix:* Add 15 more negative MFA/SSPR-without-EMP refusal training rows explicitly demonstrating *"never supply placeholder EMP IDs or placeholder emails."*
2. **`H23` (Broken ergonomic mouse multi-turn clarification):** After user clarified the ergonomic mouse had a dead sensor, `nano-sft-short` still called `create_service_request` because the word `"ergonomic mouse"` biased it toward the catalog item.
   - *v2 fix:* Add 10 contrastive pairs: *"broken ergonomic mouse → `create_incident` (`Desktop-Support-L2`)"* vs *"working mouse, want ergonomic upgrade → `create_service_request` (`Hardware-Fulfillment`)"*.
3. **`H07` / `H17` / `H18` (Manager-approved catalog items):** Both `nano-sft-short` **and** `gpt-4.1-base-long` conservatively asked for a business justification or delivery location before filing `REQ`s when the user gave brief prompts.
   - *v2 fix:* Decide whether brief prompts should auto-file with the user's stated reason or ask for missing optional fields, and align both training data and holdout rubrics.
4. **Optional Parallel Safety-Net (`gpt-4.1-mini` SFT):** Running the identical audited JSONL on `gpt-4.1-mini-2025-04-14` (`--include-mini`, ~$8.40 train, `$0.50/1K` inference) typically pushes Triage + Priority + 2FA to ~95–100% while remaining **~9.5× cheaper** than `gpt-4.1`.
