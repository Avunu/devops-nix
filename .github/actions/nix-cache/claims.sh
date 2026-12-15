#!/usr/bin/env bash
# The claims of this job's GitHub OIDC token that a cache's push rule binds, printed and
# checked (the selftest's; nixos-cluster-orchestration's niks3 kind binds `repository` or
# `repository_owner_id`, `ref` and `event_name`). Prints the payload's claims, never the
# token. $1: the workflow file `job_workflow_ref` must name, e.g.
# .github/workflows/nix-cache-claims.yml.
set -euo pipefail
want_workflow="$1"
[ -n "${ACTIONS_ID_TOKEN_REQUEST_URL:-}" ] || { echo "::error::no OIDC token: the job needs id-token: write"; exit 1; }
token=$(curl -fsS -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
  --get --data-urlencode "audience=https://cache.example.com/selftest" "$ACTIONS_ID_TOKEN_REQUEST_URL" | jq -r .value)
echo "::add-mask::$token"
payload=$(cut -d. -f2 <<<"$token" | tr '_-' '/+')
while [ $(( ${#payload} % 4 )) -ne 0 ]; do payload+="="; done
claims=$(base64 -d <<<"$payload")
jq '{iss, aud, sub, repository, repository_id, repository_owner, repository_owner_id, ref, ref_type, event_name, workflow_ref, job_workflow_ref, runner_environment, exp, iat}' <<<"$claims"
fail=0
check() { # claim, expected
  got=$(jq -r --arg c "$1" '.[$c] // empty' <<<"$claims")
  if [ "$got" = "$2" ]; then echo "ok: $1 = $got"; else echo "::error::$1 is '$got', expected '$2'"; fail=1; fi
}
check iss https://token.actions.githubusercontent.com
check aud https://cache.example.com/selftest
check repository "$GITHUB_REPOSITORY"
check repository_owner_id "$GITHUB_REPOSITORY_OWNER_ID"
check ref "$GITHUB_REF"
check event_name "$GITHUB_EVENT_NAME"
case "$(jq -r .job_workflow_ref <<<"$claims")" in
  "$GITHUB_REPOSITORY/$want_workflow@"*) echo "ok: job_workflow_ref names $want_workflow" ;;
  *) echo "::error::job_workflow_ref does not name $want_workflow"; fail=1 ;;
esac
# A string: the cache's rule compares it as one (`bound_claims.repository_owner_id`).
[ "$(jq -r '.repository_owner_id | type' <<<"$claims")" = string ] || { echo "::error::repository_owner_id is not a string"; fail=1; }
exit $fail
