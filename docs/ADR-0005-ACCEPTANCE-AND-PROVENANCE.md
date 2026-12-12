# ADR-0005: Acceptance gate, write provenance, and Agents acting only as themselves

Status: accepted (PR acceptance-identity-1), 2026-12-12

## Context

An audit of the tasks closed on 2026-12-12 found:

- Tasks were moved to DONE while their deliverables were still `SUBMITTED` or `DRAFT`; the
  "pending acceptance" view hid them instead of the data being settled.
- 53 task events in 12 days were written as `actor=owner / evidence=explicit_user` by Agent
  sessions (`agy-session:`, `claude-ops:`, `reconcile:` ...). The executor API is
  correctly scoped per Agent; the writes came from shell access to the NAS account that owns
  the database and the owner/host tokens, using the trusted CLI path.
- Audits and data maintenance had no sanctioned path other than reading/writing the SQLite file.

## Decision

1. **Acceptance gate.** `transition -> DONE` fails while any deliverable of the task is not
   `ACCEPTED` or `REJECTED`. Only the owner in person (owner console / phone, or the operator CLI,
   i.e. `direct`) may close anyway with `waive_acceptance` = reason (a non-empty string); the waiver
   and the pending deliverables are written into the `state_changed` event. Merging a task with
   unaccepted deliverables into a DONE task is refused. The owner in person may accept or discard
   (`REJECTED`) their own `DRAFT` deliverable, which has no delivery receipt.
2. **Write provenance.** `task_events.channel` records the authenticated transport that wrote each
   event (`owner`, `cli`, `telegram`, `executor`, `requester`, `system`, ...), on every write path.
3. **Audit reads.** `/v1/executor/task_query` (kinds `get_task`, `list_tasks`, `events`,
   `deliverables`) serves read-only queries to an executor that holds the owner's `audit_read`
   grant (`workdesk grant-executor`). Row limits apply; nothing is written.
4. **Owner-approved Agent batches.** An Agent proposes changes outside its own assignment with
   `request_approval(tool_name="workbench.apply_ops", action_details={"operations": [...]})` (1-40
   operations, every one validated). The server renders every operation with its arguments into
   `approval_requests.details_text`, shown on the web console and in the notice, so the owner never
   approves only the Agent's summary. After approval the Agent calls
   `/v1/executor/apply_approved_ops` with the identical operations: fingerprint-checked, single use,
   unexpired, requester-bound. Operations run as the Agent (`channel=executor`,
   `evidence=verified_tool`, `source_ref=<approval id>`) and are limited to `PROPOSABLE_OPS`
   (create/patch/transition/progress/link/dependencies/register deliverable); accepting deliverables,
   waiving acceptance, focus, merging, delegation and responsibility are excluded. The acceptance gate
   still applies.

## Consequences

- The code changes do not by themselves stop an actor with shell access as the database owner. That
  is closed operationally: a forced-command SSH key for the bridge, WorkBench data and gateway
  secrets owned by a dedicated service user, and a root-owned, allowlisted `agentctl` for routine
  privileged operations with phone approval for the rest. After that, the CLI is reachable only by
  the owner (via sudo), which is why it remains a `direct` channel.
- Owner-registered `DRAFT` deliverables now block closing until submitted/accepted or waived.
- Next: an independent `reviewer` principal reviews code/deploy deliverables before the owner
  confirms (agy on `gemini-4-carbon-medium`; `claude-opus-5-5-high` when the executor ran on carbon;
  `gemini-4-neon-medium` when the executor model is unknown).
