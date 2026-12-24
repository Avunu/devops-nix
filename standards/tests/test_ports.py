"""Ports (DESIGN §8.6): ``ci port-plan``, ``port-finish`` and ``port-status`` against a
fake GitHub, the optional module's files and schema, and the audit row A18."""

import atexit
import dataclasses
import datetime as dt
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import STUB, product_copy, run_cli
from test_ci_steps import GATES, REPO, Fake, FakeCase, protected

from standards_core.ci import labels, ports
from standards_core.commands.repo import audit
from standards_core.common import schema
from standards_core.common.report import ConfigError
from standards_core.scaffold import manifest
from standards_core.scaffold import ports as module
from standards_core.testing import conformance

_TMP = tempfile.TemporaryDirectory()
atexit.register(_TMP.cleanup)


def opted_in():
    modules = dataclasses.replace(
        STUB.modules, names=(*STUB.modules.names, "ports"), core_optional=("ports",)
    )
    ci = dataclasses.replace(STUB.ci, port_unit_file="__manifest__.py")
    copy = product_copy(STUB, Path(_TMP.name) / "stub", modules=modules, ci=ci)
    path = Path(copy.data_root) / "schema" / "modules.schema.json"
    doc = json.loads(path.read_text())
    doc["$defs"]["module-name"]["enum"].append("ports")
    doc["$defs"]["modules"]["ports"] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"enable": {"type": "boolean", "default": False}},
    }
    path.write_text(json.dumps(doc, indent=2) + "\n")
    return copy


ON = opted_in()
CFG = {
    "to": ["19.0"],
    "types": ["feat", "fix", "docs"],
    "breaking": True,
    "auto-merge": True,
}
MERGE = "a" * 40
EARLIER = "b" * 40


def pull(number=41, title="fix(edi): read the date", **kw):
    base = kw.pop("base", "18.0")
    return {
        "number": number,
        "title": title,
        "body": kw.pop("body", ""),
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "user": {"login": kw.pop("login", "someone")},
        "head": {"ref": kw.pop("head", "fix/date"), "sha": kw.pop("sha", "c" * 40)},
        "base": {"ref": base, "repo": {"full_name": REPO}},
        "labels": [{"name": n} for n in kw.pop("labels", ())],
        "merged_at": "2026-12-20T10:00:00Z",
        "merge_commit_sha": kw.pop("merge", MERGE),
        "draft": False,
        **kw,
    }


class World(Fake):
    """A repository: its branches, the commits each holds, the units each has, and the
    pull requests and their changed files."""

    def __init__(self, prs, *, branches=None, units=None, files=None, messages=None):
        super().__init__()
        self.prs = {p["number"]: p for p in prs}
        self.branches = branches or {"18.0": {MERGE}, "19.0": set()}
        self.units = units or {b: {"edi_base"} for b in self.branches}
        self.files = files or [{"filename": "edi_base/a.py", "status": "modified"}]
        self.messages = messages or {}
        self.ports: dict[str, list[dict]] = {}
        self.answers: dict[tuple[str, str], object] = {}

    def request(self, method, endpoint, body=None, paginate=False):
        self.requests.append((method, endpoint, body))
        if (method, endpoint) in self.answers:
            return 200, self.answers[(method, endpoint)]
        if method != "GET":
            return 201, {"number": 99}
        path = endpoint.removeprefix(f"repos/{REPO}/")
        if m := re.fullmatch(r"branches/(.+)", path):
            if m[1] in self.branches:
                return 200, {"name": m[1]}
        elif m := re.fullmatch(r"compare/(.+)\.\.\.(\w+)", path):
            return 200, {"ahead_by": 0 if m[2] in self.branches[m[1]] else 3}
        elif m := re.fullmatch(r"commits/(\w+)", path):
            return 200, {"commit": {"message": self.messages.get(m[1], "fix: x")}}
        elif m := re.fullmatch(r"pulls/(\d+)", path):
            return 200, self.prs[int(m[1])]
        elif re.fullmatch(r"pulls/\d+/commits.*", path):
            return 200, []
        elif re.fullmatch(r"pulls/\d+/files.*", path):
            return 200, self.files
        elif m := re.fullmatch(r"pulls\?state=(\w+)&head=example%3A(.+)", path):
            return 200, self.ports.get(m[2].replace("%2F", "/"), [])
        elif m := re.fullmatch(r"contents/(\w+)/__manifest__\.py\?ref=(.+)", path):
            branch = "18.0" if m[2] == MERGE else m[2]
            if m[1] in self.units.get(branch, set()):
                return 200, {}
        elif path.startswith("issues?"):
            return 200, []
        return super().request(method, endpoint, body, paginate)


class PlanCase(FakeCase):
    def plan(self, pr=None, *, cfg=None, again=False, **world):
        pr = pr or pull()
        self.world = self.use(World([pr, *world.pop("others", [])], **world))
        planner = ports.Planner(ON, REPO, {**CFG, **(cfg or {})})
        return planner.plan(pr, again=again)


class TestTargets(PlanCase):
    def test_a_fix_goes_to_the_next_line(self):
        self.assertEqual(self.plan().targets, ["19.0"])
        self.assertEqual(self.world.writes(), [])

    def test_what_does_not_port(self):
        for want, kw in (
            ("not in ports.types", {"title": "chore: relock"}),
            ("not in ports.types", {"title": "ci: pin"}),
            ("no conventional commit", {"title": "Read the date"}),
            ("labelled no-port", {"labels": ["no-port"]}),
            ("Dependabot", {"login": "dependabot[bot]", "title": "fix(deps): bump x"}),
            ("release or rollout", {"head": "release-please--branches--18.0"}),
            ("release or rollout", {"head": "standards/stub-nix-v3"}),
        ):
            with self.subTest(**kw):
                plan = self.plan(pull(**kw))
                self.assertEqual(plan.targets, [])
                self.assertIn(want, plan.skipped["19.0"])

    def test_a_breaking_change(self):
        for kw in ({"title": "feat!: x"}, {"body": "BREAKING CHANGE: y"}):
            with self.subTest(**kw):
                self.assertEqual(self.plan(pull(**kw)).targets, ["19.0"])
                plan = self.plan(pull(**kw), cfg={"breaking": False})
                self.assertIn("breaking", plan.skipped["19.0"])

    def test_a_label_adds_a_target_whatever_the_type(self):
        plan = self.plan(
            pull(
                title="chore: x", labels=["port 17.0", "port ../x", "port-needs-work"]
            ),
            branches={"18.0": {MERGE}, "19.0": set(), "17.0": set()},
        )
        self.assertEqual(plan.targets, ["17.0"])
        self.assertIn("ports.types", plan.skipped["19.0"])

    def test_a_label_beside_a_declared_target(self):
        self.assertEqual(self.plan(pull(labels=["port 19.0"])).targets, ["19.0"])

    def test_a_missing_branch_and_its_own(self):
        plan = self.plan(pull(labels=["port 21.0", "port 18.0"]))
        self.assertIn("no branch 21.0", plan.skipped["21.0"])
        self.assertIn("merged there", plan.skipped["18.0"])

    def test_only_a_merged_one(self):
        with self.assertRaises(ConfigError):
            self.plan(pull(merged_at=None))


class TestLoops(PlanCase):
    def test_a_change_does_not_go_back(self):
        """Made on 18.0, now merged on 19.0, whose ports go to 18.0 too."""
        message = f"fix: x\n\n(cherry picked from commit {EARLIER})"
        plan = self.plan(
            pull(base="19.0"),
            cfg={"to": ["18.0", "20.0"]},
            branches={"18.0": {EARLIER}, "19.0": {MERGE}, "20.0": set()},
            messages={MERGE: message},
        )
        self.assertEqual(plan.targets, ["20.0"])
        self.assertIn("already holds bbbb", plan.skipped["18.0"])

    def test_nor_when_the_conflict_was_committed_without_the_line(self):
        plan = self.plan(
            pull(number=55, base="19.0", head="port/19.0/41"),
            cfg={"to": ["18.0"]},
            branches={"18.0": {EARLIER}, "19.0": {MERGE}},
            others=[pull(number=41, merge=EARLIER)],
        )
        self.assertEqual(plan.targets, [])
        self.assertIn("already holds bbbb", plan.skipped["18.0"])

    def test_a_port_moves_on_to_the_line_after(self):
        plan = self.plan(
            pull(number=55, base="19.0", head="port/19.0/41", login="ci[bot]"),
            cfg={"to": ["20.0"]},
            branches={"18.0": {EARLIER}, "19.0": {MERGE}, "20.0": set()},
            others=[pull(number=41, merge=EARLIER)],
        )
        self.assertEqual(plan.targets, ["20.0"])

    def test_an_earlier_port_stops_a_second(self):
        pr = pull()
        for state, merged in (("open", None), ("closed", None), ("closed", "2026")):
            with self.subTest(state=state, merged=merged):
                self.world = self.use(World([pr]))
                self.world.ports["port/19.0/41"] = [
                    {"number": 42, "state": state, "merged_at": merged}
                ]
                planner = ports.Planner(ON, REPO, CFG)
                self.assertIn("#42", planner.plan(pr).skipped["19.0"])
                again = planner.plan(pr, again=True)
                self.assertEqual(again.targets, [] if state == "open" else ["19.0"])


class TestUnits(PlanCase):
    def test_a_unit_the_target_lacks_is_an_issue(self):
        plan = self.plan(units={"18.0": {"edi_base"}, "19.0": set()})
        self.assertEqual((plan.targets, plan.missing), ([], {"19.0": ["edi_base"]}))
        self.assertEqual(
            ports.file_issues(ON, REPO, plan), ["Migrate edi_base to 19.0"]
        )
        (write,) = self.world.writes()
        self.assertEqual(write[2]["labels"], ["port-migrate"])

    def test_an_open_issue_is_not_repeated(self):
        plan = self.plan(units={"18.0": {"edi_base"}, "19.0": set()})
        self.world.answers[
            (
                "GET",
                f"repos/{REPO}/issues?state=open&labels=port-migrate&per_page=100",
            )
        ] = [{"title": "Migrate edi_base to 19.0"}]
        self.assertEqual(ports.file_issues(ON, REPO, plan), [])

    def test_what_ports_whatever_the_target_has(self):
        lacks = {"18.0": {"edi_base", "new"}, "19.0": set()}
        both = {"18.0": {"edi_base", "b"}, "19.0": {"b"}}
        for name, units, files in (
            ("a new unit", lacks, [("new/__manifest__.py", "added")]),
            ("a root file", lacks, [("edi_base/a.py", "modified"), ("README.md", "x")]),
            ("no unit", lacks, [("docs/a.md", "modified")]),
            ("one of two", both, [("edi_base/a.py", "x"), ("b/a.py", "x")]),
        ):
            with self.subTest(name):
                files = [{"filename": f, "status": s} for f, s in files]
                self.assertEqual(self.plan(units=units, files=files).targets, ["19.0"])


class TestFinishAndStatus(FakeCase):
    def world(self, pr, contexts=GATES, checks=None, clis=None):
        fake = World([pr])
        fake.cli_answers = clis or {}
        fake.ports[pr["head"]["ref"]] = [pr]
        fake.answers |= protected([f"ci / {g}" for g in contexts], pr["base"]["ref"])
        runs = [
            {"id": i, "name": f"ci / {g}", "status": "completed", "conclusion": c}
            for i, (g, c) in enumerate((checks or {}).items())
        ]
        endpoint = f"repos/{REPO}/commits/{'c' * 40}/check-runs?per_page=100"
        fake.answers[("GET", endpoint)] = [{"check_runs": runs}]
        return self.use(fake)

    def port(self, **kw):
        return pull(55, base="19.0", head="port/19.0/41", merged_at=None, **kw)

    def finish(self, **kw):
        kw = {"auto_merge": True, "gates": GATES, "merge_method": "squash", **kw}
        with mock.patch("builtins.print"):
            return ports.finish(ON, REPO, [55], **kw)[55]

    def status(self, **kw):
        kw = {"auto_merge": True, "gates": GATES, "merge_method": "squash", **kw}
        with mock.patch("builtins.print"):
            return ports.status(ON, REPO, "port/19.0/41", **kw)

    def edits(self, fake):
        return [c[3:] for c in fake.clis if c[:2] == ("pr", "edit")]

    def merges(self, fake):
        return [c for c in fake.clis if c[:3] == ("pr", "merge", "--auto")]

    def test_a_conflicted_draft_is_labelled(self):
        fake = self.world({**self.port(), "draft": True})
        self.assertEqual(self.finish(), "needs-work")
        self.assertEqual(self.edits(fake), [("--add-label", "port-needs-work")])
        self.assertEqual(self.merges(fake), [])

    def test_a_clean_one_merges_by_itself(self):
        fake = self.world(self.port())
        self.assertEqual(self.finish(), "merging")
        self.assertEqual(len(self.merges(fake)), 1)
        self.assertEqual(self.edits(fake), [])

    def test_never_where_the_target_requires_no_checks(self):
        fake = self.world(self.port(), contexts=["lint"])
        self.assertEqual(self.finish(), "needs-review")
        self.assertEqual(self.merges(fake), [])

    def test_auto_merge_off(self):
        fake = self.world(self.port())
        self.assertEqual(self.finish(auto_merge=False), "open")
        self.assertEqual(self.merges(fake), [])

    def test_a_failed_gate_labels_once(self):
        checks = {**dict.fromkeys(GATES, "success"), "test": "failure"}
        fake = self.world(self.port(), checks=checks)
        self.assertEqual(self.status(), "failed")
        self.assertEqual(self.edits(fake), [("--add-label", "port-needs-work")])
        for label in ("port-needs-work", "port-needs-human"):
            with self.subTest(label):
                fake = self.world(self.port(labels=[label]), checks=checks)
                self.assertEqual(self.status(), "failed")
                self.assertEqual(self.edits(fake), [])

    def test_green_gates_unlabel_and_merge(self):
        checks = dict.fromkeys(GATES, "success")
        fake = self.world(self.port(labels=["port-needs-work"]), checks=checks)
        self.assertEqual(self.status(), "green")
        self.assertEqual(self.edits(fake), [("--remove-label", "port-needs-work")])
        self.assertEqual(len(self.merges(fake)), 1)

    def test_one_held_for_a_person_is_not_merged(self):
        for label in ("needs-review", "port-needs-human"):
            with self.subTest(label):
                fake = self.world(
                    self.port(labels=[label]), checks=dict.fromkeys(GATES, "success")
                )
                self.assertEqual(self.status(), "green")
                self.assertEqual(self.merges(fake), [])

    def test_pending_drafts_and_other_branches(self):
        fake = self.world(self.port(), checks={"lint": "success"})
        self.assertEqual(self.status(), "pending")
        fake = self.world({**self.port(), "draft": True})
        self.assertEqual(self.status(), "draft")
        self.assertEqual(self.edits(fake) + self.merges(fake), [])
        fake.ports.clear()
        self.assertEqual(self.status(), "closed")
        with self.assertRaises(ConfigError):
            ports.status(
                ON, REPO, "fix/x", auto_merge=True, gates=[], merge_method="squash"
            )


class TestModule(unittest.TestCase):
    def test_opting_in(self):
        paths = {e.path for e in manifest.load(ON).entries}
        self.assertIn(module.SKILL, paths)
        self.assertNotIn(module.SKILL, {e.path for e in manifest.load(STUB).entries})
        defaults = schema.defaults(ON, schema.PROFILE)["ports"]
        self.assertEqual((defaults["enable"], defaults["to"]), (False, []))
        self.assertLessEqual(CFG.keys(), defaults.keys())
        self.assertIn("port-needs-work", labels(ON))
        self.assertNotIn("port-needs-work", labels(STUB))
        self.assertIn("A18", dict(audit.row_specs(ON)))
        self.assertNotIn("A18", dict(audit.row_specs(STUB)))

    def test_conformance(self):
        self.assertEqual(conformance.check(ON), conformance.check(STUB))

    def test_the_skill_folder_is_a_skill_as_it_stands(self):
        """An agent platform installs it from the repository, unrendered."""
        root = Path(ports.__file__).parents[1] / "data/templates/ports/port"
        text = (root / "SKILL.md").read_text()
        self.assertTrue(text.startswith("---\nname: port\ndescription: "))
        for syntax in ("{{", "{%", "{#"):
            self.assertNotIn(syntax, text)
        for label in (ports.NEEDS_WORK, ports.NEEDS_HUMAN, ports.BRANCH_PREFIX):
            self.assertIn(label, text)

    def test_the_steps_need_the_module(self):
        code, out = run_cli(STUB, "ci", "port-plan", "--repo", REPO, "--pr", "1")[:2]
        self.assertEqual(code, 2, out)


class TestSteps(FakeCase):
    """The steps on a checkout, as the action runs them."""

    def step(self, *args):
        rc = SimpleNamespace(
            cfg={"integration-branch": "18.0", "ports": CFG},
            modules={"ports": True},
            gates=GATES,
        )
        with mock.patch("standards_core.commands.ci._checkout", return_value=rc):
            return run_cli(ON, "ci", *args, "--repo", REPO)

    def test_the_plan(self):
        self.use(World([pull()]))
        out = self.output_file()
        code, text = self.step("port-plan", "--pr", "41")[:2]
        self.assertEqual((code, text), (0, "19.0: port\n"))
        self.assertEqual(out.read_text(), "targets=19.0\n")

    def test_the_plan_of_another_line(self):
        self.use(World([pull(base="19.0")]))
        self.assertEqual(self.step("port-plan", "--pr", "41")[0], 2)

    def test_the_status(self):
        port = pull(55, base="19.0", head="port/19.0/41", merged_at=None, draft=True)
        self.use(World([port])).ports["port/19.0/41"] = [port]
        code, text = self.step("port-status", "--head-branch", "port/19.0/41")[:2]
        self.assertEqual((code, text), (0, "port/19.0/41: draft\n"))


class TestAudit(FakeCase):
    def test_stuck_and_missing_ports(self):
        now = dt.datetime.now(dt.UTC)

        def ago(days):
            return (now - dt.timedelta(days=days)).isoformat()

        fresh, lost = (
            pull(40, merged_at=ago(0.2)),
            pull(41, merged_at=ago(3)),
        )
        fake = self.use(World([fresh, lost]))
        stuck = pull(30, base="19.0", head="port/19.0/12", created_at=ago(9))
        fake.answers[("GET", f"repos/{REPO}/pulls?state=open&per_page=100")] = [stuck]
        fake.answers[
            (
                "GET",
                (
                    f"repos/{REPO}/pulls?state=closed&base=18.0&sort=updated"
                    "&direction=desc&per_page=30"
                ),
            )
        ] = [fresh, lost]
        target = SimpleNamespace(
            repo=REPO, product=ON, integration="18.0", cfg={"ports": CFG}
        )
        a = audit.Audit(target)
        self.assertEqual(
            audit.a18(a),
            ("amber", "#30 to 19.0 open 9 days; #41 not ported to 19.0"),
        )
        fake.ports["port/19.0/41"] = [{"number": 42, "state": "open"}]
        stuck["created_at"] = ago(2)
        self.assertEqual(audit.a18(a), ("green", ""))
