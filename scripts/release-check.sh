#!/usr/bin/env bash
# Release check for a Nexus checkout.
#
#   scripts/release-check.sh              full check before a release or a push to public
#   scripts/release-check.sh --pre-push   called by .git/hooks/pre-push (reads ref lines on stdin)
#
# Checks:
#   1. working tree is clean (full mode only)
#   2. tracked files, and files touched by outgoing commits, contain no
#      key-shaped strings, private keys, real home-directory paths, or real
#      ".local" hostnames, and the local key file is not tracked
#   3. outgoing commits use the project noreply identity as author and committer
#   4. pytest passes (skip with RELEASE_CHECK_SKIP_TESTS=1)
#
# Patterns are generic on purpose. Compatible with macOS bash 3.2.
set -uo pipefail

unset GIT_DIR GIT_WORK_TREE
cd "$(git rev-parse --show-toplevel)" || exit 1

ALLOWED_EMAIL="314062777+olympusbuildz@users.noreply.github.com"
ZERO="0000000000000000000000000000000000000000"
mode="full"
if [[ "${1:-}" == "--pre-push" ]]; then
  mode="pre-push"
fi

failed=0
fail() { printf 'release-check: FAIL: %s\n' "$*" >&2; failed=1; printf x >> "$FAILFILE"; }
FAILFILE="$(mktemp "${TMPDIR:-/tmp}/release-check-fail.XXXXXX")"
trap 'rm -f "$FAILFILE"' EXIT
ok() { printf 'release-check: ok: %s\n' "$*"; }

# Placeholder home directories used by fixtures and docs.
PLACEHOLDER_USERS='USER|example|you|u|My|user|username|yourname'

# scan_tree LABEL : scan files listed NUL-separated on stdin, relative to cwd.
scan_tree() {
  local label="$1"
  local files=()
  local f
  while IFS= read -r -d '' f; do
    [[ -f "$f" ]] && files+=("$f")
  done
  [[ ${#files[@]} -eq 0 ]] && return 0
  local hits
  hits="$(grep -I -n -E -e 'sk-[A-Za-z0-9]{20,}' -e 'xai-[A-Za-z0-9]{10,}' -e 'ghp_[A-Za-z0-9]{20,}' -e 'github_pa[t]_' -e 'BEGIN (RSA|OPENSSH|EC) PRIVATE KEY' -- "${files[@]}" /dev/null 2>/dev/null | cut -d: -f1,2)"
  if [[ -n "$hits" ]]; then
    fail "${label}: key-shaped string or private key"
    printf '%s\n' "$hits" | sed 's/^/    /' >&2
  fi
  hits="$(grep -I -n -o -E '/Users/[A-Za-z0-9._-]+' -- "${files[@]}" /dev/null 2>/dev/null \
    | awk -F: -v allow="^/Users/(${PLACEHOLDER_USERS})\$" '$3 !~ allow { print $1 ":" $2 }' | sort -u)"
  if [[ -n "$hits" ]]; then
    fail "${label}: real home-directory path"
    printf '%s\n' "$hits" | sed 's/^/    /' >&2
  fi
  hits="$(grep -I -n -o -E '[A-Za-z0-9-]+\.local\b' -- "${files[@]}" /dev/null 2>/dev/null \
    | grep -v -i -E ':(test-host|example|studio-mini|laptop)\.local$' | cut -d: -f1,2 | sort -u)"
  if [[ -n "$hits" ]]; then
    fail "${label}: .local hostname"
    printf '%s\n' "$hits" | sed 's/^/    /' >&2
  fi
}

has_key_file() {
  git ls-tree -r --name-only "$1" | grep -q -E '(^|/)\.os3_bridge_api_key$'
}

# Outgoing commits.
outgoing=()
add_revs() {
  local c
  while read -r c; do
    [[ -n "$c" ]] && outgoing+=("$c")
  done < <(git rev-list "$@")
}

if [[ "$mode" == "pre-push" ]]; then
  while read -r lref lsha rref rsha; do
    [[ -z "${lsha:-}" ]] && continue
    [[ "$lsha" == "$ZERO" ]] && continue
    if [[ "$rsha" == "$ZERO" ]]; then
      add_revs "$lsha" --not --remotes
    else
      add_revs "$rsha..$lsha"
    fi
  done
else
  upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null || true)"
  if [[ -n "$upstream" ]]; then
    add_revs "$upstream..HEAD"
  fi
fi

if [[ "$mode" == "full" ]]; then
  if [[ -n "$(git status --porcelain)" ]]; then
    fail "working tree is not clean"
    git status --porcelain | sed 's/^/    /' >&2
  else
    ok "working tree clean"
  fi
fi

before=$(wc -c < "$FAILFILE" | tr -d " ")
if git ls-files | grep -q -E '(^|/)\.os3_bridge_api_key$'; then
  fail "the local API key file is tracked"
fi
scan_tree "tracked files" < <(git ls-files -z)
[[ $(wc -c < "$FAILFILE" | tr -d " ") -eq $before ]] && ok "tracked files have no forbidden patterns"

if [[ ${#outgoing[@]} -gt 0 ]]; then
  before=$(wc -c < "$FAILFILE" | tr -d " ")
  bad="$(git log --no-walk --format='%h %ae %ce' "${outgoing[@]}" | awk -v a="$ALLOWED_EMAIL" '$2 != a || $3 != a { print $1 }')"
  if [[ -n "$bad" ]]; then
    fail "outgoing commits not authored and committed by the project noreply identity:"
    printf '%s\n' "$bad" | sed 's/^/    /' >&2
  fi
  tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/release-check.XXXXXX")"
  for c in "${outgoing[@]}"; do
    if has_key_file "$c"; then
      fail "commit ${c:0:12} contains the local API key file"
    fi
    d="$tmpdir/$c"
    mkdir -p "$d"
    while IFS= read -r -d '' p; do
      mkdir -p "$d/$(dirname "$p")"
      git show "$c:$p" > "$d/$p" 2>/dev/null || true
    done < <(git diff-tree --no-commit-id -r -z --name-only --diff-filter=AM "$c")
    git log -1 --format='%B' "$c" > "$d/.commitmsg"
    ( cd "$d" && scan_tree "commit ${c:0:12}" < <(find . -type f -print0) )
  done
  rm -rf "$tmpdir"
  [[ $(wc -c < "$FAILFILE" | tr -d " ") -eq $before ]] && ok "${#outgoing[@]} outgoing commit(s) clean, identity ok"
else
  ok "no outgoing commits"
fi

if [[ "${RELEASE_CHECK_SKIP_TESTS:-0}" == "1" ]]; then
  ok "tests skipped (RELEASE_CHECK_SKIP_TESTS=1)"
else
  py=".venv/bin/python"
  [[ -x "$py" ]] || py="python3"
  log="$(mktemp "${TMPDIR:-/tmp}/release-check-pytest.XXXXXX")"
  if "$py" -m pytest -q -p no:cacheprovider >"$log" 2>&1; then
    ok "pytest: $(tail -1 "$log")"
  else
    fail "pytest failed"
    tail -20 "$log" >&2
  fi
  rm -f "$log"
fi

if [[ $failed -ne 0 || -s "$FAILFILE" ]]; then
  printf 'release-check: FAILED\n' >&2
  exit 1
fi
printf 'release-check: PASSED\n'
exit 0
