# Engineering Design Context Rules (Strata · Tier 1)

Use the read-only Strata MCP tools to check engineering design contracts before changing Kubernetes behavior.

| Target path or change scope | Required action before editing |
|---|---|
| `pkg/controller/job/**` | Call `probe_design_constraints` first. If constraints apply and local code and tests leave the behavior ambiguous, call `query_design_context`. |
| `pkg/apis/batch/v1/**` | Call `probe_design_constraints` first. Check cross-field defaults and validation contracts with `query_design_context` before changing defaults. |
| Cross-module state transitions or API compatibility fixes | Probe the affected `file_paths`. Query when the decision is ambiguous. |
| Local comments, log wording, formatting or single-file helper refactors | Skip Strata MCP. |

Ask one concrete decision question or edge case per query. Put exact identifiers in `symbols` and affected paths in `file_paths`. Use `mode="history"` only for an explicitly requested historical rationale. Use `mode="auto"` for implementation decisions.

- `OK` — check the patch and tests against the cited normative clauses and exceptions. Use `rejected_alternatives` to understand why an approach was rejected.
- `INSUFFICIENT_EVIDENCE` — ask for the missing design decision or proceed from local code and tests with a stated assumption.
- `EXPIRED_OR_DRAFT_ONLY` — base implementation on current local contracts and state the assumption if no current evidence settles the decision.
- `CONFLICT_DETECTED` — present both excerpts for resolution. In unattended work, record the assumption used in the patch summary.
- `AUTH_OR_SERVICE_ERROR` — treat Strata evidence as unavailable. Follow local code and tests and disclose any assumption that affects the change.
