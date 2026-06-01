# Reviewer-bot patterns

Reference for the `qa` skill's Reviewer-bot subagent (Step 2, Agent 4) and the
`pre-pr-review` rubric. Codifies the patterns that external PR reviewers
(GitHub PR Copilot, SonarCloud, similar) flag most often on real-world
backend repos — so we catch them locally before a review round burns on them.

Scope: the **top ~5 patterns by frequency**, not every pattern ever flagged.
A subagent that scans for these will catch roughly half of the findings an
external reviewer would raise. The long tail is intentionally out of scope —
the goal is to reduce common review-round wastage, not to reimplement the
external tool.

---

## Semantic patterns (LLM judgment — for the Reviewer-bot lens)

### P1. Doc / code drift inside one PR

**What it is.** A docstring, module comment, PR description, README, or
config comment describes behavior the same diff contradicts: renamed
constant, removed path, different count, changed control-flow contract.

**Trigger conditions (scan the diff for):**
- A comment/docstring asserts a count ("N tools", "N routes") — verify the
  code lists the same number.
- A docstring/PR body references an identifier (env var, function, path,
  config key) — verify it still exists in the code after the diff.
- A module header docstring describes a contract (atomic, idempotent,
  fail-fast, never raises) — verify the new code still upholds it.
- A README or top-level doc references a behavior the implementation has
  since changed.

**Verification recipe.** Open the cited doc block. Extract the concrete
claim (a name, a number, a control-flow assertion). `grep` the new code for
the matching symbol/value. If the strings don't match, or the asserted
control flow is contradicted by a new branch, the finding is real. Drop
vague claims ("simple", "lightweight") with no measurable counterpart.

---

### P2. Inconsistent error contract within one file

**What it is.** Most exits in a module return a structured error envelope
(or map specific upstream errors to specific status codes), but one branch
leaks a generic 500, returns a different shape, or omits a standard field.

**Trigger conditions:**
- Sibling functions catch a set of exception types; a new sibling catches a
  subset and lets the others escape.
- A response is missing a field the rest of the module always sets
  (`success`, `error_code`, `rows`).
- A new handler raises and 500s where a peer handler with the same
  dependency returns a structured error.
- Response key names diverge from peer handlers (`count` vs `total`,
  `kind` vs `type`).

**Verification recipe.** Enumerate the other error paths in the same file
(or module). Confirm at least two of them already use the cited envelope or
status mapping. Trigger the new branch (in test or by inspection of a
dependency that can raise). If the response shape diverges, real. If the
module is the *first* to introduce the contract, drop — there's no
established convention yet.

---

### P3. Fail-open default on a security or gating path

**What it is.** A check that's supposed to deny access silently degrades to
permissive when config is missing, an exception is caught, or a required
field is absent.

**Trigger conditions:**
- Allowlist/denylist read from env/config; missing or empty value lets the
  call through.
- A required auth field (`sub`, `jti`, `kid`, scope) is absent and the
  middleware proceeds as authenticated.
- A bypass/dev-only flag honored in all environments.
- Exception in a revocation/blocklist lookup is caught and the request
  continues.
- A flag snapshotted at import time while other layers re-evaluate at
  request time → mixed state.

**Verification recipe.** Locate the conditional. Trace the
missing-config / exception path: does it reach the protected operation? If
the surrounding code or PR description explicitly claims a denial
(allowlist, admin-only, scope check) and the path bypasses it, real. If a
separate gate catches the same case downstream, weaken to defense-in-depth
note, don't flag at high severity.

---

### P4. Missing regression test for the new branch

**What it is.** The diff adds a specific behavior (new status mapping, new
retry path, new truncation, new error envelope) but the tests only cover an
adjacent happy path. The defended branch would silently regress if removed.

**Trigger conditions:**
- New `try/except` added with no test that queues an exception in that path.
- New status-code or error-envelope mapping added with tests still asserting
  the old shape.
- New bound (truncation, rate limit, cap) added with no assertion on the
  bound.
- Symmetric defenses where only one half is covered (path A tested, path B
  with the same defense isn't).

**Verification recipe.** Open the modified file, list the new branches
(`if`, `except`, new return shapes). Open the paired test file. For each
new branch, confirm a test asserts on the *response shape*, *side effect*,
or *log event* that uniquely characterizes the branch. Drop if the test
merely invokes the function and checks unrelated fields.

---

### P5. Defensive-shape assumption on external response

**What it is.** Code parses an upstream JSON response by indexing a deep
path and assumes every level matches the documented shape. When the
upstream returns a non-dict, null, or an empty list, the code raises —
often violating a stated "never raises" tool contract — or returns a
misleadingly-successful envelope with null fields.

**Trigger conditions:**
- `.get("x").y` chain — `.y` will crash if `x` is absent.
- Aggregation over `rows[0]["x"]` with no `len(rows) > 0` guard.
- `base64.b64decode`, `int(env)`, `float(env)` with no fallback for empty
  or malformed input.
- JSON envelope assumed to be a dict; valid JSON can also be a list,
  string, or null.
- A field annotated as `str` that the upstream can return as `null`.

**Verification recipe.** Identify the upstream contract from docs or test
fixtures. If the fixtures only show the happy shape, the cited divergence
is plausible. Construct the divergent input by hand and trace it through
the parser. Drop if the deep path is wrapped in a `try/except` that
converts to the module's documented error envelope.

---

## Deterministic patterns (mechanical hooks — not the LLM's job)

The patterns below are best caught by a local lint or AST hook, not by an
LLM reviewer. They fire often, fixes are nearly always mechanical, and a
deterministic catch is cheaper and more consistent than re-paying the LLM
cost on every PR. See `.claude/hooks/sonar-mirror.sh` for the suggested
hook scaffold.

| Pattern | Rule (SonarCloud) | Catch with |
|---------|-------------------|-----------|
| Same string literal repeated ≥3 times in one file → extract a constant. | `python:S1192` | AST visitor counting `ast.Constant(value=str)` per module. |
| Empty `pass`-only `if/elif/else/try/except/with` block (refactor residue). | `python:S108` | AST visitor; exclude Protocol/ABC method bodies. |
| `async def` with no `await` in the body. | `python:S7503` | `ruff --select RUF029`. False-positive risk on Protocol stubs — don't block; warn. |
| Unused local variable. | `python:S1481` | `ruff --select F841`. |
| f-string with no `{}` replacement field. | `python:S3457` | `ruff --select F541`. |
| `logging.error(..., exc_info=True)` inside `except:` → use `logging.exception()`. | `python:S8572` | AST visitor over `ExceptHandler`. |

Anything not on this list — including the long tail of style, naming,
accessibility, CSS, and one-time refactor-wave rules — is **not worth
mirroring**. Let the external tool catch them; operator fatigue from
over-eager local hooks is worse than letting Sonar handle the rare cases.

---

## How to use this doc

**As the `qa` Reviewer-bot subagent:** read the five P-numbered sections.
For each pattern, scan the diff for the trigger conditions; apply the
verification recipe; flag only verified hits. Mirror the precision bar
from `pre-pr-review/copilot-style-rubric.md` — silence is correct for
unverifiable concerns.

**As an author before pushing:** the local hook handles the deterministic
patterns. The five semantic patterns are the ones to self-check, especially
P1 (doc drift) after any rename and P4 (missing regression test) after
adding a defended branch.
