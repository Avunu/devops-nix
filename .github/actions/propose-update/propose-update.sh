#!/usr/bin/env bash
# Commits what a job regenerated to its branch and opens or updates its pull request
# (action.yml).
#
# Environment: GH_TOKEN, GH_REPO, PATHS, BRANCH, BASE, TITLE, BODY_FILE, DISPATCH,
# AUTO_MERGE, RUN_URL; RUNNER_TEMP and GITHUB_OUTPUT from the runner.
# Writes `url` (empty when nothing was pushed) to GITHUB_OUTPUT.
set -euo pipefail

bot="github-actions[bot]"
fail() {
  echo "::error title=propose-update::$*"
  exit 1
}

case "$AUTO_MERGE" in
  "" | squash | merge | rebase) ;;
  *) fail "auto-merge must be squash, merge, rebase or empty, not '$AUTO_MERGE'" ;;
esac
if [ -z "$BRANCH" ] || [ "$BRANCH" = "$BASE" ]; then
  fail "branch must be a branch of the job's own, not '$BRANCH'"
fi
[ -f "$BODY_FILE" ] || fail "body-file $BODY_FILE does not exist"
paths=()
while IFS= read -r path; do
  [ -z "${path// /}" ] || paths+=("$path")
done <<<"$PATHS"
[ "${#paths[@]}" -gt 0 ] || fail "paths is empty"

git add -- "${paths[@]}"
if git diff --cached --quiet; then
  echo "Nothing changed."
  echo "url=" >>"$GITHUB_OUTPUT"
  exit 0
fi

# The token, for this step's git alone: a header, so it is in no command line and no
# .git/config. After any git configuration the job already has.
if [ -n "${GH_TOKEN:-}" ]; then
  basic="$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\n')"
  echo "::add-mask::$basic"
  n="${GIT_CONFIG_COUNT:-0}"
  export GIT_CONFIG_COUNT=$((n + 1))
  export "GIT_CONFIG_KEY_$n=http.${GITHUB_SERVER_URL:-https://github.com}/.extraheader"
  export "GIT_CONFIG_VALUE_$n=AUTHORIZATION: basic $basic"
fi

ref="refs/heads/$BRANCH"
old="$(git ls-remote origin "$ref" | cut -f1)"
if [ -n "$old" ]; then
  author="$(gh api "repos/$GH_REPO/commits/$old" --jq '.author.login // .commit.author.name')"
  if [ "$author" != "$bot" ]; then
    echo "::warning title=propose-update::$BRANCH ends in a commit of $author's, so it is left as it is; merge or delete it for the next run to propose this update"
    echo "url=" >>"$GITHUB_OUTPUT"
    exit 0
  fi
fi

# In the environment, which a job's own GIT_AUTHOR_NAME would otherwise win from: the look
# above reads this name back on the next run.
export GIT_AUTHOR_NAME="$bot" GIT_AUTHOR_EMAIL="41898282+$bot@users.noreply.github.com"
export GIT_COMMITTER_NAME="$bot" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
git commit --quiet --no-verify -m "$TITLE"
sha="$(git rev-parse HEAD)"
# The lease: refused if somebody pushed since the look above. An empty one is a branch
# that must not exist yet.
git push --quiet --force-with-lease="$ref:$old" origin "HEAD:$ref"
echo "Pushed $sha to $BRANCH."

body="$RUNNER_TEMP/propose-update.md"
{
  cat "$BODY_FILE"
  echo
  echo "_From [this run]($RUN_URL). The next one rebuilds this branch, unless its last commit is a person's._"
} >"$body"

pr="$(gh pr list --head "$BRANCH" --base "$BASE" --state open --json number,url --jq '.[0] // empty | "\(.number) \(.url)"')"
if [ -n "$pr" ]; then
  read -r number url <<<"$pr"
  # Not `gh pr edit`, which also reads projects and so asks for more than GITHUB_TOKEN has.
  gh api -X PATCH "repos/$GH_REPO/pulls/$number" -f title="$TITLE" -F body=@"$body" --silent
else
  url="$(gh pr create --base "$BASE" --head "$BRANCH" --title "$TITLE" --body-file "$body")"
fi
echo "url=$url" >>"$GITHUB_OUTPUT"
echo "$url"

failed=0
while IFS= read -r line; do
  [ -n "${line// /}" ] || continue
  read -ra args <<<"$line"
  gh workflow run "${args[@]}" --ref "$BRANCH" || {
    echo "::error title=propose-update::could not dispatch ${args[0]} on $BRANCH: run it from the Actions tab"
    failed=1
  }
done <<<"$DISPATCH"

if [ -n "$AUTO_MERGE" ] &&
  [ "$(gh pr view "$url" --json autoMergeRequest --jq '.autoMergeRequest != null')" != true ]; then
  gh pr merge --auto "--$AUTO_MERGE" --match-head-commit "$sha" "$url" || {
    echo "::error title=propose-update::could not enable auto-merge on $url: does the repository allow it, and does $BASE require checks?"
    failed=1
  }
fi
exit "$failed"
