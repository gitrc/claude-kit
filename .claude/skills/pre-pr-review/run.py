#!/usr/bin/env python3
"""
pre-pr-review runner: runs an agentic code review using an OpenAI model
(default gpt-4.1, overridable via $CLAUDEKIT_REVIEW_MODEL).

Why an agent and not a one-shot? Captured traces of GitHub's PR Copilot
reviewer show it generating ~15 candidate findings on a real PR and
dropping ~73% after verifying them with `read_code`. A one-shot can't
verify, so it either speculates (false positives) or stays silent on
anything not visible in the diff (false negatives). This loop gives the
model a `read_file` tool plus a terminal `submit_findings` tool so it
can match that workflow.

Why OpenAI and not Claude? Same-model review has correlated blind spots.
claude-kit already runs Claude-side review via /qa. This gate exists so
a *different model's weights* see the diff before the PR is opened.

Design constraints:
- No external pip deps. urllib + json + subprocess only. claude-kit's
  inject.sh stays light.
- Graceful skip when $OPENAI_API_KEY is unset — exit 0, /ship is not
  blocked by an optional review channel being off.
- Strict file-read sandbox: read_file resolves the path and rejects
  anything escaping the repo root. No shell, no writes, no network
  beyond the OpenAI call.

Exit codes:
  0 — review ran (clean or with findings; the rubric does not have a
      blocking tier — real Copilot doesn't either)
  1 — config error or API failure
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
RUBRIC_PATH = SCRIPT_DIR / "copilot-style-rubric.md"

DEFAULT_MODEL = os.environ.get("CLAUDEKIT_REVIEW_MODEL", "gpt-4.1")
API_URL = "https://api.openai.com/v1/chat/completions"

# Diff size cap. Above this we truncate; the agent can still read whole
# files via read_file, so a truncated diff just narrows the initial scope.
MAX_DIFF_CHARS = 160_000

# Per-call read_file output cap. ~5k tokens; large enough for typical
# source files, small enough that 8 iterations × 3 calls × 20KB stays
# inside a 128k context with headroom.
MAX_FILE_READ_BYTES = 20_000

# Loop bounds. The captured Copilot trace used ~7 reads total across the
# whole review; these limits leave plenty of room without runaway cost.
MAX_ITERATIONS = 8
MAX_TOOL_CALLS_PER_TURN = 3
OPENAI_TIMEOUT_SECONDS = 120


def run_cmd(cmd: list[str], cwd: Path | None = None) -> str:
    """Run a subprocess, return stdout. Raise with stderr on failure."""
    result = subprocess.run(
        cmd, cwd=cwd, check=False, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed: {result.stderr.strip()}")
    return result.stdout


def resolve_diff_spec(custom: str | None, repo_root: Path) -> str:
    if custom:
        return custom
    for base in ("origin/main", "origin/master", "main", "master"):
        try:
            mb = run_cmd(["git", "merge-base", "HEAD", base], cwd=repo_root).strip()
            if mb:
                return f"{mb}...HEAD"
        except RuntimeError:
            continue
    return "HEAD~1...HEAD"


def fetch_diff(spec: str, repo_root: Path) -> str:
    try:
        return run_cmd(["git", "diff", "--unified=20", spec], cwd=repo_root)
    except RuntimeError as e:
        raise SystemExit(f"error: could not compute diff ({spec}): {e}")


def load_rubric() -> str:
    if not RUBRIC_PATH.exists():
        raise SystemExit(f"error: rubric missing at {RUBRIC_PATH}")
    return RUBRIC_PATH.read_text(encoding="utf-8")


def define_tools() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": (
                    "Read a file from the repo to verify a hypothesis "
                    "before flagging an issue. Use aggressively — "
                    "speculation is worse than silence. Returns the full "
                    "file by default, or a specific line range if you "
                    "pass start_line/end_line. Output is capped; for "
                    "large files, request a narrow line range."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path relative to repo root.",
                        },
                        "start_line": {
                            "type": "integer",
                            "description": "Optional 1-indexed start line.",
                        },
                        "end_line": {
                            "type": "integer",
                            "description": "Optional 1-indexed end line (inclusive).",
                        },
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "submit_findings",
                "description": (
                    "Emit the final review. Call exactly once when you "
                    "are done verifying. After this is called your review "
                    "is complete. Pass an empty findings array if the "
                    "diff is clean — silence is the correct output for a "
                    "clean PR."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "summary": {
                            "type": "string",
                            "description": "One-sentence overall judgment of the diff.",
                        },
                        "findings": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "path": {
                                        "type": "string",
                                        "description": "File path relative to repo root.",
                                    },
                                    "line": {
                                        "type": "integer",
                                        "description": "Line number in the new file.",
                                    },
                                    "body": {
                                        "type": "string",
                                        "description": (
                                            "Comment text: observation → "
                                            "impact (if non-obvious) → fix. "
                                            "1–3 sentences."
                                        ),
                                    },
                                    "suggestion": {
                                        "type": ["string", "null"],
                                        "description": (
                                            "Optional replacement code for a "
                                            "GitHub ```suggestion block. "
                                            "Just the code body, no fences. "
                                            "Use only when the fix is a "
                                            "clean line replacement."
                                        ),
                                    },
                                },
                                "required": ["path", "line", "body"],
                            },
                        },
                    },
                    "required": ["summary", "findings"],
                },
            },
        },
    ]


def safe_read_file(
    repo_root: Path,
    path: str,
    start: int | None,
    end: int | None,
) -> str:
    """Read a file, restricted to within repo_root."""
    if not path or path.startswith("/"):
        return f"error: path must be repo-relative, got '{path}'"

    repo_root_resolved = repo_root.resolve()
    try:
        target = (repo_root_resolved / path).resolve()
    except (OSError, RuntimeError) as e:
        return f"error: could not resolve '{path}': {e}"

    try:
        target.relative_to(repo_root_resolved)
    except ValueError:
        return f"error: path '{path}' escapes repo root"

    if not target.exists():
        return f"error: file '{path}' does not exist"
    if not target.is_file():
        return f"error: '{path}' is not a regular file"

    try:
        content = target.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"error: could not read '{path}': {e}"

    if start is not None and not isinstance(start, int):
        return f"error: start_line must be an integer, got {type(start).__name__}"
    if end is not None and not isinstance(end, int):
        return f"error: end_line must be an integer, got {type(end).__name__}"

    lines = content.splitlines()
    total_lines = len(lines)

    if start is not None or end is not None:
        s = max(1, start) if start is not None else 1
        e = min(total_lines, end) if end is not None else total_lines
        if s > e:
            return f"error: start_line ({s}) > end_line ({e})"
        sliced = lines[s - 1:e]
        result = "\n".join(sliced)
        header = f"# {path} (lines {s}-{e} of {total_lines})\n"
    else:
        result = "\n".join(lines)
        header = f"# {path} ({total_lines} lines)\n"

    if len(result) > MAX_FILE_READ_BYTES:
        result = (
            result[:MAX_FILE_READ_BYTES]
            + f"\n\n[...truncated at {MAX_FILE_READ_BYTES} bytes; "
              f"request a narrower line range for more]"
        )

    return header + result


def execute_tool(name: str, args: dict, repo_root: Path) -> str:
    if name == "read_file":
        path = args.get("path")
        if not isinstance(path, str):
            return "error: 'path' is required and must be a string"
        return safe_read_file(
            repo_root,
            path,
            args.get("start_line"),
            args.get("end_line"),
        )
    return f"error: unknown tool '{name}'"


def call_openai(messages: list[dict], model: str, api_key: str, tools: list[dict]) -> dict:
    body = {
        "model": model,
        "temperature": 0.2,
        "messages": messages,
        "tools": tools,
    }
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        API_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=OPENAI_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise SystemExit(f"OpenAI API error {e.code}: {detail}")
    except urllib.error.URLError as e:
        raise SystemExit(f"OpenAI API unreachable: {e.reason}")


def agent_loop(
    diff: str,
    rubric: str,
    model: str,
    api_key: str,
    repo_root: Path,
) -> dict:
    """Run the review agent loop. Returns the parsed submit_findings args."""
    messages: list[dict] = [
        {"role": "system", "content": rubric},
        {
            "role": "user",
            "content": (
                "Review the following unified diff. Use `read_file` to "
                "verify any hypothesis before flagging it. Call "
                "`submit_findings` exactly once when you are done.\n\n"
                "```diff\n" + diff + "\n```"
            ),
        },
    ]
    tools = define_tools()

    for iteration in range(MAX_ITERATIONS):
        resp = call_openai(messages, model, api_key, tools)
        try:
            msg = resp["choices"][0]["message"]
        except (KeyError, IndexError):
            raise SystemExit(
                f"unexpected OpenAI response shape: {json.dumps(resp)[:500]}"
            )

        tool_calls = (msg.get("tool_calls") or [])[:MAX_TOOL_CALLS_PER_TURN]

        assistant_entry: dict = {"role": "assistant"}
        if msg.get("content") is not None:
            assistant_entry["content"] = msg["content"]
        if tool_calls:
            assistant_entry["tool_calls"] = tool_calls
        messages.append(assistant_entry)

        if not tool_calls:
            raise SystemExit(
                "pre-pr-review: model returned content without calling "
                "submit_findings. Raw content:\n"
                + (msg.get("content") or "<empty>")
            )

        for tc in tool_calls:
            tool_name = tc["function"]["name"]
            tool_call_id = tc["id"]
            try:
                tool_args = json.loads(tc["function"]["arguments"])
            except json.JSONDecodeError as e:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": f"error: invalid JSON arguments: {e}",
                })
                continue

            if tool_name == "submit_findings":
                return tool_args

            result = execute_tool(tool_name, tool_args, repo_root)
            messages.append({
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": result,
            })

    raise SystemExit(
        f"pre-pr-review: agent did not call submit_findings within "
        f"{MAX_ITERATIONS} iterations."
    )


def render(findings_obj: dict, model: str) -> int:
    print(f"=== pre-pr-review ({model}) ===")
    summary = (findings_obj.get("summary") or "").strip()
    if summary:
        print(f"Summary: {summary}")

    findings = findings_obj.get("findings") or []
    if not isinstance(findings, list):
        findings = []
    if not findings:
        print("No findings.")
        return 0

    print(f"Findings: {len(findings)}\n")
    findings.sort(key=lambda f: (f.get("path", ""), f.get("line", 0)))
    for f in findings:
        path = f.get("path", "?")
        line = f.get("line", "?")
        body = (f.get("body") or "").strip()
        suggestion = (f.get("suggestion") or "")
        if isinstance(suggestion, str):
            suggestion = suggestion.strip()
        else:
            suggestion = ""
        print(f"--- {path}:{line} ---")
        print(body)
        if suggestion:
            print()
            print("```suggestion")
            print(suggestion)
            print("```")
        print()

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="OpenAI-backed pre-PR code review agent.",
    )
    parser.add_argument(
        "--diff-spec", default=None,
        help="git diff spec, e.g. 'origin/main...HEAD'. Default: merge-base with origin/main.",
    )
    parser.add_argument(
        "--model", default=DEFAULT_MODEL,
        help=f"OpenAI model id (default: {DEFAULT_MODEL} via $CLAUDEKIT_REVIEW_MODEL).",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Emit raw JSON findings instead of human-readable output.",
    )
    args = parser.parse_args()

    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        print("pre-pr-review: $OPENAI_API_KEY not set. Skipping OpenAI review.",
              file=sys.stderr)
        print("  Set OPENAI_API_KEY to enable a different-model reviewer.",
              file=sys.stderr)
        return 0

    try:
        repo_root = Path(run_cmd(["git", "rev-parse", "--show-toplevel"]).strip())
    except RuntimeError:
        print("pre-pr-review: not a git repo; nothing to review.", file=sys.stderr)
        return 0

    spec = resolve_diff_spec(args.diff_spec, repo_root)
    diff = fetch_diff(spec, repo_root)

    if not diff.strip() and args.diff_spec is None:
        try:
            wip_diff = run_cmd(
                ["git", "diff", "--unified=20", "HEAD"], cwd=repo_root,
            )
        except RuntimeError:
            wip_diff = ""
        if wip_diff.strip():
            print(
                "pre-pr-review: no commits past main; reviewing uncommitted "
                "working tree instead.",
                file=sys.stderr,
            )
            spec = "HEAD (working tree)"
            diff = wip_diff

    if not diff.strip():
        print(f"pre-pr-review: diff '{spec}' is empty; nothing to review.")
        return 0

    if len(diff) > MAX_DIFF_CHARS:
        truncated = diff[:MAX_DIFF_CHARS]
        last_nl = truncated.rfind("\n")
        if last_nl > 0:
            truncated = truncated[:last_nl]
        diff = truncated + "\n\n[...diff truncated for length...]"

    rubric = load_rubric()
    findings_obj = agent_loop(diff, rubric, args.model, api_key, repo_root)

    if args.json:
        print(json.dumps(findings_obj, indent=2))
        return 0

    return render(findings_obj, args.model)


if __name__ == "__main__":
    sys.exit(main())
