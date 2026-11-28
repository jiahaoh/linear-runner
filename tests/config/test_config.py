"""Layered configuration, registry validation and Linear name resolution (offline, mocked)."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from linear_runner import cli, config
from linear_runner.config import ConfigError, config_fingerprint, find_home, load_config, pin_resolution, write_resolved
from tests.fixtures import CHECKOUT, FakeLinear, TEST_REGISTRY, make_home, write
from linear_runner.linear.client import LinearClient
from linear_runner.version import RELEASE

ROOT = CHECKOUT


class LayeredConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"

    def load(self, **layers):
        home, batch = make_home(self.root, self.repo, **layers)
        return load_config(batch, home)

    def test_examples_validate_offline_without_state(self):
        loaded = load_config(ROOT / "examples/home/batches/example.json", ROOT / "examples/home")
        self.assertIsNone(loaded["project_id"])
        self.assertEqual(loaded["project_name"], "Example project")
        self.assertEqual(loaded["checks"][0]["command"][0], "python3")
        self.assertEqual(loaded["check_environment"]["TMPDIR"], "/absolute/path/to/local/scratch/example-batch")
        self.assertTrue(loaded["guidance_files"][0].endswith("prompts/generic.md"))
        self.assertEqual(set(loaded["runner"]), {"release", "commit", "dirty"})
        self.assertFalse(Path(loaded["state_dir"]).exists())
        # W-525: the example batch loads the settled implement output budget.
        self.assertEqual(loaded["policy"]["phases"]["phases"]["implement"]["budget"]["output_tokens"], 300_000)
        # W-605: the example project sets the documentation rule and one opt-out.
        self.assertEqual(loaded["documents_read_by_tests"], ["tests/data/*.md"])
        self.assertEqual([c.get("inert_changes") for c in loaded["checks"]], [None, "run"])

    def test_settled_registry_values(self):
        policy, sources, _ = config.load_registry(self.root / "no-home")
        self.assertEqual(policy["labels"]["task_kinds"], ["Research", "Implementation", "Validation", "Maintenance"])
        # Codex is every pool's default; Claude entries follow (named only).
        firsts = {(kind, profile, phase): config.pool_for(policy, kind, profile, phase)[1][0]
                  for kind in policy["labels"]["task_kinds"] for profile in ("Deep", "Standard", "Economy")
                  for phase in config.PHASES}
        self.assertEqual({e["backend"] for e in firsts.values()}, {"codex"})
        self.assertEqual(firsts[("Research", "Deep", "review")]["model"], "gpt-6-astra")
        self.assertEqual((firsts[("Implementation", "Standard", "implement")]["model"],
                          firsts[("Implementation", "Standard", "implement")]["effort"]), ("gpt-6-luna", "max"))
        self.assertEqual(firsts[("Validation", "Standard", "implement")]["effort"], "medium")
        # Research: gpt-6-astra high, then claude-opus-5-5 high and medium, in every profile and phase.
        for profile in ("Deep", "Standard", "Economy"):
            for phase in config.PHASES:
                key, entries = config.pool_for(policy, "Research", profile, phase)
                self.assertEqual((key, [(e["model"], e["effort"]) for e in entries]),
                                 (f"Research/{profile}/{phase}", [("gpt-6-astra", "high"), ("claude-opus-5-5", "high"),
                                                                  ("claude-opus-5-5", "medium")]))
        self.assertEqual({e["effort"] for _, _, e in config.pool_entries(policy) if e["model"] == "gpt-6-luna"}, {"max"})
        self.assertFalse({"gpt-6-sol", "claude-fable-5-1"} & {e["model"] for _, _, e in config.pool_entries(policy)})
        self.assertNotIn("gpt-5.6-luna", policy["models"]["models"])
        self.assertEqual(policy["linear"]["states"], {"in_progress": "In Progress", "review": "In Review", "done": "Done"})
        phases = policy["phases"]
        budgets = {name: (p["budget"]["input_tokens"], p["budget"]["output_tokens"], p["budget"]["tool_calls"], p["timeout_seconds"])
                   for name, p in phases["phases"].items()}
        self.assertEqual(budgets, {"implement": (15_000_000, 300_000, 250, 5400), "repair": (5_000_000, 150_000, 100, 5400),
                                   "review": (5_000_000, 40_000, 120, 1800)})
        self.assertEqual((phases["max_repairs"], phases["check_timeout_seconds"]), (2, 1800))
        self.assertEqual(sources["policy.phases.phases.review.budget.input_tokens"], "registry/phases.json")
        for name in config.REGISTRY_NAMES:
            text = (ROOT / "registry" / f"{name}.json").read_text()
            self.assertNotIn("draft", text.lower())

    def test_gpt_6_1_sol_reviews_standard_and_economy_issues(self):
        # The settled registry (no private override): Jiahao's review models of 2026-10-19 (W-528).
        from linear_runner.engine.runner import resolve_profile
        loaded = self.load(registry={})

        def review(labels, **kwargs):
            selection = resolve_profile(loaded, {"id": "DEV-1", "labels": labels}, "review", **kwargs)
            return selection["model"], selection["effort"]

        self.assertEqual(review(["Maintenance", "Standard"]), ("gpt-6.1-sol", "high"))
        # Economy keeps the Standard review floor unless the low-risk review rule applies.
        self.assertEqual(review(["Maintenance", "Economy"]), ("gpt-6.1-sol", "high"))
        self.assertEqual(review(["Maintenance", "Economy"], light="Economy"), ("gpt-6.1-sol", "medium"))
        self.assertEqual(review(["Maintenance", "Deep"]), ("gpt-6-astra", "high"))
        self.assertEqual(review(["Research", "Standard"]), ("gpt-6-astra", "high"))

    def test_private_registry_override_merges_and_records_source(self):
        loaded = self.load()
        self.assertEqual(config.pool_for(loaded["policy"], "Implementation", "Standard", "implement")[1][0]["model"], "astra")
        self.assertEqual(loaded["policy"]["phases"]["phases"]["review"]["timeout_seconds"], 1800)
        sources = loaded["_sources"]
        self.assertEqual(sources["policy.phases.phases.review.budget.input_tokens"], "private registry/phases.json")
        self.assertEqual(sources["policy.phases.phases.review.timeout_seconds"], "registry/phases.json")
        self.assertEqual(sources["policy.labels.task_kinds"], "registry/labels.json")
        with self.assertRaisesRegex(ConfigError, "unknown key 'draft'"):
            self.load(registry=dict(TEST_REGISTRY, labels={"draft": True}))

    def test_registry_rejects_unknown_keys_and_files(self):
        cases = [{"models": {"modles": {}}}, {"phases": {"phases": {"implement": {"budget": {"tokens": 1}}}}},
                 {"labels": {"extra": []}}, {"linear": {"states": {"blocked": "Blocked"}}},
                 {"profiles": {"phase_overrides": {"deploy": "Deep"}}}]
        for override in cases:
            with self.subTest(override=override), self.assertRaisesRegex(ConfigError, "unknown key|must be one of"):
                self.load(registry=dict(TEST_REGISTRY, **override))
        home, batch = make_home(self.root, self.repo)
        write(home / "registry" / "budgets.json", {})
        with self.assertRaisesRegex(ConfigError, "Unknown private registry file"):
            load_config(batch, home)

    def test_registry_rejects_bad_references(self):
        def profiles(**changes):
            value = copy.deepcopy(TEST_REGISTRY)
            value["profiles"] = dict(value["profiles"], **changes)
            return value
        def pools(**changes):
            value = copy.deepcopy(TEST_REGISTRY)
            value["pools"] = {"pools": dict(copy.deepcopy(TEST_REGISTRY["pools"]["pools"]), **changes)}
            return value
        star = TEST_REGISTRY["pools"]["pools"]["*"]
        def entry(**fields):
            return {"*": dict(star, Economy=dict(star["Economy"], review=[dict({"backend": "codex", "model": "luna",
                                                                                 "effort": "max"}, **fields)]))}
        cases = [
            (pools(**entry(model="missing")), "unknown model"),
            (pools(**entry(model="astra")), "not allowed"),
            (pools(**entry(backend="claude")), "runs on the 'codex' backend"),
            (pools(Docs={"Deep": star["Deep"]}), "unknown task kind"),
            (pools(Research={"Heroic": star["Deep"]}), "unknown profile"),
            (profiles(escalation_profile="Heroic"), "unknown profile"),
            (profiles(review_floors={"default": "Ultra"}), "unknown profile"),
            (profiles(review_floors={"by_task_kind": {"Docs": "Deep"}}), "unknown task kind"),
            (profiles(review_floors={"by_profile": {"Tiny": "Deep"}}), "unknown profile"),
            (profiles(phase_overrides={"repair": "Tiny"}), "unknown profile"),
            (profiles(order=["Economy", "Standard"]), "same profiles"),
            (dict(TEST_REGISTRY, labels={"profiles": ["Deep", "Standard", "Economy", "Turbo"]}), "same profiles"),
            (dict(TEST_REGISTRY, labels={"task_kinds": ["Deep"]}), "distinct"),
            (dict(TEST_REGISTRY, models={"models": {"astra": {"backend": "codex", "efforts": ["warp"]}}}), "unknown effort"),
            (dict(TEST_REGISTRY, phases={"max_repairs": 3}), "<= 2"),
            (dict(TEST_REGISTRY, phases={"phases": {"review": {"timeout_seconds": 0}}}), ">= 1"),
        ]
        for registry, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ConfigError, error):
                self.load(registry=registry)

    def test_layers_reject_unknown_keys_and_missing_references(self):
        cases = [({"site": {"typo": 1}}, "unknown key"), ({"site": {"supervisor": {}}}, "unknown key"),
                 ({"workspace": {"team": "Core"}}, "unknown key"), ({"workspace": {"token": "secret"}}, "unknown key"),
                 ({"project": {"state_dir": "x"}}, "unknown key"), ({"batch": {"efficiency": {}}}, "unknown key"),
                 ({"batch": {"project": "missing"}}, "file not found"),
                 ({"project": {"workspace": "other"}}, "file not found"),
                 ({"batch": {"issues": ["DEV-1", "DEV-1"]}}, "unique"),
                 ({"batch": {"issues": ["../escape"]}}, "invalid value"),
                 ({"batch": {"model": "gpt"}}, "unknown key")]
        for layers, error in cases:
            with self.subTest(layers=layers), self.assertRaisesRegex(ConfigError, error):
                self.load(**layers)

    def test_layer_precedence_substitution_and_sources(self):
        write(self.root / "home" / "batch-guidance.md", "Batch authorization text.")
        loaded = self.load(site={"variables": {"scratch": "/tmp/scratch"}},
                           workspace={"states": {"done": "Shipped"}},
                           project={"check_environment": {"TMPDIR": "${scratch}/${batch}", "HOME_COPY": "${home}",
                                                          "PYTHONPATH": "${worktree}/src"}},
                           batch={"guidance_files": ["../batch-guidance.md"], "worktree": "../../worktree"})
        sources = loaded["_sources"]
        self.assertEqual(loaded["states"], {"in_progress": "In Progress", "review": "In Review", "done": "Shipped"})
        self.assertEqual(sources["states.done"], "workspace test")
        self.assertEqual(sources["states.in_progress"], "registry/linear.json")
        self.assertEqual(loaded["check_environment"]["TMPDIR"], "/tmp/scratch/fixture")
        self.assertEqual(loaded["check_environment"]["PYTHONPATH"], str(self.root / "worktree" / "src"))
        self.assertEqual(loaded["check_environment"]["HOME_COPY"], str(self.root / "home"))
        self.assertEqual(loaded["worktree"], str(self.root / "worktree"))
        self.assertEqual(sources["worktree"], "batch fixture")
        self.assertEqual(loaded["state_dir"], str(self.root / "state" / "fixture"))
        self.assertEqual(sources["checks"], "project fixture")
        self.assertEqual(sources["codex"], "site")
        self.assertEqual(sources["project_id"], "unresolved")
        self.assertEqual(sources["guidance_files"], "project fixture + batch fixture")
        # Batch guidance is appended after project guidance; a missing file fails.
        with self.assertRaisesRegex(ConfigError, "file not found"):
            self.load(batch={"guidance_files": ["../missing.md"]})
        loaded = self.load(batch={"guidance_files": ["../batch-guidance.md"]})
        self.assertTrue(loaded["_guidance_parts"][-1].endswith("Batch authorization text."))
        self.assertEqual(loaded["worktree"], str(self.repo))

    def test_only_the_compact_intake_is_accepted(self):
        # W-491: the schema-1 full packet was retired; a project may still state the one mode.
        with self.assertRaisesRegex(ConfigError, r"intake_mode: must be one of \['compact'\]"):
            self.load(project={"intake_mode": "full"})
        self.assertNotIn("intake_mode", self.load(project={"intake_mode": "compact"}))

    def test_guidance_substitutes_known_variables_only(self):
        write(self.root / "home" / "vars.md", "Run ${python} in ${worktree} for ${batch}; keep shell ${HOME} literal.")
        loaded = self.load(project={"guidance_files": ["../vars.md"]})
        self.assertEqual(loaded["_guidance_parts"],
                         [f"Run {sys.executable} in {self.repo} for fixture; keep shell ${{HOME}} literal."])

    def test_substitution_rejects_undefined_or_redefined_variables(self):
        with self.assertRaisesRegex(ConfigError, "undefined variable"):
            self.load(project={"checks": [{"name": "x", "kind": "code", "tier": "default", "inputs": ["*"], "cwd": ".",
                                           "command": ["${uv}", "run"]}]})
        for name in ("home", "runner_root", "batch", "worktree"):
            with self.subTest(name=name), self.assertRaisesRegex(ConfigError, "already defined"):
                self.load(site={"variables": {name: "/elsewhere"}})
        with self.assertRaisesRegex(ConfigError, "undefined variable"):
            self.load(batch={"worktree": "${worktree}/nested"})

    def test_credentials_are_references_only(self):
        for auth in ({}, {"token_env": "A", "credentials_file": "/c.json"}):
            with self.subTest(auth=auth), self.assertRaisesRegex(ConfigError, "exactly one"):
                self.load(workspace={"auth": auth})
        with self.assertRaisesRegex(ConfigError, "unknown key"):
            self.load(workspace={"auth": {"token": "lin_api_secret"}})
        loaded = self.load(workspace={"auth": {"credentials_file": "~/.codex/.credentials.json"}})
        self.assertEqual(loaded["linear"], {"credentials_file": str(Path("~/.codex/.credentials.json").expanduser())})
        loaded = self.load(workspace={"auth": {"credentials_file": "/c.json", "auto_refresh": True}})
        self.assertEqual(loaded["linear"], {"credentials_file": "/c.json", "auto_refresh": True})
        with self.assertRaisesRegex(ConfigError, "auto_refresh: needs credentials_file"):
            self.load(workspace={"auth": {"token_env": "A", "auto_refresh": True}})
        with self.assertRaisesRegex(ConfigError, "expected boolean"):
            self.load(workspace={"auth": {"credentials_file": "/c.json", "auto_refresh": "yes"}})

    def test_phase_overrides_raise_a_timeout_up_to_the_registry_maximum(self):
        loaded = self.load(batch={"phase_overrides": {"DEV-1": {"repair": {"timeout_seconds": 9000}}}})
        self.assertEqual(loaded["phase_overrides"], {"DEV-1": {"repair": {"timeout_seconds": 9000}}})
        longest = {"DEV-1": {"implement": {"timeout_seconds": 43200}}}  # the registry maximum itself (W-464)
        self.assertEqual(self.load(batch={"phase_overrides": longest})["phase_overrides"], longest)
        self.assertNotIn("phase_overrides", self.load())  # absent: fingerprints of other batches unchanged
        cases = [({"DEV-1": {"repair": {"timeout_seconds": 43201}}}, "exceeds the registry maximum 43200"),
                 ({"DEV-9": {"repair": {"timeout_seconds": 9000}}}, "not in the issue allowlist"),
                 ({"DEV-1": {"deliver": {"timeout_seconds": 9000}}}, "unknown key"),
                 ({"DEV-1": {"review": {"budget": 1}}}, "")]
        for overrides, message in cases:
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ConfigError, message):
                self.load(batch={"phase_overrides": overrides})

    def test_a_check_may_set_its_timeout_and_its_last_issue_rule(self):
        # W-282: a legitimate check needed more than the registry's 1800 s, and two long checks
        # should not run at the last issue of batches that never touch their inputs.
        from linear_runner import cli
        base = {"kind": "code", "inputs": ["src/*"], "cwd": ".", "command": ["${python}", "-c", "pass"]}
        def project(**check):
            return {"checks": [dict(base, name="fast", tier="default"), dict(base, name="slow", tier="extended", **check)]}
        loaded = self.load(project=project(timeout_seconds=3600, last_issue="when_changed"))
        self.assertEqual({k: loaded["checks"][1][k] for k in ("timeout_seconds", "last_issue")},
                         {"timeout_seconds": 3600, "last_issue": "when_changed"})
        # An extended check also lists what it does with inert changes (W-605), here the default.
        self.assertEqual(cli.summarize(loaded)["checks"],
                         [{"name": "fast", "tier": "default", "timeout_seconds": 1800},
                          {"name": "slow", "tier": "extended", "timeout_seconds": 3600, "last_issue": "when_changed",
                           "inert_changes": "skip"}])
        plain = self.load(project=project())
        self.assertNotIn("timeout_seconds", plain["checks"][1])
        self.assertNotIn("last_issue", plain["checks"][1])
        # The options are part of the check definition, so of the configuration fingerprint.
        self.assertNotEqual(config.config_fingerprint(loaded), config.config_fingerprint(plain))
        self.assertEqual(self.load(project=project(last_issue="always"))["checks"][1]["last_issue"], "always")
        # The registry maximum itself is accepted, one second more is refused (W-525: 10800).
        self.assertEqual(self.load(project=project(timeout_seconds=10800))["checks"][1]["timeout_seconds"], 10800)
        with self.assertRaisesRegex(ConfigError, r"checks\[1\]\.timeout_seconds: 10801 exceeds the registry maximum 10800 "
                                                 r"\(phases\.max_check_timeout_seconds\)"):
            self.load(project=project(timeout_seconds=10801))
        for bad in ({"timeout_seconds": 0}, {"timeout_seconds": "long"}, {"last_issue": "sometimes"}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                self.load(project=project(**bad))
        with self.assertRaisesRegex(ConfigError, r"checks\[0\]\.last_issue: only an extended check has a last-issue rule"):
            self.load(project={"checks": [dict(base, name="fast", tier="default", last_issue="when_changed")]})

    def test_a_check_may_compare_its_outputs_with_the_base_revision(self):
        # W-344: base_parity names the files the command writes, relative to cwd or under {run_dir}.
        base = {"name": "parity", "kind": "code", "tier": "extended", "inputs": ["src/*"], "cwd": ".",
                "command": ["${python}", "-c", "pass"]}
        loaded = self.load(project={"checks": [dict(base, base_parity={"outputs": ["{run_dir}/a.json", "build/b.txt"]})]})
        self.assertEqual(loaded["checks"][0]["base_parity"], {"outputs": ["{run_dir}/a.json", "build/b.txt"]})
        with self.assertRaisesRegex(ConfigError, "outputs"):
            self.load(project={"checks": [dict(base, base_parity={})]})
        with self.assertRaisesRegex(ConfigError, "outputs"):
            self.load(project={"checks": [dict(base, base_parity={"outputs": []})]})
        for bad in ("/abs/out.txt", "../out.txt", "{run_dir}/../out.txt", "x/{run_dir}/out.txt"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, r"checks\[0\]\.base_parity\.outputs"):
                self.load(project={"checks": [dict(base, base_parity={"outputs": [bad]})]})

    def test_batch_variables_override_site_variables_for_that_batch_only(self):
        site = {"variables": {"env": "/opt/env-a", "scratch": "/tmp/scratch"}}
        project = {"check_environment": {"VIRTUAL_ENV": "${env}", "TMPDIR": "${scratch}"}}
        loaded = self.load(site=site, project=project, batch={"variables": {"env": "~/env-b"}})
        self.assertEqual(loaded["check_environment"]["VIRTUAL_ENV"], str(Path("~/env-b").expanduser()))
        self.assertEqual(loaded["check_environment"]["TMPDIR"], "/tmp/scratch")
        self.assertEqual(loaded["_sources"]["variables.env"], "batch fixture")
        self.assertEqual(loaded["_sources"]["variables.scratch"], "site")
        self.assertEqual(config.variable_overrides(loaded), {"env": str(Path("~/env-b").expanduser())})
        # Another batch on the same site keeps the site value.
        home = self.root / "home"
        other = write(home / "batches" / "other.json", {"id": "other", "project": "fixture", "issues": ["DEV-2"],
                                                        "terminal_issue": "DEV-2", "branch": "runner/other"})
        plain = load_config(other, home)
        self.assertEqual(plain["check_environment"]["VIRTUAL_ENV"], "/opt/env-a")
        self.assertEqual(config.variable_overrides(plain), {})
        # The override is part of the fingerprint; an empty override leaves it unchanged.
        baseline = self.load(site=site, project=project)
        self.assertEqual(config_fingerprint(baseline),
                         config_fingerprint(self.load(site=site, project=project, batch={"variables": {}})))
        self.assertNotEqual(config_fingerprint(baseline), config_fingerprint(loaded))
        cases = [({"env": 3}, "expected string"), ({"bad-name": "/x"}, "invalid value"),
                 ({"python": "/other/python"}, "site executable"), ({"worktree": "/elsewhere"}, "built-in"),
                 ({"typo": "/x"}, "not a site variable")]
        for variables, error in cases:
            with self.subTest(variables=variables), self.assertRaisesRegex(ConfigError, error):
                self.load(site=site, project=project, batch={"variables": variables})

    def test_validate_config_lists_batch_variable_overrides(self):
        home, path = make_home(self.root, self.repo, site={"variables": {"env": "/opt/env-a"}},
                               batch={"variables": {"env": "/opt/env-b"}})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["validate-config", "--batch", str(path), "--home", str(home)])
        self.assertEqual(json.loads(out.getvalue())["variable_overrides"], {"env": "/opt/env-b"})

    def validate(self, path, home):
        """Offline ``validate-config``: (report or None, exit status, what it wrote to stderr)."""
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                cli.main(["validate-config", "--batch", str(path), "--home", str(home)])
        except SystemExit as stop:
            return None, stop.code, err.getvalue()
        return json.loads(out.getvalue()), 0, err.getvalue()

    def test_validate_config_accepts_the_largest_check_timeout_and_refuses_one_second_more(self):
        # W-525: max_check_timeout_seconds is 10800; the command reports the check or refuses it by name.
        base = {"kind": "code", "inputs": ["src/*"], "cwd": ".", "command": ["${python}", "-c", "pass"]}
        for seconds in (10800, 10801):
            with self.subTest(seconds=seconds):
                root = self.root / f"limit-{seconds}"
                root.mkdir()
                home, path = make_home(root, self.repo, project={"checks": [
                    dict(base, name="fast", tier="default"),
                    dict(base, name="slow", tier="extended", timeout_seconds=seconds)]})
                report, status, err = self.validate(path, home)
                if seconds == 10800:
                    self.assertEqual((status, report["checks"][1]["timeout_seconds"]), (0, 10800))
                else:
                    self.assertIsNone(report)
                    self.assertNotEqual(status, 0)
                    self.assertIn("checks[1].timeout_seconds: 10801 exceeds the registry maximum 10800", err)

    def test_validate_config_accepts_max_review_repairs_up_to_two_and_refuses_three(self):
        # W-913: review repairs have their own counter beside max_repairs, default 1 and at most 2.
        self.assertEqual(json.loads((ROOT / "registry" / "phases.json").read_text())["max_review_repairs"], 1)
        loaded = load_config(ROOT / "examples/home/batches/example.json", ROOT / "examples/home")
        self.assertEqual((loaded["policy"]["phases"]["max_repairs"], loaded["policy"]["phases"]["max_review_repairs"]),
                         (2, 1))
        for value in (0, 2, 3):
            with self.subTest(value=value):
                root = self.root / f"review-repairs-{value}"
                root.mkdir()
                registry = copy.deepcopy(TEST_REGISTRY)
                registry["phases"]["max_review_repairs"] = value
                home, path = make_home(root, self.repo, registry=registry)
                report, status, err = self.validate(path, home)
                if value <= 2:
                    self.assertEqual(status, 0, err)
                    self.assertEqual(load_config(path, home)["policy"]["phases"]["max_review_repairs"], value)
                else:
                    self.assertIsNone(report)
                    self.assertNotEqual(status, 0)
                    self.assertIn("max_review_repairs", err)
                    self.assertIn("<= 2", err)

    def test_a_check_may_set_and_unset_its_own_environment_but_not_the_same_name(self):
        # W-524: validate-config lists both keys (with ${name} substitution) and refuses a name in both.
        base = {"kind": "code", "inputs": ["src/*"], "cwd": ".", "command": ["${python}", "-c", "pass"]}
        good = dict(base, name="ci", tier="extended", environment={"CACHE": "${home}/cache"},
                    unset_environment=["APPEARANCE_BANKS"])
        root = self.root / "own-environment"
        root.mkdir()
        home, path = make_home(root, self.repo, project={"checks": [dict(base, name="fast", tier="default"), good]})
        report, status, _ = self.validate(path, home)
        self.assertEqual(status, 0)
        self.assertEqual({k: report["checks"][1][k] for k in ("environment", "unset_environment")},
                         {"environment": {"CACHE": f"{home}/cache"}, "unset_environment": ["APPEARANCE_BANKS"]})
        self.assertNotIn("environment", report["checks"][0])
        clash = dict(good, unset_environment=["CACHE"])
        root = self.root / "clash"
        root.mkdir()
        home, path = make_home(root, self.repo, project={"checks": [dict(base, name="fast", tier="default"), clash]})
        report, status, err = self.validate(path, home)
        self.assertIsNone(report)
        self.assertNotEqual(status, 0)
        self.assertIn("checks[1] (ci): CACHE both set in environment and listed in unset_environment", err)

    def test_validate_config_lists_check_overrides_and_refuses_bad_entries(self):
        # W-523: a batch names extended checks to run at an issue of its allowlist.
        base = {"kind": "code", "inputs": ["src/*"], "cwd": ".", "command": ["${python}", "-c", "pass"]}
        project = {"checks": [dict(base, name="fast", tier="default"), dict(base, name="ci", tier="extended")]}
        def outcome(overrides, label):
            root = self.root / label
            root.mkdir()
            home, path = make_home(root, self.repo, project=project, batch={"check_overrides": overrides})
            return self.validate(path, home)
        report, status, _ = outcome({"DEV-1": {"run": ["ci"]}}, "good")
        self.assertEqual((status, report["check_overrides"]), (0, {"DEV-1": {"run": ["ci"]}}))
        cases = [({"DEV-1": {"run": ["missing"]}}, "check_overrides.DEV-1.run: 'missing' is not a check of the project"),
                 ({"DEV-1": {"run": ["fast"]}}, "check_overrides.DEV-1.run: 'fast' is a default check"),
                 ({"DEV-9": {"run": ["ci"]}}, "check_overrides: ['DEV-9'] not in the issue allowlist")]
        for index, (overrides, message) in enumerate(cases):
            with self.subTest(overrides=overrides):
                report, status, err = outcome(overrides, f"bad-{index}")
                self.assertIsNone(report)
                self.assertNotEqual(status, 0)
                self.assertIn(message, err)
        # Absent, it changes no other batch's fingerprint.
        self.assertNotIn("check_overrides", self.load())

    def test_validate_config_lists_inert_changes_and_documents_read_by_tests_and_refuses_bad_entries(self):
        # W-605: an extended check of kind code is not run when its matched changes are inert,
        # unless it opts out; a docs check never is. The project lists the documents tests read.
        base = {"inputs": ["src/*"], "cwd": ".", "command": ["${python}", "-c", "pass"]}
        checks = [dict(base, name="fast", kind="code", tier="default"),
                  dict(base, name="slow", kind="code", tier="extended"),
                  dict(base, name="doctest", kind="code", tier="extended", inert_changes="run"),
                  dict(base, name="docs", kind="docs", tier="extended")]
        def outcome(label, **project):
            root = self.root / label
            root.mkdir()
            home, path = make_home(root, self.repo, project=dict({"checks": checks}, **project))
            return self.validate(path, home)
        report, status, _ = outcome("good", documents_read_by_tests=["docs/read-by-tests.md", "tests/data/*.md"])
        self.assertEqual(status, 0)
        self.assertEqual([c.get("inert_changes") for c in report["checks"]], [None, "skip", "run", "run"])
        self.assertEqual(report["documents_read_by_tests"], ["docs/read-by-tests.md", "tests/data/*.md"])
        report, status, _ = outcome("unset")
        self.assertEqual((status, report["documents_read_by_tests"]), (0, None))
        cases = [({"checks": [dict(checks[0], inert_changes="run")]},
                  "checks[0].inert_changes: only an extended check is selected by inert changes"),
                 ({"checks": [checks[0], dict(checks[1], inert_changes="sometimes")]},
                  "checks[1].inert_changes: must be one of ['skip', 'run']"),
                 ({"checks": [checks[0], dict(checks[3], inert_changes="skip")]},
                  "checks[1].inert_changes: a check of kind 'docs' is never skipped for inert changes")]
        cases += [({"documents_read_by_tests": [bad]}, "documents_read_by_tests: patterns must stay inside the worktree")
                  for bad in ("/abs/docs/*.md", "../docs/*.md", "docs/../tests/*.md")]
        for index, (project, message) in enumerate(cases):
            with self.subTest(project=project):
                report, status, err = outcome(f"bad-{index}", **project)
                self.assertIsNone(report)
                self.assertNotEqual(status, 0)
                self.assertIn(message, err)

    def test_validate_config_lists_schema_documentation_and_refuses_bad_patterns(self):
        # 3.3.2: YAML schemas whose documentation keywords no extended check's tests read.
        base = {"inputs": ["schemas/*"], "cwd": ".", "command": ["${python}", "-c", "pass"]}
        checks = [dict(base, name="fast", kind="code", tier="default"), dict(base, name="slow", kind="code", tier="extended")]
        def outcome(label, **project):
            root = self.root / label
            root.mkdir()
            home, path = make_home(root, self.repo, project=dict({"checks": checks}, **project))
            return self.validate(path, home)
        report, status, _ = outcome("good", schema_documentation=["workflow/schemas/*.yaml"])
        self.assertEqual((status, report["schema_documentation"]), (0, ["workflow/schemas/*.yaml"]))
        report, status, _ = outcome("unset")
        self.assertEqual((status, report["schema_documentation"]), (0, None))
        cases = [({"schema_documentation": "workflow/schemas/*.yaml"}, "schema_documentation: expected array"),
                 ({"schema_documentation": ["/abs/schema.yaml"]}, "schema_documentation: patterns must stay inside the worktree"),
                 ({"schema_documentation": ["../schema.yaml"]}, "schema_documentation: patterns must stay inside the worktree"),
                 ({"schema_documentation": ["workflow/schemas/config.json"]}, "schema_documentation: patterns name .yaml or .yml files")]
        for index, (project, message) in enumerate(cases):
            with self.subTest(project=project):
                report, status, err = outcome(f"bad-{index}", **project)
                self.assertIsNone(report)
                self.assertNotEqual(status, 0)
                self.assertIn(message, err)

    def test_a_project_that_sets_neither_inert_key_keeps_its_fingerprint(self):
        # W-605: neither key enters the configuration unless the project sets it, so the
        # fingerprints of projects that set neither do not move.
        slow = {"name": "slow", "kind": "code", "tier": "extended", "inputs": ["src/*"], "cwd": ".",
                "command": ["${python}", "-c", "pass"]}
        def load(**project):
            return self.load(project=dict({"checks": [slow]}, **project))
        plain = load()
        effective = config._effective(plain)
        self.assertNotIn("documents_read_by_tests", effective)
        self.assertNotIn("inert_changes", effective["checks"][0])
        # Setting either key is a configuration change.
        for changed in (load(documents_read_by_tests=[]), load(checks=[dict(slow, inert_changes="run")])):
            with self.subTest(changed=changed["_sources"].get("documents_read_by_tests")):
                self.assertNotEqual(config_fingerprint(plain), config_fingerprint(changed))

    def test_a_batch_file_states_its_purpose_and_the_batch_it_follows(self):
        # W-443: the reason for each of the fifteen §2.10 batches existed only as prose in its guidance.
        example = ROOT / "examples/home/batches/example.json"
        held = json.loads(example.read_text())
        self.assertEqual([key in held for key in config.LINEAGE_KEYS], [True] * 4)
        report, status, _ = self.validate(example, ROOT / "examples/home")
        self.assertEqual((status, report["lineage"], report["warnings"]),
                         (0, {key: held[key] for key in config.LINEAGE_KEYS}, []))
        home = Path(shutil.copytree(ROOT / "examples/home", self.root / "home"))
        for follows, expected in ((7, "batch.follows: expected string or null"), ("", "batch.follows: invalid value"),
                                  ("a b", "batch.follows: invalid value")):
            write(home / "batches/example.json", dict(held, follows=follows))
            report, status, error = self.validate(home / "batches/example.json", home)
            with self.subTest(follows=follows):
                self.assertEqual((report, status), (None, 2))
                self.assertIn(expected, error)
        for key, value, expected in (("purpose", "", "batch.purpose: must not be empty"),
                                     ("reason", ["a"], "batch.reason: expected string"),
                                     ("from_issues", "TEAM-1", "batch.from_issues: expected array"),
                                     ("from_issues", ["TEAM 1"], r"batch.from_issues\[0\]: invalid value")):
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ConfigError, expected):
                self.load(batch={key: value})
        # A file without the keys loads as before, and holds none of them.
        self.assertEqual(self.load()["lineage"], {})
        self.assertEqual(self.load(batch={"follows": None})["lineage"], {"follows": None})

    def test_validate_config_reports_a_predecessor_that_is_no_batch_file_without_failing(self):
        lineage = {"purpose": "Repair what the review of the first batch found.", "follows": "fixture-first",
                   "reason": "The review found two defects.", "from_issues": ["DEV-7", "DEV-8"]}
        home, path = make_home(self.root, self.repo, batch=lineage)
        report, status, _ = self.validate(path, home)
        self.assertEqual((status, report["valid"], report["lineage"]), (0, True, lineage))
        [warning] = report["warnings"]
        self.assertNotIn("\n", warning)
        self.assertTrue(warning.startswith(f"batch fixture.follows: 'fixture-first' names no batch file in "
                                           f"{home / 'batches'}"), warning)
        # Found by its file name, or by the id of a file with another name (as the example batch has).
        write(home / "batches" / "older.json", dict(json.loads(path.read_text()), id="fixture-first"))
        self.assertEqual(self.validate(path, home)[0]["warnings"], [])
        (home / "batches" / "older.json").rename(home / "batches" / "fixture-first.json")
        write(home / "batches" / "broken.json", "{")  # another file that does not parse is not this batch's error
        self.assertEqual(self.validate(path, home)[0]["warnings"], [])
        write(path, dict(json.loads(path.read_text()), follows="fixture"))
        self.assertEqual(self.validate(path, home)[0]["warnings"], ["batch fixture.follows: 'fixture' is this batch itself"])

    def test_checks_gates_and_paths_are_validated(self):
        check = {"name": "x", "kind": "code", "tier": "default", "inputs": ["*.py"], "cwd": ".", "command": ["true"]}
        cases = [({"project": {"checks": [dict(check, cwd="..")]}}, "inside the worktree"),
                 ({"project": {"checks": [dict(check, command="python test.py")]}}, "expected array"),
                 ({"project": {"checks": [check, check]}}, "unique"),
                 ({"project": {"checks": [dict(check, kind="lint")]}}, "must be one of"),
                 ({"project": {"checks": [dict(check, inputs=[])]}}, "at least 1"),
                 ({"project": {"checks": [dict(check, inputs=["../x"])]}}, "inside the worktree"),
                 ({"project": {"checks": []}}, "at least 1"),
                 ({"project": {"delivery_checks": [{"cwd": "/abs", "command": ["true"]}]}}, "inside the worktree"),
                 ({"project": {"identity_files": ["missing.lock"]}}, "must exist"),
                 ({"project": {"guidance_files": ["empty.md"]}}, "file not found"),
                 ({"batch": {"human_gates": [{"issue_id": "DEV-1", "comment_id": "c", "author_id": "a", "approval_text": "ok"}]}},
                  "cannot also be"),
                 ({"batch": {"human_gates": [{"issue_id": "GATE-1", "comment_id": "c", "author_id": "a"}]}}, "missing required"),
                 ({"batch": {"required_done": ["DEV-1"]}}, "cannot also be"),
                 ({"site": {"state_root": str(self.repo / "state")}}, "outside the worktree")]
        for layers, error in cases:
            with self.subTest(layers=layers), self.assertRaisesRegex(ConfigError, error):
                self.load(**layers)
        write(self.root / "home" / "projects" / "empty.md", "  \n")
        with self.assertRaisesRegex(ConfigError, "must not be empty"):
            self.load(project={"guidance_files": ["empty.md"]})

    def test_supervision_launcher_and_integrity_fields(self):
        loaded = self.load()
        self.assertEqual(loaded["supervision"], {"stop_after": [], "on_block": "stop", "report_issues": [],
                                                 "decision_rules": "honor", "baseline_checks": False})
        self.assertEqual(loaded["launcher"]["backend"], "systemd-user")
        self.assertTrue(loaded["launcher"]["stop_on_exit"])
        self.assertIsNone(loaded["delivery_integrity"])
        loaded = self.load(site={"variables": {"cpus": "0-3"},
                                 "launcher": {"python": "${python}", "cpu_list": "${cpus}", "environment": {"PATH": "${home}/bin"}}},
                           batch={"supervision": {"stop_after": ["DEV-1"], "report_issues": ["TRACK-9"]}},
                           project={"delivery_integrity": {"manifest": "packet/manifest.json", "revision_field": "code_commit",
                                                           "required_checks": ["output"]}})
        self.assertEqual(loaded["launcher"]["cpu_list"], "0-3")
        self.assertEqual(loaded["launcher"]["python"], sys.executable)
        self.assertEqual(loaded["launcher"]["environment"]["PATH"], str(self.root / "home") + "/bin")
        self.assertEqual(loaded["_sources"]["supervision.stop_after"], "batch fixture")
        self.assertEqual(loaded["_sources"]["launcher.cpu_list"], "site")
        integrity = {"manifest": "m.json", "revision_field": "commit"}
        cases = [({"batch": {"supervision": {"stop_after": ["DEV-9"]}}}, "not in the issue allowlist"),
                 ({"batch": {"supervision": {"on_block": "retry"}}}, "must be one of"),
                 ({"batch": {"supervision": {"typo": 1}}}, "unknown key"),
                 ({"site": {"launcher": {"cpu_list": "all"}}}, "invalid CPU list"),
                 ({"site": {"launcher": {"backend": "cron"}}}, "must be one of"),
                 ({"project": {"delivery_integrity": dict(integrity, required_checks=["docs"])}}, "unknown check"),
                 ({"project": {"delivery_integrity": dict(integrity, manifest="../m.json")}}, "invalid value"),
                 ({"project": {"delivery_integrity": dict(integrity, file_hashes={"sha": "/abs"})}}, "invalid value"),
                 ({"project": {"delivery_integrity": {"manifest": "m.json"}}}, "missing required")]
        for layers, error in cases:
            with self.subTest(layers=layers), self.assertRaisesRegex(ConfigError, error):
                self.load(**layers)

    def test_home_discovery_order(self):
        with patch.dict(os.environ, {config.HOME_ENV: str(self.root / "env-home")}):
            self.assertEqual(find_home(str(self.root / "flag-home")), self.root / "flag-home")
            self.assertEqual(find_home(), self.root / "env-home")
        with patch.dict(os.environ, {}, clear=True), patch.dict(os.environ, {"HOME": str(self.root / "user")}):
            self.assertEqual(find_home(), self.root / "user" / ".config" / "linear-runner")

    def test_fingerprint_covers_resolved_values_not_provenance(self):
        loaded = self.load()
        resolved, fresh = pin_resolution(loaded, FakeLinear())
        self.assertTrue(fresh)
        baseline = config_fingerprint(resolved)
        self.assertNotEqual(baseline, config_fingerprint(dict(resolved, project_id="other")))
        self.assertNotEqual(baseline, config_fingerprint(dict(resolved, _guidance_parts=["changed"])))
        changed = copy.deepcopy(resolved); changed["policy"]["phases"]["max_repairs"] = 1
        self.assertNotEqual(baseline, config_fingerprint(changed))
        self.assertEqual(baseline, config_fingerprint(dict(resolved, _sources={}, _layers={})))
        # Launch settings never block resuming: they are recorded per launch instead.
        self.assertEqual(baseline, config_fingerprint(dict(resolved, launcher=dict(resolved["launcher"], cpu_list="3"))))
        # Nor does the batch's record for people (W-443): the engine never reads it.
        self.assertEqual(baseline, config_fingerprint(dict(resolved, lineage={"reason": "One corrected sentence."})))
        described = pin_resolution(self.load(batch={"purpose": "A fixture.", "follows": None}), FakeLinear())[0]
        self.assertEqual(baseline, config_fingerprint(described))


class RunnerIdentityTests(unittest.TestCase):
    """The fingerprint names the runner by commit and dirty flag, not by checkout path."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home, self.batch = make_home(self.root, self.root / "repo",
                                          project={"guidance_files": ["${runner_root}/prompts/generic.md", "../guidance.md"]})

    def checkout(self, name):
        """Copy the runner sources into a fresh Git repository with a deterministic commit."""
        target = self.root / name
        for relative in ("linear_runner/__init__.py", "linear_runner/config.py", "linear_runner/version.py",
                         "linear_runner/linear/__init__.py",
                         "linear_runner/linear/client.py", "linear_runner/backends/__init__.py",
                         "linear_runner/backends/codex.py", "linear_runner/backends/claude.py", "prompts/generic.md",
                         "interface-migrations.json", *[
                str(p.relative_to(ROOT)) for folder in ("registry", "schema") for p in (ROOT / folder).glob("*.json")]):
            (target / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, target / relative)
        env = dict(os.environ, GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                   GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
                   GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z")
        for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "runner"]):
            subprocess.run(["git", "-C", str(target), *args], check=True, env=env)
        return target, env

    def fingerprint(self, checkout):
        script = ("import json, sys\nfrom linear_runner import config\n"
                  "c = config.load_config(sys.argv[1], sys.argv[2]); c.update(project_id='p', assignee_id='u')\n"
                  "print(json.dumps([config.config_fingerprint(c), c['runner'], c['variables']['runner_root']]))")
        output = subprocess.run([sys.executable, "-c", script, str(self.batch), str(self.home)], cwd=checkout,
                                check=True, capture_output=True, text=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1")).stdout
        return json.loads(output)

    def test_moving_checkout_keeps_fingerprint_but_commit_or_dirty_changes_it(self):
        first, env = self.checkout("checkout-a")
        second, _ = self.checkout("elsewhere/checkout-b")
        a, b = self.fingerprint(first), self.fingerprint(second)
        # ${runner_root} is the checkout root (where runner.py, registry/ and schema/ live), not the package.
        self.assertEqual((a[2], b[2]), (str(first), str(second)))
        self.assertEqual(a[1]["commit"], subprocess.run(["git", "-C", str(first), "rev-parse", "HEAD"], check=True,
                                                        capture_output=True, text=True).stdout.strip())
        self.assertNotEqual(a[2], b[2])
        self.assertEqual(a[1], b[1])
        self.assertFalse(a[1]["dirty"])
        self.assertEqual(a[0], b[0])
        (second / "prompts" / "generic.md").write_text("Edited guidance in the runner checkout.")
        dirty = self.fingerprint(second)
        self.assertTrue(dirty[1]["dirty"])
        self.assertNotEqual(dirty[0], a[0])
        subprocess.run(["git", "-C", str(second), "commit", "-qam", "new runner revision"], check=True, env=env)
        committed = self.fingerprint(second)
        self.assertNotEqual(committed[1]["commit"], a[1]["commit"])
        self.assertFalse(committed[1]["dirty"])
        self.assertNotEqual(committed[0], a[0])

    def test_runner_identity_outside_git_is_unknown(self):
        self.assertEqual(config.runner_identity(self.root / "not-a-repo"), {"release": RELEASE, "commit": None, "dirty": None})

    def test_path_normalization_is_exact(self):
        root = "/opt/runner"
        value = {"a": root, "b": root + "/prompts/x.md", "c": root + "-other/x", root + "/k": [root + "/y"]}
        self.assertEqual(config._portable(value, root),
                         {"a": "${runner_root}", "b": "${runner_root}/prompts/x.md", "c": root + "-other/x",
                          "${runner_root}/k": ["${runner_root}/y"]})


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def client(self, responses):
        client = LinearClient({"token_env": "UNUSED_TEST_TOKEN"}); calls = []
        def call(name, **args):
            calls.append((name, args))
            value = responses[name]
            return copy.deepcopy(value(args) if callable(value) else value)
        client.call = call
        return client, calls

    def test_project_names_resolve_exactly_once_or_fail(self):
        page = {"projects": [{"id": "p-1", "name": "Thesis"}, {"id": "p-2", "name": "Thesis archive"}], "hasNextPage": False}
        client, calls = self.client({"list_projects": page})
        self.assertEqual(client.resolve_project("Thesis"), "p-1")
        self.assertEqual(calls[0], ("list_projects", {"query": "Thesis", "limit": 50}))
        with self.assertRaisesRegex(RuntimeError, "no exact match"):
            client.resolve_project("thesis")
        client, _ = self.client({"list_projects": [{"id": "a", "name": "Dup"}, {"id": "b", "name": "Dup"}]})
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            client.resolve_project("Dup")
        pages = {None: {"projects": [{"id": "x", "name": "Other"}], "hasNextPage": True, "cursor": "c2"},
                 "c2": {"projects": [{"id": "y", "name": "Later"}], "hasNextPage": False}}
        client, _ = self.client({"list_projects": lambda args: pages[args.get("cursor")]})
        self.assertEqual(client.resolve_project("Later"), "y")

    def test_project_resolution_prefers_the_uuid_issues_reference(self):
        # Linear returns a short project id plus the UUID that issues carry as projectId.
        page = {"projects": [{"id": "P-TEAM-12", "uuid": "uuid-of-thesis", "name": "Thesis"}],
                "hasNextPage": False}
        client, _ = self.client({"list_projects": page})
        self.assertEqual(client.resolve_project("Thesis"), "uuid-of-thesis")

    def test_tool_errors_carry_the_server_detail(self):
        client = LinearClient({"token_env": "UNUSED_TEST_TOKEN"})
        client.initialized = True
        client.rpc = lambda method, params=None, notification=False: {
            "isError": True, "content": [{"type": "text", "text": "limit: Too big: expected number to be <=50"}]}
        with self.assertRaisesRegex(RuntimeError, r"list_projects failed \(limit: Too big"):
            client.call("list_projects", query="x", limit=250)

    def test_assignee_me_and_exact_user_names(self):
        client, calls = self.client({"get_user": {"id": "u-me", "name": "Owner"},
                                     "list_users": {"users": [{"id": "u-1", "name": "Ada", "email": "ada@example.invalid"},
                                                              {"id": "u-2", "name": "Ada Lovelace"}]}})
        self.assertEqual(client.resolve_user("me"), "u-me")
        self.assertEqual(calls[0], ("get_user", {"query": "me"}))
        self.assertEqual(client.resolve_user("ada@example.invalid"), "u-1")
        with self.assertRaisesRegex(RuntimeError, "no exact match"):
            client.resolve_user("Grace")
        client, _ = self.client({"get_user": {"name": "No id"}})
        with self.assertRaisesRegex(RuntimeError, "no ID"):
            client.resolve_user("me")

    def test_resolution_is_pinned_with_sources_and_reused(self):
        home, batch = make_home(self.root, self.root / "repo")
        loaded = load_config(batch, home)
        linear = FakeLinear()
        resolved, fresh = pin_resolution(loaded, linear)
        self.assertTrue(fresh)
        self.assertEqual((resolved["project_id"], resolved["assignee_id"]), ("p", "owner"))
        self.assertEqual(linear.resolutions, [("project", "Fixture project"), ("user", "me")])
        write_resolved(resolved)
        pinned = json.loads((Path(resolved["state_dir"]) / "resolved-config.json").read_text())
        self.assertEqual(pinned["resolution"]["ids"], {"project_id": "p", "assignee_id": "owner"})
        self.assertEqual(pinned["sources"]["project_id"], "Linear name resolution")
        self.assertEqual(pinned["sources"]["checks"], "project fixture")
        self.assertEqual(pinned["config_sha256"], config_fingerprint(resolved))
        self.assertNotIn("_sources", pinned["config"])
        self.assertIn("TEST_LINEAR_TOKEN", json.dumps(pinned))  # the reference, never a value
        # A later run reuses pinned IDs without any Linear call.
        class NoNetwork:
            def __getattr__(self, name):
                raise AssertionError("pinned IDs must be reused without Linear access")
        again, fresh = pin_resolution(load_config(batch, home), NoNetwork())
        self.assertFalse(fresh)
        self.assertEqual(config_fingerprint(again), config_fingerprint(resolved))
        self.assertEqual(again["_sources"]["project_id"], "pinned resolved-config.json")
        # Renamed project or changed guidance cannot silently reuse the pinned batch once it has run.
        write(Path(resolved["state_dir"]) / "state.json", "{}")
        project = json.loads((home / "projects/fixture.json").read_text())
        write(home / "projects/fixture.json", dict(project, linear_project="Renamed"))
        with self.assertRaisesRegex(ConfigError, "names changed"):
            pin_resolution(load_config(batch, home), NoNetwork())
        write(home / "projects/fixture.json", project)
        write(home / "guidance.md", "Different scope")
        with self.assertRaisesRegex(ConfigError, "Configuration/guidance changed"):
            pin_resolution(load_config(batch, home), NoNetwork())

    def test_a_batch_that_has_not_run_replaces_its_pin_with_the_files_as_they_are(self):
        # W-378: s210-impl-a-20261007 was dry-run, one guidance sentence was corrected, and then
        # `dry-run` refused the change while `recover repin-config` had "no pinned state to re-pin".
        home, batch = make_home(self.root, self.root / "repo")
        resolved, _ = pin_resolution(load_config(batch, home), FakeLinear())
        write_resolved(resolved)
        pinned_path = Path(resolved["state_dir"]) / "resolved-config.json"
        self.assertFalse((pinned_path.parent / "state.json").exists())
        notices = []
        with patch.object(config, "NOTICE", notices.append):
            same, fresh = pin_resolution(load_config(batch, home), FakeLinear())
            self.assertEqual((fresh, notices), (False, []))  # unchanged files keep the pin, with no word
            write(home / "guidance.md", "One corrected sentence.")
            linear = FakeLinear()
            adopted, fresh = pin_resolution(load_config(batch, home), linear)
        self.assertTrue(fresh)
        self.assertEqual(linear.resolutions, [("project", "Fixture project"), ("user", "me")])
        self.assertNotEqual(config_fingerprint(adopted), config_fingerprint(resolved))
        [notice] = notices
        self.assertIn("This batch has not run yet, so the configuration pinned at", notice)
        self.assertIn("is replaced by the configuration files as they are now.", notice)
        write_resolved(adopted)
        self.assertEqual(json.loads(pinned_path.read_text())["config_sha256"], config_fingerprint(adopted))
        again, fresh = pin_resolution(load_config(batch, home), FakeLinear())
        self.assertEqual((fresh, config_fingerprint(again)), (False, config_fingerprint(adopted)))
        # A command that has no Linear client, the watchdog's, never re-pins.
        write(home / "guidance.md", "Another sentence.")
        with self.assertRaisesRegex(ConfigError, "Configuration/guidance changed"):
            pin_resolution(load_config(batch, home), None)



class InterfaceVersionTests(unittest.TestCase):
    """The runner-project interface a project profile and a batch file declare (W-205)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"

    def load(self, project=None, batch=None):
        home, path = make_home(self.root, self.repo, project=project, batch=batch)
        return load_config(path, home)

    def interface(self, current, migrations):
        """Stand-in interface files: ``current`` and the given migrations."""
        interface = write(self.root / "interface.json", {"interface_version": current, "covers": ["batch file schema"]})
        table = write(self.root / "migrations.json", {"migrations": migrations})
        for name, path in (("INTERFACE_PATH", interface), ("MIGRATIONS_PATH", table)):
            patcher = patch.object(config, name, path); patcher.start(); self.addCleanup(patcher.stop)

    def test_the_published_interface_and_migrations_are_consistent(self):
        current = config.read_json(config.INTERFACE_PATH)
        self.assertEqual(current["covers"], ["project profile schema", "guidance slots", "site.json keys", "labels",
                                             "batch file schema"])
        migrations = config.read_layer(config.MIGRATIONS_PATH, "interface-migrations", "migrations")["migrations"]
        self.assertEqual([(m["from"], m["to"]) for m in migrations],
                         [(n, n + 1) for n in range(1, current["interface_version"])])
        example = load_config(ROOT / "examples/home/batches/example.json", ROOT / "examples/home")
        self.assertEqual(example["_interface"]["undeclared"], [])

    def test_a_matching_interface_passes_and_is_reported(self):
        loaded = self.load(project={"interface_version": 1}, batch={"interface_version": 1})
        self.assertEqual(loaded["_interface"], {"current": 1, "declared": {"batch fixture": 1, "project fixture": 1},
                                                "undeclared": [], "note": None})
        self.assertNotIn("_interface", config._effective(loaded))  # never part of the fingerprint

    def test_an_undeclared_interface_is_reported_not_refused(self):
        loaded = self.load(batch={"interface_version": 1})
        self.assertEqual(loaded["_interface"]["undeclared"], ["project fixture"])
        self.assertIn('Declare "interface_version": 1 in project fixture', loaded["_interface"]["note"])

    def test_an_older_interface_fails_with_every_migration_step_before_any_schema_error(self):
        self.interface(3, [
            {"from": 1, "to": 2, "release": "2.1.0", "changes": ["checks[].tier was renamed checks[].level."],
             "steps": ["Rename tier to level in every check."]},
            {"from": 2, "to": 3, "release": "3.0.0", "changes": ["Batch supervision.on_block became required."],
             "steps": ["Add \"on_block\": \"stop\" to the batch supervision block."]}])
        # The file already has a key interface 1 does not know; the migration hint still comes first.
        with self.assertRaises(ConfigError) as caught:
            self.load(project={"interface_version": 1, "unknown_new_key": True}, batch={"interface_version": 3})
        message = str(caught.exception)
        self.assertTrue(message.startswith("project fixture.interface_version is 1, but this runner implements "
                                           "interface 3."), message)
        self.assertIn("interface 1 -> 2 (release 2.1.0): checks[].tier was renamed checks[].level. To migrate: "
                      "Rename tier to level in every check.", message)
        self.assertIn("interface 2 -> 3 (release 3.0.0): Batch supervision.on_block became required.", message)
        self.assertTrue(message.endswith("Then set interface_version to 3."))

    def test_a_missing_migration_and_a_newer_interface_are_named(self):
        self.interface(2, [])
        with self.assertRaisesRegex(ConfigError, r"batch fixture\.interface_version is 1.*interface 1 -> 2: no "
                                                 r"migration is recorded; see CHANGELOG\.md"):
            self.load(batch={"interface_version": 1})
        with self.assertRaisesRegex(ConfigError, r"project fixture\.interface_version 5 is newer than this runner's "
                                                 r"interface 2; update the runner"):
            self.load(project={"interface_version": 5})

    def test_validate_config_prints_the_interface(self):
        home, path = make_home(self.root, self.repo, project={"interface_version": 1})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["validate-config", "--batch", str(path), "--home", str(home)])
        report = json.loads(out.getvalue())["interface"]
        self.assertEqual((report["current"], report["undeclared"]), (1, ["batch fixture"]))


if __name__ == "__main__":
    unittest.main()
