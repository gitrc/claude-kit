#!/usr/bin/env bash
# Mechanical check for the single highest-frequency Copilot-style finding:
# doc/code drift inside one PR. After a rename/removal, prose elsewhere
# in the repo (README, docs/, CLAUDE.md, PR body) still references the
# old name.
#
# For each identifier that disappeared or was renamed in the diff,
# greps the doc surface for the old name. Advisory only — drift can be
# intentional during a multi-step rename — but surfaces it before push.
#
# Invocation: designed for a /ship or /verify workflow, or as a git
# pre-push hook. Exit codes:
#   0 — no drift found (or nothing to check)
#   1 — drift candidates present (informational)
#
# Requires: git, grep. Uses `gh pr view --json body` if available; skips
# the PR-body check otherwise.

set -euo pipefail

base=""
if git rev-parse --abbrev-ref --symbolic-full-name '@{u}' >/dev/null 2>&1; then
  base="$(git rev-parse '@{u}')"
elif git rev-parse HEAD~1 >/dev/null 2>&1; then
  base="HEAD~1"
else
  exit 0
fi

# Identifiers removed in the diff: lines starting with '-' that look like
# Python constants, env vars, function defs, or path string literals.
# Captures things like ALL_CAPS, env_var_names, def name(, and /path/literals.
removed=$(
  git diff "$base" -- ':!*.lock' ':!*.snap' \
    | awk '/^-[^-]/ {print}' \
    | grep -oE '\b[A-Z][A-Z0-9_]{3,}\b|\bdef [a-zA-Z_][a-zA-Z0-9_]+|/[A-Za-z0-9_./{}-]{4,}' \
    | sed 's/^def //' \
    | sort -u
)

# Identifiers added in the diff — used to deduplicate (don't flag a name
# that was just moved around or modified inline).
added=$(
  git diff "$base" \
    | awk '/^\+[^+]/ {print}' \
    | grep -oE '\b[A-Z][A-Z0-9_]{3,}\b|\bdef [a-zA-Z_][a-zA-Z0-9_]+|/[A-Za-z0-9_./{}-]{4,}' \
    | sed 's/^def //' \
    | sort -u
)

# Vanished = removed and not re-added under the same name.
vanished=$(comm -23 <(echo "$removed") <(echo "$added") | grep -v '^$' || true)
[ -z "$vanished" ] && exit 0

# Doc surface to scan — only files that exist.
doc_paths=()
for p in README.md CLAUDE.md docs; do
  [ -e "$p" ] && doc_paths+=("$p")
done

drift_found=0

scan_files() {
  local needle="$1"
  if [ "${#doc_paths[@]}" -gt 0 ]; then
    if grep -rIn --fixed-strings -- "$needle" "${doc_paths[@]}" 2>/dev/null; then
      drift_found=1
    fi
  fi
}

scan_pr_body() {
  local needle="$1"
  command -v gh >/dev/null 2>&1 || return 0
  local body
  body=$(gh pr view --json body --jq .body 2>/dev/null || true)
  [ -z "$body" ] && return 0
  if echo "$body" | grep --fixed-strings -- "$needle" >/dev/null; then
    echo "PR body still references vanished identifier: $needle"
    drift_found=1
  fi
}

while IFS= read -r needle; do
  [ -z "$needle" ] && continue
  scan_files "$needle"
  scan_pr_body "$needle"
done <<< "$vanished"

if [ "$drift_found" -eq 1 ]; then
  echo ""
  echo "pr-doc-drift: doc surface still references identifiers removed in this diff."
  echo "Either update the docs/PR body, or confirm the drift is intentional (e.g., mid-rename)."
  exit 1
fi
exit 0
