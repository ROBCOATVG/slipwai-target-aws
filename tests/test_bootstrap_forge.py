"""Where the project has `scripts/forge.py`, every forge call is that script's; where it has none, nothing changes.

The forge script is a stub written into a scratch project: it records each call's argv and stdin and answers
from a table, so what is proved is this target's side of forge contract 1 — which verbs `bootstrap.py`'s push
and configuration and `deploy.py`'s promote ask, that a secret goes in on stdin and never in argv or the
printed command, that "this forge does not do that" (exit 3) on an environment is skipped, that `describe`'s
identity decides how the pipeline signs in, and that a project with no `scripts/forge.py` — or `FORGE=none` —
never runs one.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PACKAGE = Path(__file__).resolve().parents[1]
SECRET = "s3cr3t-never-in-argv"

STUB = '''import json, pathlib, sys
root = pathlib.Path(__file__).resolve().parents[1]
table = root / "forge-stub.json"
config = json.loads(table.read_text()) if table.is_file() else {}
verb = sys.argv[1]
with open(root / "forge-calls.jsonl", "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}) + "\\n")
code = config.get("exit", {}).get(verb, 0)
if code:
    print(f"stub: {verb} refused; fix the stub", file=sys.stderr)
    sys.exit(code)
print(json.dumps(config.get("answers", {}).get(verb, {})))
'''

DESCRIBE = {
    "contract": 1, "forge": "github", "host": "github.com", "api": "https://api.github.com",
    "repository": "owner/name", "identity": "oidc", "ci": {"dialect": "actions"},
    "capabilities": ["environments", "dispatch", "variables", "secrets"],
}
SUBJECT = {"issuer": "https://token.actions.githubusercontent.com", "audience": "sts.amazonaws.com",
           "subject_prefix": "repo:owner@1/name@2"}


def load(script: str, root: Path):
    spec = importlib.util.spec_from_file_location(f"{script}_forge_test", PACKAGE / f"scripts/{script}.py")
    assert spec and spec.loader
    found = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(found)
    found.ROOT = root
    if hasattr(found, "STACK"):
        found.STACK = root / "infra/bootstrap"
        found.STATE = found.STACK / "terraform.tfstate"
    return found


class Scratch(unittest.TestCase):
    """A scratch project, with a stub `scripts/forge.py` unless a test removes it."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "scripts").mkdir()
        (self.root / "scripts/forge.py").write_text(STUB, encoding="utf-8")
        self.answer({})

    def answer(self, exits: dict[str, int], **answers) -> None:
        table = {"exit": exits, "answers": {"describe": DESCRIBE, "oidc-subject": SUBJECT, **answers}}
        (self.root / "forge-stub.json").write_text(json.dumps(table), encoding="utf-8")

    def calls(self) -> list[dict]:
        log = self.root / "forge-calls.jsonl"
        if not log.is_file():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


class BootstrapTest(Scratch):
    def setUp(self) -> None:
        super().setUp()
        self.script = load("bootstrap", self.root)

    def args(self, **given) -> argparse.Namespace:
        return argparse.Namespace(**{"repository": None, "forge": None, "token": None, "auto_promote": "true",
                                     "plan": True, **given})

    def test_push_asks_the_forge_for_a_private_repository_then_pushes(self) -> None:
        ran = []
        with mock.patch.object(self.script, "run", lambda command, **_: ran.append(command) or ""), \
                mock.patch.object(self.script, "remote_url", lambda: None), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.script.main(["push", "https://github.com/owner/name.git"]), 0)
        self.assertEqual([call["argv"] for call in self.calls()],
                         [["ensure-repo", "--private", "--remote", "https://github.com/owner/name.git"]])
        self.assertEqual(ran, [["git", "remote", "add", "origin", "https://github.com/owner/name.git"],
                               ["git", "push", "-u", "origin", "main"]])

    def test_configuring_sets_variables_and_secrets_and_the_environments(self) -> None:
        decision = {"repository": "owner/name", "forge": "github", "deploy_with": "oidc"}
        with contextlib.redirect_stderr(io.StringIO()) as said, contextlib.redirect_stdout(io.StringIO()) as out:
            self.script.configure_with_forge(decision, {"AWS_REGION": "eu-west-2"}, {"AWS_SECRET_ACCESS_KEY": SECRET})
        calls = self.calls()
        self.assertEqual([call["argv"] for call in calls], [
            ["set-variable", "AWS_REGION", "eu-west-2"],
            ["set-secret", "AWS_SECRET_ACCESS_KEY"],
            ["ensure-environment", "staging", "--branch", "main"],
            ["ensure-environment", "production", "--branch", "main"],
        ])
        self.assertEqual(calls[1]["stdin"], SECRET, "the secret is handed over on stdin")
        self.assertFalse(any(SECRET in word for call in calls for word in call["argv"]), "and never in argv")
        self.assertNotIn(SECRET, said.getvalue() + out.getvalue(), "nor in anything printed")

    def test_a_forge_with_no_environments_is_skipped_and_said(self) -> None:
        self.answer({"ensure-environment": 3})
        decision = {"repository": "owner/name", "forge": "gitea", "deploy_with": "oidc"}
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.script.configure_with_forge(decision, {"AWS_REGION": "eu-west-2"}, {})
        self.assertEqual([call["argv"][0] for call in self.calls()].count("ensure-environment"), 2)
        self.assertIn("has no environments", said.getvalue())

    def test_a_refused_variable_is_a_failure_naming_the_forge_s_reason(self) -> None:
        self.answer({"set-variable": 4})
        with self.assertRaises(self.script.Failure) as caught, contextlib.redirect_stderr(io.StringIO()):
            self.script.configure_with_forge({"repository": "o/n", "forge": "github", "deploy_with": "oidc"},
                                             {"AWS_REGION": "eu-west-2"}, {})
        self.assertIn("fix the stub", str(caught.exception))

    def test_describe_s_identity_decides_how_the_pipeline_signs_in(self) -> None:
        with mock.patch.dict(os.environ, {"AWS_REGION": "eu-west-2"}), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.script.decide(self.args())["deploy_with"], "oidc")
            self.answer({}, describe={**DESCRIBE, "forge": "gitea", "identity": "stored"})
            decided = self.script.decide(self.args())
        self.assertEqual((decided["forge"], decided["deploy_with"]), ("gitea", "access-key"))

    def test_another_contract_or_another_forge_is_refused_before_anything_is_asked(self) -> None:
        self.answer({}, describe={**DESCRIBE, "contract": 2})
        with self.assertRaises(self.script.Failure) as caught, contextlib.redirect_stderr(io.StringIO()):
            self.script.decide(self.args())
        self.assertIn("contract", str(caught.exception))
        self.answer({})
        with self.assertRaises(self.script.Failure), contextlib.redirect_stderr(io.StringIO()):
            self.script.decide(self.args(forge="gitea"))

    def test_the_trust_names_the_subject_the_forge_says(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.script.forge_subject_prefix("owner/name"), "repo:owner@1/name@2")
        self.answer({}, **{"oidc-subject": {**SUBJECT, "issuer": "https://gitlab.example.com"}})
        with self.assertRaises(self.script.Failure), contextlib.redirect_stderr(io.StringIO()):
            self.script.forge_subject_prefix("owner/name")

    def test_forge_none_and_a_project_without_the_script_never_run_one(self) -> None:
        with mock.patch.dict(os.environ, {"AWS_REGION": "eu-west-2"}), \
                mock.patch.object(self.script, "remote_url", lambda: None):
            decided = self.script.decide(self.args(forge="none", repository="owner/name"))
            self.assertEqual((decided["forge"], decided["deploy_with"]), ("none", "access-key"))
            (self.root / "scripts/forge.py").unlink()
            decided = self.script.decide(self.args(repository="owner/name"))
        self.assertEqual((decided["forge"], decided["deploy_with"]), ("github", "oidc"))
        self.assertNotIn("forge_script", decided)
        self.assertEqual(self.calls(), [])


class PromoteTest(Scratch):
    def setUp(self) -> None:
        super().setUp()
        self.script = load("deploy", self.root)
        staging = [{"sha": "abc1234def", "at": "2026-12-01T00:00:00Z"}]
        patcher = mock.patch.object(self.script, "releases", lambda environment: staging)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_promote_dispatches_production_through_the_forge(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.script.promote(["abc1234"])
        self.assertEqual([call["argv"] for call in self.calls()], [
            ["describe"],
            ["dispatch", "production.yml", "--ref", "main", "--input", "commit=abc1234"],
        ])

    def test_a_forge_that_cannot_dispatch_says_where_to_start_it(self) -> None:
        self.answer({"dispatch": 3})
        with self.assertRaises(self.script.Failure) as caught, contextlib.redirect_stderr(io.StringIO()):
            self.script.promote([])
        self.assertIn("Actions tab", str(caught.exception))

    def test_without_the_script_promote_is_today_s(self) -> None:
        (self.root / "scripts/forge.py").unlink()
        ran = []
        with mock.patch.object(self.script, "origin", lambda: ("github", "https://github.com/api/v1", "owner/name")), \
                mock.patch.object(self.script, "which", lambda tool: None), \
                mock.patch.object(self.script, "run", lambda command, **_: ran.append(command) or ""), \
                contextlib.redirect_stdout(io.StringIO()):
            self.script.promote([])
        self.assertEqual(ran, [["gh", "workflow", "run", "production.yml", "--repo", "owner/name"]])
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
