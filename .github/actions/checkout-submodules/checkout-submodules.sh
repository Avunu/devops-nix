#!/usr/bin/env bash
# checkout-submodules.sh: the step of .github/actions/checkout-submodules. Runs in the
# repository root with INPUT_TOKEN, INPUT_DEPTH and INPUT_MARKER set (action.yml), and
# RUNNER_ENVIRONMENT, which GitHub sets on every runner.
set -euo pipefail
# Byte-wise matching: under some locales a range such as A-Z also takes accented letters.
export LC_ALL=C

# A marker this step created and has not staged is removed when the step fails, so a retry is
# not refused as already existing.
created=
cleanup() {
  local status=$?
  if [ "$status" -ne 0 ] && [ -n "$created" ]; then
    rm -f -- "$created"
  fi
}
trap cleanup EXIT

output_marker() {
  echo "marker=$1" >> "$GITHUB_OUTPUT"
}

# The inputs are checked before anything else, so a bad input fails in every repository, not
# only in one that has submodules.
case "$INPUT_DEPTH" in
  auto)
    if [ "${RUNNER_ENVIRONMENT:-}" = github-hosted ]; then shallow=1; else shallow=0; fi
    ;;
  shallow) shallow=1 ;;
  full) shallow=0 ;;
  *)
    echo "::error::depth must be auto, shallow or full"
    exit 1
    ;;
esac

marker=$INPUT_MARKER
if [[ ! "$marker" =~ ^[A-Za-z0-9._-]+$ ]] || [ "$marker" = . ] || [ "$marker" = .. ]; then
  echo "::error::marker must be a plain file name at the repository root, of letters, digits, '.', '_' and '-'"
  exit 1
fi
if [ -e "$marker" ] || [ -L "$marker" ] || git ls-files --error-unmatch -- "$marker" > /dev/null 2>&1; then
  echo "::error::$marker already exists in the checkout; choose another marker"
  exit 1
fi

if [ -z "$INPUT_TOKEN" ]; then
  echo "::error::token is empty: the submodules cannot be fetched without one"
  exit 1
fi

# Appended to any git configuration the job already has (GIT_CONFIG_COUNT).
count=${GIT_CONFIG_COUNT:-0}
if [[ ! "$count" =~ ^[0-9]+$ ]]; then
  echo "::error::GIT_CONFIG_COUNT must be a number"
  exit 1
fi

if [ ! -f .gitmodules ]; then
  echo "no .gitmodules: no submodules to check out"
  output_marker ""
  exit 0
fi

basic=$(printf 'x-access-token:%s' "$INPUT_TOKEN" | base64 | tr -d '\n')
header="AUTHORIZATION: basic $basic"
echo "::add-mask::$INPUT_TOKEN"
echo "::add-mask::$basic"
echo "::add-mask::$header"
# Given to this step's git commands only. The token is then dropped from this process's
# environment.
export GIT_CONFIG_COUNT=$((count + 1))
export "GIT_CONFIG_KEY_$count=http.https://github.com/.extraheader"
export "GIT_CONFIG_VALUE_$count=$header"
unset INPUT_TOKEN basic header

git submodule sync --recursive
depth=()
if [ "$shallow" = 1 ]; then
  depth=(--depth 1)
fi
# No --force: a checkout that would overwrite local changes in a submodule stops the step rather
# than discarding them.
if ! git submodule update --init --recursive ${depth[@]+"${depth[@]}"}; then
  echo "::error::git could not update the submodules; the git message above gives the cause. An authentication or not-found error means the token cannot read that submodule's repository."
  exit 1
fi

# Captured first: piping into grep -q would end git early, and pipefail would then fail the test.
# '-' is a submodule with no checkout, '+' one checked out at another commit than the
# superproject records, 'U' one with a merge conflict. Nix would read any of them as they are.
status=$(git submodule status --recursive)
if grep -q '^[-+U]' <<< "$status"; then
  echo "::error::a submodule is missing or not at the commit the superproject records after the update. A marker over that tree makes Nix read the wrong code or fail, so the step stops here:"
  grep '^[-+U]' <<< "$status" >&2
  exit 1
fi

: > "$marker"
created=$marker
output_marker "$marker"
git add -- "$marker"
created=
echo "staged $marker: Nix reads the checked-out submodules without fetching them"
