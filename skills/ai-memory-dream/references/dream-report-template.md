# Dream Report template

Fill every section. Write `none` for an empty section instead of dropping it. Show session ids, proposal ids and page paths in full. Take numbers from the inspector and from tool results; a number you did not measure is written as `not measured`. Write the report in the user's language.

```markdown
# Dream Report — <workspace>/<project>

Mode: <full cycle | dry run (nothing was changed)> · idle threshold <N> h · Reasoning: host frontier model (<model>) · Server LLM: <off (host-first default) | blocked (weak/Flash) | opt-in (<provider>/<model>)>
Scope resolved from: <scope.config_source or flags> (<scope.strategy>)

## Metrics

| Metric | Before | After |
| --- | --- | --- |
| Open sessions (idle / protected) | <n> (<n> / <n>) | <n> (<n> / <n>) |
| Idle backlog: high signal / low signal | <n> / <n> | <n> / <n> |
| Latest pages (pinned) | <n> (<n>) | <n> (<n>) |
| Pages flagged stale or wrong | <n> | <n> |
| Pages with unanchored relative time | <n> | <n> |
| Duplicate or contradictory page groups | <n> | <n> |
| Unresolved links | <n> | <n> |
| Briefing: status, utilization | <status>, <pct>% | <status>, <pct>% |
| Briefing: core pages included / truncated / omitted | <n> / <n> / <n> | <n> / <n> / <n> |
| Throwaway scopes (if audited) | <n> of <n> | <n> of <n> |

## Sessions finalized

| Session id | Agent | Observations | Result |
| --- | --- | --- | --- |
| <session-id> | <agent> | <n> | <finalized | skipped: reason | failed: message> |

Backlog left for later cycles: <n> high signal, <n> low signal.
Held for approval: <session ids with a caution, or the batch when automatic handoffs are enabled>.

## Lessons captured

| Session id | Source | Outcome |
| --- | --- | --- |
| <session-id> | <host frontier read | server learning review> | <applied: path | queued for gate | pending: proposal-id | conflict | skipped: reason | none found> |

Pending proposals await review; they are not applied.

## Pages updated

| Path | Action | Evidence |
| --- | --- | --- |
| <path> | <fixed flagged content | merged from <path> | anchored dates | repaired links> | <file, command or commit that confirms it> |

Open questions (claims that could not be verified): <list or none>

## Briefing budget

Status <status>: <estimated_injected_bytes> of <max_chars> bytes, full core set needs <min_budget_for_full_core>.
<One line per core page: path, bytes, included | truncated | omitted.>
Plan: <steps with projected bytes, or "no action needed">

## Not done

<Steps skipped or failed, each with the reason: dry run, no LLM provider, tool error, missing permission.>

## Pending approval

1. <operation> — <target> — <reason> — lost: <what> — undo: <how, or "cannot be undone">
2. ...
```

After the report, stop at the approval gate. When there is nothing to approve, say so and end the cycle.
