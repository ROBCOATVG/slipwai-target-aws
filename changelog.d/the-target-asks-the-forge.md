MINOR

**A project that has `scripts/forge.py` is configured through it.** `make bootstrap`, `./init`'s push and
`make promote` spoke GitHub and Gitea themselves — `gh` on one, the REST API and `GITEA_TOKEN` on the other —
and a forge was whatever the remote's host suggested. Where the project has the script its forge package
ships (slipwai's phase 26, forge contract 1), every forge call is that script's: `describe` says which forge
and whether a pipeline there signs in with OIDC or a stored key, `oidc-subject` the subject prefix the
deploy role trusts, `set-variable` and `set-secret` write the repository's configuration — a secret on
stdin, never in argv or a log line — `ensure-environment` the `staging` and `production` environments
(skipped where the forge has none, with a warning where OIDC is in use), `ensure-repo --private` the
repository `./init` pushes to, and `dispatch production.yml` what `make promote` starts. A forge script that
speaks another contract is refused before it is asked anything. The GitHub OIDC provider, its reuse across
an account and the bootstrap state stay this target's: nothing in `bootstrap/` changes.

**A project without `scripts/forge.py` does exactly what it did.** Its `gh` and Gitea code is kept as the
legacy path, and `make bootstrap FORGE=none` still asks no forge and prints the variables for a person.

**Catch-up:** none. A project gets `scripts/forge.py` when its forge is chosen (`slipwai forge use <name>`);
until then nothing changes.
