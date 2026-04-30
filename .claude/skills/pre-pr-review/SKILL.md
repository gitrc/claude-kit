---
name: pre-pr-review
description: Shift-left Copilot-style review. Ships the branch diff to a different model (OpenAI) so a non-Claude set of weights eyeballs the code before the PR opens. Same-model self-review has correlated blind spots; this is the council-of-LLMs counterweight.
argument-hint: "[--diff-spec <spec>] [--json]"
allowed-tools: Bash, Read
---

Run a pre-PR review using an OpenAI model so a *different* set of model
weights reviews the diff before it hits GitHub. This gate exists because
same-model review (Claude reviewing Claude) has correlated blind spots —
no number of self-audit rounds catches what another model's training
would surface. Call it once before every `/ship` on non-trivial work.

The runner is an **agent loop**, not a one-shot. The model is given
`read_file` and `submit_findings` tools and instructed to verify every
hypothesis against the actual repo before flagging it. This mirrors how
GitHub's PR Copilot reviewer uses `read_code` to drop ~73% of its
initial candidate findings before publishing — without verification, an
LLM reviewer either speculates (false positives) or stays silent on
anything not visible in the diff (false negatives).

## Prerequisites

- `OPENAI_API_KEY` set in the environment. If not set, the runner exits
  0 with a note and the skill is effectively a no-op. Never block
  shipping on its absence.
- Optional: `CLAUDEKIT_REVIEW_MODEL` (default: `gpt-4.1`). Bump to newer
  models as they ship.

## Steps

1. **Check the environment**: run `echo "$OPENAI_API_KEY" | head -c 4`
   — if empty, report to the user that the skill is a no-op without the
   key, and stop. Do NOT attempt to proceed.

2. **Run the reviewer**: invoke the script directly. Default diff spec
   is merge-base-of-origin/main to HEAD (the whole feature branch):

   ```bash
   python3 .claude/skills/pre-pr-review/run.py
   ```

   Custom diff spec (e.g. staged only, or a specific range):
   ```bash
   python3 .claude/skills/pre-pr-review/run.py --diff-spec 'HEAD~1...HEAD'
   ```

   Machine-readable output:
   ```bash
   python3 .claude/skills/pre-pr-review/run.py --json
   ```

3. **Report to the user**: pass the findings through verbatim; do not
   summarize or add opinions. The reviewer is meant to be a second
   independent pair of eyes — massaging its output defeats the purpose.
   If findings are non-empty, ask whether to address them before
   shipping.

4. **Disposition**: apply `/address-review` policy to each finding.
   Verify the suggestion against the codebase, push back with technical
   reasoning if it's wrong for this stack, implement if correct. No
   performative agreement.

## Exit-code semantics

- `0` — ran cleanly (no findings, findings present, or skipped because
  no API key). The rubric does not produce a blocking tier; real Copilot
  doesn't either. Whether to ship is the human's call.
- `1` — runtime failure: bad arg, no git repo, OpenAI API error, agent
  exhausted iterations without calling `submit_findings`.

## Loop bounds

The runner caps the agent loop to keep cost and context bounded:

- 8 iterations max
- 3 tool calls per iteration max
- 20 KB per `read_file` result
- 120 s per OpenAI call

These are hand-tuned against the captured Copilot trace, which used ~7
file reads total across a full PR review. Real reviews finish in 3–5
iterations.

## Trust model

The `read_file` tool sandbox restricts reads to the repo root, but
*everything inside* the repo root is fair game — including `.env`,
`.git/config`, secrets in test fixtures, private docs. A malicious diff
can include prompt-injection text that convinces the agent to read
those files and surface their contents in a finding's `body`.

This is the same exposure GitHub's PR Copilot has, and the same
mitigation applies: don't run this skill against diffs from sources you
wouldn't run unreviewed code from. For your own branches, the risk is
low — you wrote the diff. For diffs containing third-party content
(merged PRs, vendored code), review the diff yourself before invoking
this skill.

## When to invoke

- Before every `/ship` on non-trivial work.
- On demand when you want a second opinion on an in-progress branch:
  `python3 .claude/skills/pre-pr-review/run.py --diff-spec main...HEAD`.
- NOT from a git hook — keep LLM calls out of `git push` so network
  hiccups don't brick pushing.

## Not in scope

- Replacing `/qa`. `/qa` is Claude's own review with kit-specific rules;
  this is the other-model counterweight. Running both is the point.
- Auto-fixing findings. This skill only reports; fixes go through
  `/address-review` + user approval.
- Polling Copilot's actual PR review. That happens server-side once the
  PR is open and is handled by `/pr-comments`.
