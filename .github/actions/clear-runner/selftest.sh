#!/usr/bin/env bash
# clear.sh against a runner's directories made here: no runner is touched.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
t=$(mktemp -d)
trap 'chmod -R u+w "$t"; rm -rf "$t"' EXIT
export RUNNER_TEMP="$t/temp" GITHUB_WORKSPACE="$t/work"

mkdir -p "$RUNNER_TEMP"/{_runner,left/store,"with space"} "$GITHUB_WORKSPACE/result/bin" "$t/outside"
touch "$RUNNER_TEMP"/_runner/keep "$RUNNER_TEMP"/left/store/ro "$RUNNER_TEMP/.hidden" "$GITHUB_WORKSPACE"/result/bin/ro "$t/outside/ro"
ln -s "$t/outside" "$RUNNER_TEMP/link"
ln -s "$t/outside" "$GITHUB_WORKSPACE/link"
chmod -R a-w "$RUNNER_TEMP/left" "$GITHUB_WORKSPACE/result" "$t/outside"

bash "$here/clear.sh"
[ "$(ls -A "$RUNNER_TEMP")" = _runner ] || { echo "left in the temp dir: $(ls -A "$RUNNER_TEMP")"; exit 1; }
[ -e "$RUNNER_TEMP/_runner/keep" ] || { echo "the runner's own files are gone"; exit 1; }
[ -w "$GITHUB_WORKSPACE/result/bin/ro" ] || { echo "the workspace is still read-only"; exit 1; }
[ ! -w "$t/outside/ro" ] || { echo "a symlink was followed"; exit 1; }

# Nothing to clear, and a workspace that does not exist yet.
rm -rf "$GITHUB_WORKSPACE"
bash "$here/clear.sh"
echo "clear-runner: ok"
