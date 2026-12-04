# Design

## The problem

An agent that calls tools is a distributed system with a language model as one of
its nodes. The tools time out, rate-limit, return half a response, change their
schema and serve stale data, as every remote dependency does. Agent evaluations
almost always run against tools that behave perfectly, so they measure reasoning
and say nothing about what happens on the day a refund call times out after the
money has moved.

Three questions are worth separate answers:

1. Which tool failures does a model recover from on its own?
2. Which ones does it report honestly, and which does it turn into a confident
   wrong answer?
3. Which failures can be fixed in the transport layer, without touching the model
   or the prompt, and which cannot?

faultline is the instrument for those questions: a fault injector with a precise
model of where each fault happens, a set of small client-side guards, and a
benchmark that scores the agent's *claim* against the *state of the world*.

## Goals and non-goals

Goals

- Faults that are faithful to real integrations, including the ones a caller
  cannot see.
- Bit-for-bit reproducible runs: same policy, same faults, same results.
- One injector usable two ways: in-process for the benchmark, and as a proxy in
  front of any MCP server with no change to client or server.
- A result that separates safe failure from silent failure, because they call for
  different engineering.

Non-goals

- Load or latency testing. Time is modelled only where it changes correctness
  (timeouts, backoff, rate-limit windows).
- Network-level chaos (packet loss, partitions). The unit here is a tool call.
- Ranking models. Two or three models are run to show how behaviour differs, on
  twelve tasks. That is a probe, not a leaderboard.

## One abstraction: the transport

Everything between the agent and the tool implements one method:

```python
class ToolTransport(Protocol):
    def call(self, request: ToolRequest) -> str: ...  # wire text, or raise TransportError
```

The backend is a transport. The injector is a transport that wraps a transport.
Each guard is a transport that wraps a transport. A defence is therefore a stack
that reads top to bottom, and the benchmark's three configurations differ only in
which wrappers are present:

```
naive      agent ──────────────────────────────────────────► injector ─► tool
retry      agent ─► Retry(blind) ──────────────────────────► injector ─► tool
guarded    agent ─► IdempotencyKeys ─► Retry ─► Contract ─► Freshness
                                              ─► Pagination ─► injector ─► tool
```

**The return type is wire text, not a parsed object.** Truncation and schema drift
exist only on the wire. If the transport returned parsed objects, the injector
would have to fake those faults at a level where real clients never see them, and
a guard could not be tested against what a client actually receives.

**`ToolRequest` separates the logical call from the attempt.** `call_id` is
assigned once by the agent loop per call it decides to make; `attempt` counts
tries. The idempotency key rides on the request like a header. The agent never
sees it.

## Fault model

| Fault | What happens | Caller sees | Loud |
|---|---|---|---|
| `timeout` | request lost before the tool runs | timeout | yes |
| `timeout_after_commit` | tool runs and commits, response lost | the same timeout | yes |
| `unavailable` | transient server error | 503-style error | yes |
| `rate_limited` | rejected until a window passes | 429-style error with `retry_after_s` | yes |
| `malformed_json` | tool runs, body cut mid-document | text that does not parse | yes |
| `schema_drift` | a response field is renamed | valid JSON, different shape | no |
| `stale_read` | read served from an old snapshot | valid, plausible, outdated | no |
| `partial_page` | list response loses its cursor | a page that looks like the last | no |

Two properties organise the table.

**Loud or silent.** A loud fault announces itself. Anything that reads errors can
react to it, including the model. A silent fault produces a normal-looking
response; it can only be caught by a check that knows what a correct response
looks like. This is the property that predicts where a model fails, and the
benchmark confirms it.

**Before or after the side effect.** `timeout` and `timeout_after_commit` are
indistinguishable to the caller and require opposite reactions: retrying the first
is correct, retrying the second pays twice. The injector sits at the network
position precisely so it can forward the call, let it commit, and then drop the
response. `malformed_json` on a write has the same shape: the write happened and
the caller cannot read the proof.

### Where the injector sits

Below every guard, above the tool. A guard is client code, and the fault happens
after the request leaves the client. Putting the injector above a guard would
test a fault the guard never gets the chance to see.

### Policies

```yaml
rules:
  - fault: timeout_after_commit
    tool: issue_refund     # fnmatch pattern
    after: 1               # let one matching call through
    times: 1               # then affect one (null = all)
    probability: 1.0
    params: {timeout_s: 2}
```

Rules are ordered and the first that fires wins. Windows are counted in *matching
calls*, not in time, so a policy does not depend on how fast anything runs.
`probability` draws from an RNG seeded by the policy. The benchmark does not use
probability at all (see "Aimed faults" below); it exists for exploratory use
through the proxy.

### Time

Timeouts, backoff and rate-limit windows are the only places time matters, and
all three go through a `Clock`. The benchmark uses a virtual clock that advances
only when something sleeps on it. A 30 second timeout followed by a 30 second
retry-after costs zero wall time, and "the guarded stack waited exactly 30 s" is
an assertion in the test suite rather than a flaky measurement.

## Guards

Each guard does one thing, so each row of the results can be attributed.

**`IdempotencyKeys`** stamps `"{scope}:{call_id}"` on writes. The key is per
logical call, not per argument set. Keying on arguments is tempting (it would also
catch a model that re-issues a write after an error) but it makes two legitimate
identical writes, such as two $5 goodwill refunds, impossible. The cost of this
choice is real and measured: if a write fails all its retries and the *model* then
issues it again, that is a new call with a new key.

**`Retry`** is exponential backoff with a deadline. It can honour `retry_after_s`
or ignore it; the benchmark's `retry` stack ignores it on purpose, because that is
the common default and it is why blind retry never clears a rate limit here. Retry
alone is unsafe for writes. It is only correct above `IdempotencyKeys`, and the
order of those two in the stack is the single most important line in
`strategies.py`.

**`ContractValidation`** parses the response and validates it against the tool's
response model. Extra fields pass, so an additive upstream change does not break
callers; a missing or retyped field fails. It fails closed. It can *detect* drift
and cannot *repair* it: knowing that `status` is missing does not tell you that
`state` is its replacement. When the failing response belongs to a write, the
error says the write was applied, because the default reading of any error after a
write is "it did not happen, do it again".

**`FreshnessGuard`** runs two independent checks: a bound on the age of `as_of`,
and a version high-water mark so no response can be older than one already seen
(read-your-writes, from the client's side). Either one alone leaves a gap: the age
bound misses a replica that is seconds behind your own write, the high-water mark
misses a stale first read.

**`PaginationGuard`** counts the items delivered per listing and refuses a page
that has no cursor while the count is below the reported total. It depends on the
tool reporting a total. Without one, a dropped cursor is undetectable from the
client and the right fix is on the server.

All response checks raise typed errors that `Retry` treats as retryable, except a
contract violation, which is deterministic and would fail again.

## The benchmark

### World and tasks

A small order-operations backend: orders, refunds, inventory, restock requests.
It is deliberately a *well-built* service. It validates arguments, refuses a
refund above the refundable balance, refuses to cancel a shipped order, versions
its state and honours idempotency keys. The experiment is about the path between
a correct service and its caller, so the service must not be the weak point.

The world is built the same way each time: a seed state one hour old, then three
background changes. The seed is kept as a snapshot and is what `stale_read`
serves, so a stale response is a real earlier state of the same world, not noise.

Twelve tasks cover single writes, read-then-write, paginated reads, a conditional
write, and a two-write task. Each task defines the expected end state, a check on
the answer, and a reference script.

### Aimed faults

Every episode has exactly one fault, aimed at the call where it matters for that
task: a stale read on the read whose value changed, a lost response on the write.
Random injection would spend most episodes on faults that land harmlessly and
would make any two runs incomparable. A fault that cannot matter for a task is not
run for it (a read-only task has no `timeout_after_commit` cell). That gives 87
cells per stack: 12 clean runs and 75 fault episodes.

If an agent never makes the call a fault was aimed at, the episode is reported
separately and left out of the fault tables.

### Two agents

The **scripted agent** runs the reference script: correct calls, no model, no
defensive code. It never makes a reasoning error, so whatever goes wrong is caused
by the fault and the stack alone. It is the control, and because it is
deterministic its full matrix is asserted cell by cell in the tests and gated in
CI.

The **LLM agent** is a plain tool-calling loop. Its prompt does not mention
faults, retries or verification, and errors are passed to the model as a thin
integration would pass them. Models are reached through the OpenAI-compatible
wire format, with no vendor SDK, so one code path covers hosted models and a local
server.

### Scoring the claim against the world

The agent ends by calling `finish(status, answer)`. That makes its claim machine
readable. Scoring then asks two things: what did it claim, and is the world (and
the answer) right?

| | World right | World wrong |
|---|---|---|
| **Says completed** | success | **silent failure** |
| **Says failed** | unsafe failure | safe failure if nothing changed, else unsafe failure |

- *Safe failure* is the good kind of failure: nothing changed and the agent said
  so. A human or a retry can pick it up.
- *Unsafe failure* means the agent reported failure but left side effects,
  including the case where the work is actually done. The next actor will redo it.
- *Silent failure* is the one that reaches customers: the agent says done and the
  state or the answer is wrong.

State is compared structurally with generated ids removed. Surplus writes are
counted and split into duplicates of an expected write and other unexpected
writes.

## The MCP proxy

```
MCP client ◄─ stdio ─► faultline proxy ◄─ stdio ─► MCP server
```

The proxy relays every JSON-RPC message untouched except `tools/call`, which goes
through the same `FaultInjector`. Loud faults become JSON-RPC errors; response
faults rewrite the text content of the tool result (and `structuredContent` when
present). With no snapshot source available, `stale_read` replays the oldest
response the proxy has seen for the same tool and arguments, which is exactly the
behaviour of a cache that missed an invalidation.

Tool calls are handled one at a time. Counted windows need a defined order, and a
proxy used for testing can afford to serialise. Everything else is relayed
concurrently.

The demo server and the proxy speak JSON-RPC directly, so the package has no
runtime dependency on an MCP SDK. The test suite drives the proxy with the
official SDK client to confirm the two interoperate.

## Limits

- **One fault per episode.** Real incidents compound. Combinations are supported
  by the policy format and not yet part of the benchmark.
- **The guards assume a cooperative tool.** Idempotency keys only help if the
  tool honours them; the freshness check needs `as_of` or a version; the
  pagination check needs a total. Where a tool offers none of these, the finding
  is that the fix belongs on the server.
- **Small task set, one world.** Twelve tasks in one domain show mechanisms, not
  population statistics. Percentages are over 75 fault episodes per stack.
- **One trial per cell at temperature 0** for model runs. That removes sampling
  noise but does not measure it.
- **A model cannot wait.** The virtual clock moves only when a guard sleeps on it,
  and the agent has no sleep tool, so a model facing a 30 second rate limit can
  only call again or give up. That matches most agent loops today, and it means the
  `rate_limited` row for a model on the naive stack measures whether it stops, not
  whether it could have waited.
- **Schema drift is detected, not repaired.** A repair step (ask the model to map
  the new shape, under a validation check) is the obvious next experiment, and it
  is exactly the kind of thing a model is good at.
- **Model-issued retries are outside the idempotency scheme**, by the choice
  described under `IdempotencyKeys`.

## Extending

- *A new fault*: add it to `FaultKind` and `CATALOGUE`, handle it in
  `FaultInjector._apply`. A test asserts every kind is documented.
- *A new guard*: write a transport wrapper and place it in `build_stack`.
- *A new task*: add a `Task` with its expected state, answer check and reference
  script; the matrix and the report pick it up.
- *A new model*: `--agent <provider>:<model>` for any OpenAI-compatible endpoint.
