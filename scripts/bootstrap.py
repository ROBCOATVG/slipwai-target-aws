#!/usr/bin/env python3
"""`make bootstrap`: the one thing a person does so the pipeline can deploy — and it is one command.

The first commit carries the pipeline and the infrastructure, but something has to exist before the pipeline
can act: a place for state, an identity it may assume, repositories for its images, and the repository on the
forge configured to say where those are. This script does all of that from administrator credentials you
already hold, then tells you what to commit. Run it again after `add-service` (a new service needs an image
repository) or whenever the bootstrap stack changes; it is idempotent.

    make bootstrap                      # reads the repository from `git remote get-url origin`
    make bootstrap REPOSITORY=owner/name FORGE=github|gitea|none
    make bootstrap AUTO_PROMOTE=true|false  # whether a green commit reaches production by itself
    scripts/bootstrap.py --plan         # say what would be done and why, change nothing
    scripts/bootstrap.py push <url>     # what `./init` runs: create the repository on the forge if it is
                                        # missing, add it as `origin`, push main

What it decides for you, and how:

- **Where.** `AWS_REGION` from the environment, else the CLI's configured region, else `infra/region` — the
  answer a previous run wrote down; else, in a terminal, it asks once and writes that file for the next
  `make deploy` and `make bootstrap` (commit it with the state).
- **Who you are.** Whatever the `aws` CLI finds — a profile, SSO, environment variables (`AWS_PROFILE=<an
  administrator profile> make bootstrap`). Refuses if nothing does, and refuses *before applying anything* if
  that identity cannot create what the stack creates — a bucket, a role, a repository — naming the actions.
- **Which forge.** From the remote: `github.com` means the pipeline signs in with a short-lived OIDC token and
  no stored credential; any other host is treated as Gitea (or a forge without OIDC federation), which gets
  an IAM user whose only permission is to assume the deploy role, its key stored as repository secrets.
- **The GitHub OIDC provider.** An account holds one per issuer URL, so where the account already has
  GitHub's it is reused rather than created again — unless this project's own state already owns it, in
  which case it keeps owning it. A reused provider is never in this project's state: tearing one project
  down leaves every other project's trust standing.
- **Whether to auto-promote to production.** `true` — every commit that passes `verify` on `main` goes to
  staging and then straight on to production, which is the default and what this project was designed
  around. `false` — staging still deploys on every green push, and production moves only when somebody runs
  `make promote`, which promotes what staging is already running. Either way production costs the same once
  it exists; `false` is for a project that wants a person in between, or one that does not want to pay for
  production yet. From `AUTO_PROMOTE=`/`--auto-promote`, else `infra/auto-promote` — the answer a previous
  run wrote down; else, in a terminal, it asks once and writes that file. Written to the forge as the
  `AUTO_PROMOTE` variable, which is the only thing `deploy.yml` reads to decide.
- **The passphrase** encrypting the committed bootstrap state: `TF_VAR_state_passphrase` if set; else, where
  the state already exists, read back from the account — the stack keeps it as the SSM parameter
  `/<project>/bootstrap/state-passphrase`, a SecureString that only a signed-in identity allowed
  `ssm:GetParameter` on it can read; otherwise a new one is generated for a first run, printed once, and
  kept there by the apply. Keep the printed copy too: an account that is closed takes the parameter with it.
- **The repository's configuration**: variables (identifiers) and, on a forge without OIDC, secrets (the key).
  On GitHub it also creates the `staging` and `production` environments the deploy workflows name, each
  deployable from `main` and nothing else: the deploy role trusts the subject a job in an environment
  carries, and that subject names no branch, so the branch is said here instead (`ensure_environments`).

**How the forge is asked.** Where the project has `scripts/forge.py` — the script its forge package ships,
chosen once and recorded in `project.json` — every forge call is that script's: `describe` says which forge
and whether a pipeline there signs in with OIDC (`identity`), `oidc-subject` says the subject prefix the
trust names, `set-variable` and `set-secret` (the value on stdin, never in argv) write the configuration,
`ensure-environment` the two environments — where the forge answers "not here" (exit 3), nothing holds them
to `main` and the run says so — and `ensure-repo --private` makes the repository `push` pushes to. Nothing
in this file speaks a forge's API on that path. A project with no `scripts/forge.py`, made before forges
were packages, keeps the code it was given: `gh` on GitHub and the REST API on Gitea (`GITEA_TOKEN`, or
`--token`), under "The forge, without scripts/forge.py" below. `FORGE=none` on either path asks no forge
and prints the variables for a person to set.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "infra/bootstrap"
STATE = STACK / "terraform.tfstate"
# Where the account keeps the passphrase: a SecureString parameter the bootstrap stack writes, so a later
# `make bootstrap` — after `add-service`, or from somebody else's laptop — reads it back rather than asking
# a person to find it. Named after the project the way every resource is.
PASSPHRASE_PARAMETER = "/{project}/bootstrap/state-passphrase"
# Where the region is remembered once it has been decided, so it is asked once, not on every verb.
REGION_FILE = ROOT / "infra/region"
# The same, for whether a green commit is promoted to production by itself. Committed like the region, so a
# second `make bootstrap` — after `add-service`, or from somebody else's laptop — writes the answer this
# project already gave rather than silently putting it back to the default.
PROMOTE_FILE = ROOT / "infra/auto-promote"
PROMOTE_CHOICES = ("true", "false")

# What the pipeline reads, and which bootstrap output each comes from.
#
# `AUTO_PROMOTE` is the one variable that is not an output: it is a decision, not an identifier, and the
# only thing `.github/workflows/deploy.yml` reads to decide whether its production job runs. It is written
# on every run, so a project that has one is never left guessing from an absent variable.
PROMOTE_VARIABLE = "AUTO_PROMOTE"
VARIABLES = {
    "AWS_REGION": "region",
    "TOFU_STATE_BUCKET": "state_bucket",
    "AWS_DEPLOY_ROLE_ARN": "deploy_role_arn",
    "IMAGE_REGISTRY": "image_registry",
}
SECRETS = {
    "AWS_ACCESS_KEY_ID": "deploy_access_key_id",
    "AWS_SECRET_ACCESS_KEY": "deploy_secret_access_key",
}

# The one credential in this repository that the cloud did not issue. A project whose identity answer is
# Auth0 applies `infra/service/auth0.tf` with a machine-to-machine application's credentials, read from the
# environment by the provider. They are not outputs of the bootstrap stack — nothing here can create an
# Auth0 tenant — so they are asked for and stored, which is the whole of what this script does about them.
# Domain and client id are identifiers and go in as variables; the secret goes in as a secret.
AUTH0_VARIABLES = ("AUTH0_DOMAIN", "AUTH0_CLIENT_ID")
AUTH0_SECRETS = ("AUTH0_CLIENT_SECRET",)
AUTH0_PROMPTS = {
    "AUTH0_DOMAIN": "Auth0 tenant domain (for example example.eu.auth0.com)",
    "AUTH0_CLIENT_ID": "Auth0 machine-to-machine application client id",
    "AUTH0_CLIENT_SECRET": "Auth0 machine-to-machine application client secret",
}

# The two environments the deploy workflows name, which are the two `infra/service/variables.tf` admits.
# On GitHub they are created here rather than left to be created on first use, because an environment that
# nobody configured has no deployment branch policy — and the deploy role's trust names the subject GitHub
# writes for a job in one of them, which carries no branch (see `ensure_environments`).
ENVIRONMENTS = ("staging", "production")
# The only branch those environments may be deployed from, and the branch the trust's other subject names.
DEPLOY_BRANCH = "main"


# The forge contract this script speaks to `scripts/forge.py` in: its verbs, its JSON and its exit codes. A
# forge script describing another contract is refused before anything is asked of it.
FORGE_CONTRACT = 1
# `describe`'s `identity`, as the bootstrap stack's `deploy_with` names the same choice.
IDENTITIES = {"oidc": "oidc", "stored": "access-key"}
# What `scripts/forge.py` exits with when the forge does not do what it was asked: a step to skip, not a
# failure — the way environments are skipped on a forge that has none.
NOT_HERE = 3


# Every request to the forge names itself. The default `Python-urllib/3.x` agent is a banned signature on
# proxies that front a self-hosted forge — Cloudflare answers 403 with a body of `error code: 1010` before
# the forge sees the request at all — and that refusal looks exactly like a bad token until the body is read.
USER_AGENT = "slipwai-bootstrap"


class Failure(Exception):
    """Something this script can name, printed without a traceback."""


def run(command: list[str], *, capture: bool = False, env: dict | None = None, quiet: bool = False) -> str:
    if not quiet:
        print("+", " ".join(command), file=sys.stderr, flush=True)
    result = subprocess.run(command, text=True, env=env, stdout=subprocess.PIPE if capture else None, check=False)
    if result.returncode != 0:
        raise Failure(f"`{command[0]}` exited {result.returncode}")
    return result.stdout if capture else ""


def which(tool: str, why: str) -> None:
    if shutil.which(tool) is None:
        raise Failure(f"{tool} is not on the PATH; it is needed to {why} (infra/README.md)")


def remote_url() -> str | None:
    result = subprocess.run(["git", "remote", "get-url", "origin"], cwd=ROOT, text=True, capture_output=True)
    return result.stdout.strip() or None if result.returncode == 0 else None


def parse_remote(url: str) -> tuple[str, str, str]:
    """(scheme, host, owner/name) from an https or ssh remote."""
    ssh = re.fullmatch(r"(?:ssh://)?git@([^:/]+)[:/](.+?)(?:\.git)?/?", url)
    if ssh:
        return "https", ssh.group(1), ssh.group(2)
    parsed = urllib.parse.urlparse(url)
    if not parsed.netloc:
        raise Failure(f"cannot read a forge out of the remote {url!r}")
    host = parsed.netloc.rsplit("@", 1)[-1]
    path = parsed.path.strip("/").removesuffix(".git")
    if path.count("/") != 1:
        raise Failure(f"the remote {url!r} does not end in owner/name")
    return parsed.scheme or "https", host, path


def decide(args: argparse.Namespace) -> dict:
    """Everything the run depends on, worked out before anything is touched."""
    if forge_script().is_file() and args.forge != "none":
        return decide_with_forge(args)
    url = remote_url()
    if args.repository:
        repository, scheme, host = args.repository, "https", "github.com"
        if url:
            scheme, host, _ = parse_remote(url)
    elif url:
        scheme, host, repository = parse_remote(url)
    else:
        raise Failure(
            "this repository has no `origin` remote yet. The pipeline is configured on the forge, so push it "
            "first (`git remote add origin <url> && git push -u origin main`), or say which repository with "
            "`make bootstrap REPOSITORY=owner/name`"
        )
    forge = args.forge or ("github" if host.endswith("github.com") else "gitea")
    return {
        "repository": repository,
        "forge": forge,
        "forge_api": f"{scheme}://{host}/api/v1",
        "deploy_with": "oidc" if forge == "github" else "access-key",
        "region": region(ask=not args.plan),
        "auto_promote": auto_promote(args.auto_promote, ask=not args.plan),
    }


def decide_with_forge(args: argparse.Namespace) -> dict:
    """`decide`, where the project's `scripts/forge.py` says which forge this is and how a pipeline there
    signs in. `describe` asks no network, so `--plan` can say it too."""
    said = describe()
    repository = str(said.get("repository") or "")
    if args.repository and args.repository != repository:
        raise Failure(
            f"scripts/forge.py speaks for {repository or 'the origin remote'}, and REPOSITORY= names "
            f"{args.repository}: point `origin` at {args.repository} (`git remote set-url origin <url>`), or "
            "drop REPOSITORY="
        )
    if args.forge and args.forge != said.get("forge"):
        raise Failure(
            f"FORGE={args.forge} was asked for, and this project's scripts/forge.py is {said.get('forge')!r}'s: "
            f"choose the forge with `slipwai forge use {args.forge}`, or drop FORGE= (FORGE=none asks no forge)"
        )
    identity = said.get("identity")
    if identity not in IDENTITIES:
        raise Failure(f"scripts/forge.py describes its identity as {identity!r}, not oidc or stored: update the "
                      "forge package (`slipwai forge install`) and run again")
    return {
        "repository": repository,
        "forge": str(said.get("forge")),
        "forge_api": str(said.get("api") or ""),
        "forge_script": said,
        "deploy_with": IDENTITIES[identity],
        "region": region(ask=not args.plan),
        "auto_promote": auto_promote(args.auto_promote, ask=not args.plan),
    }


def configured_region() -> str | None:
    if shutil.which("aws") is None:
        return None
    result = subprocess.run(["aws", "configure", "get", "region"], text=True, capture_output=True)
    return result.stdout.strip() or None


def region(ask: bool) -> str | None:
    """The region, from the environment, the CLI's configuration, or the file a previous run wrote — else,
    in a terminal, asked once and written down for the verbs that follow."""
    found = os.environ.get("AWS_REGION") or configured_region()
    if not found and REGION_FILE.is_file():
        found = REGION_FILE.read_text(encoding="utf-8").strip() or None
    if not found and ask and sys.stdin.isatty():
        found = input("AWS region for this project (for example eu-west-2): ").strip() or None
        if found:
            REGION_FILE.write_text(found + "\n", encoding="utf-8")
            print(f"+ wrote {REGION_FILE.relative_to(ROOT)} — commit it with the state", file=sys.stderr)
    return found


def auto_promote(given: str | None, ask: bool) -> str:
    """Whether a green commit is promoted to production by itself: what was asked for, else what a previous
    run wrote down, else — in a terminal — asked once and written down; else the default, which is yes.

    Asked here rather than at generation time because it is not part of the project's shape: it is a fact
    about the account this repository deploys to, it changes on the day somebody runs `make promote`, and
    nothing has cost a penny until this script runs. Asked here rather than in `./init` because this is the
    script that knows whether the answer is already written down.

    `ask` is false under `--plan`, which says what would be done and writes nothing — so the answer is still
    worked out and reported, and the file is left for the run that means it.
    """
    if given:
        # Held to PROMOTE_CHOICES by argparse, which `make bootstrap AUTO_PROMOTE=…` also goes through.
        found = given
    elif PROMOTE_FILE.is_file() and PROMOTE_FILE.read_text(encoding="utf-8").strip() in PROMOTE_CHOICES:
        return PROMOTE_FILE.read_text(encoding="utf-8").strip()
    elif ask and sys.stdin.isatty():
        print(
            "\nAuto-promote means every commit that passes verify on main goes to staging and then "
            "straight on to production, which is what this project was designed around.\nSay no and "
            "staging still deploys on every green push, while production waits for `make promote` — the "
            "same images, when you say so — and is not created at all until the first one.\nEither costs "
            "the same once production exists.",
            file=sys.stderr,
        )
        answer = input("Auto-promote to production? [Y/n]: ").strip().lower()
        found = "false" if answer[:1] == "n" else "true"
    else:
        found = "true"
    if ask:
        PROMOTE_FILE.write_text(found + "\n", encoding="utf-8")
        print(f"+ wrote {PROMOTE_FILE.relative_to(ROOT)} = {found} — commit it with the state", file=sys.stderr)
    return found


def project_name() -> str:
    """The project's name, from the tfvars the stack reads it from."""
    return str(json.loads((STACK / "project.auto.tfvars.json").read_text(encoding="utf-8"))["project"])


def parameter_name() -> str:
    return PASSPHRASE_PARAMETER.format(project=project_name())


def kept_passphrase(env: dict) -> str | None:
    """The passphrase the account keeps, or nothing where it has none — a project bootstrapped before the
    stack kept one, or a sign-in that may not read it — so the caller can say what to do instead."""
    found = subprocess.run(
        ["aws", "ssm", "get-parameter", "--name", parameter_name(), "--with-decryption",
         "--query", "Parameter.Value", "--output", "text"],
        text=True, capture_output=True, env=env,
    )
    return found.stdout.strip() or None if found.returncode == 0 else None


def passphrase(env: dict) -> tuple[str, bool]:
    """The state passphrase, and whether it was made just now."""
    given = os.environ.get("TF_VAR_state_passphrase")
    if given:
        return given, False
    if STATE.exists():
        kept = kept_passphrase(env)
        if kept:
            print(f"passphrase read back from the account ({parameter_name()})", file=sys.stderr)
            return kept, False
        raise Failure(
            "infra/bootstrap/terraform.tfstate exists and is encrypted, and the account has no readable copy of "
            f"its passphrase at {parameter_name()}: set TF_VAR_state_passphrase to the passphrase it was created "
            "with before running again"
        )
    return secrets.token_urlsafe(32), True


def uses_auth0() -> bool:
    """Whether any service in this project answered an identity axis with Auth0.

    Read from the same `project.auto.tfvars.json` the stack reads, so the question is answered by what was
    generated rather than by a flag somebody has to remember to pass.
    """
    data = ROOT / "infra/service/project.auto.tfvars.json"
    if not data.is_file():
        return False
    services = json.loads(data.read_text(encoding="utf-8")).get("services", {})
    return any(service.get(axis) == "auth0" for service in services.values() for axis in ("auth", "users"))


def auth0_credentials(ask: bool) -> dict[str, str]:
    """The three values the Auth0 provider needs, from the environment or — in a terminal — asked for.

    Nothing is written to disk: two of them are identifiers this script is about to put on the forge, and
    the third is a credential that belongs nowhere else. A value already in the environment is taken as
    given, so a second run is not a second interrogation, and CI never reaches this code at all.
    """
    found: dict[str, str] = {}
    for name in (*AUTH0_VARIABLES, *AUTH0_SECRETS):
        value = os.environ.get(name, "").strip()
        if not value and ask and sys.stdin.isatty():
            value = input(f"{AUTH0_PROMPTS[name]}: ").strip()
        if not value:
            raise Failure(
                f"{name} is not set, and this project answered an identity axis with Auth0.\n"
                "Create the tenant and one machine-to-machine application authorised for the Auth0\n"
                "Management API, then set AUTH0_DOMAIN, AUTH0_CLIENT_ID and AUTH0_CLIENT_SECRET and run\n"
                "this again. infra/README.md says what the application needs to be allowed to do."
            )
        found[name] = value
    return found


def outputs(env: dict) -> dict:
    raw = json.loads(run(["tofu", f"-chdir={STACK}", "output", "-json"], capture=True, env=env, quiet=True))
    return {name: value["value"] for name, value in raw.items()}


# ── The account ────────────────────────────────────────────────────────────────────────────────────────

# What the bootstrap stack creates, as the actions an identity has to be allowed. Checked against the caller
# before the apply, because a plan that fails halfway on AccessDenied leaves the state — and the passphrase —
# in a worse place than a refusal does.
NEEDED_ACTIONS = [
    "s3:CreateBucket",
    "ssm:PutParameter",
    "iam:CreateRole",
    "iam:CreateUser",
    "iam:CreateOpenIDConnectProvider",
    "ecr:CreateRepository",
]


def principal_arn(identity: dict) -> str:
    """The IAM principal to simulate: the user itself, or the role behind an assumed-role session."""
    arn = identity["Arn"]
    if ":assumed-role/" in arn:
        account = identity["Account"]
        role = arn.split(":assumed-role/", 1)[1].split("/", 1)[0]
        return f"arn:aws:iam::{account}:role/{role}"
    return arn


GITHUB_ISSUER = "token.actions.githubusercontent.com"
#: The provider's address in this stack, as `tofu state list` prints it.
PROVIDER_ADDRESS = "aws_iam_openid_connect_provider.github"


def existing_github_provider(env: dict) -> str | None:
    """The account's GitHub OIDC provider, or nothing where it has none — or where the CLI cannot say."""
    found = subprocess.run(["aws", "iam", "list-open-id-connect-providers", "--output", "json"],
                           text=True, capture_output=True, env=env)
    if found.returncode != 0:
        return None
    try:
        rows = json.loads(found.stdout or "{}").get("OpenIDConnectProviderList", [])
    except ValueError:
        return None
    return next((str(row["Arn"]) for row in rows if str(row.get("Arn", "")).endswith(f"/{GITHUB_ISSUER}")), None)


def owns_github_provider(env: dict) -> bool:
    """Whether this project's own state already holds the provider — a first project, bootstrapped before
    the account had one. Told to reuse the account's, the apply would destroy its own and every trust in
    the account with it, so such a project keeps creating (which is to say keeping) it."""
    if not STATE.exists():
        return False
    listed = subprocess.run(["tofu", f"-chdir={STACK}", "state", "list"], text=True, capture_output=True, env=env)
    return listed.returncode == 0 and any(line.strip().startswith(PROVIDER_ADDRESS) for line in listed.stdout.splitlines())


def reused_provider(deploy_with: str, env: dict) -> str:
    """The provider ARN the apply is told to reuse, or empty where it creates — or keeps — its own."""
    if deploy_with != "oidc":
        return ""
    existing = existing_github_provider(env)
    if not existing:
        return ""
    if owns_github_provider(env):
        print(f"this project's state owns the account's GitHub OIDC provider ({existing}); kept, as before",
              file=sys.stderr)
        return ""
    print(f"the account already has a GitHub OIDC provider ({existing}): reused, not created, and not this "
          f"project's to destroy", file=sys.stderr)
    return existing


def check_permissions(identity: dict, deploy_with: str, creating_provider: bool = True) -> None:
    """Refuse before the apply when the caller cannot create what the stack creates.

    A simulation the caller is not allowed to run is not a denial: the check is skipped with a note, and the
    apply says what it finds.
    """
    actions = [a for a in NEEDED_ACTIONS if not (a == "iam:CreateUser" and deploy_with != "access-key")
               and not (a == "iam:CreateOpenIDConnectProvider" and (deploy_with != "oidc" or not creating_provider))]
    result = subprocess.run(
        ["aws", "iam", "simulate-principal-policy", "--policy-source-arn", principal_arn(identity),
         "--action-names", *actions, "--output", "json"],
        text=True, capture_output=True,
    )
    if result.returncode != 0:
        print("(could not check this identity's permissions ahead; the apply will say)", file=sys.stderr)
        return
    denied = [
        r["EvalActionName"] for r in json.loads(result.stdout).get("EvaluationResults", [])
        if r.get("EvalDecision") != "allowed"
    ]
    if denied:
        raise Failure(
            f"{identity['Arn']} is not allowed to {', '.join(denied)}, and bootstrapping needs an administrator "
            "of the account: sign in as one (for example `AWS_PROFILE=<admin profile> make bootstrap`) and run "
            "again. Nothing was applied."
        )


# ── The forge, through scripts/forge.py ────────────────────────────────────────────────────────────────


def forge_script() -> Path:
    """The script the project's forge package ships. Its presence is the whole test: a project made before
    forges were packages has none, and takes the code below the next heading, unchanged."""
    return ROOT / "scripts/forge.py"


def forge(verb: str, *arguments: str, stdin: str = "") -> tuple[int, object, str]:
    """Run `scripts/forge.py <verb>` from the project's root: (exit code, the JSON it printed, its reason).

    A secret goes in on stdin and nowhere else, so it is never in this process's argv, nor in the line
    printed for the command. stdin is always a pipe, so a verb with nothing to read cannot read the
    terminal. Exit 2 is a forge script that does not know the verb as this target asks it — one older than
    the contract — and that is said here, once, rather than at every caller.
    """
    print("+ scripts/forge.py", " ".join([verb, *arguments]), file=sys.stderr, flush=True)
    result = subprocess.run(
        [sys.executable, str(forge_script()), verb, *arguments],
        cwd=ROOT, input=stdin, text=True, capture_output=True,
    )
    lines = result.stderr.strip().splitlines()
    if result.returncode == 0:
        if result.stderr.strip():
            print(result.stderr.rstrip(), file=sys.stderr)
        try:
            return 0, json.loads(result.stdout or "{}"), ""
        except ValueError as error:
            raise Failure(f"scripts/forge.py {verb} printed something that is not JSON: update the forge "
                          "package (`slipwai forge install`) and run again") from error
    reason = lines[-1] if lines else f"exited {result.returncode}"
    if result.returncode == 2:
        raise Failure(f"scripts/forge.py does not take `{verb}` as this target asks it ({reason}): update the "
                      "forge package (`slipwai forge install`) and run again")
    return result.returncode, None, reason


def describe() -> dict:
    """`describe`: which forge, which repository, how a pipeline there signs in. No network. Its `contract`
    is read before anything else, because a target and a forge are two packages with no keel between them."""
    code, said, reason = forge("describe")
    if code != 0 or not isinstance(said, dict):
        raise Failure(f"scripts/forge.py describe: {reason or 'printed no description'}")
    if said.get("contract") != FORGE_CONTRACT:
        raise Failure(
            f"scripts/forge.py speaks forge contract {said.get('contract')!r} and this target speaks "
            f"{FORGE_CONTRACT}: install a target and a forge made for the same contract, then run again"
        )
    return said


def forge_subject_prefix(repository: str) -> str:
    """`oidc-subject`'s prefix: what the forge will put at the head of the `sub` claim of this repository's
    tokens — `repo:owner/name`, or the immutable `repo:owner@<id>/name@<id>` form an organisation can turn on.

    The trust in `infra/bootstrap` is GitHub's issuer and nobody else's, and stays that way here, so a forge
    that federates under another issuer is refused before the apply rather than given a trust its tokens
    cannot meet. A forge that cannot say falls back to the name form, and says so, as GitHub's lookup did.
    """
    default = f"repo:{repository}"
    code, said, reason = forge("oidc-subject")
    if code != 0 or not isinstance(said, dict):
        print(f"! the forge could not say {repository}'s OIDC subject prefix ({reason}); trusting {default}. If "
              "the pipeline cannot assume the deploy role, run `python3 scripts/forge.py oidc-subject` and "
              "run again.", file=sys.stderr)
        return default
    issuer = str(said.get("issuer") or "").removeprefix("https://").rstrip("/")
    if issuer and issuer != GITHUB_ISSUER:
        raise Failure(
            f"the forge issues OIDC tokens as {said.get('issuer')}, and this target trusts {GITHUB_ISSUER} "
            "alone: bootstrap with a stored key instead (`make bootstrap FORGE=none`, then set what it prints)"
        )
    prefix = str(said.get("subject_prefix") or "") or default
    if prefix != default:
        print(f"+ the forge issues tokens for {repository} as {prefix}; the trust names that", file=sys.stderr)
    return prefix


def configure_with_forge(decision: dict, variables: dict[str, str], secret_values: dict[str, str]) -> None:
    """Write the configuration with `set-variable` and `set-secret`, and the two environments with
    `ensure-environment`. A forge that keeps no variables or secrets (exit 3) has them printed for a person
    instead; one with no environments is skipped, and where the pipeline signs in with OIDC the run says
    what that leaves unguarded."""
    repository = decision["repository"]
    by_hand: dict[str, str] = {}
    secrets_by_hand: list[str] = []
    for name, value in variables.items():
        code, _, reason = forge("set-variable", name, value)
        if code == NOT_HERE:
            by_hand[name] = value
        elif code:
            raise Failure(f"scripts/forge.py set-variable {name}: {reason}")
    for name, value in secret_values.items():
        code, _, reason = forge("set-secret", name, stdin=value)
        if code == NOT_HERE:
            secrets_by_hand.append(name)
        elif code:
            raise Failure(f"scripts/forge.py set-secret {name}: {reason}")
    if by_hand or secrets_by_hand:
        # Named from the constants rather than from the values' own mapping: only a name is printed, and
        # the line that prints it never holds anything a secret was read into.
        print_for_a_person(by_hand, [known for known in (*SECRETS, *AUTH0_SECRETS) if known in secrets_by_hand],
                           "this forge keeps no variables or secrets")
    for environment in ENVIRONMENTS:
        code, _, reason = forge("ensure-environment", environment, "--branch", DEPLOY_BRANCH)
        if code == NOT_HERE:
            if decision["deploy_with"] == "oidc":
                print(f"! {decision['forge']} has no environments, so nothing there holds {environment} to "
                      f"{DEPLOY_BRANCH}: the deploy role trusts `…:environment:{environment}` from {repository}, "
                      "and a job on any branch can claim it.", file=sys.stderr)
            continue
        if code:
            # Reported and not raised, as `ensure_environments` does: the account is bootstrapped by now.
            print(f"! could not configure the {environment} environment of {repository}: {reason}.\n"
                  f"  Until it deploys from {DEPLOY_BRANCH} only, a job on any branch can claim it. Set it by "
                  "hand in the forge's settings, or fix what the line above names and run again.", file=sys.stderr)
            continue
        print(f"+ {repository}: environment {environment} deploys from {DEPLOY_BRANCH} only", file=sys.stderr)


def push_with_forge(url: str) -> None:
    """`push`, where the forge package makes the repository: `ensure-repo --private`, then `git push`."""
    code, said, reason = forge("ensure-repo", "--private", "--remote", url)
    if code == NOT_HERE:
        raise Failure(f"this forge does not create repositories: create {url}, private, and run again")
    if code:
        raise Failure(f"scripts/forge.py ensure-repo: {reason}")
    if isinstance(said, dict) and said.get("created"):
        print(f"+ created {said.get('repository') or url} (private)", file=sys.stderr)
    if remote_url() is None:
        run(["git", "remote", "add", "origin", url])
    run(["git", "push", "-u", "origin", "main"])


def print_for_a_person(variables: dict[str, str], secret_names, why: str) -> None:
    print(f"\n{why}; set these on yours:", file=sys.stderr)
    for name, value in variables.items():
        print(f"  variable {name} = {value}")
    for name in secret_names:
        where = (f"from `tofu -chdir=infra/bootstrap output -raw {SECRETS[name]}`" if name in SECRETS
                 else "the value you gave")
        print(f"  secret   {name} = ({where})")


# ── The forge, without scripts/forge.py ────────────────────────────────────────────────────────────────
#
# The legacy path: a project made before forges were packages has no `scripts/forge.py`, and keeps exactly
# what it was given — `gh` on GitHub, the REST API on Gitea. Nothing is added here; it goes when the schema
# that stops such projects does.


def github_subject_prefix(repository: str) -> str:
    """The prefix GitHub will put in the `sub` claim of tokens this repository's workflows ask for.

    Usually `repo:owner/name`, but an organisation can have the immutable form enabled, and then it is
    `repo:owner@<owner id>/name@<repo id>` — the same repository, spelled so a rename cannot hand the trust
    to someone else. The trust policy has to match whichever one the token will carry, so ask rather than
    assume: `sub_claim_prefix` from the repository's OIDC customization endpoint is the answer. If the
    endpoint cannot be reached or the token is not allowed to read it, fall back to the name form and say so
    — a wrong guess here is a pipeline that cannot assume the role, with a trust policy that reads correctly.
    """
    default = f"repo:{repository}"
    if shutil.which("gh") is None:
        return default
    result = subprocess.run(
        ["gh", "api", f"/repos/{repository}/actions/oidc/customization/sub"], text=True, capture_output=True,
    )
    prefix = ""
    if result.returncode == 0:
        try:
            prefix = json.loads(result.stdout).get("sub_claim_prefix") or ""
        except json.JSONDecodeError:
            prefix = ""
    if not prefix:
        print(
            f"! could not read {repository}'s OIDC subject prefix from GitHub; trusting {default}. If the "
            "pipeline cannot assume the deploy role, check `gh api "
            f"/repos/{repository}/actions/oidc/customization/sub` and run again.",
            file=sys.stderr,
        )
        return default
    if prefix != default:
        print(f"+ GitHub issues tokens for {repository} as {prefix}; the trust names that", file=sys.stderr)
    return prefix


def configure_github(repository: str, variables: dict[str, str], secret_values: dict[str, str]) -> None:
    which("gh", "configure the GitHub repository; `gh auth login` first")
    for name, value in variables.items():
        run(["gh", "variable", "set", name, "--repo", repository, "--body", value])
    for name, value in secret_values.items():
        subprocess.run(["gh", "secret", "set", name, "--repo", repository], input=value, text=True, check=True)
        print("+ gh secret set", name, "--repo", repository, "(value withheld)", file=sys.stderr)
    # Only here, and not in `configure_gitea`: environments are a GitHub API Gitea does not implement, and on
    # Gitea the pipeline signs in with a key rather than a token whose subject names an environment, so there
    # is nothing there for a branch policy to hold. The whole step is GitHub's, and skipped rather than
    # attempted-and-forgiven elsewhere.
    ensure_environments(repository)


def gh_api(method: str, path: str, payload: dict | None = None) -> subprocess.CompletedProcess:
    """A REST call through `gh`, which carries the authentication `gh auth login` already set up.

    Not `run`: these calls are allowed to fail. `gh api` exits non-zero on any status GitHub refuses with,
    and what a refusal means here is worth saying in words rather than as a traceback. stdin is always a
    pipe, so a call with no body cannot end up reading the terminal.
    """
    command = ["gh", "api", "--method", method, path]
    if payload is not None:
        command += ["--input", "-"]
    print("+", " ".join(command), file=sys.stderr, flush=True)
    return subprocess.run(
        command, input=json.dumps(payload) if payload is not None else "", text=True, capture_output=True,
    )


def ensure_environments(repository: str) -> None:
    """Create `staging` and `production` on GitHub, each deployable from `main` and nothing else.

    The deploy role's trust has to name the subject GitHub puts in the token, and for a job that declares an
    `environment:` that is `<prefix>:environment:<name>` — not the `:ref:refs/heads/main` form a job without
    one gets. Trusting those two subjects is what lets the deploy jobs assume the role at all; it also gives
    away the property the ref form carried for free, because an environment subject says nothing about the
    branch. Without what this function does, any branch could declare `environment: staging` and be the
    deploy role — and `rollback.yml` is a `workflow_dispatch`, which is run from a branch by choosing one.

    So the branch is put back on the forge: an environment with a deployment branch policy naming `main`
    makes GitHub refuse to start a job pointed at it from anywhere else, which means no such token is ever
    minted. The two halves are one change and neither stands alone.

    `custom_branch_policies`, not `protected_branches`. The latter admits whatever branches happen to carry a
    protection rule, which in the repository `./init` has just created is none — every deploy refused, and
    for a reason that reads like the bug this replaced — and it widens by itself the day somebody protects a
    second branch. A custom policy naming `main` says main, and goes on saying it.

    Idempotent, because `make bootstrap` is run again after `add-service` and whenever the stack changes: an
    environment already on this policy is not rewritten, and the branch is added only when it is not already
    named. A failure is reported and not raised — the account is bootstrapped by this point, and a refusal here
    (environment protection rules need a paid plan on a private repository, and a token needs `repo`) is a
    thing to go and finish in Settings, not a reason to leave the state of the run in doubt.
    """
    for environment in ENVIRONMENTS:
        path = f"/repos/{repository}/environments/{environment}"
        # Read before writing, because that PUT is a replace: what it is not given, the environment loses.
        # An environment already on custom branch policies is one this has configured, and possibly one
        # somebody has since added reviewers or a wait timer to, so it is left exactly as it is and only its
        # branch list is checked below. One that has never been configured — the state GitHub leaves an
        # environment created on first use in — is written.
        found = gh_api("GET", path)
        configured = False
        if found.returncode == 0:
            try:
                policy = json.loads(found.stdout).get("deployment_branch_policy") or {}
            except json.JSONDecodeError:
                policy = {}
            configured = bool(policy.get("custom_branch_policies"))
        made = found if configured else gh_api(
            "PUT", path,
            {"deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}},
        )
        if made.returncode != 0:
            print(
                f"! could not configure the {environment} environment of {repository}: "
                f"{made.stderr.strip().splitlines()[-1] if made.stderr.strip() else 'gh failed'}.\n"
                f"  The deploy role trusts `…:environment:{environment}` from this repository, and until that "
                f"environment only deploys from {DEPLOY_BRANCH}, a job on any branch can claim it. Set it by "
                "hand under Settings → Environments, or check this token's scopes and run again.",
                file=sys.stderr,
            )
            continue
        policies = f"{path}/deployment-branch-policies"
        listed = gh_api("GET", policies)
        named = []
        if listed.returncode == 0:
            try:
                named = [branch.get("name") for branch in json.loads(listed.stdout).get("branch_policies", [])]
            except json.JSONDecodeError:
                named = []
        if DEPLOY_BRANCH in named:
            print(f"+ {repository}: environment {environment} deploys from {DEPLOY_BRANCH} only", file=sys.stderr)
            continue
        added = gh_api("POST", policies, {"name": DEPLOY_BRANCH, "type": "branch"})
        if added.returncode != 0:
            print(
                f"! {repository}: the {environment} environment exists but naming {DEPLOY_BRANCH} as the only "
                f"branch that may deploy to it failed: "
                f"{added.stderr.strip().splitlines()[-1] if added.stderr.strip() else 'gh failed'}",
                file=sys.stderr,
            )
            continue
        print(f"+ {repository}: environment {environment} deploys from {DEPLOY_BRANCH} only", file=sys.stderr)


def gitea(api: str, token: str, method: str, path: str, payload: dict | None = None) -> int:
    request = urllib.request.Request(
        f"{api}{path}", method=method, data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"token {token}", "Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status
    except urllib.error.HTTPError as error:
        with error:  # the status is all this asks for; the body is closed rather than left to the collector
            return error.code
    except urllib.error.URLError as error:
        raise Failure(f"cannot reach the forge at {api}: {error.reason}") from error


def configure_gitea(api: str, repository: str, token: str | None, variables: dict[str, str], secret_values: dict[str, str]) -> None:
    if not token:
        raise Failure(
            f"a Gitea token is needed to configure {repository} on {api}: set GITEA_TOKEN (a token with "
            "repository write access), or pass --token"
        )
    for name, value in variables.items():
        path = f"/repos/{repository}/actions/variables/{name}"
        # Created with POST, updated with PUT; the GET tells which.
        exists = gitea(api, token, "GET", path) == 200
        status = gitea(api, token, "PUT" if exists else "POST", path, {"name": name, "value": value})
        if status >= 300:
            raise Failure(f"Gitea answered {status} setting variable {name}")
        print(f"+ {repository}: variable {name} = {value}", file=sys.stderr)
    for name, value in secret_values.items():
        status = gitea(api, token, "PUT", f"/repos/{repository}/actions/secrets/{name}", {"data": value})
        if status >= 300:
            raise Failure(f"Gitea answered {status} setting secret {name}")
        print(f"+ {repository}: secret {name} (value withheld)", file=sys.stderr)


# ── Pushing to a repository that may not exist yet ────────────────────────────────────────────────────


def ensure_repository(scheme: str, host: str, repository: str, token: str | None) -> None:
    """Create the repository on the forge when it is not there, private, so the first push has a target."""
    owner, name = repository.split("/", 1)
    if host.endswith("github.com"):
        which("gh", "create the repository on GitHub; `gh auth login` first")
        exists = subprocess.run(["gh", "repo", "view", repository], capture_output=True).returncode == 0
        if not exists:
            run(["gh", "repo", "create", repository, "--private"])
        return
    api = f"{scheme}://{host}/api/v1"
    if not token:
        raise Failure(f"a Gitea token is needed to create or check {repository} on {host}: set GITEA_TOKEN")
    # Only a 404 means the repository is not there. Anything else answered — a rejected token, a proxy
    # refusing the request — is a reason to stop and say so, not a reason to try creating what may exist.
    looked = gitea(api, token, "GET", f"/repos/{repository}")
    if looked == 200:
        return
    if looked != 404:
        hint = " — check GITEA_TOKEN is valid and has read:repository" if looked in (401, 403) else ""
        raise Failure(f"the forge at {api} answered {looked} for {repository}, so whether it exists is unknown{hint}")
    me = json.loads(fetch_json(api, token, "/user"))
    path = "/user/repos" if me.get("login") == owner else f"/orgs/{owner}/repos"
    status = gitea(api, token, "POST", path, {"name": name, "private": True, "default_branch": "main"})
    if status >= 300:
        raise Failure(f"Gitea answered {status} creating {repository}")
    print(f"+ created {repository} on {host} (private)", file=sys.stderr)


def fetch_json(api: str, token: str, path: str) -> str:
    request = urllib.request.Request(
        f"{api}{path}", headers={"Authorization": f"token {token}", "User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.read().decode()
    # An answered status is not an unreachable forge, and saying so sends whoever reads it to the network
    # when the answer is in the body: a rejected token, or a proxy refusing the request before the forge.
    except urllib.error.HTTPError as error:
        # Closed once read, the way `gitea` above closes the one it only takes a status from.
        with error:
            detail = error.read().decode(errors="replace").strip()[:200]
        hint = " — check GITEA_TOKEN is valid and has read:user" if error.code in (401, 403) else ""
        raise Failure(f"the forge at {api} answered {error.code} for {path}: {detail or error.reason}{hint}") from error
    except urllib.error.URLError as error:
        raise Failure(f"cannot reach the forge at {api}: {error.reason}") from error


def push(url: str, token: str | None) -> None:
    """Make `url` this repository's `origin` — creating it on the forge if need be — and push `main`."""
    if forge_script().is_file():
        push_with_forge(url)
        return
    scheme, host, repository = parse_remote(url)
    ensure_repository(scheme, host, repository, token)
    if remote_url() is None:
        run(["git", "remote", "add", "origin", url])
    run(["git", "push", "-u", "origin", "main"])


# ── The run ────────────────────────────────────────────────────────────────────────────────────────────


def plan(decision: dict) -> None:
    key = decision["deploy_with"] == "access-key"
    asked = decision.get("forge_script")
    if asked:
        where = f"asked through scripts/forge.py, {decision['forge_api'] or 'no API'}"
    else:
        where = "via the gh CLI" if decision["forge"] == "github" else decision["forge_api"]
    print(f"repository   {decision['repository']} on {decision['forge']} ({where})")
    print(f"region       {decision['region'] or '(unset: export AWS_REGION, or `aws configure set region`)'}")
    print(f"pipeline     {'signs in with an OIDC token; no credential is stored' if not key else 'signs in with an IAM user key, stored as repository secrets, and assumes the deploy role'}")
    print("apply        infra/bootstrap: state bucket, deploy role, image repositories" + (", the deploy user and its key" if key else ", the GitHub OIDC trust — on the provider the account already has, or one created for it"))
    print(f"auto-promote {decision['auto_promote']}: " + (
        "every commit that passes verify on main is deployed to staging and then production"
        if decision["auto_promote"] == "true"
        else "staging on every green push; production only when `make promote` says so"
    ))
    print("configure    variables " + ", ".join([*VARIABLES, PROMOTE_VARIABLE]) + (" and secrets " + ", ".join(SECRETS) if key else ""))
    if asked:
        if "environments" in (asked.get("capabilities") or []):
            print("environments " + " and ".join(ENVIRONMENTS) + f", each deploying from {DEPLOY_BRANCH} only")
        elif not key:
            print(f"environments none on {decision['forge']}: nothing there holds staging and production to "
                  f"{DEPLOY_BRANCH}")
    elif decision["forge"] == "github":
        print("environments " + " and ".join(ENVIRONMENTS) + f", each deploying from {DEPLOY_BRANCH} only")
    print("passphrase   " + (
        "TF_VAR_state_passphrase, as set" if os.environ.get("TF_VAR_state_passphrase")
        else f"generated now, printed once and kept in the account at {parameter_name()}" if not STATE.exists()
        else f"read back from the account ({parameter_name()}); TF_VAR_state_passphrase overrides it"))


def bootstrap(args: argparse.Namespace) -> None:
    decision = decide(args)
    if args.plan:
        plan(decision)
        return
    which("tofu", "apply the bootstrap stack")
    which("aws", "sign in to the account")
    if not decision["region"]:
        raise Failure("no region: export AWS_REGION, `aws configure set region <region>`, or write it to infra/region")
    identity = json.loads(run(["aws", "sts", "get-caller-identity", "--output", "json"], capture=True))
    print(f"account {identity['Account']} as {identity['Arn']}, region {decision['region']}", file=sys.stderr)
    env = {**os.environ, "AWS_REGION": decision["region"]}
    check_permissions(identity, decision["deploy_with"],
                      creating_provider=existing_github_provider(env) is None)
    phrase, fresh = passphrase(env)
    if fresh:
        # Before the apply, not after: a failed first apply still writes an encrypted state, and a passphrase
        # only shown on success would be one nobody has.
        print(
            f"\nThe committed bootstrap state will be encrypted with a passphrase generated now. The apply keeps "
            f"it in the account as the SSM parameter {parameter_name()}, and a later `make bootstrap` signed in "
            f"there reads it back. Keep this copy too — an account that is closed takes the parameter with it:\n"
            f"  TF_VAR_state_passphrase={phrase}\n",
            file=sys.stderr,
        )
    env["TF_VAR_state_passphrase"] = phrase
    if decision.get("forge_script"):
        subject_prefix = forge_subject_prefix(decision["repository"]) if decision["deploy_with"] == "oidc" else ""
    else:
        subject_prefix = github_subject_prefix(decision["repository"]) if decision["forge"] == "github" else ""
    run(["tofu", f"-chdir={STACK}", "init", "-input=false"], env=env)
    # After `init` and with the passphrase in the environment, because the one question this answers that
    # the CLI cannot — does this project's own state hold the provider — is read from the encrypted state.
    reused = reused_provider(decision["deploy_with"], env)
    run([
        "tofu", f"-chdir={STACK}", "apply", "-input=false", "-auto-approve",
        f"-var=repository={decision['repository']}", f"-var=deploy_with={decision['deploy_with']}",
        f"-var=oidc_subject_prefix={subject_prefix}", f"-var=github_oidc_provider_arn={reused}",
    ], env=env)
    found = outputs(env)
    variables = {name: str(found[output]) for name, output in VARIABLES.items()}
    variables[PROMOTE_VARIABLE] = decision["auto_promote"]
    secret_values = {
        name: str(found[output]) for name, output in SECRETS.items() if found.get(output)
    }
    if uses_auth0():
        given = auth0_credentials(ask=True)
        variables.update({name: given[name] for name in AUTH0_VARIABLES})
        secret_values.update({name: given[name] for name in AUTH0_SECRETS})
    if decision.get("forge_script"):
        configure_with_forge(decision, variables, secret_values)
    elif decision["forge"] == "github":
        configure_github(decision["repository"], variables, secret_values)
    elif decision["forge"] == "gitea":
        configure_gitea(decision["forge_api"], decision["repository"], args.token or os.environ.get("GITEA_TOKEN"), variables, secret_values)
    else:
        print("\nno forge to configure; set these on yours:", file=sys.stderr)
        for name, value in variables.items():
            print(f"  variable {name} = {value}")
        for name in secret_values:
            print(f"  secret   {name} = (from `tofu -chdir=infra/bootstrap output -raw {SECRETS[name]}`)")
    print("\nbootstrapped. Now:")
    if fresh:
        print(f"  1. Keep the passphrase printed above (TF_VAR_state_passphrase={phrase}); the account keeps it at "
              f"{parameter_name()}, and this is the copy for the day it cannot.")
    print(
        "  2. git add infra/bootstrap/terraform.tfstate infra/bootstrap/.terraform.lock.hcl infra/region "
        "infra/auto-promote && git commit"
    )
    if decision["auto_promote"] == "true":
        print("  3. git push — the pipeline builds, deploys staging, then production, and proves each.")
    else:
        print("  3. git push — the pipeline builds, deploys staging and proves it. Production is not created.")
        print("  4. `make promote` when you want production: it deploys what staging is running, and proves it.")


def main(argv: list[str]) -> int:
    if argv[:1] == ["push"]:
        try:
            if len(argv) != 2:
                raise Failure("push takes the repository URL and nothing else")
            push(argv[1], os.environ.get("GITEA_TOKEN"))
        except Failure as failure:
            print(f"bootstrap: {failure}", file=sys.stderr)
            return 1
        return 0
    parser = argparse.ArgumentParser(prog="scripts/bootstrap.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--repository", help="owner/name on the forge (default: from the origin remote)")
    parser.add_argument(
        "--forge", choices=["github", "gitea", "none"],
        help="default: what scripts/forge.py describes, else the remote's host; `none` asks no forge and prints "
             "the variables",
    )
    parser.add_argument("--token", help="a Gitea token with repository write access (default: GITEA_TOKEN)")
    parser.add_argument(
        "--auto-promote", choices=list(PROMOTE_CHOICES),
        help="`true`: a green commit reaches production by itself (the default). `false`: production waits "
             "for `make promote`. Default: what infra/auto-promote says, else asked in a terminal, else true",
    )
    parser.add_argument("--plan", action="store_true", help="say what would be done and change nothing")
    args = parser.parse_args(argv)
    if args.token and forge_script().is_file():
        # The forge script reads its token from the environment its manifest names, never from argv; a
        # token given the old way is handed on that way rather than refused.
        os.environ["GITEA_TOKEN"] = args.token
    try:
        bootstrap(args)
    except Failure as failure:
        print(f"bootstrap: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
