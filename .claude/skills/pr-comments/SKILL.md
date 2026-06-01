---
name: pr-comments
description: Review and address GitHub Copilot (or any) PR review comments. Auto-detects PR from current branch.
argument-hint: "[pr-number]"
allowed-tools: Read, Grep, Glob, Bash, Edit, Write, Agent
---

Address all open review comments on a GitHub Pull Request.

## Step 1: Identify the PR
If an argument was provided, use PR #$ARGUMENTS.
Otherwise, auto-detect from the current branch:
```
gh pr view --json number,title,url,headRefName
```
If no PR is found, tell the user and stop.

## Step 2: Pull All Open Work

### 2a. Review comments
Fetch all review comments (pending and active):
```
gh api repos/{owner}/{repo}/pulls/{number}/comments --paginate
```
Also fetch review threads to identify which are resolved vs unresolved:
```
gh pr view {number} --json reviewDecision,reviews,comments
```
Filter to only **unresolved** comment threads.

### 2b. Failing CI/CD checks
Run `gh pr checks {number}` to enumerate the status of every check on the PR.
For each failing check, treat it as another item in the same work queue as
the unresolved comments — the goal is one unified pass over every blocker
on the PR, not a per-tool context switch.

To investigate each failing check, prefer tools in this order:
1. **An MCP tool wired for that system** — if the project's MCP config
   exposes a server that matches the failing check (a code-quality scanner,
   coverage tool, security scanner, deploy system, etc.), use it to fetch
   the findings or logs.
2. **The vendor's CLI**, if installed locally.
3. **The vendor's REST API**, when credentials are available in the env
   or `.env`.
4. **`gh run view <run-id> --log-failed`** for GitHub Actions failures.
5. If none of the above are available, surface the failing check to the
   user with its name and URL and ask how to proceed. Do not blindly fix
   what you cannot inspect.

Different projects pin different checks (lint, type, security, coverage,
deploy gates, custom scanners). Discover what's failing on this PR and
match it to whichever tool the project has wired up; do not assume any
particular toolchain.

## Step 3: Analyze and Address Each Item

Apply the `/address-review` policy for every comment AND every failing
check. In short:
- Read the referenced file and line (for comments) or the failure detail
  (for CI checks) for full context before judging.
- Verify the suggestion against actual codebase reality — never trust blindly.
- Push back with technical reasoning when the reviewer or check is wrong, contradicts CLAUDE.md conventions, or violates YAGNI.
- No performative agreement in replies — no "Great catch!", no "You're absolutely right!", no gratitude. State the fix or the pushback.
- Style nits with no substance: just implement, don't argue.
- Questions: prepare a direct answer.
- CI failures that reveal a real bug: fix the bug, not the test (unless the test is asserting the wrong thing).

Make fixes with the Edit tool, one item at a time.

## Step 4: Verify Before Pushing

Apply the `/verify` gate before committing:
- Run the test suite. Read the output. 0 failures.
- Run the linter / type checker if the project has one. 0 errors.
- If a fix was supposed to resolve a specific bug, re-run the reproduction case.

If anything fails, fix it before moving on. Never push a "probably works" fix in response to review feedback — that triggers another review round and erodes trust.

## Step 5: Commit and Push
After all comments are addressed and verification passes:
1. Stage changed files: `git add <specific files>`
2. Commit with a message like: `fix: address PR review comments`
3. Push: `git push`

## Step 6: Reply to Each Comment Thread
For each comment that was addressed:
1. Reply to the comment thread explaining what was done:
   ```
   gh api repos/{owner}/{repo}/pulls/{number}/comments/{comment_id}/replies -f body="..."
   ```
2. **Resolve the thread** if the fix fully addresses it. Use the GraphQL API:
   ```
   gh api graphql -f query='mutation { resolveReviewThread(input: {threadId: "THREAD_NODE_ID"}) { thread { isResolved } } }'
   ```

To get the thread node ID, use:
```
gh api graphql -f query='{ repository(owner: "OWNER", name: "REPO") { pullRequest(number: PR_NUM) { reviewThreads(first: 100) { nodes { id isResolved comments(first: 1) { nodes { body databaseId } } } } } } }'
```

## Step 7: Summary
Report to the user:
- How many comments were addressed
- How many threads were resolved
- Any comments that need human judgment
- Remind them to re-run `/pr-comments` after Copilot's next pass
