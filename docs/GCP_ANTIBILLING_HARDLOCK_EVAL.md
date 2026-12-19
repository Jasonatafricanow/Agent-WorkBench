# GCP Paid-API Hard-Lock Evaluation & Rollout Guide

> **Scope**: Restrict hard-lock guardrails strictly to the target paid Gemini API GCP projects (`<API_PROJECT_A>` and `<API_PROJECT_B>`).
>
> **Safety Redline**: **Never touch separate infrastructure/VM GCP projects (`<PROTECTED_INFRA_PROJECT>`).** Any IAM grant, quota override, or billing auto-unlink logic must enforce project-level allowlist isolation and must never grant Billing-Account-wide unlink permissions.

---

## 1. Background & Current Posture

- **Code-layer guardrails**: Active paid evaluation scripts enforce `PaidApiBudgetGuard` (locked by default + cumulative USD circuit breaker) and disallow implicit local key-file fallbacks.
- **WorkBench memory bridge**: `memory_bridge.py` + `http_api.py` + `agent_mcp.py` wrap summaries into compliant `inline_proposal` payloads for MR-Mem TrueSpan (`body_inline_zero_llm`, 0 external compiler LLM calls).
- **Remaining exposure**: External clients or ad-hoc terminals holding a paid API key directly are outside local script locks and require GCP platform-level guardrails.

---

## 2. Platform Hard-Lock Options

| Dimension | Option A: Per-Project Consumer Quota Overrides | Option B: Billing-Budget Pub/Sub Auto-Unlink |
| :--- | :--- | :--- |
| **Enforcement latency** | **Millisecond synchronous block** (`429 RESOURCE_EXHAUSTED` before spend occurs) | **15 min – hours lag** (billing export & budget alerts are non-realtime) |
| **Limit unit** | Per-model **RPD / RPM / TPM** | Actual billed USD (`costAmount`) across all SKUs in the project |
| **Blast radius** | **Minimal**: caps only `generativelanguage.googleapis.com`; auto-resets daily at 00:00 PT | **Broad**: setting `billingAccountName=""` disables all billable services in that project |
| **Protected VM risk** | **Zero** (configured strictly inside target API projects) | **Requires strict project-level IAM + hardcoded project allowlist** |

---

## 3. Recommended Defense-in-Depth Rollout

### Layer 1 (Recommended Immediately · Zero Side Effects): Consumer Quota Overrides
In GCP Console → **IAM & Admin → Quotas & System Limits**, switch individually to `<API_PROJECT_A>` and `<API_PROJECT_B>`, filter `Generative Language API` (`generativelanguage.googleapis.com`), and configure **Consumer Quota Overrides**:
1. Cap per-minute input tokens (**TPM**) at 2–3× expected peak to stop runaway concurrent loops.
2. Cap daily requests (**RPD**) per model family (reasoning, embedding, and decision models) according to daily budget.

### Layer 2 (Optional Backstop · Owner Approval Required): Budget Pub/Sub Auto-Unlink
Only after confirming each target project hosts no unrelated always-on paid infrastructure and uses project-filtered Billing Budgets:
1. Grant minimal project-level unlink IAM (`billing.resourceAssociations.delete` / `get`) strictly on `<API_PROJECT_A>` and `<API_PROJECT_B>` — never at the Billing Account level.
2. Enforce a hardcoded project allowlist (`ALLOWED_UNLINK_PROJECTS`), default `--dry-run`, explicit `hardStopCostAmount`, and immediate owner notification upon trigger.
