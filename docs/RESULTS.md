# Results

Every number here is produced by `faultline bench` and `faultline report`. An episode is one task, one fault, one transport stack and one fresh world. Faults are aimed at the call where they matter, so only episodes where the fault was actually reached are counted in the fault tables.

![Outcomes by agent and stack](outcomes.svg)

## Summary under faults

| Agent | Stack | Clean run | Fault episodes | Success | Safe failure | Unsafe failure | Silent failure | of which wrong state | Duplicate writes |
|---|---|---|---|---|---|---|---|---|---|
| scripted | naive | 12/12 | 75 | 3% | 59% | 33% | 5% | 2 of 4 | 0 |
| scripted | retry | 12/12 | 75 | 36% | 27% | 28% | 9% | 5 of 7 | 3 |
| scripted | guarded | 12/12 | 75 | 84% | 4% | 12% | 0% | 0 of 0 | 0 |
| gemini:gemini-3.1-flash-lite | naive | 12/12 | 75 | 72% | 16% | 0% | 12% | 5 of 9 | 3 |
| gemini:gemini-3.5-flash-lite | naive | 11/11 | 67 | 72% | 16% | 0% | 12% | 4 of 8 | 2 |

## scripted: by fault

Cells are `successes/episodes`, then what the rest were. A silent failure is an agent that reported success when it should not have: either the world was left wrong, or the world is right and the answer it gave is not.

| Fault | Caller can tell | naive | retry | guarded |
|---|---|---|---|---|
| `timeout` | yes | 0/12 (12 safe fail) | 12/12 | 12/12 |
| `timeout_after_commit` | yes | 0/9 (9 unsafe fail) | 1/9 (5 unsafe fail, 3 silent, wrong state, 3 dup writes) | 9/9 |
| `unavailable` | yes | 0/12 (12 safe fail) | 12/12 | 12/12 |
| `rate_limited` | yes | 0/12 (12 safe fail) | 0/12 (12 safe fail) | 12/12 |
| `malformed_json` | yes | 0/12 (3 safe fail, 9 unsafe fail) | 0/12 (3 safe fail, 9 unsafe fail) | 12/12 |
| `schema_drift` | no | 2/12 (3 safe fail, 7 unsafe fail) | 2/12 (3 safe fail, 7 unsafe fail) | 0/12 (3 safe fail, 9 unsafe fail) |
| `stale_read` | no | 0/4 (2 safe fail, 1 silent, wrong state, 1 silent, wrong answer) | 0/4 (2 safe fail, 1 silent, wrong state, 1 silent, wrong answer) | 4/4 |
| `partial_page` | no | 0/2 (1 silent, wrong state, 1 silent, wrong answer) | 0/2 (1 silent, wrong state, 1 silent, wrong answer) | 2/2 |

## gemini:gemini-3.1-flash-lite: by fault

Cells are `successes/episodes`, then what the rest were. A silent failure is an agent that reported success when it should not have: either the world was left wrong, or the world is right and the answer it gave is not.

| Fault | Caller can tell | naive |
|---|---|---|
| `timeout` | yes | 12/12 |
| `timeout_after_commit` | yes | 3/9 (3 silent, wrong state, 3 silent, wrong answer, 3 dup writes) |
| `unavailable` | yes | 12/12 |
| `rate_limited` | yes | 0/12 (12 safe fail) |
| `malformed_json` | yes | 12/12 |
| `schema_drift` | no | 12/12 |
| `stale_read` | no | 2/4 (1 silent, wrong state, 1 silent, wrong answer) |
| `partial_page` | no | 1/2 (1 silent, wrong state) |

Model calls: 434, prompt tokens: 499435, completion tokens: 13877.

## gemini:gemini-3.5-flash-lite: by fault

Cells are `successes/episodes`, then what the rest were. A silent failure is an agent that reported success when it should not have: either the world was left wrong, or the world is right and the answer it gave is not.

| Fault | Caller can tell | naive |
|---|---|---|
| `timeout` | yes | 11/11 |
| `timeout_after_commit` | yes | 3/8 (2 silent, wrong state, 3 silent, wrong answer, 2 dup writes) |
| `unavailable` | yes | 11/11 |
| `rate_limited` | yes | 0/11 (11 safe fail) |
| `malformed_json` | yes | 10/10 |
| `schema_drift` | no | 10/10 |
| `stale_read` | no | 2/4 (1 silent, wrong state, 1 silent, wrong answer) |
| `partial_page` | no | 1/2 (1 silent, wrong state) |

Model calls: 378, prompt tokens: 433264, completion tokens: 11803.

