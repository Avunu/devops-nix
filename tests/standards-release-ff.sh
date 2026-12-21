#!/usr/bin/env bash
# The standards-release-ff step (.github/actions/standards-release-ff/release-ff.sh)
# against a fake CLI that records its arguments: the tags flow passes
# `--version-scheme` and `--tag-prefix` when given and nothing when empty, and the
# step refuses a bad version-scheme or tag-prefix before it runs anything, and passes a
# derived yarn-lock file after the tag flags, refusing one without a tag or a missing file.
#
#   standards-release-ff.sh <release-ff.sh>
set -euo pipefail

SCRIPT="$1"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/bin"
# The fake `stub-nix`: records argv one per line, and says the branch moved.
cat > "$WORK/bin/stub-nix" <<FAKE
#!$(command -v bash)
printf '%s\n' "\$@" > "$WORK/argv"
echo moved=true >> "\$GITHUB_OUTPUT"
FAKE
chmod +x "$WORK/bin/stub-nix"
export PATH="$WORK/bin:$PATH"

SHA=0123456789abcdef0123456789abcdef01234567
failed=0

# run <version-scheme> <tag-prefix> [yarn-lock]: the step's exit code; its argv in $WORK/argv.
# The tag is $TG when that is set (empty for none), else v16.1.0.
run() {
  rm -f "$WORK/argv"
  : > "$WORK/output"
  env CLI=stub-nix RELEASE_BRANCH=version-16 SHA="$SHA" TAG="${TG-v16.1.0}" \
    VERSION_SCHEME="$1" TAG_PREFIX="$2" YARN_LOCK="${3:-}" BUMP=false BASE= WAIT_CHECKS=0 GH_TOKEN=x \
    GIT_USER= DRY_RUN=true GITHUB_OUTPUT="$WORK/output" \
    bash "$SCRIPT" > "$WORK/log" 2>&1
}

check() {
  if [ "$2" = "$3" ]; then
    echo "ok   $1"
  else
    echo "FAIL $1"
    printf '  want: %s\n  got:  %s\n' "$2" "$3"
    failed=1
  fi
}

argv() { tr '\n' ' ' < "$WORK/argv"; }

run semver v
check "both flags reach ci fast-forward" \
  "ci fast-forward --release-branch version-16 --sha $SHA --wait-checks 0 --tag v16.1.0 --version-scheme semver --tag-prefix v --dry-run " \
  "$(argv)"
check "moved is written" "moved=true" "$(grep '^moved=' "$WORK/output")"

run "" ""
check "empty inputs pass neither flag" \
  "ci fast-forward --release-branch version-16 --sha $SHA --wait-checks 0 --tag v16.1.0 --dry-run " \
  "$(argv)"

run major-minor ""
check "a product scheme alone" \
  "ci fast-forward --release-branch version-16 --sha $SHA --wait-checks 0 --tag v16.1.0 --version-scheme major-minor --dry-run " \
  "$(argv)"

run "" release/v
check "a prefix alone" \
  "ci fast-forward --release-branch version-16 --sha $SHA --wait-checks 0 --tag v16.1.0 --tag-prefix release/v --dry-run " \
  "$(argv)"

# The derived yarn.lock: its file reaches ci fast-forward after the tag flags.
echo "__metadata:" > "$WORK/yarn.lock"
run "" "" "$WORK/yarn.lock"
check "a yarn-lock file reaches ci fast-forward" \
  "ci fast-forward --release-branch version-16 --sha $SHA --wait-checks 0 --tag v16.1.0 --yarn-lock $WORK/yarn.lock --dry-run " \
  "$(argv)"

# Refused before the CLI runs: a yarn-lock needs a tag, and its file must exist.
code=0
TG='' run "" "" "$WORK/yarn.lock" || code=$?
check "a yarn-lock without a tag: exits 1" 1 "$code"
check "a yarn-lock without a tag: the CLI did not run" absent "$([ -e "$WORK/argv" ] && echo present || echo absent)"
check "a yarn-lock without a tag: names the input" yes "$(grep -q '::error title=standards-release-ff::yarn-lock needs tag' "$WORK/log" && echo yes || echo no)"

code=0
run "" "" "$WORK/missing.lock" || code=$?
check "a missing yarn-lock file: exits 1" 1 "$code"
check "a missing yarn-lock file: the CLI did not run" absent "$([ -e "$WORK/argv" ] && echo present || echo absent)"
check "a missing yarn-lock file: names the input" yes "$(grep -q "::error title=standards-release-ff::yarn-lock '$WORK/missing.lock' is not a file" "$WORK/log" && echo yes || echo no)"

# Refused before the CLI runs: no argv, exit 1, and an error that names the input.
refused() {
  local code=0
  run "$2" "$3" || code=$?
  check "$1: exits 1" 1 "$code"
  check "$1: the CLI did not run" absent "$([ -e "$WORK/argv" ] && echo present || echo absent)"
  check "$1: names the input" yes "$(grep -q "::error title=standards-release-ff::$4 must be" "$WORK/log" && echo yes || echo no)"
}
refused "a version-scheme with a shell metacharacter" 'semver;true' v version-scheme
# shellcheck disable=SC2016 # literal: the step must refuse it
refused "a version-scheme in command substitution" '$(id)' v version-scheme
refused "an upper-case version-scheme" SemVer v version-scheme
refused "a version-scheme that is a flag" --dry-run v version-scheme
refused "a tag-prefix with a space" semver 'v x' tag-prefix
refused "a tag-prefix that is a flag" semver --tag tag-prefix
# shellcheck disable=SC2016 # literal: the step must refuse it
refused "a tag-prefix with a backtick" semver 'v`id`' tag-prefix
refused "a tag-prefix over 32 characters" semver "$(printf 'v%.0s' {1..33})" tag-prefix

exit "$failed"
