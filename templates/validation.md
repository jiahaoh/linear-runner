---
kind: validation
author: runner
headline.passed: Checks passed for {issue} ({checks}); the runner is committing and will start the independent review, so no action is needed.
headline.repairing: {failed} of {total} checks failed for {issue}; the runner is starting validation repair {repair} of {max_repairs}, so no action is needed yet.
---
{headline}

**Not applicable**
{empty}

**Failing checks**
{failing}

**Repair**
{repair_note}

Evidence: {evidence}
