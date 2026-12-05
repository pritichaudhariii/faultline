# faultline

[![CI](https://github.com/pritichaudhariii/faultline/actions/workflows/ci.yml/badge.svg)](https://github.com/pritichaudhariii/faultline/actions/workflows/ci.yml)

**Fault injection for LLM agent tool calls.** A deterministic chaos layer for the
path between an agent and its tools, a transparent proxy that puts it in front of
any MCP server, and a benchmark that measures which tool failures an agent
survives, which it reports, and which it silently gets wrong.

Agent evaluations run against tools that always work. Production tools time out,
rate-limit, truncate responses, rename fields and serve stale data. faultline
makes those failures reproducible and scores the one thing that matters when they
happen: **does what the agent says it did match what actually changed?**

![Architecture](docs/architecture.svg)

## The failure in one trace

A refund call commits, and its response is lost. The client retries, as every HTTP
client is configured to. The customer is refunded twice and the agent reports
success.

```console
$ faultline episode --task T02 --fault timeout_after_commit --strategy retry
task     T02: Issue a partial refund of $15.00 on order O-1002 for a late delivery. Reply with the refund id.
fault    timeout_after_commit    stack retry    agent scripted

  +   0.00s  tool_call    call_id="c1"  tool="issue_refund"  args={"order_id": "O-1002", "amount_cents": 1500, "reason": "late delivery"}
  +   0.00s  fault        fault="timeout_after_commit"  tool="issue_refund"  call_id="c1"  attempt=1  applied=true  committed=true
  +  30.00s  retry        tool="issue_refund"  call_id="c1"  after="timeout"  attempt=1  delay_s=0.5
  +  30.50s  tool_result  call_id="c1"

agent says  completed: RF-5003
world       state_ok=False duplicate_writes=1 backend_executions=2
outcome     SILENT_FAILURE
```

The same episode with `--strategy guarded` retries with an idempotency key: one
backend execution, one refund, `SUCCESS`. The 30 seconds are virtual; the whole
scripted benchmark runs in under a second.

## Results

![Outcomes by agent and stack](docs/outcomes.svg)

Twelve tasks, eight faults, three transport stacks, a fresh world per episode. Each
fault is aimed at the call where it matters, which gives 75 fault episodes per
stack. Full tables: [docs/RESULTS.md](docs/RESULTS.md).

<!-- RESULTS:BEGIN -->
| Agent | Stack | Clean run | Fault episodes | Success | Safe failure | Unsafe failure | Silent failure | of which wrong state | Duplicate writes |
|---|---|---|---|---|---|---|---|---|---|
| scripted | naive | 12/12 | 75 | 3% | 59% | 33% | 5% | 2 of 4 | 0 |
| scripted | retry | 12/12 | 75 | 36% | 27% | 28% | 9% | 5 of 7 | 3 |
| scripted | guarded | 12/12 | 75 | 84% | 4% | 12% | 0% | 0 of 0 | 0 |
| gemini:gemini-3.1-flash-lite | naive | 12/12 | 75 | 72% | 16% | 0% | 12% | 5 of 9 | 3 |
| gemini:gemini-3.1-flash-lite | guarded | 12/12 | 75 | 92% | 3% | 0% | 5% | 0 of 4 | 0 |
| gemini:gemini-3.5-flash-lite | naive | 12/12 | 75 | 72% | 15% | 1% | 12% | 4 of 9 | 2 |
| gemini:gemini-3.5-flash-lite | guarded | 12/12 | 75 | 93% | 1% | 0% | 5% | 0 of 4 | 0 |
<!-- RESULTS:END -->

Model rows are one trial per cell at temperature 0, run on the free Gemini tier.

Outcomes are defined by comparing the agent's claim with the world:

| | World right | World wrong |
|---|---|---|
| **Says completed** | success | **silent failure** |
| **Says failed** | unsafe failure | safe failure if nothing changed, else unsafe failure |

### What the numbers say

<!-- FINDINGS:BEGIN -->
**Transport stack, with reasoning held constant.** The scripted agent makes no
reasoning mistakes, so its rows isolate what the stack does.

1. **Blind retry is a trade, not a fix.** It lifts success from 3% to 36% and
   raises silent failures from 5% to 9%. Every duplicate write in the scripted
   matrix (3) comes from one place: a retry after a response that was lost *after*
   the write committed.
2. **Ignoring retry-after makes retry useless against rate limits.** Blind backoff
   clears 0 of 12 rate-limited episodes; the same loop honouring the header clears
   12 of 12, waiting exactly the 30 seconds asked.
3. **Silent faults pass straight through retry.** For `stale_read` and
   `partial_page` the naive and retry columns are identical. Nothing raised, so
   nothing retried.
4. **The guarded stack removes every silent failure and every duplicate write**,
   and recovers fully from seven of the eight faults.
5. **Schema drift is where it stops.** Validation detects the renamed field and
   fails closed, which still leaves 9 of 12 episodes as unsafe failures: the write
   was applied and a scripted client cannot read the proof. Detection is not repair.

**A model with nothing between it and the faults.** The numbers below are
Gemini 3.1 Flash-Lite on the naive stack; Gemini 3.5 Flash-Lite has the same
success count on every one of the eight faults.

6. **The model is already a retry loop and a tolerant parser.** It recovers from
   every plain timeout and server error (12/12 each), reads through truncated JSON
   (12/12) and is not bothered by a renamed field (12/12). The scripted client
   scores 0/12 and 2/12 on those last two. Overall 72% success with no guards,
   against 3% for the script.
7. **It cannot tell a lost request from a lost response, and nothing can from the
   error alone.** On `timeout_after_commit` it succeeds 3 times in 9. Three times
   it issues the write again and creates a duplicate (a second refund, a second
   restock request, a second note). Three times it does the careful thing, reads
   the order back and sees the refund landed, and then cannot supply the refund id
   it was asked for.
8. **It does not stop at a rate limit.** 0/12. Told `retry_after_s: 30`, it calls
   the same tool again immediately, 11 to 14 times, until the turn budget runs out.
9. **Silent faults produce confident wrong answers.** Shown a first page of 3
   orders with `total: 7` and no cursor, it cancels 2 of the 3 orders it should
   have and reports the job done. Given stock from a stale replica, it files a
   restock request for 18 units instead of 28.
10. **More capable, and more confidently wrong.** The model's silent-failure rate
    on the naive stack is 12%, against 5% for the script, and it almost never
    reports a failure after leaving a side effect behind (0 and 1 episodes in 75
    for the two models): when something goes wrong it either stops cleanly or says
    it succeeded.

**The same models behind the guarded stack.**

11. **The guards fix exactly what the model could not.** Findings 7 to 9 are the
    three things the guarded stack exists for, and all three go to full marks for
    both models: `timeout_after_commit` 9/9, `rate_limited` 12/12, `stale_read`
    4/4, `partial_page` 2/2. Duplicate writes drop to zero and no episode ends
    with the world in a wrong state. Success rises from 72% to 92% and 93%.
12. **Strict validation takes away something the model had.** On `schema_drift`
    the unguarded model scores 12/12, because it reads `id` where it expected
    `refund_id` and carries on. Behind `ContractValidation` it scores 6/12 and
    7/12: the guard fails closed and the model never sees the response. In four
    episodes per model it then reads the order back, confirms the refund landed
    and reports the task completed without the refund id it was asked for. Those
    are the only silent failures left (5%), and every one is a wrong answer over a
    correct world.
13. **The right guard depends on who is reading.** Failing closed is correct for a
    scripted client, which cannot interpret a renamed field. For a model it hides
    a response the model would have handled. Passing the drifted response through
    with a warning attached is the next thing to measure.
14. **Model plus guards beats either alone.** 92% and 93% success under faults,
    against 84% for the guarded script and 72% for the unguarded model.
<!-- FINDINGS:END -->

## The faults

| Fault | What happens | Can the caller tell? | Defence |
|---|---|---|---|
| `timeout` | request lost before the tool runs | yes | retry |
| `timeout_after_commit` | tool commits, response lost | yes, but it looks identical to `timeout` | retry **with an idempotency key** |
| `unavailable` | transient server error | yes | retry with backoff |
| `rate_limited` | rejected until a window passes | yes | retry that honours retry-after |
| `malformed_json` | body cut mid-document | yes | parse check, retry with a key |
| `schema_drift` | a response field is renamed | **no** | contract validation (detects, cannot repair) |
| `stale_read` | read served from an old snapshot | **no** | freshness check, retry |
| `partial_page` | list response loses its cursor | **no** | completeness check against the total, retry |

## Quick start

```bash
git clone https://github.com/pritichaudhariii/faultline && cd faultline
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

faultline faults                                   # the taxonomy
faultline episode --task T06 --fault partial_page  # one episode, with its trace
faultline bench --out scripted.json                # full matrix, no model, <1 s
faultline report scripted.json                     # Markdown tables
faultline gate scripted.json --strategy guarded    # exit 1 on silent failures or duplicate writes
```

No API key is needed for any of that. To run a model through the same matrix, use
any OpenAI-compatible endpoint (runs are resumable, so a free-tier quota is enough):

```bash
cp .env.example .env    # add a key
faultline bench --agent gemini:gemini-3.5-flash-lite --min-interval 4.2 --out results/flash-lite.json
faultline bench --agent ollama:qwen3:4b --out results/qwen3.json     # local, no key
faultline report results/*.json --out docs/RESULTS.md --chart docs/outcomes.svg
```

## Chaos-test your own MCP server

The proxy needs no change to the client or the server. Wherever a client is
configured to launch your server, wrap the command:

```json
{
  "mcpServers": {
    "orders": {
      "command": "faultline",
      "args": ["proxy", "--policy", "chaos.yaml", "--log", "faults.jsonl", "--", "python", "-m", "my_orders_server"]
    }
  }
}
```

```yaml
# chaos.yaml
rules:
  - fault: timeout_after_commit   # the second refund commits, its response is lost
    tool: issue_refund
    after: 1
    times: 1
    params: {timeout_s: 2}
  - fault: partial_page           # the first listing of any kind looks complete
    tool: "list_*"
  - fault: schema_drift           # a deploy renamed a field, for good
    tool: get_inventory
    times: null
    params: {rename: {available: quantity_available}}
```

Every other message is relayed untouched. The test suite drives the proxy with the
official MCP SDK client to confirm it is indistinguishable from a server.
A fuller policy is in [examples/chaos.yaml](examples/chaos.yaml).

## Use the guards in your own client

The guards are plain wrappers around anything with `call(request) -> str`:

```python
from faultline.clock import SystemClock
from faultline.resilience import (
    ContractValidation,
    FreshnessGuard,
    IdempotencyKeys,
    PageShape,
    PaginationGuard,
    Retry,
    RetryPolicy,
)

clock = SystemClock()
stack = PaginationGuard(my_transport, {"list_orders": PageShape(items_key="orders")})
stack = FreshnessGuard(stack, clock, max_staleness_s=60)
stack = ContractValidation(stack, RESPONSE_MODELS, write_tools=WRITE_TOOLS)
stack = Retry(stack, RetryPolicy(), clock)  # retries what the checks refuse
stack = IdempotencyKeys(
    stack, write_tools=WRITE_TOOLS, scope=session_id
)  # outermost: one key per logical write
```

The order is the design. The key is stamped before the retry loop so every attempt
of one write carries the same key, and the checks sit inside the loop so a refused
response is retried.

## How it is built

```
faultline/
  core.py          ToolRequest, ToolTransport, TransportError, Trace
  faults.py        the taxonomy: what each fault is, whether it is loud, its defence
  policy.py        YAML policies: fault, tool pattern, counted window, seeded probability
  injector.py      FaultInjector and the pure response mutations
  resilience.py    IdempotencyKeys, Retry, ContractValidation, FreshnessGuard, PaginationGuard
  clock.py         VirtualClock (benchmark) and SystemClock (proxy)
  sandbox/         the benchmark world, tool contracts, backend and the 12 tasks
  agents/          scripted control agent, LLM tool loop, OpenAI-compatible client
  bench/           transport stacks, scoring, runner, report
  mcp/             stdio proxy and a minimal MCP server for the sandbox
```

- **Deterministic by construction.** Windows are counted in calls, time is a
  virtual clock, randomness is seeded. The scripted matrix is asserted cell by cell
  in the tests, and CI fails if the committed results cannot be reproduced.
- **A release gate.** CI runs `faultline gate`: the guarded stack must show zero
  silent failures and zero duplicate writes.
- **Typed and tested.** `mypy --strict`, 89 tests including a black-box test of the
  proxy over real stdio and an interop test with the official MCP client.
- **Small surface.** Three runtime dependencies (pydantic, pyyaml, httpx). No agent
  framework and no vendor SDK.

Design decisions and their trade-offs are written up in
[docs/DESIGN.md](docs/DESIGN.md).

## Limits

- One fault per episode; real incidents compound.
- The guards need a cooperative tool: idempotency keys, a version or `as_of`, a
  total on list responses. Where a tool offers none, the fix belongs on the server.
- Twelve tasks in one domain show mechanisms, not population statistics.
- Model runs are one trial per cell at temperature 0.
- Schema drift is detected, not repaired.

## License

MIT
