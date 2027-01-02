# M2 results

1 attempts on 1 problems.
Each split is reported alone: dev and held-out numbers are never pooled.
Attempts SREGym couldn't finish (a failed deploy, an incomplete run) don't count as M2's failures.

## Dev problems

### Does M2 get it right

| Version | Problems | Attempts | Diagnosis passed (95% CI) | Judge score | D1 | D2 | D3 | Fault fixed (95% CI) | Both |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| ach_rca +sweep +logs +judge-answer · deepseek/deepseek-v4.1-flash-1214 | 1 | 1 | 1/1 (100%) [21%-100%] | 1.00 | 1.00 | 1.00 | 1.00 | 0/1 (0%) [0%-79%] | 0/1 (0%) |

### Anchoring and cost

| Version | Kept first favourite | Locked in on a wrong first favourite | Changed lead after a read against it | Reads on rivals | Reads | Time (median s) | LLM tokens | Two causes named |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| ach_rca +sweep +logs +judge-answer · deepseek/deepseek-v4.1-flash-1214 | 1/1 (100%) | 0/1 (0%) | n/a | 2/3 (67%) | 3.0 | 13.3 | 10034 | 0 |

### Versions compared on the same problems

No two versions were graded on the same problem.
