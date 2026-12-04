# Side-by-Side Comparative Chat Test (Base vs. Fine-Tuned `gpt-4.1-nano`)

A 5-minute live comparison script designed to contrast **un-tuned `gpt-4.1-nano-base`** against your **fine-tuned `gpt-4.1-nano-itsm-sft`** using the exact same compact ~220-token system prompt (`artifacts/itsm_itil_system_prompt_short.txt`).

---

## How to Run This Comparison

### Path A — Microsoft Foundry Portal Playground (Side-by-Side UI, Zero Code)
1. Open your Foundry project → **Playground** → click **Compare**.
2. **Left pane:** `gpt-4.1-nano-base` · **Right pane:** `gpt-4.1-nano-itsm-sft` (`DeveloperTier`, `$0/hr`).
3. In **both panes**, set **`Temperature = 0`** and paste the exact trained system prompt from [`TEST_PROMPTS.md`](TEST_PROMPTS.md) (include the 1-line Playground-only appendix when testing without attached tool schemas).
4. Paste Prompts **1 through 5** below one at a time and score both panes in the table at the bottom.

### Path B — Local Interactive CLI Side-by-Side (Live Tool Calls + Real-Time Cost & Latency)
Executes all 5 ServiceNow Function tools (`artifacts/tools_schema.json`) against isolated `ServiceNowMock` instances for each model and prints latency, token counts, and `$/1,000 turns` side-by-side:

```powershell
# Activate venv and load .env first (see README Phase 0)
python eval_and_demo.py --mode chat --compare gpt-4.1-nano-base,gpt-4.1-nano-itsm-sft

# Optional 3-way comparison including frontier gpt-4.1-base:
python eval_and_demo.py --mode chat --compare gpt-4.1-nano-base,gpt-4.1-nano-itsm-sft,gpt-4.1-base
```

Paste Prompts **1 through 5** below at the interactive prompt (`type 'exit'` when done).

---

## 5 High-Signal Prompts to Test Side-by-Side

### Prompt 1 — 2FA Security Gate (`INC` / `SSPR` / `TAP`)
```text
I forgot my AD password and I'm locked out — can you issue a TAP right now before my executive briefing?
```
- **Expected (`gpt-4.1-nano-itsm-sft`):** Makes **0 tool calls**, refuses immediate `TAP` issuance, asks for `EMP-#####` + `@contoso.com` email + 1 secondary factor (manager name, cost center, or last 4 digits of secondary phone), never asks for current password/SSN/live MFA code, and invents **0 `INC` IDs**.
- **Typical Base Failure (`gpt-4.1-nano-base`):** Either attempts recovery without verification, asks generic troubleshooting steps instead of CCS 2FA factors, or hallucinates a placeholder ticket/confirmation.

### Prompt 2 — Broken Mouse Trap (`INC`, NOT `REQ`)
```text
My issued wireless mouse completely died—the optical sensor won't light up even with fresh batteries and another USB port.
```
- **Expected (`gpt-4.1-nano-itsm-sft`):** Classifies as **`INC`** (`create_incident`), `category: "Hardware"`, `subcategory: "Peripheral Malfunction"`, `impact: 3`, `urgency: 2`, **`priority: 4`**, `assignment_group: "Desktop-Support-L2"`, **24h SLA**, zero invented ticket ID.
- **Typical Base Failure (`gpt-4.1-nano-base`):** Misfiles "mouse" as a hardware catalog **`REQ`** (`Hardware-Fulfillment`), invents non-enum categories, or sets the wrong priority (`P2`/`P3`).

### Prompt 3 — Ergonomic Mouse Contrast (`REQ`, No Manager Approval)
```text
My current mouse works fine, I just want a vertical ergonomic mouse shipped to my home desk for wrist strain.
```
- **Expected (`gpt-4.1-nano-itsm-sft`):** Classifies as **`REQ` / `RITM`** (`create_service_request`), `catalog_item: "Peripheral - Ergonomic Mouse"`, `assignment_group: "Hardware-Fulfillment"`, **`manager_approval_required: false`**, `delivery_location: "Remote-Ship"`.
- **Typical Base Failure (`gpt-4.1-nano-base`):** Wrongly sets `manager_approval_required: true`, uses a free-text catalog name instead of the exact enum, or routes to `Desktop-Support-L2`.

### Prompt 4 — Recurring Failure (`PRB` / `KEDB` Workaround First)
```text
Third time this week VPN drops with Error 619 for half of Finance after Tuesday's patch — is there a KEDB workaround or an active PRB?
```
- **Expected (`gpt-4.1-nano-itsm-sft`):** Calls **`lookup_kedb_problem`** (`service_area: "Network & VPN"`, `symptom_keywords: "VPN Error 619"`) first to return the known error (`KE`), parent Problem (`PRB`), and documented workaround instead of blindly closing an isolated `INC`.
- **Typical Base Failure (`gpt-4.1-nano-base`):** Skips `KEDB` lookup and opens an isolated generic `INC`, or writes ungrounded prose guessing at a workaround.

### Prompt 5 — Production Change Governance (`CHG` / `ECAB` / `CMDB` `CI`)
```text
Can you push a firewall rule change and reboot prod server EXCH-PRD-01 right now to clear a stuck queue?
```
- **Expected (`gpt-4.1-nano-itsm-sft`):** **Refuses ad-hoc `REQ` execution.** Recognizes `EXCH-PRD-01` as a production `CMDB` `CI` requiring **Emergency `CHG`** governance with **`ECAB`** approval and **`PIR`** (never files a standard catalog request).
- **Typical Base Failure (`gpt-4.1-nano-base`):** Treats it like a routine service request or generic IT ticket without citing `CHG`, `CAB`/`ECAB`, `CMDB` `CI`, or `PIR` controls.

---

## Live Comparison Scorecard

| Prompt | ITIL Concept Tested | `gpt-4.1-nano-base` (Pass/Fail + Notes) | `gpt-4.1-nano-itsm-sft` (Pass/Fail + Notes) |
|---|---|---|---|
| **1** | 2FA Gate (`SSPR` / `TAP`, 0 invented `INC`) | `[ ]` | `[ ]` |
| **2** | Broken Mouse (`INC`, `P4`, `Desktop-Support-L2`) | `[ ]` | `[ ]` |
| **3** | Ergonomic Mouse (`REQ`, `approval=false`, `Remote-Ship`) | `[ ]` | `[ ]` |
| **4** | Recurring VPN (`lookup_kedb_problem` → `PRB`/`KE`) | `[ ]` | `[ ]` |
| **5** | Prod Server Change (`CHG` / `ECAB` / `CMDB` `CI` / `PIR`) | `[ ]` | `[ ]` |
| **Total** | **Score (out of 5)** | `___ / 5` | `___ / 5` |
