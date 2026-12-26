# KEP-9901: Synthetic Draft Policy for Job Pod Preemption Retries

## Summary

This synthetic provisional KEP exists solely to validate Strata's 4A draft/expired
hard gate (T4) and Markdown table preservation within normative H3 sections.

## Proposal

Introduce an experimental `preemptionRetryBudget` field on `JobSpec` that caps
how many preemption-induced pod terminations are excluded from `.spec.backoffLimit`.

## Design Details

### Preemption Retry Matrix

The table below defines provisional handling by termination reason:

| Termination Reason | Counts Toward Backoff | Replacement Trigger |
| --- | --- | --- |
| PreemptedByScheduler | No (up to budget) | Immediate |
| OOMKilled | Yes | Standard policy |

Note: Containers that exited with code 0 before preemption are never counted toward
`preemptionRetryBudget`. This exception MUST remain attached to the matrix above.

### Test Plan

Synthetic blacklisted test plan section. Must NEVER be ingested into PG or Milvus.

### Graduation Criteria

#### Alpha

Synthetic blacklisted graduation criteria. Must NEVER be ingested.

## Implementation History

- 2025-06-01: Synthetic draft created. Must NEVER be ingested.

## Alternatives

### Reuse backoffLimit directly

Rejected because overloading `backoffLimit` conflates infrastructure preemption with
application failures.

## Infrastructure Needed (Optional)

Synthetic blacklisted infrastructure section. Must NEVER be ingested.
