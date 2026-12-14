# Engineering Design Context Rules · Strata Personal

Before changing a behavioral contract, call `probe_design_constraints` with the affected repository-relative paths. When a constraint applies and the requested behavior remains ambiguous, call `query_design_context` with one concrete decision question, exact identifiers in `symbols`, and the affected paths in `file_paths`. Skip the tools for wording, formatting, and local refactors that preserve behavior.

Use `mode="auto"` for implementation decisions. Select `mode="history"` only for an explicitly requested historical rationale.

- `OK` — use the complete cited sections and their exceptions to check the patch and tests. Read `rejected_alternatives` as design rationale.
- `INSUFFICIENT_EVIDENCE` — ask for the missing decision or state the assumption used to proceed from local code and tests.
- `EXPIRED_OR_DRAFT_ONLY` — base implementation on current contracts and disclose any assumption needed to resolve the decision.
- `SERVICE_ERROR` — proceed from local code and tests when they settle the decision. State any assumption that affects behavior.
