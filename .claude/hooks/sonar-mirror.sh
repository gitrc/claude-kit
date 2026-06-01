#!/usr/bin/env bash
# Mirrors the one SonarCloud rule that, on real codebases, fires often,
# fixes mechanically, and has no false-positive history: S1192 (duplicated
# string literals). Catching it locally saves a Sonar review round.
#
# Scope intentionally small. Mirror more rules only if you find them
# recurring on YOUR repo — most Sonar/lint smells are already covered by
# ruff or are low-frequency. See .claude/skills/qa/qa-review-patterns.md.
#
# Invocation: designed to be wired into a /ship or /verify workflow, or
# installed as a git pre-push hook (`ln -s ... .git/hooks/pre-push`).
# Reads changed .py files from `git diff --name-only` against the upstream
# branch (or HEAD~1 if no upstream). Advisory exit codes:
#   0 — no findings (or no Python files changed)
#   1 — findings present (informational; caller decides whether to block)

set -euo pipefail

if ! command -v python3 >/dev/null 2>&1; then
  echo "sonar-mirror: python3 not found; skipping" >&2
  exit 0
fi

# Determine the diff base.
base=""
if git rev-parse --abbrev-ref --symbolic-full-name '@{u}' >/dev/null 2>&1; then
  base="$(git rev-parse '@{u}')"
elif git rev-parse HEAD~1 >/dev/null 2>&1; then
  base="HEAD~1"
else
  exit 0
fi

mapfile -t files < <(git diff --name-only --diff-filter=AM "$base" -- '*.py' 2>/dev/null || true)
[ "${#files[@]}" -eq 0 ] && exit 0

python3 - "${files[@]}" <<'PY'
import ast, sys
from collections import Counter
from pathlib import Path

MIN_LEN = 5           # ignore very short literals (e.g. "GET", "id")
MIN_OCCURRENCES = 3   # Sonar S1192 default threshold
findings = 0

for path in sys.argv[1:]:
    p = Path(path)
    if not p.exists():
        continue
    try:
        tree = ast.parse(p.read_text())
    except (SyntaxError, UnicodeDecodeError):
        continue

    counts = Counter()
    locations = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            v = node.value
            if len(v) < MIN_LEN:
                continue
            counts[v] += 1
            locations.setdefault(v, []).append(node.lineno)

    repeats = [(v, n) for v, n in counts.items() if n >= MIN_OCCURRENCES]
    for v, n in sorted(repeats, key=lambda x: -x[1]):
        lines = ", ".join(str(l) for l in locations[v][:5])
        more = "" if len(locations[v]) <= 5 else f", +{len(locations[v]) - 5} more"
        snippet = v if len(v) <= 60 else v[:57] + "..."
        print(f"{path}: literal {snippet!r} repeated {n} times (lines {lines}{more}) — extract a constant [S1192]")
        findings += 1

sys.exit(1 if findings else 0)
PY
