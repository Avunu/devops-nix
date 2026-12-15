#!/usr/bin/env bash
# selftest.sh: checkout-submodules.sh against throwaway repositories. Run by
# .github/workflows/selftest-checkout-submodules.yml, and anywhere git is installed. Nothing
# leaves the machine: every submodule's "remote" is a directory here.
#
# CHECKOUT_SUBMODULES_SELFTEST_REQUIRE_NIX=1 makes a missing nix fail the run, rather than skip
# the Nix checks.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
script="$here/checkout-submodules.sh"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

export GIT_AUTHOR_NAME=selftest GIT_AUTHOR_EMAIL=selftest@example.invalid
export GIT_COMMITTER_NAME=selftest GIT_COMMITTER_EMAIL=selftest@example.invalid
# git refuses file transport for submodules unless allowed. The action appends its own
# GIT_CONFIG_* entries after these, as it would after a job's, so both apply.
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=protocol.file.allow GIT_CONFIG_VALUE_0=always

failures=0
pass() { echo "ok    $1"; }
fail() {
  echo "FAIL  $1"
  failures=$((failures + 1))
  if [ -s "$work/log" ]; then sed 's/^/        | /' "$work/log" | tail -n 15; fi
}
expect() { # expect DESCRIPTION COMMAND...: passes when the command succeeds
  local what=$1
  shift
  if "$@"; then pass "$what"; else fail "$what"; fi
}
expect_not() { # expect_not DESCRIPTION COMMAND...: passes when the command fails
  local what=$1
  shift
  if "$@"; then fail "$what"; else pass "$what"; fi
}
has_line() { grep -qxF -- "$1" "$2"; }
lacks() { # lacks TEXT PATH...: no file under the paths contains TEXT
  ! grep -rqs -- "$1" "${@:2}"
}
staged() { git -C "$1" diff --cached --name-only; }

# A git shim on PATH. When the step updates the submodules it records what the step's git
# configuration gives a github.com URL and a gitlab.com URL, then runs the real git.
real_git=$(command -v git)
shim="$work/shim"
mkdir "$shim"
cat > "$shim/git" << 'EOF'
#!/usr/bin/env bash
if [ "$1" = submodule ] && [ "${2:-}" = update ]; then
  "$SELFTEST_REAL_GIT" config --get-urlmatch http.extraheader https://github.com/owner/repo.git > "$SELFTEST_WORK/header-github" 2> /dev/null || true
  "$SELFTEST_REAL_GIT" config --get-urlmatch http.extraheader https://gitlab.com/owner/repo.git > "$SELFTEST_WORK/header-other" 2> /dev/null || true
fi
exec "$SELFTEST_REAL_GIT" "$@"
EOF
chmod +x "$shim/git"
export SELFTEST_REAL_GIT=$real_git SELFTEST_WORK=$work

# step DIR DEPTH MARKER TOKEN [RUNNER]: runs the action's step in DIR. RUNNER is its
# RUNNER_ENVIRONMENT (default self-hosted). Its log goes to $work/log and its outputs to $work/out.
step() {
  local runner=${5:-self-hosted}
  : > "$work/out"
  (cd "$1" && env PATH="$shim:$PATH" INPUT_DEPTH="$2" INPUT_MARKER="$3" INPUT_TOKEN="$4" \
    RUNNER_ENVIRONMENT="$runner" GITHUB_OUTPUT="$work/out" bash "$script") > "$work/log" 2>&1
}

make_repo() { # make_repo DIR: a repository with one commit holding file.txt
  git init -q -b main "$1"
  echo "contents of $(basename "$1")" > "$1/file.txt"
  git -C "$1" add file.txt
  git -C "$1" commit -q -m init
}
make_super() { # make_super NAME: an upstream NAME-sub, and a superproject NAME with it at sub/
  make_repo "$work/$1-sub"
  make_repo "$work/$1"
  git -C "$work/$1" submodule add -q "file://$work/$1-sub" sub
  git -C "$work/$1" commit -q -m "add sub"
}

echo "== no .gitmodules"
make_repo "$work/plain"
expect "no .gitmodules: the step succeeds" step "$work/plain" full .devops-nix-submodules x
expect "no .gitmodules: the output marker is empty" has_line "marker=" "$work/out"
expect "no .gitmodules: nothing is staged" test -z "$(staged "$work/plain")"
expect_not "no .gitmodules: an unknown depth is still refused" step "$work/plain" deep .devops-nix-submodules x
expect_not "no .gitmodules: an empty token is still refused" step "$work/plain" full .devops-nix-submodules ""
expect "no .gitmodules: refused runs leave no marker" test ! -e "$work/plain/.devops-nix-submodules"

echo "== checkout and marker"
make_super super
git clone -q "$work/super" "$work/happy"
expect "a fresh clone: the step succeeds" step "$work/happy" full .devops-nix-submodules x
expect "a fresh clone: the submodule is checked out" test -f "$work/happy/sub/file.txt"
expect "a fresh clone: the marker is the only staged file" test "$(staged "$work/happy")" = ".devops-nix-submodules"
expect "a fresh clone: the output names the marker" has_line "marker=.devops-nix-submodules" "$work/out"

echo "== token"
git clone -q "$work/super" "$work/token"
step "$work/token" full .devops-nix-submodules s3cr3t
b64=$(printf 'x-access-token:s3cr3t' | base64 | tr -d '\n')
expect "the token is masked in the step's log" has_line "::add-mask::s3cr3t" "$work/log"
expect "the basic credential is masked in the step's log" has_line "::add-mask::$b64" "$work/log"
expect "the header is masked in the step's log" has_line "::add-mask::AUTHORIZATION: basic $b64" "$work/log"
expect "github.com gets the header with the token" test "$(cat "$work/header-github")" = "AUTHORIZATION: basic $b64"
expect "another host gets no header" test ! -s "$work/header-other"
expect "the token is not written to the repository" lacks s3cr3t "$work/token/.git"
expect "the credential is not written to the repository" lacks "$b64" "$work/token/.git"

echo "== nested submodules"
make_repo "$work/leaf"
make_repo "$work/middle"
git -C "$work/middle" submodule add -q "file://$work/leaf" leaf
git -C "$work/middle" commit -q -m "add leaf"
make_repo "$work/nested"
git -C "$work/nested" submodule add -q "file://$work/middle" middle
git -C "$work/nested" commit -q -m "add middle"
git clone -q "$work/nested" "$work/nestedclone"
expect "nested submodules: the step succeeds" step "$work/nestedclone" full .devops-nix-submodules x
expect "nested submodules: the innermost checkout is present" test -f "$work/nestedclone/middle/leaf/file.txt"

echo "== depth"
git clone -q "$work/super" "$work/shallow"
expect "depth shallow: the step succeeds" step "$work/shallow" shallow .devops-nix-submodules x
expect "depth shallow: the submodule is a shallow clone" \
  test "$(git -C "$work/shallow/sub" rev-parse --is-shallow-repository)" = true
git clone -q "$work/super" "$work/full"
expect "depth full: the step succeeds" step "$work/full" full .devops-nix-submodules x
expect "depth full: the submodule is not shallow" \
  test "$(git -C "$work/full/sub" rev-parse --is-shallow-repository)" = false
git clone -q "$work/super" "$work/hosted"
expect "depth auto on a GitHub-hosted runner: the step succeeds" \
  step "$work/hosted" auto .devops-nix-submodules x github-hosted
expect "depth auto on a GitHub-hosted runner: the submodule is shallow" \
  test "$(git -C "$work/hosted/sub" rev-parse --is-shallow-repository)" = true
git clone -q "$work/super" "$work/kept"
expect "depth auto on a self-hosted runner: the step succeeds" \
  step "$work/kept" auto .devops-nix-submodules x self-hosted
expect "depth auto on a self-hosted runner: the submodule is not shallow" \
  test "$(git -C "$work/kept/sub" rev-parse --is-shallow-repository)" = false

echo "== refusals"
git clone -q "$work/super" "$work/exists"
echo keep > "$work/exists/.devops-nix-submodules"
expect_not "an existing marker: the step refuses" step "$work/exists" full .devops-nix-submodules x
expect "an existing marker: its contents are kept" test "$(cat "$work/exists/.devops-nix-submodules")" = keep
git clone -q "$work/super" "$work/refused"
expect_not "a marker outside the root: the step refuses" step "$work/refused" full ../escape x
expect_not "an empty token: the step refuses" step "$work/refused" full .devops-nix-submodules ""
expect_not "an unknown depth: the step refuses" step "$work/refused" deep .devops-nix-submodules x
GIT_CONFIG_COUNT=two expect_not "a GIT_CONFIG_COUNT that is not a number: the step refuses" \
  step "$work/refused" full .devops-nix-submodules x
expect "a GIT_CONFIG_COUNT that is not a number: the step says why" \
  has_line "::error::GIT_CONFIG_COUNT must be a number" "$work/log"
expect "refused runs stage nothing" test -z "$(staged "$work/refused")"

echo "== a submodule that cannot be fetched"
make_super gone
git clone -q "$work/gone" "$work/unreachable"
mv "$work/gone-sub" "$work/gone-sub.away"
expect_not "an unreachable submodule: the step fails" step "$work/unreachable" full .devops-nix-submodules x
expect "an unreachable submodule: nothing is staged" test -z "$(staged "$work/unreachable")"
mv "$work/gone-sub.away" "$work/gone-sub"

echo "== the guard: a submodule the update leaves without the recorded checkout"
git clone -q "$work/super" "$work/nocheckout"
git -C "$work/nocheckout" config submodule.sub.update none
expect_not "no checkout (status -): the step refuses" step "$work/nocheckout" full .devops-nix-submodules x
expect "no checkout: nothing is staged" test -z "$(staged "$work/nocheckout")"
expect "no checkout: no marker is left on disk" test ! -e "$work/nocheckout/.devops-nix-submodules"

make_super edited
echo "changed upstream" > "$work/edited-sub/file.txt"
git -C "$work/edited-sub" commit -q -am "change the file"
changed=$(git -C "$work/edited-sub" rev-parse HEAD)
# The superproject records the first commit, "contents of edited-sub".
git clone -q "$work/edited" "$work/wrongpin"
git -C "$work/wrongpin" submodule update --init -q
git -C "$work/wrongpin/sub" checkout -q "$changed"
git -C "$work/wrongpin" config submodule.sub.update none
expect_not "a checkout at another commit (status +): the step refuses" \
  step "$work/wrongpin" full .devops-nix-submodules x
expect "a checkout at another commit: nothing is staged" test -z "$(staged "$work/wrongpin")"

echo "== local edits a checkout would overwrite"
git clone -q "$work/edited" "$work/dirtyedit"
git -C "$work/dirtyedit" submodule update --init -q
git -C "$work/dirtyedit/sub" checkout -q "$changed"
echo "LOCAL EDIT" > "$work/dirtyedit/sub/file.txt"
expect_not "a checkout that would overwrite a local edit: the step stops" \
  step "$work/dirtyedit" full .devops-nix-submodules x
expect "a checkout that would overwrite a local edit: the edit is kept" \
  test "$(cat "$work/dirtyedit/sub/file.txt")" = "LOCAL EDIT"

echo "== failed runs leave nothing behind"
git clone -q "$work/super" "$work/ignored"
printf '%s\n' .devops-nix-submodules > "$work/ignored/.gitignore"
git -C "$work/ignored" add .gitignore
git -C "$work/ignored" commit -q -m "ignore the marker"
expect_not "a marker that .gitignore ignores: the step fails" step "$work/ignored" full .devops-nix-submodules x
expect "a marker that .gitignore ignores: no file is left on disk" test ! -e "$work/ignored/.devops-nix-submodules"

git clone -q "$work/super" "$work/nooutput"
no_output() { # runs the step without GITHUB_OUTPUT, which GitHub always sets
  (cd "$1" && env -u GITHUB_OUTPUT PATH="$shim:$PATH" INPUT_DEPTH=full INPUT_MARKER=.devops-nix-submodules \
    INPUT_TOKEN=x RUNNER_ENVIRONMENT=self-hosted bash "$script") > "$work/log" 2>&1
}
expect_not "no GITHUB_OUTPUT: the step fails" no_output "$work/nooutput"
expect "no GITHUB_OUTPUT: no marker is left on disk" test ! -e "$work/nooutput/.devops-nix-submodules"
expect "no GITHUB_OUTPUT: nothing is staged" test -z "$(staged "$work/nooutput")"

echo "== Nix (only where nix is installed)"
# nix_value DIR: evaluates DIR's flake with a cold cache; Nix's stderr goes to the log. Nix
# reads NIX_CACHE_HOME ahead of XDG_CACHE_HOME, and self-hosted runners set it to a cache
# shared between jobs, so both are pointed at the fresh directory.
nix_value() {
  local cache
  cache=$(mktemp -d "$work/cache.XXXX")
  NIX_CACHE_HOME=$cache XDG_CACHE_HOME=$cache nix --extra-experimental-features "nix-command flakes" \
    eval --raw "git+file://$1#value" 2> "$work/log"
}
# nix_fails_for_the_missing_remote DIR: the evaluation fails because the removed remote is gone.
nix_fails_for_the_missing_remote() {
  if nix_value "$1" > /dev/null; then return 1; fi
  grep -q 'does not exist' "$work/log"
}
# nix_reads DIR CONTENTS: the flake's value is CONTENTS.
nix_reads() { test "$(nix_value "$1")" = "$2"; }
# nix_fails DIR: the evaluation fails.
nix_fails() { ! nix_value "$1" > /dev/null; }

if command -v nix > /dev/null 2>&1; then
  echo "using $(nix --version)"
  make_super nixsuper
  # A flake that reads a file out of its submodule, the way a project declares its submodules.
  printf '%s\n' '{ inputs.self.submodules = true; outputs = { self }: { value = builtins.readFile (self + "/sub/file.txt"); }; }' \
    > "$work/nixsuper/flake.nix"
  git -C "$work/nixsuper" add flake.nix
  git -C "$work/nixsuper" commit -q -m flake
  git clone -q "$work/nixsuper" "$work/nixclean"
  git -C "$work/nixclean" submodule update --init --recursive -q
  git clone -q "$work/nixsuper" "$work/nixdirty"
  step "$work/nixdirty" full .devops-nix-submodules x
  # The hosted default is shallow, so the shallow case is the one a hosted runner evaluates.
  git clone -q "$work/nixsuper" "$work/nixshallow"
  step "$work/nixshallow" shallow .devops-nix-submodules x
  git clone -q "$work/nixsuper" "$work/nixmissing"
  step "$work/nixmissing" full .devops-nix-submodules x
  rm -rf "$work/nixmissing/sub"
  # Checked while the remote still exists, so a failure here is the missing checkout, not the remote.
  expect "a marked tree whose checkout is missing: Nix fails, with the remote still there" \
    nix_fails "$work/nixmissing"
  mv "$work/nixsuper-sub" "$work/nixsuper-sub.away"
  expect "a clean tree with the remote gone: Nix fetches the submodule and fails for want of it" \
    nix_fails_for_the_missing_remote "$work/nixclean"
  expect "a marked tree with the remote gone: Nix reads the checkout" \
    nix_reads "$work/nixdirty" "contents of nixsuper-sub"
  expect "a shallow checkout, marked, with the remote gone: Nix reads the checkout" \
    nix_reads "$work/nixshallow" "contents of nixsuper-sub"
elif [ "${CHECKOUT_SUBMODULES_SELFTEST_REQUIRE_NIX:-0}" = 1 ]; then
  echo "FAIL  nix is not installed, and CHECKOUT_SUBMODULES_SELFTEST_REQUIRE_NIX=1"
  failures=$((failures + 1))
else
  echo "skip  nix is not installed"
fi

echo
if [ "$failures" -ne 0 ]; then
  echo "$failures check(s) failed"
  exit 1
fi
echo "all checks passed"
