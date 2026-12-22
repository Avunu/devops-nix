#!/usr/bin/env bash
# selftest.sh: propose-update.sh against a throwaway remote and a stand-in gh. Run by
# .github/workflows/selftest-propose-update.yml, and anywhere git is installed. Nothing leaves
# the machine.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=person GIT_AUTHOR_EMAIL=person@example.invalid
export GIT_COMMITTER_NAME=person GIT_COMMITTER_EMAIL=person@example.invalid

failures=0
expect() { # expect DESCRIPTION COMMAND...: passes when the command succeeds
  if "${@:2}"; then
    echo "ok    $1"
  else
    echo "FAIL  $1"
    failures=$((failures + 1))
    sed 's/^/        | /' "$work/log" "$work/gh.log"
  fi
}
called() { grep -qF -- "$1" "$work/gh.log"; }
not() { ! "$@"; }
output() { [ "$(cat "$work/output")" = "url=$1" ]; }
tip() { git -C "$work/remote" rev-parse --verify -q "refs/heads/${1:-auto}"; }

# gh: logs each call. The branch's last author is the remote's own record of it; an open pull
# request is the file `pr`, enabled auto-merge the file `auto`.
mkdir "$work/bin"
cat >"$work/bin/gh" <<'EOF'
#!/usr/bin/env bash
echo "$*" >>"$WORK/gh.log"
case "$1 $2" in
  "api repos/"*) git -C "$WORK/remote" log -1 --format=%an "${2##*/}" ;;
  "api -X") cp "$(sed 's/.*body=@\([^ ]*\).*/\1/' <<<"$*")" "$WORK/body" ;;
  "pr list") if [ -e "$WORK/pr" ]; then echo "7 https://example.invalid/pull/7"; fi ;;
  "pr create") touch "$WORK/pr"; echo https://example.invalid/pull/7 ;;
  "pr view") if [ -e "$WORK/auto" ]; then echo true; else echo false; fi ;;
  "pr merge") touch "$WORK/auto" ;;
  "workflow run") [ "$3" != broken.yml ] ;;
esac
EOF
chmod +x "$work/bin/gh"

git init -q --bare -b main "$work/remote"
git init -q -b main "$work/seed"
(
  cd "$work/seed"
  echo one >data
  echo one >other
  git add .
  git commit -qm seed
  git push -q "$work/remote" main
)

url=https://example.invalid/pull/7
echo "What changed." >"$work/summary.md"
# propose DATA [VAR=VALUE...]: a fresh checkout of main whose data file says DATA, and the step.
propose() {
  local data=$1
  shift
  rm -rf "$work/tree"
  : >"$work/output"
  : >"$work/gh.log"
  git clone -q "$work/remote" "$work/tree"
  echo "$data" >"$work/tree/data"
  echo stray >"$work/tree/other"
  (
    cd "$work/tree"
    env PATH="$work/bin:$PATH" WORK="$work" GH_TOKEN=secret-token GH_REPO=o/r \
      PATHS=data BRANCH=auto BASE=main TITLE="fix: refresh" BODY_FILE="$work/summary.md" \
      DISPATCH=$'check.yml\npolicy.yml -f a=b\n' AUTO_MERGE=squash RUN_URL=https://example.invalid/run \
      RUNNER_TEMP="$work" GITHUB_OUTPUT="$work/output" "$@" bash "$here/propose-update.sh"
  ) >"$work/log" 2>&1
}

expect "no change: the step passes" propose one
expect "no change: nothing is pushed" not tip
expect "no change: no pull request" output ""

expect "a change: the step passes" propose two
expect "a change: one commit on main" [ "$(tip auto^)" = "$(tip main)" ]
expect "a change: only the paths" [ "$(git -C "$work/remote" diff --name-only main auto)" = data ]
expect "a change: the bot's commit" [ "$(git -C "$work/remote" log -1 --format='%an %s' auto)" = "github-actions[bot] fix: refresh" ]
expect "a change: the pull request is opened" called "pr create --base main --head auto --title fix: refresh"
expect "a change: its body" grep -qx "What changed." "$work/propose-update.md"
expect "a change: the url" output "$url"
expect "a change: check.yml is dispatched" called "workflow run check.yml --ref auto"
expect "a change: an input is passed" called "workflow run policy.yml -f a=b --ref auto"
expect "a change: auto-merge, at the pushed head" called "pr merge --auto --squash --match-head-commit $(tip) $url"
expect "a change: the token is in no git configuration" not grep -rqs secret-token "$work/tree/.git"

(
  cd "$work/seed"
  echo two >other
  git commit -qam "main moves"
  git push -q "$work/remote" main
)
expect "a second run: the step passes" propose three
expect "a second run: rebuilt on main" [ "$(tip auto^)" = "$(tip main)" ]
expect "a second run: the open pull request is updated" called "api -X PATCH repos/o/r/pulls/7 -f title=fix: refresh"
expect "a second run: with the new body" grep -qx "What changed." "$work/body"
expect "a second run: none is opened" not called "pr create"
expect "a second run: auto-merge stays on" not called "pr merge"

expect "a failed dispatch fails the step" not propose four DISPATCH=$'broken.yml\ncheck.yml'
expect "a failed dispatch: the others still run" called "workflow run check.yml"

rm "$work/auto"
expect "no auto-merge: the step passes" propose five AUTO_MERGE=
expect "no auto-merge: a person merges" not called "pr merge"

(
  cd "$work/seed"
  git fetch -q "$work/remote" auto
  git checkout -q FETCH_HEAD
  git commit -q --allow-empty -m "a person's fix"
  git push -q "$work/remote" HEAD:auto
)
before=$(tip)
expect "a person's commit: the step passes" propose six
expect "a person's commit: is not overwritten" [ "$(tip)" = "$before" ]
expect "a person's commit: a warning" grep -q "::warning.*commit of person's" "$work/log"

expect "refused: an unknown merge method" not propose seven AUTO_MERGE=yes
expect "refused: the base as the branch" not propose seven BRANCH=main
expect "refused: no paths" not propose seven PATHS=
expect "refused: no body file" not propose seven BODY_FILE="$work/none"
expect "refused: nothing was pushed" [ "$(tip)" = "$before" ]

if [ "$failures" -gt 0 ]; then
  echo "$failures failed"
  exit 1
fi
echo "all passed"
