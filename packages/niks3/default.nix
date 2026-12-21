# niks3 from nixpkgs, as the nix-cache action pushes with it, with one fix: an upload
# that S3 closes with 400 RequestTimeout is sent again. OVH's object storage closes an
# upload whose connection moved no data for 60 s, and answers with that 400; niks3 1.19
# retries 408 and 5xx but not it, so one slow part failed a whole push. Drop the patch
# once niks3 retries RequestTimeout itself.
{ niks3 }:
niks3.overrideAttrs (old: {
  patches = (old.patches or [ ]) ++ [ ./retry-s3-request-timeout.patch ];
  # nixpkgs tests only the commands, which have no tests: run the retry loop's,
  # the patch's own among them.
  postCheck = (old.postCheck or "") + ''
    go test ./client -run 'TestDoWithRetry|TestRetry' -count=1 -v
  '';
})
