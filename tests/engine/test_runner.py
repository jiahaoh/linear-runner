"""Engine behavior: real Git and checks, fake boundary for Codex and Linear I/O."""
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from linear_runner.config import (RUNNER_ROOT, config_fingerprint, load_config, load_registry, pin_resolution,
                                  write_resolved)
from tests.fixtures import FakeLinear, make_home, make_repo
from linear_runner.linear.client import LinearClient
from linear_runner import cli as cli_module
from linear_runner.engine import runner as runner_module
from linear_runner.cli import main
from linear_runner.backends.codex import execution_evidence
from linear_runner.linear import attention
from linear_runner.linear import messages
from linear_runner.reporting import records as records_module
from linear_runner.engine.delivery import check_deferred, check_passed, check_skipped
from linear_runner.engine.runner import (RESULT_SCHEMA, ContractChanged, Runner, expected_seconds, fingerprint, git, issue_contract, project_lock,
                                         publication_form, published_contract_matches, published_issue, resolve_profile, review_criteria,
                                         review_schema, usage_totals, write_json)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.repo = self.root / "repo"; self.repo.mkdir()
        make_repo(self.repo)
        self.home, self.batch = make_home(self.root, self.repo)
        self.linear = FakeLinear()
        self.config, _ = pin_resolution(load_config(self.batch, self.home), self.linear)
        self.policy = self.config["policy"]
        self.runner = Runner(self.config, self.linear)
        self.calls = []
        def codex(prompt, directory, **kwargs):
            phase = Path(directory).name.split('-')[0]; self.calls.append(phase)
            Path(directory).mkdir(parents=True)
            if phase in ("implement", "repair"):
                (self.repo / "result.txt").write_text("ready")
            session = kwargs.get("resume") or phase
            write_json(Path(directory) / "session.json", {"session_id": session, "requested_model": kwargs["model"],
                       "requested_reasoning_effort": kwargs["effort"], "exit_code": 0,
                       "execution_evidence": {"usage_events": [{"usage": {"input_tokens": 100, "output_tokens": 5}}]}})
            result = {"issue_id": "DEV-1", "status": "ready", "commit": git(self.repo, "rev-parse", "HEAD"),
                      "summary": "Ready", "acceptance": [{"criterion": "Produce validated output", "satisfied": True, "evidence": "result.txt and successful output check"}],
                      "limitations": []}
            return result, [], session
        self.runner.run_session = codex

    # --- End-to-end lifecycle and controller-owned commit ------------------------

    def test_end_to_end_only_implementation_and_review_use_models(self):
        start = git(self.repo, "rev-parse", "HEAD")
        self.runner.execute(limit=1)
        self.assertEqual(self.calls, ["implement", "review"])
        self.assertEqual(self.linear.data["statusType"], "completed")
        self.assertEqual(self.runner.state["phase"], "queue_complete")
        self.assertFalse(git(self.repo, "status", "--porcelain"))
        # The controller, not the worker, made exactly one commit on top of the baseline.
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^"), start)
        # The fixture issue has no title: the generic wording, the worker's summary and the trailer.
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "feat(dev-1): implement validated issue deliverables")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%(trailers:key=Linear-Issue,valueonly)").strip(), "DEV-1")
        self.runner.execute(limit=1)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue((self.runner.root / "terminal-report.json").is_file())
        manifest = json.loads((Path(self.runner.state["history"][0]["run_dir"]) / "controller-manifest.json").read_text())
        self.assertEqual(manifest["issue_url"], "https://linear.app/test/issue/DEV-1")
        # Stage comments name what ran: the fixture's Standard pools are astra medium on Codex.
        self.assertIn("Implementation runs with astra (medium effort, Codex).", self.linear.last("DEV-1", "claim"))
        self.assertIn("Repairs, if needed, run with luna (max effort, Codex).", self.linear.last("DEV-1", "claim"))
        self.assertIn("It was implemented with astra (medium effort, Codex) and reviewed with astra (medium effort, "
                      "Codex).", self.linear.last("DEV-1", "done"))
        self.assertNotIn("_sources", manifest["config"])

    def test_worker_commit_is_rejected_before_controller_commit(self):
        original = self.runner.run_session
        def committing(prompt, directory, **kwargs):
            value = original(prompt, directory, **kwargs)
            if kwargs.get("writable"):
                git(self.repo, "add", "--all"); git(self.repo, "commit", "-qm", "worker commit")
            return value
        self.runner.run_session = committing
        with self.assertRaisesRegex(RuntimeError, "changed Git history"):
            self.runner.execute(limit=1)
        self.assertNotEqual(self.linear.data["statusType"], "completed")

    def test_missing_labels_and_changed_dependency_fail_before_model(self):
        self.linear.data["labels"] = ["Implementation"]
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            self.runner.execute(limit=1)
        self.assertFalse(self.calls)
        self.linear.data["labels"] = ["Implementation", "Standard"]
        self.linear.data["relations"]["blockedBy"] = [{"id": "OTHER-1"}]
        self.linear.others["OTHER-1"] = {"id": "OTHER-1", "statusType": "started"}
        with self.assertRaisesRegex(RuntimeError, "prerequisite"):
            self.runner.execute(limit=1)
        self.assertFalse(self.calls)

    # --- Linear workflow states ---------------------------------------------------

    def test_review_phase_moves_issue_to_in_review_with_readback(self):
        original = self.runner.run_session
        seen = []
        def observe(prompt, directory, **kwargs):
            seen.append((Path(directory).name.split("-")[0], self.linear.data["status"]))
            return original(prompt, directory, **kwargs)
        self.runner.run_session = observe
        self.runner.execute(limit=1)
        self.assertEqual(self.linear.writes, ["In Progress", "In Review", "Done"])
        self.assertEqual(seen, [("implement", "In Progress"), ("review", "In Review")])
        self.assertEqual(self.linear.data["status"], "Done")

    def test_repairs_and_validation_stay_in_progress(self):
        self.runner.config["checks"][0]["command"] = [sys.executable, "-c", "import sys; from pathlib import Path; "
                                                      "sys.exit(0 if Path('result.txt').read_text() == 'fixed' else 1)"]
        original = self.runner.run_session
        statuses = []
        def repairing(prompt, directory, **kwargs):
            value = original(prompt, directory, **kwargs)
            statuses.append(self.linear.data["status"])
            if Path(directory).name.startswith("repair"):
                (self.repo / "result.txt").write_text("fixed")
            return value
        self.runner.run_session = repairing
        self.runner.execute(limit=1)
        self.assertEqual(statuses, ["In Progress", "In Progress", "In Review"])
        self.assertEqual(self.linear.writes, ["In Progress", "In Review", "Done"])

    def test_lagging_status_read_back_is_read_again_without_a_second_write(self):
        # W-238: Linear showed In Review only a moment after acknowledging the write.
        self.linear.lag = 2
        self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["phase"], "queue_complete")
        self.assertEqual(self.linear.writes, ["In Progress", "In Review", "Done"])

    def test_in_review_readback_failure_stops_before_review(self):
        original = self.linear.call
        def ignored(name, **args):
            if args.get("state") == "In Review":
                self.linear.writes.append("In Review (not applied)")
                return copy.deepcopy(self.linear.data)
            return original(name, **args)
        self.linear.call = ignored
        with self.assertRaisesRegex(RuntimeError, "read-back does not show In Review"):
            self.runner.execute(limit=1)
        self.assertEqual(self.calls, ["implement"])
        self.assertEqual(self.runner.state["active"]["step"], "review")
        self.linear.call = original
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.calls, ["implement", "review"])
        self.assertEqual(self.linear.data["status"], "Done")

    def test_interrupted_in_review_write_resumes_without_rewrite(self):
        original = self.linear.call
        def lost(name, **args):
            result = original(name, **args)
            if args.get("state") == "In Review":
                raise RuntimeError("response lost after In Review write")
            return result
        self.linear.call = lost
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.runner.execute(limit=1)
        self.assertEqual(self.linear.data["status"], "In Review")
        self.assertEqual(self.calls, ["implement"])
        self.linear.call = original
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.linear.writes, ["In Progress", "In Review", "Done"])
        self.assertEqual(self.calls, ["implement", "review"])

    def test_failed_review_resumes_from_in_review(self):
        original = self.runner.run_session
        def blocked(prompt, directory, **kwargs):
            result, events, session = original(prompt, directory, **kwargs)
            if not kwargs.get("writable"):
                result["status"] = "blocked"
            return result, events, session
        self.runner.run_session = blocked
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            self.runner.execute(limit=1)
        self.assertEqual(self.linear.data["status"], "In Review")
        self.runner.run_session = original
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.linear.writes, ["In Progress", "In Review", "Done"])
        self.assertEqual(self.calls, ["implement", "review", "review"])

    def test_foreign_live_states_block_each_step(self):
        cases = [("validate", "In Review", "started"), ("review", "Blocked", "started"), ("publish", "In Progress", "started"),
                 ("publish", "Canceled", "canceled"), ("done", "In Review", "started")]
        for step, status, kind in cases:
            with self.subTest(step=step, status=status):
                with self.assertRaisesRegex(RuntimeError, "state changed outside"):
                    self.runner.verify_live_state({"status": status, "statusType": kind}, step)
        for step, status, kind in [("implement", "Todo", "unstarted"), ("implement", "In Progress", "started"),
                                   ("review", "In Progress", "started"), ("review", "In Review", "started"),
                                   ("publish", "In Review", "started"), ("publish", "Done", "completed"), ("done", "Done", "completed")]:
            self.runner.verify_live_state({"status": status, "statusType": kind}, step)

    def test_renamed_workspace_states_are_used(self):
        self.runner.config["states"] = {"in_progress": "Doing", "review": "Checking", "done": "Shipped"}
        original = self.linear.call
        def mapped(name, **args):
            result = original(name, **args)
            if name == "save_issue":
                self.linear.data["statusType"] = {"Doing": "started", "Checking": "started", "Shipped": "completed"}[args["state"]]
            return result
        self.linear.call = mapped
        self.runner.execute(limit=1)
        self.assertEqual(self.linear.writes, ["Doing", "Checking", "Shipped"])

    # --- Gates -------------------------------------------------------------------

    def test_human_gate_requires_pinned_done_comment_author_and_text(self):
        gate = {"issue_id": "GATE-1", "comment_id": "approval", "author_id": "owner", "approval_text": "approved"}
        self.runner.config["human_gates"] = [gate]
        self.linear.others["GATE-1"] = {"id": "GATE-1", "statusType": "completed"}
        good = {"id": "approval", "author": {"id": "owner"}, "body": "Scope approved."}
        cases = [([], "completed"), ([dict(good, id="other")], "completed"), ([dict(good, author={"id": "someone"})], "completed"),
                 ([dict(good, body="Scope pending.")], "completed"), ([good, good], "completed"), ([good], "started")]
        for comments, state in cases:
            with self.subTest(comments=comments, state=state):
                self.linear.comments = lambda identity, c=comments: copy.deepcopy(c)
                self.linear.others["GATE-1"]["statusType"] = state
                with self.assertRaisesRegex(RuntimeError, "Human approval"):
                    self.runner.execute(limit=1)
                self.assertFalse(self.calls)
        self.linear.comments = lambda identity: [copy.deepcopy(good)]
        self.linear.others["GATE-1"]["statusType"] = "completed"
        self.runner.execute(limit=1)
        self.assertEqual(self.linear.data["statusType"], "completed")

    def test_required_done_gate_blocks_dispatch(self):
        self.runner.config["required_done"] = ["READY-1"]
        self.linear.others["READY-1"] = {"id": "READY-1", "statusType": "started"}
        with self.assertRaisesRegex(RuntimeError, "READY-1 is not Done"):
            self.runner.execute(limit=1)
        self.assertFalse(self.calls)
        self.assertEqual(self.linear.data["statusType"], "unstarted")

    # --- Routing, budgets and repairs -----------------------------------------

    def test_review_floor_and_labels_pin(self):
        self.linear.data["labels"] = ["Validation", "Economy"]
        self.assertEqual(resolve_profile(self.config, self.linear.data, "review")["profile"], "Deep")
        self.assertEqual(resolve_profile(self.config, self.linear.data, "repair")["profile"], "Economy")
        self.linear.data["labels"] = ["Maintenance", "Economy"]
        self.assertEqual(resolve_profile(self.config, self.linear.data, "review")["profile"], "Standard")
        self.assertEqual(resolve_profile(self.config, self.linear.data, "implement")["selection_source"], "issue labels")
        self.linear.data["labels"] = ["Implementation", {"name": "Deep"}]
        self.assertEqual(resolve_profile(self.config, self.linear.data, "review")["model"], "astra")
        self.assertEqual(resolve_profile(self.config, self.linear.data, "review")["effort"], "high")

    def test_phase_overrides_set_the_active_issue_phase_timeout(self):
        self.runner.config["phase_overrides"] = {"DEV-1": {"repair": {"timeout_seconds": 9000}}}
        registry = self.policy["phases"]["phases"]
        self.assertEqual(self.runner.phase_timeout("repair"), registry["repair"]["timeout_seconds"])  # no active issue
        self.runner.state["active"] = {"issue_id": "DEV-1"}
        self.assertEqual(self.runner.phase_timeout("repair"), 9000)
        self.assertEqual(self.runner.phase_timeout("implement"), registry["implement"]["timeout_seconds"])
        self.runner.state["active"] = {"issue_id": "DEV-2"}
        self.assertEqual(self.runner.phase_timeout("repair"), registry["repair"]["timeout_seconds"])

    def test_soft_budget_is_persistent_checkpoint(self):
        self.policy["phases"]["phases"]["implement"]["budget"]["input_tokens"] = 1
        with self.assertRaisesRegex(RuntimeError, "soft budget"):
            self.runner.execute(limit=1)
        with self.assertRaisesRegex(RuntimeError, "reconciliation"):
            self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.calls, ["implement"])

    def test_repair_limits_survive_resume(self):
        self.runner.config["checks"][0]["command"] = [sys.executable, "-c", "raise SystemExit(1)"]
        with self.assertRaisesRegex(RuntimeError, "Repeated unchanged failure|repair limit"):
            self.runner.execute(limit=1)
        repairs = self.runner.state["active"]["repairs"]
        with self.assertRaisesRegex(RuntimeError, "Repeated unchanged failure|repair limit"):
            self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.runner.state["active"]["repairs"], repairs)

    def test_two_repairs_share_one_escalation_and_survive_resume(self):
        self.linear.data["labels"] = ["Maintenance", "Economy"]
        self.config["checks"][0]["command"] = [sys.executable, "-c", "raise SystemExit(1)"]
        original = self.runner.run_session
        models = []
        def changing(*args, **kwargs):
            value = original(*args, **kwargs)
            models.append(kwargs["model"])
            if kwargs.get("writable"):
                (self.repo / "result.txt").write_text(str(len(self.calls)))
            return value
        self.runner.run_session = changing
        with self.assertRaisesRegex(RuntimeError, "repair limit"):
            self.runner.execute(limit=1)
        active = self.runner.state["active"]
        self.assertEqual(active["repairs"], 2)
        self.assertEqual(active["escalation"], "Deep")
        self.assertEqual(self.calls, ["implement", "repair", "repair"])
        self.assertEqual(models, ["luna", "luna", "astra"])
        with self.assertRaisesRegex(RuntimeError, "repair limit|Repeated"):
            self.runner.execute(limit=1, resume=True)
        self.assertEqual(len(self.calls), 3)

    def test_unavailable_model_stops_before_claim_or_dispatch(self):
        for phases in self.policy["pools"]["pools"]["*"]["Standard"].values():
            phases[0]["model"] = "unavailable"
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            self.runner.execute(limit=1)
        self.assertEqual(self.linear.data["statusType"], "unstarted")
        self.assertFalse(self.calls)
        # A listed model without the requested effort is also unavailable (fresh state: config changed).
        config = copy.deepcopy(self.config); config["state_dir"] = str(self.root / "state-effort")
        config["policy"]["pools"]["pools"]["*"]["Standard"] = {
            phase: [{"backend": "codex", "model": "luna", "effort": "medium"}] for phase in ("implement", "repair", "review")}
        runner = Runner(config, self.linear); runner.run_session = self.runner.run_session
        write_json(self.root / "models.json", {"models": [{"slug": "luna", "supported_reasoning_levels": [{"effort": "max"}]}]})
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            runner.execute(limit=1)
        self.assertFalse(self.calls)

    # --- Check evidence reuse and frozen source ------------------------------------

    def test_evidence_reuse_and_invalidation(self):
        self.runner.execute(limit=1)
        run = Path(self.runner.state["history"][0]["run_dir"])
        active = {"run_dir": str(run), "issue_id": "DEV-1", "starting_commit": git(self.repo, "rev-parse", "HEAD")}
        self.assertTrue(self.runner.run_checks(active))
        records = json.loads((Path(active["validation_dir"]) / "checks.json").read_text())
        self.assertTrue(records[0]["reused"])
        (self.repo / "result.txt").write_text("bad")
        self.assertFalse(self.runner.run_checks(active))
        (self.repo / "result.txt").write_text("ready")
        self.assertTrue(self.runner.run_checks(active))

    def test_evidence_survives_a_relaunch_and_the_ignored_files_a_check_writes(self):
        # W-282: each recovery needs a new launch, and each launch is a new unit with its own
        # INVOCATION_ID; the W-266 repairs changed no worktree file, yet every check ran again.
        from unittest import mock
        from linear_runner.engine.runner import LAUNCH_VARIABLES, evidence_environment
        (self.repo / ".gitignore").write_text("cache/\n")
        git(self.repo, "add", ".gitignore"); git(self.repo, "commit", "-qm", "ignore the cache")
        # A check that passes and, like pytest or Sphinx, leaves an ignored file its inputs match.
        writes_cache = [sys.executable, "-c", "import pathlib; pathlib.Path('cache').mkdir(exist_ok=True); "
                                              "pathlib.Path('cache/nodeids').write_text('ids')"]
        self.config["checks"] = [{"name": "tests", "kind": "code", "tier": "default", "inputs": ["*", "**/*"],
                                  "cwd": ".", "command": writes_cache}]
        active = {"run_dir": str(self.root / "runs" / "manual"), "issue_id": "DEV-1",
                  "starting_commit": git(self.repo, "rev-parse", "HEAD")}
        Path(active["run_dir"]).mkdir(parents=True)
        def record():
            return json.loads((Path(active["validation_dir"]) / "checks.json").read_text())[0]
        with mock.patch.dict(os.environ, {"INVOCATION_ID": "first-launch", "JOURNAL_STREAM": "8:1"}):
            self.assertTrue(self.runner.run_checks(active))
            first = record()
            self.assertFalse(first["reused"])
            self.assertTrue((self.repo / "cache" / "nodeids").is_file())
        with mock.patch.dict(os.environ, {"INVOCATION_ID": "second-launch", "JOURNAL_STREAM": "8:2"}):
            self.assertNotIn("INVOCATION_ID", evidence_environment(self.config))
            self.assertTrue(self.runner.run_checks(active))
            second = record()
        self.assertTrue(second["reused"])
        self.assertEqual(second["key"], first["key"])
        self.assertTrue({"INVOCATION_ID", "JOURNAL_STREAM", "SYSTEMD_EXEC_PID"} <= LAUNCH_VARIABLES)
        # Everything else still invalidates: another environment value, or a changed input.
        with mock.patch.dict(os.environ, {"SOME_TOOL_HOME": "/elsewhere"}):
            self.assertTrue(self.runner.run_checks(active))
            self.assertFalse(record()["reused"])
        self.assertTrue(self.runner.run_checks(active))
        self.assertFalse(record()["reused"])  # the previous round ran under the other environment
        self.assertTrue(self.runner.run_checks(active))
        self.assertTrue(record()["reused"])
        (self.repo / "cache" / "nodeids").write_text("other ids")
        self.assertTrue(self.runner.run_checks(active))
        self.assertFalse(record()["reused"])

    def test_a_check_sets_and_unsets_its_own_environment(self):
        # W-524: the project's check_environment applied to every check; the CI-like check had to
        # hide a variable with `/usr/bin/env -u` in its command.
        from unittest import mock
        names = ("PROJECT_A", "PROJECT_B", "CHECK_C", "INHERITED_D")
        dump = [sys.executable, "-c", "import json, os, pathlib; pathlib.Path(r'{run_dir}', 'env.json').write_text("
                                      f"json.dumps({{k: os.environ.get(k) for k in {names!r}}}))"]
        self.config["check_environment"] = dict(self.config["check_environment"], PROJECT_A="a", PROJECT_B="b")
        self.config["checks"] = [{"name": "ci", "kind": "code", "tier": "default", "inputs": ["*"], "cwd": ".",
                                  "command": dump, "environment": {"CHECK_C": "c"},
                                  "unset_environment": ["PROJECT_A", "INHERITED_D"]}]
        active = {"run_dir": str(self.root / "runs" / "manual"), "issue_id": "DEV-1",
                  "starting_commit": git(self.repo, "rev-parse", "HEAD")}
        Path(active["run_dir"]).mkdir(parents=True)
        with mock.patch.dict(os.environ, {"INHERITED_D": "d"}):
            self.assertTrue(self.runner.run_checks(active))
        record = json.loads((Path(active["validation_dir"]) / "checks.json").read_text())[0]
        seen = json.loads((Path(record["log"]).parent / "env.json").read_text())
        self.assertEqual(seen, {"PROJECT_A": None, "PROJECT_B": "b", "CHECK_C": "c", "INHERITED_D": None})
        self.assertEqual({k: record["environment_overrides"].get(k) for k in ("PROJECT_A", "PROJECT_B", "CHECK_C")},
                         {"PROJECT_A": None, "PROJECT_B": "b", "CHECK_C": "c"})
        self.assertEqual(record["unset_environment"], ["PROJECT_A", "INHERITED_D"])

    def test_a_change_of_a_checks_own_environment_reruns_it(self):
        # W-524: both keys are part of the check definition, so of its evidence key.
        quick = [sys.executable, "-c", "pass"]
        check = {"name": "ci", "kind": "code", "tier": "default", "inputs": ["*"], "cwd": ".", "command": quick,
                 "environment": {"CHECK_C": "c"}, "unset_environment": ["PROJECT_A"]}
        active = {"run_dir": str(self.root / "runs" / "manual"), "issue_id": "DEV-1",
                  "starting_commit": git(self.repo, "rev-parse", "HEAD")}
        Path(active["run_dir"]).mkdir(parents=True)
        def reused(spec):
            self.config["checks"] = [spec]
            self.assertTrue(self.runner.run_checks(active))
            return json.loads((Path(active["validation_dir"]) / "checks.json").read_text())[0]["reused"]
        self.assertFalse(reused(check))
        self.assertTrue(reused(check))
        self.assertFalse(reused(dict(check, environment={"CHECK_C": "other"})))
        self.assertFalse(reused(dict(check, environment={"CHECK_C": "other"}, unset_environment=["PROJECT_B"])))
        self.assertTrue(reused(dict(check, environment={"CHECK_C": "other"}, unset_environment=["PROJECT_B"])))

    def test_a_check_runs_under_its_own_timeout(self):
        # W-282: the registry's check_timeout_seconds was the only limit.
        sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
        quick = [sys.executable, "-c", "pass"]
        self.config["checks"] = [
            {"name": "quick", "kind": "code", "tier": "default", "inputs": ["*"], "cwd": ".", "command": quick},
            {"name": "slow", "kind": "code", "tier": "default", "inputs": ["*"], "cwd": ".", "command": sleeper,
             "timeout_seconds": 1}]
        active = {"run_dir": str(self.root / "runs" / "manual"), "issue_id": "DEV-1",
                  "starting_commit": git(self.repo, "rev-parse", "HEAD")}
        Path(active["run_dir"]).mkdir(parents=True)
        logged = []
        self.runner.log = logged.append
        self.assertFalse(self.runner.run_checks(active))
        quick_record, slow_record = json.loads((Path(active["validation_dir"]) / "checks.json").read_text())
        self.assertEqual((quick_record["status"], quick_record["timeout_seconds"]),
                         ("passed", self.policy["phases"]["check_timeout_seconds"]))
        self.assertEqual((slow_record["status"], slow_record["exit_code"], slow_record["timeout_seconds"], slow_record["note"]),
                         ("failed", 124, 1, "stopped after 1 seconds (the check's time limit)"))
        self.assertIn("Validation: stopped after 1 seconds (the check's time limit)", logged)

    def test_last_issue_when_changed_skips_a_check_the_batch_never_touched(self):
        # W-282: at the last issue every extended check ran, whatever its inputs.
        from linear_runner.engine.delivery import SKIPPED_NOTE, check_passed, check_skipped
        marker = self.root / "slow-runs.txt"
        slow = [sys.executable, "-c", f"open({str(marker)!r}, 'a').write('run\\n')"]
        def checks(**option):
            return [self.config["checks"][0],
                    dict({"name": "slow", "kind": "code", "tier": "extended", "inputs": ["slow/*"], "cwd": ".",
                          "command": slow}, **option)]
        self.config["issues"] = ["DEV-1", "DEV-2"]
        self.linear.add_issue("DEV-2")
        (self.repo / "result.txt").write_text("ready")
        base = git(self.repo, "rev-parse", "HEAD")
        def run(issue, starting_commit=base):
            active = {"run_dir": str(self.root / "runs" / f"manual-{issue}-{len(list((self.root / 'runs').glob('*')))}"),
                      "issue_id": issue, "starting_commit": starting_commit}
            Path(active["run_dir"]).mkdir(parents=True)
            passed = self.runner.run_checks(active)
            return passed, json.loads((Path(active["validation_dir"]) / "checks.json").read_text())
        def runs():
            return marker.read_text().count("run") if marker.exists() else 0
        (self.root / "runs").mkdir(exist_ok=True)

        # Not the last issue and no matching change: skipped silently, as before.
        self.config["checks"] = checks(last_issue="when_changed")
        passed, records = run("DEV-1")
        self.assertEqual((passed, [r["name"] for r in records], runs()), (True, ["output"], 0))
        # DEV-1 is Done: DEV-2 is the last issue, decided by the queue (W-342).
        self.linear.data.update(status="Done", statusType="completed")
        # The last issue, nothing in the batch matches: recorded as skipped, with the reason.
        passed, records = run("DEV-2")
        self.assertTrue(passed)
        skipped = records[1]
        self.assertEqual({k: skipped[k] for k in ("name", "status", "exit_code", "last_issue", "note", "reused")},
                         {"name": "slow", "status": "skipped", "exit_code": None, "last_issue": "when_changed",
                          "note": SKIPPED_NOTE, "reused": False})
        self.assertTrue(check_skipped(skipped) and check_passed(skipped))
        self.assertEqual(runs(), 0)
        comment = messages.validation(self.runner.ctx, issue="DEV-2", records=records, passed=True,
                                      directory=str(self.root / "runs"))
        self.assertTrue(comment.startswith("Checks passed for DEV-2 (1 check"), comment)
        self.assertIn("**Not applicable**\nslow was skipped: no file changed in this batch matches its inputs.", comment)
        self.assertEqual(records_module.outcome_text(records_module.check_status(skipped)),
                         "skipped (no change in the batch matches its inputs)")
        # Without the option (or with "always") the last issue runs it: today's behavior.
        for option in ({}, {"last_issue": "always"}):
            self.config["checks"] = checks(**option)
            before = runs()
            passed, records = run("DEV-2")
            self.assertEqual((passed, records[1]["status"], runs()), (True, "passed", before + 1))
        # An earlier issue of the batch changed a matching file: the last issue runs the check,
        # although its own changes do not match.
        self.config["checks"] = checks(last_issue="when_changed")
        (self.repo / "slow").mkdir(); (self.repo / "slow" / "data.txt").write_text("changed by DEV-1")
        git(self.repo, "add", "slow"); git(self.repo, "commit", "-qm", "DEV-1 changes a slow input")
        self.runner.state["history"] = [{"issue_id": "DEV-1", "starting_commit": base}]
        before = runs()
        passed, records = run("DEV-2", starting_commit=git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual((passed, records[1]["status"], runs()), (True, "passed", before + 1))
        # A round in which every check is skipped is not a validation.
        self.runner.state["history"] = []
        self.config["checks"] = [dict(checks(last_issue="when_changed")[1], inputs=["never/*"])]
        with self.assertRaisesRegex(RuntimeError, "No applicable validation checks"):
            run("DEV-2", starting_commit=git(self.repo, "rev-parse", "HEAD"))
        # A skipped check is no evidence for a required check.
        from linear_runner.engine.delivery import DeliveryError, verify_delivery
        with self.assertRaisesRegex(DeliveryError, r"required check\(s\) \['slow'\] are not in the validated evidence"):
            verify_delivery({"required_checks": ["slow"], "manifest": "m.json", "revision_field": "revision"},
                            self.root, "0" * 40, [skipped])

    def test_last_issue_reuses_extended_evidence_only_for_the_same_worktree(self):
        # W-507: at W-486, the last issue, a repair changed test files that two extended checks run
        # but their inputs omit, and their logs of the earlier state were reused.
        marker = self.root / "runs.txt"
        def recording(name):  # each run appends the check's name and the tests.txt it ran
            return [sys.executable, "-c", f"open({str(marker)!r}, 'a').write({name!r} + ' ' + open('tests.txt').read() + '\\n')"]
        self.config["checks"] = [
            {"name": "fast", "kind": "code", "tier": "default", "inputs": ["lib/*"], "cwd": ".", "command": recording("fast")},
            {"name": "slow", "kind": "code", "tier": "extended", "inputs": ["lib/*"], "cwd": ".", "command": recording("slow")}]
        self.config["issues"] = ["DEV-1", "DEV-2"]
        self.linear.add_issue("DEV-2")
        base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "lib").mkdir(); (self.repo / "lib" / "code.txt").write_text("code")
        (self.repo / "tests.txt").write_text("v1")  # run by both checks, named by neither
        (self.root / "runs").mkdir()
        def run(issue):
            active = {"run_dir": str(self.root / "runs" / f"{issue}-{len(list((self.root / 'runs').iterdir()))}"),
                      "issue_id": issue, "starting_commit": base}
            Path(active["run_dir"]).mkdir()
            self.assertTrue(self.runner.run_checks(active))
            records = json.loads((Path(active["validation_dir"]) / "checks.json").read_text())
            return {r["name"]: (r["reused"], r.get("reuse_scope")) for r in records}
        def runs():
            return marker.read_text().splitlines() if marker.exists() else []

        # DEV-1 is not the last issue: both checks are keyed on their inputs, as before.
        self.assertEqual(run("DEV-1"), {"fast": (False, None), "slow": (False, None)})
        (self.repo / "tests.txt").write_text("v2")
        self.assertEqual(run("DEV-1"), {"fast": (True, None), "slow": (True, None)})
        self.assertEqual(runs(), ["fast v1", "slow v1"])
        # DEV-1 is Done, so DEV-2 is the last issue: the extended check does not reuse DEV-1's
        # evidence of another worktree; the default check still reuses on its inputs.
        self.linear.data.update(status="Done", statusType="completed")
        self.assertEqual(run("DEV-2"), {"fast": (True, None), "slow": (False, "worktree")})
        # A round with no file changed (a revalidation after a timeout, say) reuses it.
        self.assertEqual(run("DEV-2"), {"fast": (True, None), "slow": (True, "worktree")})
        # A repair changes a file outside its inputs: it runs again, on that file.
        (self.repo / "tests.txt").write_text("v3")
        self.assertEqual(run("DEV-2"), {"fast": (True, None), "slow": (False, "worktree")})
        self.assertEqual(runs(), ["fast v1", "slow v1", "slow v2", "slow v3"])
        cache = json.loads((self.runner.root / "check-cache.json").read_text())
        self.assertEqual(cache["slow"]["reuse_scope"], "worktree")
        self.assertEqual(cache["slow"]["key"], self.runner.check_keys(self.config["checks"][1], base=base,
                                                                      worktree=fingerprint(self.repo))[0])
        self.assertNotEqual(cache["slow"]["key"], self.runner.check_keys(self.config["checks"][1], base=base)[0])

    def parity_setup(self):
        """W-344: a command whose output is data.txt's content and the PROBE variable."""
        (self.repo / "data.txt").write_text("same\n"); (self.repo / "other.txt").write_text("1")
        git(self.repo, "add", "."); git(self.repo, "commit", "-qm", "base revision")
        base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "other.txt").write_text("2")  # the issue changes a file the output does not read
        git(self.repo, "add", "."); git(self.repo, "commit", "-qm", "the issue")
        writer = ("import os, sys, pathlib; pathlib.Path(sys.argv[1]).write_text(pathlib.Path('data.txt').read_text()); "
                  "pathlib.Path(sys.argv[2]).write_text(os.environ['PROBE'] + '\\n' + os.getcwd())")
        self.config["check_environment"] = dict(self.config["check_environment"], PROBE=str(self.repo / "src"))
        self.config["checks"] = [{"name": "parity", "kind": "code", "tier": "default", "inputs": ["*.txt"], "cwd": ".",
                                  "command": [sys.executable, "-c", writer, "{run_dir}/out.txt", "{run_dir}/where.txt"],
                                  "base_parity": {"outputs": ["{run_dir}/out.txt"]}}]
        (self.root / "runs").mkdir(exist_ok=True)
        def run():
            active = {"run_dir": str(self.root / "runs" / f"parity-{len(list((self.root / 'runs').glob('*')))}"),
                      "issue_id": "DEV-1", "starting_commit": base}
            Path(active["run_dir"]).mkdir(parents=True)
            passed = self.runner.run_checks(active)
            [record] = json.loads((Path(active["validation_dir"]) / "checks.json").read_text())
            return passed, record, Path(active["validation_dir"]) / "0"
        return base, run

    def test_a_base_parity_check_passes_when_every_output_equals_the_base(self):
        base, run = self.parity_setup()
        worktrees = git(self.repo, "worktree", "list")
        before = git(self.repo, "status", "--porcelain")
        passed, record, directory = run()
        self.assertTrue(passed)
        self.assertEqual((record["status"], record["exit_code"], record["base_parity"]["base_commit"]), ("passed", 0, base))
        comparison = json.loads((directory / "parity.json").read_text())
        self.assertTrue(comparison["equal"])
        self.assertEqual(comparison["outputs"][0]["base_sha256"], comparison["outputs"][0]["result_sha256"])
        self.assertEqual((directory / "outputs" / "base" / "0-out.txt").read_text(), "same\n")
        self.assertEqual((directory / "outputs" / "result" / "0-out.txt").read_text(), "same\n")
        # The base run saw the exported tree in the environment and as its directory; the worktree is untouched.
        probe, cwd = (directory / "base" / "where.txt").read_text().splitlines()
        self.assertNotIn(str(self.repo), probe + cwd)
        self.assertTrue(probe.endswith("/tree/src") and cwd.endswith("/tree"))
        self.assertEqual((directory / "result" / "where.txt").read_text().splitlines(), [str(self.repo / "src"), str(self.repo)])
        self.assertEqual((git(self.repo, "worktree", "list"), git(self.repo, "status", "--porcelain")), (worktrees, before))
        # The base commit is part of the evidence key: the same bytes against another base run again.
        self.assertNotEqual(self.runner.check_keys(self.config["checks"][0], base=base),
                            self.runner.check_keys(self.config["checks"][0], base="0" * 40))
        passed, again, _ = run()
        self.assertTrue(passed and again["reused"])

    def test_a_base_parity_check_fails_and_names_the_first_difference(self):
        base, run = self.parity_setup()
        (self.repo / "data.txt").write_text("changed\n")
        passed, record, directory = run()
        self.assertFalse(passed)
        self.assertEqual((record["status"], record["exit_code"]), ("failed", 1))
        self.assertEqual(record["note"], f"{{run_dir}}/out.txt differs from the base revision {base[:12]}: "
                                         "line 1: base 'same', result 'changed'")
        self.assertIn(record["note"], Path(record["log"]).read_text())
        self.assertFalse(json.loads((directory / "parity.json").read_text())["equal"])
        # A failing command fails the check whatever the outputs.
        (self.repo / "data.txt").write_text("same\n")
        self.config["checks"][0]["command"] = [sys.executable, "-c", "raise SystemExit(3)"]
        passed, record, _ = run()
        self.assertEqual((passed, record["status"], record["note"]), (False, "failed", "the command failed in the base and the result run"))

    def test_dry_run_logs_criterion_lint_warnings(self):
        # W-345: the same rules as the launch preflight, as log lines.
        self.config["criterion_lint"] = [{"pattern": "unchanged", "message": "say what compares with the base"}]
        self.linear.data["description"] = "- [ ] Produce validated output\n- [ ] The A19 hash lists are unchanged."
        logged = []
        self.runner.log = logged.append
        self.runner.execute(dry_run=True)
        self.assertIn('Criterion lint: DEV-1 criterion 2 says "unchanged": say what compares with the base', logged)

    def test_dry_run_follows_prerequisites_and_writes_nothing(self):
        # W-351: in canary-w342-20261006 the first issue waited for the second, and dry-run stopped
        # with "Incomplete prerequisite" while the supervisor selected the second issue.
        self.config["issues"] = ["DEV-1", "DEV-2"]
        self.linear.add_issue("DEV-2")
        self.linear.data["relations"] = {"blockedBy": [{"id": "DEV-2"}]}
        files = lambda: {p.name: p.read_bytes() for p in self.runner.root.glob("*") if p.is_file()}
        before = files()
        logged = []
        self.runner.log = logged.append
        self.runner.execute(dry_run=True)
        self.assertEqual(logged, ["Dry run: DEV-1 waits for DEV-2", "Dry run: selected=DEV-2; ready"])
        self.assertEqual(files(), before)
        self.assertFalse((self.runner.root / "snapshot.json").exists())
        # Nothing ready: the waiting issue is named and nothing raises.
        self.linear.others["DEV-2"]["relations"] = {"blockedBy": [{"id": "DEV-1"}]}
        logged.clear()
        self.runner.execute(dry_run=True)
        self.assertEqual(logged[-1], "Dry run: selected=None; nothing ready; issues wait on prerequisites")

    def named_check_batch(self, last_issue=None):
        """Three allowlisted issues; an extended check `ci` whose inputs (env/*) no issue changes,
        named for DEV-1 (W-523). Returns (run(issue) -> {name: record}, runs() -> marker lines)."""
        marker = self.root / "runs.txt"
        def recording(name):
            return [sys.executable, "-c", f"open({str(marker)!r}, 'a').write({name!r} + '\\n')"]
        ci = {"name": "ci", "kind": "code", "tier": "extended", "inputs": ["env/*"], "cwd": ".", "command": recording("ci")}
        if last_issue:
            ci["last_issue"] = last_issue
        self.config["checks"] = [
            {"name": "fast", "kind": "code", "tier": "default", "inputs": ["lib/*"], "cwd": ".", "command": recording("fast")}, ci]
        self.config["issues"] = ["DEV-1", "DEV-2", "DEV-3"]
        self.config["check_overrides"] = {"DEV-1": {"run": ["ci"]}}
        self.linear.add_issue("DEV-2"); self.linear.add_issue("DEV-3")
        base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "lib").mkdir(); (self.repo / "lib" / "code.txt").write_text("v1")
        (self.root / "runs").mkdir()
        def run(issue):
            active = {"run_dir": str(self.root / "runs" / f"{issue}-{len(list((self.root / 'runs').iterdir()))}"),
                      "issue_id": issue, "starting_commit": base}
            Path(active["run_dir"]).mkdir()
            self.assertTrue(self.runner.run_checks(active))
            return {r["name"]: r for r in json.loads((Path(active["validation_dir"]) / "checks.json").read_text())}
        def runs():
            return marker.read_text().splitlines() if marker.exists() else []
        return run, runs

    def test_a_batch_runs_a_named_extended_check_at_a_named_issue(self):
        # W-523: W-519's and W-487's criteria cited the CI-environment check's log, which the
        # controller ran only at the last issue or when the environment files changed.
        run, runs = self.named_check_batch()
        reason = "named in the batch's check_overrides for DEV-1"
        # DEV-1 is not the last issue and changes none of the check's inputs; the batch names it.
        first = run("DEV-1")
        self.assertEqual((first["ci"]["status"], first["ci"]["reused"], first["ci"]["reuse_scope"], first["ci"]["run_reason"]),
                         ("passed", False, "worktree", reason))
        self.assertEqual(runs(), ["fast", "ci"])
        # DEV-2 is neither named nor last: the check does not run there.
        self.runner.state["history"] = [{"issue_id": "DEV-1"}]
        self.assertNotIn("ci", run("DEV-2"))
        self.assertEqual(runs(), ["fast", "ci"])  # fast reused its evidence
        # DEV-3 is the last issue: a repair changed a file, so the check runs again, for its own reason.
        self.runner.state["history"] = [{"issue_id": "DEV-1"}, {"issue_id": "DEV-2"}]
        (self.repo / "lib" / "code.txt").write_text("v2")
        last = run("DEV-3")
        self.assertEqual((last["ci"]["status"], last["ci"]["reused"]), ("passed", False))
        self.assertNotIn("run_reason", last["ci"])
        self.assertEqual(runs(), ["fast", "ci", "fast", "ci"])

    def test_the_last_issue_reuses_a_named_run_of_the_same_worktree_without_its_reason(self):
        # W-523 with W-507: the named run's evidence is keyed on the worktree, as at the last issue;
        # with no file changed since, the last issue reuses it, and the record is the last issue's own.
        run, runs = self.named_check_batch()
        self.assertEqual(run("DEV-1")["ci"]["run_reason"], "named in the batch's check_overrides for DEV-1")
        self.runner.state["history"] = [{"issue_id": "DEV-1"}, {"issue_id": "DEV-2"}]
        last = run("DEV-3")["ci"]
        self.assertEqual((last["reused"], last["reuse_scope"]), (True, "worktree"))
        self.assertNotIn("run_reason", last)
        self.assertEqual(runs(), ["fast", "ci"])

    def test_a_named_when_changed_check_follows_the_last_issue_rule_at_its_issue(self):
        # W-523 changes nothing about when_changed: at the named issue the check is treated as at the
        # last issue, so it is skipped while the batch has not touched its inputs, with the reason.
        run, runs = self.named_check_batch(last_issue="when_changed")
        first = run("DEV-1")["ci"]
        self.assertEqual((first["status"], first["run_reason"]), ("skipped", "named in the batch's check_overrides for DEV-1"))
        (self.repo / "env").mkdir(); (self.repo / "env" / "pyproject.toml").write_text("[project]")
        self.assertEqual(run("DEV-1")["ci"]["status"], "passed")
        self.assertEqual(runs(), ["fast", "ci"])

    # --- Validation order and fail-fast (W-552) -------------------------------------

    def fail_fast_checks(self, extra=()):
        """Two default checks (`fast` fails until `fixed.txt` exists, `lint` passes) and two extended
        checks (`slow1`, `slow2`), all recording their runs; every check matches every changed file.
        Returns runs() -> marker lines in execution order."""
        marker = self.root / "runs.txt"
        def recording(name, needs=None):
            code = f"open({str(marker)!r}, 'a').write({name!r} + '\\n')"
            if needs:
                code += f"; import pathlib, sys; sys.exit(0 if pathlib.Path({needs!r}).exists() else 1)"
            return [sys.executable, "-c", code]
        check = lambda name, tier, **kw: {"name": name, "kind": "code", "tier": tier, "inputs": ["*"], "cwd": ".",
                                          "command": recording(name, kw.pop("needs", None)), **kw}
        self.config["checks"] = [check("fast", "default", needs="fixed.txt"), check("slow1", "extended"),
                                 check("lint", "default"), check("slow2", "extended"), *extra]
        return lambda: marker.read_text().splitlines() if marker.exists() else []

    def test_a_failed_default_check_skips_the_extended_checks_and_the_repair_runs_them(self):
        # W-552: at W-535 a 22-minute default failure was followed by about 3.5 hours of extended
        # checks before a one-line repair. Now the extended checks wait for the repair.
        runs = self.fail_fast_checks()
        original = self.runner.run_session
        def fixing(prompt, directory, **kwargs):
            if Path(directory).name.startswith("repair"):
                (self.repo / "fixed.txt").write_text("fixed")
            return original(prompt, directory, **kwargs)
        self.runner.run_session = fixing
        self.runner.execute(limit=1)
        self.assertEqual(self.calls, ["implement", "repair", "review"])
        self.assertEqual(self.linear.data["statusType"], "completed")
        # Validation directories do not order within one second (README "Checks"): tell them apart
        # by content, and take the accepted one from the state.
        accepted = Path(self.runner.state["history"][0]["validation_dir"])
        validations = list(Path(self.runner.state["history"][0]["run_dir"]).glob("validation-*"))
        self.assertEqual(len(validations), 2)
        failed = [v for v in validations if v != accepted]
        validations = [failed[0], accepted]
        first = {r["name"]: r for r in json.loads((validations[0] / "checks.json").read_text())}
        self.assertEqual((first["fast"]["status"], first["lint"]["status"]), ("failed", "passed"))
        for name in ("slow1", "slow2"):
            self.assertEqual((first[name]["status"], first[name]["exit_code"], first[name]["skipped_after"]),
                             ("skipped", None, "fast"))
            self.assertIn("the default check fast failed", first[name]["note"])
            self.assertFalse((validations[0] / str([c["name"] for c in self.config["checks"]].index(name))).exists())
        # Both default checks ran in the first validation and no extended check did; the repair's
        # validation ran all four, the extended ones for the first time.
        self.assertEqual(runs()[:2], ["fast", "lint"])
        self.assertEqual(sorted(runs()[2:]), ["fast", "lint", "slow1", "slow2"])
        second = {r["name"]: r for r in json.loads((validations[1] / "checks.json").read_text())}
        self.assertTrue(all(r["status"] == "passed" and not r["reused"] for r in second.values()))
        comment = "\n".join(text for issue, text in self.linear.posts if "validation" in text or "checks failed" in text)
        self.assertIn("Not run after fast failed: slow1, slow2; they run in the validation after the repair.", comment)

    def test_a_deferred_record_is_not_evidence_and_not_passing(self):
        # W-552: a check left unrun is never reused and never satisfies delivery integrity.
        self.fail_fast_checks()
        (self.repo / "result.txt").write_text("changed")
        active = {"run_dir": str(self.root / "run"), "issue_id": "DEV-1",
                  "starting_commit": git(self.repo, "rev-list", "--max-parents=0", "HEAD")}
        Path(active["run_dir"]).mkdir()
        self.assertFalse(self.runner.run_checks(active))
        records = json.loads((Path(active["validation_dir"]) / "checks.json").read_text())
        deferred = [r for r in records if r.get("skipped_after")]
        self.assertEqual([r["name"] for r in deferred], ["slow1", "slow2"])
        self.assertTrue(all(check_deferred(r) and not check_passed(r) and not check_skipped(r) for r in deferred))
        cache = json.loads((self.runner.root / "check-cache.json").read_text())
        self.assertEqual(sorted(cache), ["fast", "lint"])
        from linear_runner.engine.delivery import DeliveryError, verify_delivery
        with self.assertRaisesRegex(DeliveryError, "slow1"):
            verify_delivery({"required_checks": ["slow1"], "manifest": "m.json", "revision_field": "r"},
                            self.root, "c", deferred)
        with self.assertRaisesRegex(DeliveryError, "required check"):
            verify_delivery({"required_checks": ["slow1"], "manifest": "m.json", "revision_field": "r"},
                            self.root, "c", [r for r in records if r["name"] == "lint"])
        # The report helpers name the outcome; the validation loop does not count it as a failure.
        from linear_runner.reporting import records as report_records
        self.assertEqual(report_records.outcome_text(report_records.check_status(deferred[0])),
                         "not run (a default check failed first)")

    def test_checks_run_default_first_then_shortest_first_by_the_check_cache(self):
        # W-552: the order of execution; each check keeps its configuration index as its evidence directory.
        def extended(name):
            return {"name": name, "kind": "code", "tier": "extended", "inputs": ["*"], "cwd": ".",
                    "command": [sys.executable, "-c", f"open({str(self.root / 'runs.txt')!r}, 'a').write({name!r} + '\\n')"]}
        runs = self.fail_fast_checks(extra=[extended("slow3"), extended("slow4"), extended("tieA"), extended("tieB"),
                                            extended("slow5")])
        (self.repo / "fixed.txt").write_text("fixed")  # every check passes
        def passing(seconds):
            return {"status": "passed", "exit_code": 0, "key": "stale",
                    "started_at": "2026-10-22T00:00:00+00:00", "finished_at": f"2026-10-22T00:00:{seconds:02d}+00:00"}
        # lint is shorter than fast; slow2 is shorter than slow1; tieA and tieB take the same time and
        # keep configuration order; slow3 (a failed record), slow4 and slow5 (no record) have no time
        # and follow in configuration order.
        write_json(self.runner.root / "check-cache.json",
                   {"fast": passing(30), "lint": passing(5), "slow1": passing(50), "slow2": passing(10),
                    "tieA": passing(20), "tieB": passing(20), "slow3": dict(passing(1), status="failed", exit_code=1)})
        active = {"run_dir": str(self.root / "run"), "issue_id": "DEV-1",
                  "starting_commit": git(self.repo, "rev-list", "--max-parents=0", "HEAD")}
        Path(active["run_dir"]).mkdir()
        self.assertTrue(self.runner.run_checks(active))
        self.assertEqual(runs(), ["lint", "fast", "slow2", "tieA", "tieB", "slow1", "slow3", "slow4", "slow5"])
        names = [c["name"] for c in self.config["checks"]]
        for name in names:
            self.assertTrue((Path(active["validation_dir"]) / str(names.index(name)) / "checks.json").is_file(), name)
        self.assertEqual(expected_seconds(passing(30)), 30.0)
        self.assertIsNone(expected_seconds(dict(passing(30), status="failed", exit_code=1)))
        self.assertIsNone(expected_seconds({"status": "passed", "exit_code": 0}))

    def test_the_last_issue_keeps_its_rules_under_fail_fast(self):
        # W-552 with W-342/W-523: at the last issue a failing default check still defers the extended
        # checks it would run, while a when_changed check the batch never touched keeps its own skip.
        run, runs = self.named_check_batch(last_issue="when_changed")
        self.config["checks"][0]["command"] = [sys.executable, "-c", "raise SystemExit(1)"]
        self.config["checks"].append({"name": "full", "kind": "code", "tier": "extended", "inputs": ["nothing/*"],
                                      "cwd": ".", "command": [sys.executable, "-c", "pass"]})
        base = git(self.repo, "rev-parse", "HEAD")
        self.runner.state["history"] = [{"issue_id": "DEV-1", "starting_commit": base},
                                        {"issue_id": "DEV-2", "starting_commit": base}]
        active = {"run_dir": str(self.root / "runs" / "last"), "issue_id": "DEV-3", "starting_commit": base}
        Path(active["run_dir"]).mkdir()
        self.assertFalse(self.runner.run_checks(active))
        records = {r["name"]: r for r in json.loads((Path(active["validation_dir"]) / "checks.json").read_text())}
        self.assertEqual(records["fast"]["status"], "failed")
        self.assertTrue(check_skipped(records["ci"]) and "skipped_after" not in records["ci"])
        self.assertEqual((records["full"]["status"], records["full"]["skipped_after"]), ("skipped", "fast"))
        self.assertEqual(runs(), [])  # fast failed without writing the marker; nothing else ran

    def test_a_check_named_in_check_overrides_is_deferred_after_a_default_failure_with_its_reason(self):
        # W-552 with W-523: at its named issue the check is selected as at the last issue; a failing
        # default check then defers it, and the record keeps the selection's reason.
        run, runs = self.named_check_batch()
        self.config["checks"][0]["command"] = [sys.executable, "-c", "raise SystemExit(1)"]
        active = {"run_dir": str(self.root / "runs" / "named"), "issue_id": "DEV-1",
                  "starting_commit": git(self.repo, "rev-parse", "HEAD")}
        Path(active["run_dir"]).mkdir()
        self.assertFalse(self.runner.run_checks(active))
        ci = {r["name"]: r for r in json.loads((Path(active["validation_dir"]) / "checks.json").read_text())}["ci"]
        self.assertEqual((ci["status"], ci["skipped_after"], ci["run_reason"]),
                         ("skipped", "fast", "named in the batch's check_overrides for DEV-1"))
        self.assertTrue(check_deferred(ci))
        self.assertEqual(runs(), [])
        # After a fix the named check runs at its issue as before.
        self.config["checks"][0]["command"] = [sys.executable, "-c", "pass"]
        self.assertTrue(self.runner.run_checks(active))
        self.assertEqual(runs(), ["ci"])

    def test_the_last_issue_is_decided_by_the_queue(self):
        # W-342: the last entry of the allowlist is not necessarily the issue that runs last.
        self.config["issues"] = ["DEV-1", "DEV-2", "DEV-3"]
        self.linear.add_issue("DEV-2"); self.linear.add_issue("DEV-3")
        self.runner.state["history"] = [{"issue_id": "DEV-1"}]
        # DEV-3 is still to run (here: DEV-3 waits for DEV-2), so DEV-2 is not last.
        self.assertFalse(self.runner.is_last_issue("DEV-2"))
        # DEV-3 is the list's last entry, but DEV-2, which waits for it, is still to run.
        self.assertFalse(self.runner.is_last_issue("DEV-3"))
        # A deferred list end, or one already Done in Linear, does not count.
        self.runner.state["deferred"] = {"DEV-3": {"event": "review_blocked"}}
        self.assertTrue(self.runner.is_last_issue("DEV-2"))
        self.runner.state["deferred"] = {}
        self.linear.others["DEV-3"].update(status="Done", statusType="completed")
        self.assertTrue(self.runner.is_last_issue("DEV-2"))
        # A Linear read that fails counts as "may be last", with a log line.
        del self.linear.others["DEV-3"]
        logged = []
        self.runner.log = logged.append
        self.assertTrue(self.runner.is_last_issue("DEV-2"))
        self.assertIn("could not read DEV-3 to decide the last issue", logged[0])

    def test_failed_checks_are_never_reused(self):
        active = {"run_dir": str(self.root / "runs" / "manual"), "issue_id": "DEV-1", "starting_commit": git(self.repo, "rev-parse", "HEAD")}
        Path(active["run_dir"]).mkdir(parents=True)
        (self.repo / "result.txt").write_text("bad")
        for _ in range(2):
            self.assertFalse(self.runner.run_checks(active))
            records = json.loads((Path(active["validation_dir"]) / "checks.json").read_text())
            self.assertFalse(records[0]["reused"])
            self.assertNotEqual(records[0]["exit_code"], 0)
        # Tampered successful evidence is also rerun, not trusted.
        (self.repo / "result.txt").write_text("ready")
        self.assertTrue(self.runner.run_checks(active))
        cache = json.loads((self.runner.root / "check-cache.json").read_text())
        Path(cache["output"]["log"]).write_text("edited")
        self.assertTrue(self.runner.run_checks(active))
        self.assertFalse(json.loads((Path(active["validation_dir"]) / "checks.json").read_text())[0]["reused"])

    def test_allowed_empty_selection_counts_as_passing_and_is_recorded(self):
        empty = [sys.executable, "-c", "raise SystemExit(5)"]
        self.config["checks"].append({"name": "pytest-extended", "kind": "code", "tier": "default", "inputs": ["*"],
                                      "cwd": ".", "command": empty, "allow_empty": True})
        self.runner.execute(limit=1)
        self.assertEqual(self.calls, ["implement", "review"])  # no repair
        self.assertEqual(self.linear.data["statusType"], "completed")
        run = Path(self.runner.state["history"][0]["run_dir"])
        records = json.loads(next(run.glob("validation-*/checks.json")).read_text())
        record = next(r for r in records if r["name"] == "pytest-extended")
        self.assertEqual((record["exit_code"], record["status"], record["allow_empty"], record["note"]),
                         (5, "empty", True, "no tests selected; not applicable"))
        self.assertEqual(records[0]["status"], "passed")
        comment = self.linear.last("DEV-1", "validation")
        self.assertTrue(comment.startswith("Checks passed for DEV-1 (2 checks)"))
        self.assertIn("**Not applicable**\npytest-extended selected no tests (allowed).", comment)
        # An empty outcome is passing evidence, so it is reused while its identity is unchanged.
        active = {"run_dir": str(run), "issue_id": "DEV-1", "starting_commit": git(self.repo, "rev-parse", "HEAD")}
        self.assertTrue(self.runner.run_checks(active))
        reused = json.loads((Path(active["validation_dir"]) / "checks.json").read_text())
        self.assertEqual([(r["status"], r["reused"]) for r in reused], [("passed", True), ("empty", True)])

    def test_empty_selection_without_allow_empty_and_other_exits_still_fail(self):
        active = {"run_dir": str(self.root / "runs" / "manual"), "issue_id": "DEV-1",
                  "starting_commit": git(self.repo, "rev-parse", "HEAD")}
        Path(active["run_dir"]).mkdir(parents=True)
        (self.repo / "result.txt").write_text("ready")
        spec = {"name": "pytest-extended", "kind": "code", "tier": "default", "inputs": ["*"], "cwd": "."}
        cases = [(5, False, "failed"), (1, True, "failed"), (4, True, "failed"), (5, True, "empty"), (0, True, "passed")]
        keys = {}
        for code, allow, status in cases:
            with self.subTest(code=code, allow_empty=allow):
                check = dict(spec, command=[sys.executable, "-c", f"raise SystemExit({code})"])
                if allow:
                    check["allow_empty"] = True
                self.config["checks"] = [check]
                self.assertEqual(self.runner.run_checks(active), status != "failed")
                record = json.loads((Path(active["validation_dir"]) / "checks.json").read_text())[0]
                self.assertEqual((record["exit_code"], record["status"], record["reused"]), (code, status, False))
                self.assertEqual("note" in record, status == "empty")
                keys[(code, allow)] = record["key"]
        # allow_empty is part of the check definition: it changes the reuse identity.
        self.assertNotEqual(keys[(5, False)], keys[(5, True)])

    def test_allow_empty_is_part_of_the_configuration_fingerprint(self):
        from linear_runner.config import config_fingerprint
        project = json.loads((self.home / "projects" / "fixture.json").read_text())
        project["checks"][0]["allow_empty"] = True
        (self.home / "projects" / "fixture.json").write_text(json.dumps(project))
        changed = load_config(self.batch, self.home)
        self.assertIs(changed["checks"][0]["allow_empty"], True)
        self.assertNotEqual(config_fingerprint(dict(changed, project_id="p", assignee_id="owner")),
                            config_fingerprint(self.config))
        project["checks"][0]["allow_empty"] = "yes"
        (self.home / "projects" / "fixture.json").write_text(json.dumps(project))
        from linear_runner.config import ConfigError
        with self.assertRaisesRegex(ConfigError, "allow_empty: expected boolean"):
            load_config(self.batch, self.home)

    def test_report_and_measure_name_empty_outcomes(self):
        from linear_runner.reporting import measure
        from linear_runner.reporting import trajectory
        run = self.root / "runs" / "DEV-1" / "20260101T000000Z-0000000a"
        validation = run / "validation-20260101T000100Z-0000000b"
        validation.mkdir(parents=True)
        log = validation / "check-0.log"; log.write_text("collected 0 items / 3 deselected")
        write_json(validation / "checks.json", [
            {"name": "pytest-extended", "exit_code": 5, "status": "empty", "allow_empty": True, "reused": False,
             "log": str(log), "sha256": runner_module.hashlib.sha256(log.read_bytes()).hexdigest(),
             "started_at": "2026-01-01T00:01:00+00:00", "finished_at": "2026-01-01T00:01:02+00:00"}])
        result = trajectory.from_roots([self.root / "runs"], captured_at="2026-01-02T00:00:00+00:00")
        self.assertEqual(result["validation_audit"][0]["status"], "empty")
        self.assertIn("| DEV-1 | validation-20260101T000100Z-0000000b | pytest-extended | 5 | empty (no tests "
                      "selected; allowed) |", trajectory.render_markdown(result))
        report = measure.measure([self.root / "runs"])
        self.assertEqual(report["issues"]["DEV-1"]["checks"][0]["status"], "empty")
        self.assertIn("| pytest-extended | 5 | empty (no tests selected; allowed) | no |", measure.render_markdown(report))

    def test_review_cannot_change_validated_source(self):
        original = self.runner.run_session
        def corrupt(prompt, directory, **kwargs):
            result = original(prompt, directory, **kwargs)
            if not kwargs.get("writable"):
                (self.repo / "result.txt").write_text("unvalidated")
            return result
        self.runner.run_session = corrupt
        with self.assertRaisesRegex(RuntimeError, "Frozen"):
            self.runner.execute(limit=1)
        self.assertNotEqual(self.linear.data["statusType"], "completed")

    # --- Criterion-level review --------------------------------------------------

    def test_checklist_omission_blocks_done(self):
        original = self.runner.run_session
        def omission(*args, **kwargs):
            result, events, session = original(*args, **kwargs)
            if not kwargs.get("writable"):
                result["acceptance"][0]["criterion"] = "Some other criterion"
            return result, events, session
        self.runner.run_session = omission
        with self.assertRaisesRegex(RuntimeError, "omitted"):
            self.runner.execute(limit=1)
        self.assertEqual(self.linear.data["statusType"], "started")

    def test_review_schema_pins_identity_and_count_without_rewriting_markup(self):
        criterion = 'Inspect <issue id="fixture">DEV-2</issue> and preserve units'
        issue = dict(self.linear.data, description='- [ ] Produce validated output\n- [ ] ' + criterion)
        schema = review_schema(issue, "committed-sha")
        self.assertEqual(schema["properties"]["issue_id"]["enum"], ["DEV-1"])
        self.assertEqual(schema["properties"]["commit"]["enum"], ["committed-sha"])
        entries = schema["properties"]["acceptance"]
        self.assertEqual((entries["minItems"], entries["maxItems"]), (2, 2))
        self.assertNotIn("enum", entries["items"]["properties"]["criterion"])
        self.assertEqual(review_criteria(issue), ["Produce validated output", criterion])
        self.assertNotIn("enum", RESULT_SCHEMA["properties"]["issue_id"])
        self.assertNotIn("minItems", RESULT_SCHEMA["properties"]["acceptance"])
        self.assertEqual(review_schema(dict(issue, description="No checkbox"), "sha")["properties"]["acceptance"]["minItems"], 1)

    def test_the_controller_commit_says_what_the_issue_delivers(self):
        self.linear.data["title"] = ("Add a calibrated synthetic preset version with lognormal brightness, correlated "
                                     "noise and a balanced codebook")
        original = self.runner.run_session
        def summarized(*args, **kwargs):
            result, events, session = original(*args, **kwargs)
            result["summary"] = ("Added preset version 3 with lognormal spot brightness and correlated background "
                                 "noise. The codebook is balanced across channels, and the focused tests pass.")
            return result, events, session
        self.runner.run_session = summarized
        self.runner.execute(limit=1)
        subject = git(self.repo, "log", "-1", "--format=%s")
        self.assertEqual(subject, "feat(dev-1): add a calibrated synthetic preset version with lognormal…")
        self.assertLessEqual(len(subject), 72)
        body = git(self.repo, "log", "-1", "--format=%b")
        self.assertIn("Added preset version 3 with lognormal spot brightness", body)
        self.assertTrue(all(len(line) <= 72 for line in body.splitlines()))
        self.assertTrue(body.strip().endswith("Linear-Issue: DEV-1"))
        from linear_runner.engine.runner import commit_message
        active = {"issue_id": "W-9", "issue": {"title": "QC report shows error bars."}, "last_result": {}}
        self.assertEqual(commit_message(active), "feat(w-9): QC report shows error bars\n\nLinear-Issue: W-9")
        self.assertEqual(commit_message(active, review_fix=True).splitlines()[0],
                         "fix(w-9): address review findings (QC report shows error bars)")
        # The 2.2.0 canary: a long title, and a summary written before the controller committed.
        active = {"issue_id": "W-253", "issue": {"title": "Document the codebook-aware research scripts in the "
                                                          "developer docs"},
                  "last_result": {"summary": "Added the page and its index link. Changes are uncommitted. The "
                                             "focused option check passes; nothing was committed."}}
        message = commit_message(active, review_fix=True)
        subject = message.splitlines()[0]
        self.assertEqual(subject, "fix(w-253): address review findings (document the codebook-aware…)")
        self.assertLessEqual(len(subject), 72)
        self.assertIn("Added the page and its index link.", message)
        self.assertNotIn("ommit", message.split("\n\n")[1])

    def test_w947_worker_prompts_say_the_summary_is_the_commit_body_and_ask_for_no_commit_state(self):
        guidance = (RUNNER_ROOT / "prompts" / "generic.md").read_text()
        self.assertIn("uses your result summary as the commit body", guidance)
        self.assertIn("say nothing about whether the worktree is committed", guidance)
        prompts = []
        original = self.runner.run_session
        def spy(prompt, directory, **kwargs):
            prompts.append(prompt)
            return original(prompt, directory, **kwargs)
        self.runner.run_session = spy
        self.runner.execute(limit=1)
        implement = prompts[0]
        self.assertIn("Your result summary becomes the commit body", implement)
        self.assertIn("do not state whether the worktree is committed", implement)
        self.assertNotIn("uncommitted", implement)

    def test_nested_sub_items_are_joined_into_their_criterion(self):
        # W-233's shape: a criterion ending in ':' whose content is a nested list.
        description = ("## Acceptance criteria\n\n"
                       "- [ ] Each recipe reports:\n"
                       "  * the median spot SNR per preset;\n"
                       "  * the runtime in seconds\n"
                       "    per image.\n"
                       "- [x] Accepted earlier:\n"
                       "  * a sub-item of a checked criterion\n"
                       "- [ ] One line\n"
                       "  - [ ] A nested criterion\n"
                       "\n"
                       "  * after a blank line: not part of any criterion\n")
        expected = ["Each recipe reports: the median spot SNR per preset; the runtime in seconds per image.",
                    "One line", "A nested criterion"]
        issue = dict(self.linear.data, description=description)
        self.assertEqual(review_criteria(issue), expected)
        from linear_runner.engine.intake import unchecked_criteria
        self.assertEqual(unchecked_criteria(description), expected)
        schema = review_schema(issue, "sha")["properties"]["acceptance"]
        self.assertEqual((schema["minItems"], schema["maxItems"]), (3, 3))
        # A one-line checklist is unchanged.
        self.assertEqual(review_criteria(dict(issue, description="- [ ] A\n* [ ] B\n- [x] C")), ["A", "B"])

    def test_invalid_review_results_never_publish_and_resume_without_reimplementation(self):
        original = self.runner.run_session
        cases = [
            ({"issue_id": "invalid generated identity", "acceptance": []}, "identity"),
            ({"commit": "wrong-revision"}, "identity"),
            ({"acceptance": []}, "omitted"),
            ({"acceptance": [None]}, "malformed"),
            ({"acceptance": [{"criterion": "Produce validated output", "satisfied": True, "evidence": "checked"}] * 2}, "repeated"),
            ({"acceptance": [{"criterion": "Produce validated output", "satisfied": True, "evidence": "checked"},
                             {"criterion": "Unrequested claim", "satisfied": True, "evidence": "checked"}]}, "unexpected"),
            ({"acceptance": [{"criterion": "Produce validated output", "satisfied": True, "evidence": "  "}]}, "incomplete"),
            ({"acceptance": [{"criterion": "Produce validated output", "satisfied": False, "evidence": "missing runtime"}]}, "incomplete"),
            ({"status": "blocked"}, "incomplete"),
        ]
        for index, (changes, error) in enumerate(cases):
            def invalid(prompt, directory, **kwargs):
                result, events, session = original(prompt, directory, **kwargs)
                if not kwargs.get("writable"):
                    self.assertIsInstance(kwargs["schema"], dict)
                    self.assertEqual(kwargs["schema"]["properties"]["issue_id"]["enum"], ["DEV-1"])
                    self.assertIn("Exact required criteria:", prompt)
                    result.update(changes)
                return result, events, session
            self.runner.run_session = invalid
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, error):
                self.runner.execute(limit=1, resume=index > 0)
            self.assertEqual(self.linear.data["statusType"], "started")
            self.assertEqual(self.runner.state["active"]["step"], "review")
            self.assertEqual(self.runner.state["history"], [])
        self.runner.run_session = original
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.calls.count("implement"), 1)
        self.assertEqual(self.linear.data["statusType"], "completed")

    # --- Publication, [x]/[X] read-back and interrupted writes ----------------------

    def test_linear_uppercase_checked_markers_complete(self):
        original = self.linear.call
        def serialize(name, **args):
            result = original(name, **args)
            if name == "save_issue" and "description" in args:
                self.linear.data["description"] = args["description"].replace("[x]", "[X]")
            return result
        self.linear.call = serialize
        self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["phase"], "queue_complete")
        self.assertEqual(self.linear.data["description"], "- [X] Produce validated output")
        self.assertEqual(self.calls, ["implement", "review"])

    def test_publication_comparison_preserves_contract_content(self):
        original = copy.deepcopy(self.linear.data)
        live = published_issue(original)
        live["description"] = live["description"].replace("[x]", "[X]")
        self.assertTrue(published_contract_matches(live, original))
        self.assertTrue(published_contract_matches(published_issue(original), original))
        changes = {"description": ["- [ ] Produce validated output", "- [X] Changed output",
                                    "- [X] Produce validated output\n- [X] Added criterion"],
                   "id": ["OTHER-1"], "assigneeId": ["someone"], "projectId": ["other"],
                   "projectMilestone": [{"id": "new"}], "relations": [{"blockedBy": [{"id": "NEW-1"}]}]}
        for field, values in changes.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    altered = dict(live, **{field: value})
                    self.assertFalse(published_contract_matches(altered, original))
        # Do not lowercase arbitrary prose or inline checkbox examples.
        for before, after in [("Prose X", "Prose x"), ("Example `[X]`", "Example `[x]`")]:
            self.assertFalse(published_contract_matches(dict(live, description=after), dict(original, description=before)))

    # The W-229 shape: Linear dropped the emphasis pair between an issue mention and a code span.
    EMPHASIS = 'State *Accepted (*<issue id="fixture">DEV-2</issue>*, on 2026-01-02, at* `abc1234`*)*.'
    RESERIALIZED = 'State *Accepted (*<issue id="fixture">DEV-2</issue>, on 2026-01-02, at `abc1234`*)*.'

    def test_linear_emphasis_reserialization_completes(self):
        self.linear.data["description"] = "* " + self.EMPHASIS + "\n\n- [ ] Produce validated output"
        original = self.linear.call
        def serialize(name, **args):
            result = original(name, **args)
            if name == "save_issue" and "description" in args:
                # Linear links the plain identifier the runner writes (W-506), then drops the pair.
                self.assertNotIn("<issue", args["description"])
                linked = args["description"].replace("DEV-2", '<issue id="fixture">DEV-2</issue>')
                self.linear.data["description"] = (linked.replace("[x]", "[X]")
                                                   .replace(self.EMPHASIS, self.RESERIALIZED))
            return result
        self.linear.call = serialize
        self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["phase"], "queue_complete")
        self.assertEqual(self.linear.data["description"], "* " + self.RESERIALIZED + "\n\n- [X] Produce validated output")

    def test_publication_comparison_ignores_only_emphasis_outside_code(self):
        original = dict(self.linear.data, description=self.EMPHASIS + "\n* [ ] Produce *validated* output")
        live = dict(original, description=self.RESERIALIZED + "\n* [X] Produce validated output")
        self.assertTrue(published_contract_matches(live, original))
        self.assertEqual(publication_form("* [X] **Bold** `a*b`"), "* [x] Bold `a*b`")
        for after in [self.RESERIALIZED.replace("2026-01-02", "2026-01-03"),   # a changed word
                      self.RESERIALIZED.replace("`abc1234`", "`abc1234*`"),    # a changed code span
                      self.RESERIALIZED.replace("State ", "- State ")]:         # a new bullet
            with self.subTest(after=after):
                self.assertFalse(published_contract_matches(
                    dict(live, description=after + "\n* [X] Produce validated output"), original))
        self.assertFalse(published_contract_matches(
            dict(live, description=self.RESERIALIZED + "\n- [X] Produce validated output"), original))

    def test_w934_self_closing_mentions_compare_equal_to_the_published_plain_identifiers(self):
        # W-929's line 1: the intake had a Markdown link to W-925, which the runner published as a
        # plain identifier and Linear returned as a self-closing mention; the other mention was
        # already self-closing at intake.
        def self_closing(identifier, uuid):
            return (f'<issue id="{uuid}" label="{identifier}" href="https://linear.app/example/issue/'
                    f'{identifier}/the-slug" />')
        w929 = self_closing("W-929", "fixture-929")
        w925 = self_closing("W-925", "fixture-925")
        intake = f"Stop S-1, {w929} at `publish`: [W-925](<https://linear.app/example/issue/W-925>)'s RD3"
        published = "Stop S-1, W-929 at `publish`: W-925's RD3"
        read_back = f"Stop S-1, {w929} at `publish`: {w925}'s RD3"
        self.assertEqual(runner_module.updates.plain_mentions(intake), published)
        self.assertEqual(publication_form(read_back), publication_form(published))
        self.assertEqual(publication_form(read_back), published)
        crossed = read_back.replace("example/issue/W-925/", "example/issue/W-929/")
        self.assertNotEqual(publication_form(crossed), publication_form(published))
        original = dict(self.linear.data, description=intake + "\n\n- [ ] Produce validated output")
        live = dict(original, description=read_back + "\n\n- [X] Produce validated output")
        self.assertTrue(published_contract_matches(live, original))

    def test_w212_escaped_emphasis_compares_equal_and_completes_publication(self):
        # W-212's snapshot fragment quoted in W-777, with a public placeholder for the markup.
        published = '**<issue id="fixture">W-649</issue>\'s U9**'
        live = r"W-649\*\*'s U9\*\*"
        self.assertEqual(publication_form(published), "W-649's U9")
        self.assertEqual(publication_form(published), publication_form(live))
        self.assertNotEqual(publication_form(published), publication_form(live.replace("U9", "U8")))
        self.linear.data["description"] = published + "\n\n- [ ] Produce validated output"
        original = self.linear.call
        def serialize(name, **args):
            result = original(name, **args)
            if name == "save_issue" and "description" in args:
                self.linear.data["description"] = live + "\n\n- [X] Produce validated output"
            return result
        self.linear.call = serialize
        self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["phase"], "queue_complete")

    def test_escaped_emphasis_keeps_code_spans_and_other_backslashes(self):
        text = r"* [X] \*Bold\* `a\*b` ``c\*d`` path\name \_text\_ \~text\~"
        self.assertEqual(publication_form(text),
                         r"* [x] Bold `a\*b` ``c\*d`` path\name \_text\_ \~text\~")
        self.assertNotEqual(publication_form(r"`a\*b`"), publication_form("`ab`"))

    def test_w654_angle_link_and_escaped_emphasis_compare_equal(self):
        # W-654's accepted list item 3 as quoted in W-777; only the workspace and slug are placeholders.
        published = "3. W-622**'s notes** say …"
        link = "[W-622](<https://linear.app/example/issue/W-622/slug>)"
        live = "3. " + link + r"\*\*'s notes\*\* say …"
        self.assertEqual(publication_form(published), publication_form(live))
        self.assertNotEqual(publication_form(published),
                            publication_form(live.replace("/W-622/", "/W-623/")))
        self.assertNotEqual(publication_form(published), publication_form(live.replace("notes", "report")))

    def publication_mismatch(self, expected, actual):
        self.linear.data["description"] = expected
        original = self.linear.call
        def serialize(name, **args):
            result = original(name, **args)
            if name == "save_issue" and "description" in args:
                self.linear.data["description"] = actual
            return result
        self.linear.call = serialize
        with self.assertRaisesRegex(RuntimeError, "Published checklist read-back mismatch") as raised:
            self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["active"]["step"], "publish")
        self.assertFalse(self.runner.state["history"])
        return str(raised.exception)

    def test_publication_mismatch_stop_names_first_differing_normalized_line(self):
        error = self.publication_mismatch("**Context**\n\nExpected word\nLater difference\n"
                                          "- [ ] Produce validated output",
                                          "Context\n\nChanged word\nAnother difference\n"
                                          "- [X] Produce validated output")
        self.assertEqual(error, "Published checklist read-back mismatch at line 3: "
                                "expected 'Expected word'; read back 'Changed word'")

    def test_publication_mismatch_stop_names_missing_line(self):
        error = self.publication_mismatch("- [ ] Produce validated output\nExpected tail",
                                          "- [X] Produce validated output")
        self.assertEqual(error, "Published checklist read-back mismatch at line 2: "
                                "expected 'Expected tail'; read back None")

    def test_publication_mismatch_stop_names_added_line(self):
        error = self.publication_mismatch("- [ ] Produce validated output",
                                          "- [X] Produce validated output\nAdded tail")
        self.assertEqual(error, "Published checklist read-back mismatch at line 2: "
                                "expected None; read back 'Added tail'")

    # The W-242 shape: a plain identifier written before that issue existed came back as a mention.
    PLAIN = "- [ ] Draft the amendment as DEV-42 and link it from the report."
    MENTION = ('- [X] Draft the amendment as <issue id="fixture-uuid" href="https://linear.app/example/issue/DEV-42/'
               'draft-the-amendment">DEV-42</issue> and link it from the report.')

    def test_linear_mention_markup_completes_publication(self):
        context = "Context: " + self.PLAIN[6:]
        self.linear.data["description"] = context + "\n\n- [ ] Produce validated output"
        original = self.linear.call
        def link(name, **args):
            result = original(name, **args)
            if name == "save_issue" and "description" in args:
                self.linear.data["description"] = ("Context: " + self.MENTION[6:] + "\n\n- [X] Produce validated output")
            return result
        self.linear.call = link
        self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["phase"], "queue_complete")

    def test_publication_comparison_equates_mention_markup_with_its_identifier(self):
        original = dict(self.linear.data, description=self.PLAIN)
        live = dict(original, description=self.MENTION)
        self.assertTrue(published_contract_matches(live, original))
        # The raw contract hash still sees the difference.
        self.assertNotEqual(issue_contract(dict(original, description=self.MENTION.replace("[X]", "[ ]"))),
                            issue_contract(original))
        link = "- [x] Draft the amendment as [DEV-42](https://linear.app/example/issue/DEV-42) and link it from the report."
        self.assertTrue(published_contract_matches(dict(live, description=link), original))
        for after in [self.MENTION.replace(">DEV-42<", ">DEV-43<").replace("/DEV-42/", "/DEV-43/"),  # another issue
                      self.MENTION.replace("/DEV-42/", "/DEV-43/"),                                # href names another
                      self.MENTION.replace("link it", "cite it"),                                  # a changed word
                      link.replace("issue/DEV-42", "issue/DEV-43")]:
            with self.subTest(after=after):
                self.assertFalse(published_contract_matches(dict(live, description=after), original))

    # The W-483 shape (W-506): the intake snapshot holds Linear's mention markup; re-saving a
    # description sent with it, Linear moved a backtick of a code span in the same paragraph.
    @staticmethod
    def mention(number):
        return (f'<issue id="fixture-{number}" href="https://linear.app/example/issue/DEV-{number}/'
                f'the-scene-page">DEV-{number}</issue>')

    def linear_resave(self, text):
        """Linear's re-save as seen on W-483 and W-484: in a line sent with mention markup the
        first backtick after the markup moves two characters on; a plain identifier it knows
        becomes markup; a checked item becomes ``[X]``."""
        lines = [re.sub(r"(</issue>[^`]*)`(\w\w)", r"\1\2`", line, count=1) if "<issue" in line else line
                 for line in text.split("\n")]
        linked = re.sub(r"(?<![\w>/-])DEV-(42|43)(?![\w<-])", lambda m: self.mention(m.group(1)), "\n".join(lines))
        return linked.replace("- [x] ", "- [X] ")

    def test_publication_writes_plain_identifiers(self):
        context = f"* `docs/scene.md` ({self.mention(42)}, corrected by {self.mention(43)}) and `docs/check.md`"
        self.linear.data["description"] = context + "\n\n- [ ] Produce validated output"
        intake = copy.deepcopy(self.linear.data)
        # The fake reproduces the defect: the description written as before fails the read-back.
        before = self.linear_resave(published_issue(intake)["description"])
        self.assertIn("do`cs/check.md`", before)
        self.assertFalse(published_contract_matches(dict(intake, description=before), intake))
        sent = []
        original = self.linear.call
        def save(name, **args):
            if name == "save_issue" and "description" in args:
                sent.append(args["description"])
                args = dict(args, description=self.linear_resave(args["description"]))
            return original(name, **args)
        self.linear.call = save
        self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["phase"], "queue_complete")
        self.assertEqual(sent, ["* `docs/scene.md` (DEV-42, corrected by DEV-43) and `docs/check.md`\n\n"
                                "- [x] Produce validated output"])
        self.assertEqual(self.linear.data["description"], context + "\n\n- [X] Produce validated output")
        # Markup whose link names another issue than its text is written as it is.
        crossed = self.mention(42).replace(">DEV-42<", ">DEV-43<")
        self.assertEqual(runner_module.updates.plain_mentions(f"See {crossed} and {self.mention(43)}."),
                         f"See {crossed} and DEV-43.")

    # --- The issue contract: scope fields only, related links excluded -------------

    RELATED = [{"id": "OTHER-7", "title": "An unrelated issue that mentions this one"}]

    def test_related_links_are_not_part_of_the_contract(self):
        issue = dict(copy.deepcopy(self.linear.data), relations={"blocks": [], "blockedBy": [{"id": "PRE-1"}],
                                                                 "duplicateOf": None})
        pinned = issue_contract(issue)
        for related in (self.RELATED, self.RELATED + [{"id": "OTHER-8", "title": "a comment mention"}], []):
            with self.subTest(related=related):
                self.assertEqual(issue_contract(dict(issue, relations=dict(issue["relations"], relatedTo=related))),
                                 pinned)
        removed = dict(issue, relations={k: v for k, v in issue["relations"].items()})
        self.assertEqual(issue_contract(removed), pinned)
        # blocks mirrors another issue's blockedBy: outside the contract too (W-282).
        self.assertEqual(issue_contract(dict(issue, relations=dict(issue["relations"], blocks=[{"id": "NEXT-1"}]))),
                         pinned)
        changes = {"blockedBy": [], "duplicateOf": {"id": "DUP-1"}}
        for relation, value in changes.items():
            with self.subTest(relation=relation):
                self.assertNotEqual(issue_contract(dict(issue, relations=dict(issue["relations"], **{relation: value}))),
                                    pinned)
        for field, value in {"description": "- [ ] Produce other output", "projectMilestone": {"id": "later"},
                             "projectId": "other", "assigneeId": "someone", "id": "DEV-2"}.items():
            with self.subTest(field=field):
                self.assertNotEqual(issue_contract(dict(issue, **{field: value})), pinned)
        # Fields outside the contract (title, labels, status) never change it.
        self.assertEqual(issue_contract(dict(issue, title="Renamed", labels=["Maintenance"], status="Done")), pinned)
        live = published_issue(dict(issue, relations=dict(issue["relations"], relatedTo=self.RELATED)))
        self.assertTrue(published_contract_matches(live, issue))

    def test_relations_compare_by_issue_id_only(self):
        issue = dict(copy.deepcopy(self.linear.data), relations={
            "blocks": [{"id": "NEXT-2", "title": "Second"}, {"id": "NEXT-1", "title": "First"}],
            "blockedBy": [{"id": "PRE-1", "title": "Prerequisite"}], "duplicateOf": None})
        pinned = issue_contract(issue)
        def variant(**relations):
            return dict(issue, relations=dict(copy.deepcopy(issue["relations"]), **relations))
        unchanged = {"renamed blocker": variant(blockedBy=[{"id": "PRE-1", "title": "Prerequisite, renamed"}]),
                     "renamed blocked issue": variant(blocks=[{"id": "NEXT-2", "title": "Renamed"},
                                                              {"id": "NEXT-1", "title": "First"}]),
                     "reordered": variant(blocks=[{"id": "NEXT-1", "title": "First"}, {"id": "NEXT-2", "title": "Second"}]),
                     # W-282: blocks mirrors another issue's blockedBy, so it is not this issue's scope.
                     "removed blocked issue": variant(blocks=[{"id": "NEXT-1", "title": "First"}]),
                     "added blocked issue": variant(blocks=[{"id": "NEXT-2"}, {"id": "NEXT-1"}, {"id": "NEXT-3"}])}
        for name, other in unchanged.items():
            with self.subTest(name):
                self.assertEqual(issue_contract(other), pinned)
        duplicate = variant(duplicateOf={"id": "DUP-1", "title": "Original"})
        self.assertEqual(issue_contract(variant(duplicateOf={"id": "DUP-1", "title": "Original, renamed"})),
                         issue_contract(duplicate))
        changed = {"added blocker": variant(blockedBy=[{"id": "PRE-1", "title": "Prerequisite"},
                                                       {"id": "PRE-2", "title": "Another"}]),
                   "removed blocker": variant(blockedBy=[]),
                   "replaced blocker": variant(blockedBy=[{"id": "PRE-9", "title": "Prerequisite"}]),
                   "duplicate set": duplicate}
        for name, other in changed.items():
            with self.subTest(name):
                self.assertNotEqual(issue_contract(other), pinned)

    def test_a_renamed_blocker_passes_and_a_mismatched_snapshot_stops(self):
        from linear_runner.engine.runner import contract_matches, pinned_contract
        snapshot = dict(copy.deepcopy(self.linear.data), relations={
            "blocks": [], "blockedBy": [{"id": "PRE-1", "title": "Prerequisite"}], "duplicateOf": None,
            "relatedTo": list(self.RELATED)})
        live = dict(copy.deepcopy(snapshot), relations=dict(copy.deepcopy(snapshot["relations"]),
                                                            blockedBy=[{"id": "PRE-1", "title": "Renamed"}], relatedTo=[]))
        active = {"issue": snapshot, "contract": issue_contract(snapshot), "step": "review"}
        self.assertEqual(pinned_contract(active), issue_contract(snapshot))
        self.assertTrue(contract_matches(live, active))
        blocked = dict(live, relations=dict(live["relations"], blockedBy=[{"id": "PRE-2", "title": "New"}]))
        self.assertFalse(contract_matches(blocked, active))
        with self.assertRaisesRegex(RuntimeError, "does not match its pinned contract hash"):
            pinned_contract({"issue": snapshot, "contract": issue_contract(live | {"id": "DEV-2"}), "step": "review"})

    def test_a_related_link_added_while_paused_is_not_scope(self):
        from linear_runner.engine.runner import pinned_contract
        self.linear.data["relations"] = {"blocks": [], "blockedBy": [], "relatedTo": list(self.RELATED),
                                         "duplicateOf": None}
        original = self.linear.call
        def interrupted(name, **args):
            if args.get("state") == "Done":
                raise RuntimeError("interrupted write")
            return original(name, **args)
        self.linear.call = interrupted
        with self.assertRaisesRegex(RuntimeError, "interrupted write"):
            self.runner.execute(limit=1)
        self.linear.call = original
        active = self.runner.state["active"]
        self.assertEqual(active["step"], "publish")
        # Linear adds a related link (a new issue or a comment mentions this one).
        self.linear.data["relations"]["relatedTo"].append({"id": "OTHER-8", "title": "Filed later"})
        self.assertEqual(pinned_contract(active), issue_contract(self.linear.data))
        # A snapshot that does not match its stored hash is not trusted.
        tampered = dict(active, issue=dict(active["issue"], description="- [ ] Something else"))
        with self.assertRaisesRegex(RuntimeError, "does not match its pinned contract hash"):
            pinned_contract(tampered)
        # A substantive change still stops, then the paused publication completes without a model.
        self.linear.others["NEW-1"] = {"id": "NEW-1", "statusType": "completed"}
        self.linear.data["relations"]["blockedBy"] = [{"id": "NEW-1"}]
        with self.assertRaisesRegex(RuntimeError, "scope/dependencies/ownership changed"):
            self.runner.execute(limit=1, resume=True)
        self.linear.data["relations"]["blockedBy"] = []
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.calls, ["implement", "review"])
        self.assertEqual(self.linear.data["statusType"], "completed")
        self.assertEqual(len(self.runner.state["history"]), 1)

    def test_readback_mismatch_blocks_advancement(self):
        original = self.linear.call
        def dropped(name, **args):
            result = original(name, **args)
            if name == "save_issue" and args.get("state") == "Done":
                self.linear.data["statusType"] = "started"  # write acknowledged but not visible on read-back
            return result
        self.linear.call = dropped
        with self.assertRaisesRegex(RuntimeError, "read-back is not Done"):
            self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["history"], [])
        self.assertEqual(self.runner.state["active"]["step"], "publish")

    def test_a_live_edit_after_the_pin_pauses_before_the_review(self):
        original = self.runner.run_session
        def edit_during_implement(prompt, directory, **kwargs):
            value = original(prompt, directory, **kwargs)
            if Path(directory).name.startswith("implement"):
                self.linear.data["description"] = "- [ ] Produce validated output with a legend"
            return value
        self.runner.run_session = edit_during_implement
        with self.assertRaises(ContractChanged) as raised:
            self.runner.execute(limit=1)
        message = str(raised.exception)
        self.assertIn("DEV-1: the live acceptance criteria or scope changed after the contract was pinned "
                      "(acceptance criteria), so the runner stopped before the review", message)
        self.assertRegex(message, r"`python3 \S+/runner\.py recover review --repin-contract --batch fixture "
                                  r"--home \S+ --reason \"<why>\" --authorized-by \"<your name>\"`, then launch$")
        self.assertEqual(attention.classify_stop(raised.exception), "needs-decision")
        # No review model call, and the issue never moved to In Review.
        self.assertEqual(self.calls, ["implement"])
        self.assertEqual(self.linear.writes, ["In Progress"])
        self.assertEqual(self.runner.state["active"]["step"], "review")
        stop = self.runner.record_stop(raised.exception)
        self.assertEqual((stop["event"], stop["class"]), ("contract_changed", "needs-decision"))
        body = self.runner.blocked_body(stop)
        self.assertIn("DEV-1 is paused because its acceptance criteria or scope changed in Linear after the runner "
                      "pinned them", body)
        self.assertIn("Changed: acceptance criteria.", body)
        commands = [line.split(" --batch")[0].split("runner.py ")[1] for line in body.splitlines() if "runner.py" in line]
        self.assertEqual(commands, ["recover review --repin-contract", "recover resume", "launch",
                                    "recover defer --issue DEV-1 --restore-worktree"])
        # With the pinned wording restored, the review proceeds.
        self.linear.data["description"] = "- [ ] Produce validated output"
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.calls, ["implement", "review"])
        self.assertEqual(self.linear.data["statusType"], "completed")

    def test_a_new_blocks_relation_after_the_pin_does_not_pause_the_review(self):
        # W-282 (W-270): an issue created while this one ran declared itself blocked by it.
        original = self.runner.run_session
        def relate_during_implement(prompt, directory, **kwargs):
            value = original(prompt, directory, **kwargs)
            if Path(directory).name.startswith("implement"):
                self.linear.data["relations"]["blocks"] = [{"id": "NEXT-9", "title": "A later human review"}]
            return value
        self.runner.run_session = relate_during_implement
        logged = []
        self.runner.log = logged.append
        self.runner.execute(limit=1)
        self.assertEqual(self.calls, ["implement", "review"])
        self.assertEqual(self.linear.data["statusType"], "completed")
        self.assertEqual([line for line in logged if "blocks relation" in line],
                         ["DEV-1: the blocks relation changed after the contract was pinned (added NEXT-9); "
                          "it is not part of the contract, so the review proceeds"])

    def test_an_edit_before_a_resumed_review_pauses_before_the_model_call(self):
        original = self.runner.run_session
        def review_fails_once(prompt, directory, **kwargs):
            if Path(directory).name.startswith("review") and not self.runner.state.get("review_failed"):
                self.runner.state["review_failed"] = True
                raise RuntimeError("Codex failed or did not finish a turn")
            return original(prompt, directory, **kwargs)
        self.runner.run_session = review_fails_once
        with self.assertRaisesRegex(RuntimeError, "did not finish a turn"):
            self.runner.execute(limit=1)
        self.assertEqual((self.runner.state["active"]["step"], self.calls), ("review", ["implement"]))
        self.linear.data["description"] = "- [ ] Produce validated output with a legend"
        with self.assertRaisesRegex(ContractChanged, r"DEV-1: the live acceptance criteria or scope changed .*"
                                                     r"recover review --repin-contract"):
            self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.calls, ["implement"])

    def test_publication_keeps_its_own_contract_check(self):
        original = self.linear.call
        def interrupted(name, **args):
            result = original(name, **args)
            if name == "save_issue" and "description" in args:
                raise RuntimeError("response lost after successful write")
            return result
        self.linear.call = interrupted
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["active"]["step"], "publish")
        self.linear.call = original
        self.linear.data["description"] = "- [x] Produce validated output, changed after acceptance"
        with self.assertRaisesRegex(RuntimeError, "scope/dependencies/ownership changed; reconcile intake") as raised:
            self.runner.execute(limit=1, resume=True)
        self.assertNotIsInstance(raised.exception, ContractChanged)
        self.assertIn("recover publish --accept-contract-drift", str(raised.exception))

    def test_interrupted_publish_reconciles_uppercase_without_rewrite_or_model(self):
        original = self.linear.call
        def interrupted(name, **args):
            result = original(name, **args)
            if name == "save_issue" and "description" in args:
                self.linear.data["description"] = args["description"].replace("[x]", "[X]")
                raise RuntimeError("response lost after successful write")
            return result
        self.linear.call = interrupted
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.runner.execute(limit=1)
        checkpoint = copy.deepcopy(self.runner.state)
        active = checkpoint["active"]
        self.assertEqual(active["step"], "publish")
        self.assertNotEqual(issue_contract(self.linear.data), active["published_contract"])
        def no_rewrite(name, **args):
            self.assertNotEqual(name, "save_issue")
            return original(name, **args)
        self.linear.call = no_rewrite
        # Substantive edits still block an interrupted publication before any write.
        self.linear.data["description"] += " changed scope"
        with self.assertRaisesRegex(RuntimeError, "scope/dependencies/ownership changed"):
            self.runner.execute(limit=1, resume=True)
        self.assertFalse(self.runner.state["history"])
        self.linear.data["description"] = "- [X] Produce validated output"
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.calls, ["implement", "review"])
        self.assertIsNone(self.runner.state["active"])
        self.assertEqual(len(self.runner.state["history"]), 1)

    def test_failed_publish_resumes_without_repeating_model_work(self):
        original = self.linear.call
        def interrupted(name, **args):
            if args.get("state") == "Done":
                raise RuntimeError("interrupted write")
            return original(name, **args)
        self.linear.call = interrupted
        with self.assertRaisesRegex(RuntimeError, "interrupted write"):
            self.runner.execute(limit=1)
        self.assertEqual(self.calls, ["implement", "review"])
        self.linear.call = original
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.calls, ["implement", "review"])
        self.assertEqual(self.linear.data["statusType"], "completed")

    def test_failed_event_post_is_pending_in_state_and_blocks_advancing(self):
        self.linear.fail_posts = True
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.runner.execute(limit=1)
        self.assertFalse(self.calls)
        pending = [e for e in self.runner.state["events"].values() if e["status"] == "pending"]
        self.assertEqual([(e["issue"], e["kind"], e["seq"]) for e in pending], [("DEV-1", "claim", 1)])
        self.linear.fail_posts = False
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.linear.data["statusType"], "completed")
        self.assertEqual(self.linear.kinds("DEV-1"), ["claim", "ready", "validation", "review", "done", "run-summary",
                                                      "batch-finished"])
        self.assertFalse([e for e in self.runner.state["events"].values() if e["status"] == "pending"])

    def test_linear_client_appends_new_comments_and_never_edits(self):
        client = LinearClient({"token_env": "TEST"}); calls = []
        comments = [{"id": "c1", "body": "older comment\n\n<!-- linear-runner b/DEV-1/done/1 -->"}]
        client.comments = lambda issue: copy.deepcopy(comments)
        def call(name, **args):
            calls.append((name, args))
            comment = {"id": f"c{len(comments) + 1}", "body": args["body"]}
            comments.append(comment)
            return comment
        client.call = call
        marker = "<!-- linear-runner b/DEV-1/blocked/1 -->"
        body = "DEV-1 is paused.\n\n" + marker
        self.assertEqual(client.post_comment("DEV-1", body, marker), "c2")
        self.assertEqual(calls, [("save_comment", {"issueId": "DEV-1", "body": body})])  # new comment, no id
        # A reconciling retry adopts the written comment instead of posting or editing.
        self.assertEqual(client.post_comment("DEV-1", body, marker, reconcile=True), "c2")
        self.assertEqual(len(calls), 1)
        self.assertEqual(comments[0]["body"], "older comment\n\n<!-- linear-runner b/DEV-1/done/1 -->")
        comments.append({"id": "c9", "body": "copy\n\n" + marker})
        with self.assertRaisesRegex(RuntimeError, "Duplicate"):
            client.post_comment("DEV-1", body, marker, reconcile=True)
        client.call = lambda name, **args: {"id": "lost"}
        with self.assertRaisesRegex(RuntimeError, "read-back failed"):
            client.post_comment("DEV-1", "Other.\n\n<!-- linear-runner b/DEV-1/claim/1 -->",
                                "<!-- linear-runner b/DEV-1/claim/1 -->")

    UNAVAILABLE = {"isError": True, "content": [{"type": "text", "text": '{"error":"upstream_unavailable","message":'
                                                                          '"Linear is temporarily unavailable. Please '
                                                                          'try again.","status":502}'}]}

    def test_transient_linear_errors_are_retried_without_double_posting(self):
        # The 2.2.0 canary: a 502 upstream_unavailable on a comment write stopped the batch.
        from linear_runner.linear.client import LinearTransient
        client = LinearClient({"token_env": "TEST"}); client.initialized = True
        answers = [self.UNAVAILABLE, self.UNAVAILABLE, {"content": [{"type": "text", "text": '{"id": "DEV-1"}'}]}]
        client.rpc = lambda method, params=None, notification=False: answers.pop(0)
        self.assertEqual(client.issue("DEV-1"), {"id": "DEV-1"})  # a read: retried twice
        answers[:] = [self.UNAVAILABLE] * 3
        with self.assertRaisesRegex(LinearTransient, "Linear temporarily unavailable: get_issue failed"):
            client.issue("DEV-1")
        from linear_runner.linear import attention
        self.assertEqual(attention.classify_stop(LinearTransient("Linear temporarily unavailable: save_comment "
                                                                 "failed (...)")), "environment")
        # A comment write is never repeated by call(); append_comment adopts one that landed ...
        answers[:] = [self.UNAVAILABLE]
        with self.assertRaises(LinearTransient):
            client.call("save_comment", issueId="DEV-1", body="x")
        marker = "<!-- linear-runner b/DEV-1/blocked/1 -->"
        body = "DEV-1 is paused.\n\n" + marker
        comments, writes = [], []
        client.comments = lambda issue: copy.deepcopy(comments)
        def landed_then_failed(name, **args):
            writes.append(args["body"]); comments.append({"id": "c1", "body": args["body"]})
            raise LinearTransient("Linear temporarily unavailable: save_comment failed")
        client.call = landed_then_failed
        self.assertEqual(client.post_comment("DEV-1", body, marker), "c1")
        self.assertEqual(len(writes), 1)
        # ... and posts again only when it did not land.
        comments.clear(); writes.clear()
        def failed_once(name, **args):
            writes.append(args["body"])
            if len(writes) == 1:
                raise LinearTransient("Linear temporarily unavailable: save_comment failed")
            comments.append({"id": "c2", "body": args["body"]})
            return {"id": "c2"}
        client.call = failed_once
        self.assertEqual(client.post_comment("DEV-1", body, marker), "c2")
        self.assertEqual((len(writes), len(comments)), (2, 1))

    def test_expired_oauth_is_not_silently_refreshed(self):
        p = self.root / "credentials.json"
        write_json(p, {"linear": {"server_name": "linear", "server_url": "https://mcp.linear.app/mcp", "expires_at": 1000, "access_token": "test"}})
        with self.assertRaisesRegex(RuntimeError, "expired at .*refresh it with `codex exec "):
            LinearClient({"credentials_file": str(p)}).token()
        with self.assertRaisesRegex(RuntimeError, "refresh it with `my-refresh`"):
            LinearClient({"credentials_file": str(p), "refresh_command": "my-refresh"}).token()

    def test_preflight_reports_the_linear_credential_lifetime(self):
        from linear_runner.supervision.launcher import LaunchError, _check_linear_credential
        p = self.root / "credentials.json"
        def lifetime(minutes, **auth):
            write_json(p, {"linear": {"server_name": "linear", "server_url": "https://mcp.linear.app/mcp",
                                      "expires_at": 1_700_000_000 + minutes * 60, "access_token": "test"}})
            auth = dict(auth, credentials_file=str(p))
            return _check_linear_credential({"linear": auth}, LinearClient(auth), clock=lambda: 1_700_000_000)
        result = lifetime(24 * 60)
        self.assertEqual((result["remaining_minutes"], result.get("warning")), (1440, None))
        self.assertNotIn("test", json.dumps(result))  # never the token
        self.assertIn("expires in 5 h 0 min", lifetime(300)["warning"])
        self.assertIn("refreshes it only once it has expired", lifetime(300)["warning"])
        self.assertIn("run `codex exec", lifetime(300)["warning"])
        self.assertIn("recover resume", lifetime(300)["warning"])
        self.assertNotIn("warning", lifetime(300, warn_lifetime_minutes=120))
        self.assertFalse(lifetime(300)["auto_refresh"])
        automatic = lifetime(300, auto_refresh=True)
        self.assertTrue(automatic["auto_refresh"])
        self.assertIn("The runner then refreshes it automatically with `codex exec", automatic["warning"])
        self.assertIn("only if that fails", automatic["warning"])
        self.assertIn("warning", lifetime(20))  # no failure by default: an early refresh changes nothing
        with self.assertRaisesRegex(LaunchError, r"expires in 20 minutes, at .* \(preflight needs at least 30\); "
                                                 r"the owning CLI refreshes it only once it has expired"):
            lifetime(20, min_lifetime_minutes=30)
        lifetime(20, min_lifetime_minutes=10)
        write_json(p, {"linear": {"server_name": "linear", "server_url": "https://mcp.linear.app/mcp", "access_token": "t"}})
        auth = {"credentials_file": str(p)}
        self.assertIsNone(_check_linear_credential({"linear": auth}, LinearClient(auth))["remaining_minutes"])
        auth = {"token_env": "TEST_LINEAR_TOKEN"}
        self.assertEqual(_check_linear_credential({"linear": auth}, LinearClient(auth))["source"], "token_env")

    # --- Evidence, usage and reports ----------------------------------------------

    # --- Resumed-phase budget: the W-193 replay ---------------------------------------
    # A Codex implement turn failed before any completed turn (no usage counter); the resumed
    # turn completed with a cumulative counter of 1,602,748 input and 39,173 output tokens.

    W193 = {"input_tokens": 1_602_748, "cached_input_tokens": 1_499_392, "output_tokens": 39_173,
            "reasoning_output_tokens": 22_663}

    def replay_implement(self, steps):
        """Implement attempts in one session: each step is (usage counter or None, finished), or
        (counter, finished, {"status", "tool_calls"}) for a finished attempt's status and tool calls."""
        original = self.runner.run_session
        def session(prompt, directory, **kwargs):
            if not Path(directory).name.startswith("implement"):
                return original(prompt, directory, **kwargs)
            counter, finished, *rest = steps.pop(0)
            outcome = rest[0] if rest else {}
            self.calls.append("implement")
            Path(directory).mkdir(parents=True)
            (self.repo / "result.txt").write_text("ready")
            identity = kwargs.get("resume") or "sess-resumed"
            write_json(Path(directory) / "session.json", {
                "session_id": identity, "started_at": runner_module.now(), "exit_code": 0 if finished else 1,
                "execution_evidence": {"usage_events": [{"usage": counter}] if counter else None}})
            if not finished:
                self.runner.state["active"]["session_id"] = identity
                self.runner.save()
                raise RuntimeError(f"Codex failed or did not finish a turn; see {directory}")
            status = outcome.get("status", "ready")
            result = {"issue_id": "DEV-1", "status": status, "commit": "", "summary": status.capitalize(),
                      "limitations": [], "acceptance": [{"criterion": "Produce validated output",
                                                         "satisfied": status == "ready", "evidence": "ok"}]}
            events = [{"type": "item.completed", "item": {"type": "command_execution"}}] * outcome.get("tool_calls", 0)
            return result, events, identity
        self.runner.run_session = session

    def implement_usage(self):
        run = Path(self.runner.state["history"][0]["run_dir"] if self.runner.state["history"]
                   else self.runner.state["active"]["run_dir"])
        return [json.loads(p.read_text()) for p in sorted(run.glob("implement-*/phase-usage.json"))]

    def canary_budget(self, input_tokens=15_000_000):
        self.policy["phases"]["phases"]["implement"]["budget"] = {"input_tokens": input_tokens,
                                                                  "output_tokens": 150_000, "tool_calls": 250}

    def test_resumed_phase_after_a_counterless_failure_uses_the_upper_bound(self):
        self.canary_budget()
        self.replay_implement([(None, False), (self.W193, True)])
        with self.assertRaisesRegex(RuntimeError, "did not finish a turn"):
            self.runner.execute(limit=1)
        self.runner.execute(limit=1, resume=True)
        self.assertEqual(self.runner.state["phase"], "queue_complete")
        self.assertEqual(self.calls, ["implement", "implement", "review"])
        [usage] = self.implement_usage()  # the failed attempt never reached the budget check
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["basis"]),
                         (1_602_748, 39_173, "cumulative-upper-bound"))
        # The session's cumulative counter counts once in the totals.
        run = Path(self.runner.state["history"][0]["run_dir"])
        totals = usage_totals([json.loads(p.read_text()) for p in run.glob("*/session.json")])
        self.assertEqual(totals["totals"]["input_tokens"], 1_602_748 + 100)  # + the review session
        self.assertEqual(totals["sessions"], 2)

    def test_upper_bound_over_budget_still_checkpoints(self):
        self.canary_budget(input_tokens=100_000)  # below the 103,356 uncached input too
        self.replay_implement([(None, False), (self.W193, True)])
        with self.assertRaisesRegex(RuntimeError, "did not finish a turn"):
            self.runner.execute(limit=1)
        with self.assertRaisesRegex(RuntimeError, r"soft budget exceeded: uncached input_tokens 103356 > 100000 "
                                                  r"\(an upper bound\)"):
            self.runner.execute(limit=1, resume=True)
        exceeded = self.runner.state["active"]["budget_exceeded"]
        self.assertEqual((exceeded["basis"], exceeded["observed"]["input_tokens"]), ("cumulative-upper-bound", 1_602_748))
        with self.assertRaisesRegex(RuntimeError, "reconciliation"):
            self.runner.execute(limit=1, resume=True)

    # W-249's figures: implement read 22.2M input, 21.8M of it cached context of a resumed session.
    W249_IMPLEMENT = {"input_tokens": 22_200_000, "cached_input_tokens": 21_800_000, "output_tokens": 90_000,
                      "reasoning_output_tokens": 40_000}

    def test_a_ready_phase_over_budget_only_on_cached_input_is_not_stopped(self):
        self.canary_budget()  # 15M input, 150k output
        self.replay_implement([(self.W249_IMPLEMENT, True)])
        logged = []
        log = self.runner.log
        self.runner.log = lambda message: (logged.append(message), log(message))
        self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["phase"], "queue_complete")
        [usage] = self.implement_usage()
        self.assertIn("only 400000 was uncached", usage["budget_note"])
        # W-303: the note stays with the usage record; the log has no line for it.
        self.assertTrue(logged)
        self.assertFalse([line for line in logged if "uncached" in line])

    # W-263: implement checkpoints that stopped only for cached input or for output within the
    # raised output budget (registry implement budget: 15M input, 300k output, 250 tool calls).
    W245 = ({"input_tokens": 20_175_546, "cached_input_tokens": 19_801_428, "output_tokens": 166_709}, 98, "ready")
    W255 = ({"input_tokens": 15_946_775, "cached_input_tokens": 15_664_806, "output_tokens": 127_677}, 87, "blocked")
    W256 = ({"input_tokens": 31_131_630, "cached_input_tokens": 30_724_111, "output_tokens": 183_191}, 124, "blocked")

    def registry_budget(self, **changes):
        policy, _, _ = load_registry(self.root / "no-home")
        budget = policy["phases"]["phases"]["implement"]["budget"]
        self.assertEqual(budget, {"input_tokens": 15_000_000, "output_tokens": 300_000, "tool_calls": 250})
        self.policy["phases"]["phases"]["implement"]["budget"] = dict(budget, **changes)

    def test_the_w263_implement_figures_no_longer_checkpoint_under_the_registry_budget(self):
        for usage, tool_calls, status in (self.W245, self.W255, self.W256):
            with self.subTest(usage=usage):
                self.setUp()
                self.registry_budget()
                self.replay_implement([(usage, True, {"status": status, "tool_calls": tool_calls})])
                if status == "ready":
                    self.runner.execute(limit=1)
                    self.assertEqual(self.runner.state["phase"], "queue_complete")
                else:  # the phase's own block, not a budget checkpoint
                    with self.assertRaisesRegex(RuntimeError, "Worker reported blocked"):
                        self.runner.execute(limit=1)
                    self.assertNotIn("budget_exceeded", self.runner.state["active"])
                [recorded] = self.implement_usage()
                self.assertEqual(recorded["tool_calls"], tool_calls)
                uncached = usage["input_tokens"] - usage["cached_input_tokens"]
                self.assertEqual(recorded["budget_note"],
                                 f"input {usage['input_tokens']} > 15000000, but only {uncached} was uncached; "
                                 "the input budget judges uncached input")

    # W-440: five ready repairs of the §2.10 batches wrote 66,138 to 134,258 output tokens against the
    # 50,000 the registry had, and each stopped its batch (registry repair budget: 5M input, 150k output, 100 tool calls).
    def replay_repair(self, output_tokens):
        """One failing check, then a repair that fixes it and writes ``output_tokens``. The repair
        resumes the implement session, whose counter (5 output tokens so far) is cumulative."""
        policy, _, _ = load_registry(self.root / "no-home")
        budget = policy["phases"]["phases"]["repair"]["budget"]
        self.assertEqual(budget, {"input_tokens": 5_000_000, "output_tokens": 150_000, "tool_calls": 100})
        self.policy["phases"]["phases"]["repair"]["budget"] = dict(budget)
        self.runner.config["checks"][0]["command"] = [sys.executable, "-c", "import sys; from pathlib import Path; "
                                                      "sys.exit(0 if Path('result.txt').read_text() == 'fixed' else 1)"]
        original = self.runner.run_session
        def session(prompt, directory, **kwargs):
            value = original(prompt, directory, **kwargs)
            if Path(directory).name.startswith("repair"):
                (self.repo / "result.txt").write_text("fixed")
                record = json.loads((Path(directory) / "session.json").read_text())
                record["execution_evidence"]["usage_events"] = [{"usage": {"input_tokens": 200, "output_tokens": 5 + output_tokens}}]
                write_json(Path(directory) / "session.json", record)
            return value
        self.runner.run_session = session

    def test_a_repair_of_the_size_seen_in_s210_passes_the_registry_budget_and_a_larger_one_stops(self):
        self.replay_repair(134_258)  # W-357, the largest of the five
        self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["phase"], "queue_complete")
        self.assertEqual(self.calls, ["implement", "repair", "review"])
        self.setUp()
        self.replay_repair(150_001)
        with self.assertRaisesRegex(RuntimeError, r"Phase soft budget exceeded: output_tokens 150001 > 150000; reconcile before resume"):
            self.runner.execute(limit=1)
        self.assertEqual(self.runner.state["active"]["budget_exceeded"]["phase"], "repair")
        # The other budgets are as before.
        policy, _, _ = load_registry(self.root / "no-home")
        phases = policy["phases"]
        self.assertEqual(phases["phases"]["implement"]["budget"], {"input_tokens": 15_000_000, "output_tokens": 300_000, "tool_calls": 250})
        self.assertEqual(phases["phases"]["review"]["budget"]["output_tokens"], 40_000)
        self.assertEqual(phases["max_repairs"], 2)

    def test_uncached_input_or_output_over_budget_still_checkpoints_a_blocked_or_ready_phase(self):
        usage, tool_calls, _ = self.W256
        self.registry_budget(input_tokens=400_000)  # below W-256's 407,519 uncached input
        self.replay_implement([(usage, True, {"status": "blocked", "tool_calls": tool_calls})])
        with self.assertRaisesRegex(RuntimeError, r"soft budget exceeded: uncached input_tokens 407519 > 400000; "):
            self.runner.execute(limit=1)
        exceeded = self.runner.state["active"]["budget_exceeded"]
        self.assertEqual(exceeded["observed"]["input_tokens"], 31_131_630)  # the checkpoint keeps the totals
        self.assertNotIn("ready_result", exceeded)
        self.setUp()
        usage, tool_calls, _ = self.W245
        self.registry_budget(output_tokens=150_000)
        self.replay_implement([(usage, True, {"status": "ready", "tool_calls": tool_calls})])
        with self.assertRaisesRegex(RuntimeError, r"soft budget exceeded: output_tokens 166709 > 150000; "):
            self.runner.execute(limit=1)
        self.assertIn("ready_result", self.runner.state["active"]["budget_exceeded"])
        [recorded] = self.implement_usage()
        self.assertIn("was uncached", recorded["budget_note"])  # input alone was within budget

    def test_without_a_cached_figure_the_budget_judges_total_input(self):
        usage, tool_calls, _ = self.W245
        self.registry_budget()
        total_only = {k: v for k, v in usage.items() if k != "cached_input_tokens"}
        self.replay_implement([(total_only, True, {"status": "ready", "tool_calls": tool_calls})])
        with self.assertRaisesRegex(RuntimeError, r"soft budget exceeded: input_tokens 20175546 > 15000000; "):
            self.runner.execute(limit=1)
        [recorded] = self.implement_usage()
        self.assertNotIn("budget_note", recorded)

    def test_current_attempt_without_a_counter_is_unavailable_never_zero(self):
        self.canary_budget()
        self.replay_implement([(self.W193, False), (None, True)])
        with self.assertRaisesRegex(RuntimeError, "did not finish a turn"):
            self.runner.execute(limit=1)
        with self.assertRaisesRegex(RuntimeError, "telemetry unavailable.*input_tokens, output_tokens"):
            self.runner.execute(limit=1, resume=True)
        exceeded = self.runner.state["active"]["budget_exceeded"]
        self.assertEqual(exceeded["basis"], "unavailable")
        self.assertIsNone(exceeded["observed"]["input_tokens"])

    def test_attempt_usage_bases(self):
        from linear_runner.engine.runner import attempt_usage
        run = self.root / "attempts"
        def attempt(name, session, started, counter, invocation=None):
            evidence = {"usage_events": [{"usage": counter}] if counter else None}
            if invocation:
                evidence["invocation_usage_events"] = [{"usage": invocation}]
            write_json(run / name / "session.json", {"session_id": session, "started_at": started,
                                                     "execution_evidence": evidence})
            return run / name
        first = attempt("implement-1", "a", "2026-01-01T00:00:00", {"input_tokens": 100, "output_tokens": 10})
        self.assertEqual(attempt_usage(first)["basis"], "delta")  # a new session: its counter is exact
        resumed = attempt("repair-2", "a", "2026-01-01T00:10:00", {"input_tokens": 250, "output_tokens": 30})
        self.assertEqual((attempt_usage(resumed)["input_tokens"], attempt_usage(resumed)["basis"]), (150, "delta"))
        attempt("repair-3", "a", "2026-01-01T00:20:00", None)  # failed: no counter
        after_gap = attempt("repair-4", "a", "2026-01-01T00:30:00", {"input_tokens": 400, "output_tokens": 50})
        usage = attempt_usage(after_gap)
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["basis"]),
                         (150, 20, "cumulative-upper-bound"))  # covers the failed attempt too
        attempt("review-5", "b", "2026-01-01T00:05:00", None)  # another session's gap does not matter
        self.assertEqual(attempt_usage(resumed)["basis"], "delta")
        claude = attempt("implement-6", "c", "2026-01-01T00:40:00", {"input_tokens": 90},
                         invocation={"input_tokens": 40, "output_tokens": 4})
        self.assertEqual({k: attempt_usage(claude)[k] for k in ("input_tokens", "output_tokens", "basis")},
                         {"input_tokens": 40, "output_tokens": 4, "basis": "invocation"})
        empty = attempt_usage(attempt("implement-7", "d", "2026-01-01T00:50:00", None))
        self.assertEqual((empty["input_tokens"], empty["basis"]), (None, "unavailable"))

    # W-437: the controller's record of a run has a name of its own. In s210-impl-c-20261007 the worker of
    # W-382 wrote its record to manifest.json at the top of the run directory and the controller replaced it.
    def test_a_workers_manifest_at_the_top_of_the_run_directory_keeps_its_content(self):
        original = self.runner.run_session
        def session(prompt, directory, **kwargs):
            value = original(prompt, directory, **kwargs)
            if Path(directory).name.startswith("implement"):
                (Path(directory).parent / "manifest.json").write_text('{"worker": "my own record"}')
            return value
        self.runner.run_session = session
        self.runner.execute(limit=1)
        run = Path(self.runner.state["history"][0]["run_dir"])
        self.assertEqual((run / "manifest.json").read_text(), '{"worker": "my own record"}')
        record = json.loads((run / "controller-manifest.json").read_text())
        self.assertEqual(record["run_id"], run.name)
        # The worker's file is one of the run's files in the controller's record, like any other.
        self.assertEqual(record["files_sha256"]["manifest.json"],
                         hashlib.sha256(b'{"worker": "my own record"}').hexdigest())
        self.assertNotIn("controller-manifest.json", record["files_sha256"])
        self.assertFalse(list(run.glob("controller-manifest.replaced-*")))

    def test_a_file_the_controller_did_not_write_at_its_own_path_is_kept_and_named(self):
        logged = []
        log = self.runner.log
        self.runner.log = lambda message: (logged.append(message), log(message))
        original = self.runner.run_session
        def session(prompt, directory, **kwargs):
            value = original(prompt, directory, **kwargs)
            if Path(directory).name.startswith("implement"):
                (Path(directory).parent / "controller-manifest.json").write_text("not the controller's")
            return value
        self.runner.run_session = session
        self.runner.execute(limit=1)
        run = Path(self.runner.state["history"][0]["run_dir"])
        [kept] = run.glob("controller-manifest.replaced-*.json")
        self.assertEqual(kept.read_text(), "not the controller's")
        self.assertEqual(json.loads((run / "controller-manifest.json").read_text())["run_id"], run.name)
        [line] = [line for line in logged if "was not written by the controller" in line]
        self.assertIn(f"DEV-1: {run / 'controller-manifest.json'} was not written by the controller; its content is "
                      f"kept as {kept.name}", line)

    def test_the_review_applies_an_owners_recorded_reading_and_the_worker_keeps_the_criteria(self):
        # W-522: at W-487 a review refused the owner's recorded readings of three criteria because
        # they awaited his confirmation; the operator had to edit the criteria and repin them.
        prompts = {}
        original_session, original_phase = self.runner.run_session, self.runner.model_phase
        def session(prompt, directory, **kwargs):
            prompts[Path(directory).name.split("-")[0]] = prompt
            return original_session(prompt, directory, **kwargs)
        def phase(active, *args, **kwargs):
            active["operator_notes"] = [{"id": "note-1", "authorized_by": "Owner (delegated to the operator)",
                                         "text": "Criterion 2: the worker's own run in the CI-like environment is the evidence."}]
            return original_phase(active, *args, **kwargs)
        self.runner.run_session, self.runner.model_phase = session, phase
        self.runner.config["checks"][0]["command"] = [sys.executable, "-c", "import sys; from pathlib import Path; "
                                                      "sys.exit(0 if Path('result.txt').read_text() == 'fixed' else 1)"]
        def fixing(prompt, directory, **kwargs):
            value = session(prompt, directory, **kwargs)
            if Path(directory).name.startswith("repair"):
                (self.repo / "result.txt").write_text("fixed")
            return value
        self.runner.run_session = fixing
        self.runner.execute(limit=1)
        self.assertEqual(sorted(prompts), ["implement", "repair", "review"])
        decision = ("The criteria's text stays the contract, but an owner's decision or reading recorded in a note is "
                    "how this review reads them for this issue. A note's decision applies as recorded, under the "
                    "authorization the note carries. Its being pending the owner's later confirmation does not by "
                    "itself make a criterion unmet; the owner may still revise it. Name each such decision you "
                    "applied under Concerns.")
        note = "- [note-1, authorized by Owner (delegated to the operator)] Criterion 2:"
        self.assertIn(decision, prompts["review"])
        self.assertIn(note, prompts["review"])
        self.assertNotIn("they do not change the acceptance criteria", prompts["review"])
        for worker in ("implement", "repair"):
            with self.subTest(phase=worker):
                self.assertIn("Operator recovery notes (recorded with reason and authorizer; they do not change the "
                              "acceptance criteria):", prompts[worker])
                self.assertIn(note, prompts[worker])
                self.assertNotIn(decision, prompts[worker])

    def test_every_model_prompt_names_the_controllers_record(self):
        prompts = {}
        original = self.runner.run_session
        def session(prompt, directory, **kwargs):
            prompts[Path(directory).name.split("-")[0]] = prompt
            return original(prompt, directory, **kwargs)
        self.runner.run_session = session
        self.runner.config["checks"][0]["command"] = [sys.executable, "-c", "import sys; from pathlib import Path; "
                                                      "sys.exit(0 if Path('result.txt').read_text() == 'fixed' else 1)"]
        def fixing(prompt, directory, **kwargs):
            value = session(prompt, directory, **kwargs)
            if Path(directory).name.startswith("repair"):
                (self.repo / "result.txt").write_text("fixed")
            return value
        self.runner.run_session = fixing
        self.runner.execute(limit=1)
        self.assertEqual(sorted(prompts), ["implement", "repair", "review"])
        for phase, prompt in prompts.items():
            with self.subTest(phase=phase):
                self.assertIn("The controller keeps its own record of this run in `controller-manifest.json` at the "
                              "top of the issue's run directory. It writes that file when the batch pauses on the "
                              "issue and when the issue is done, so during a later phase the file may still name an "
                              "earlier commit; that is not a defect of the work. Never write or edit that file. A "
                              "worker keeps records of its own under other names in the run directory, and a reviewer "
                              "does not count the controller's file as the worker's.", prompt)
        # 2.7.0 said "rewrites it after every phase", which the engine does not do: the record is
        # written at a pause and at Done, and a review that follows a repair reads the earlier one.
        run = Path(self.runner.state["history"][0]["run_dir"])
        self.assertEqual(len(list(run.glob("controller-manifest*.json"))), 1)
        self.assertNotIn("after every phase", runner_module.CONTROLLER_RECORD)
        self.assertNotIn("run manifest", (RUNNER_ROOT / "prompts" / "generic.md").read_text())

    def test_a_run_directory_from_before_the_rename_is_read_by_its_old_name(self):
        old = self.root / "old-run"; old.mkdir()
        write_json(old / "manifest.json", {"starting_commit": "abc", "run_id": "old-run", "controller_state": "idle"})
        self.assertEqual(runner_module.read_manifest(old)["starting_commit"], "abc")
        write_json(old / "controller-manifest.json", {"starting_commit": "def"})
        self.assertEqual(runner_module.read_manifest(old)["starting_commit"], "def")

    def test_paused_work_has_patch_and_untracked_snapshot(self):
        (self.repo / "README.md").write_text("after\n")
        (self.repo / "new").write_text("new content\n")
        directory = self.root / "run"; directory.mkdir()
        self.runner.manifest({"issue_id": "DEV-1", "run_dir": str(directory), "starting_commit": "baseline", "session_id": "s"})
        data = json.loads((directory / "controller-manifest.json").read_text())
        snapshot = data["uncommitted_snapshot"]
        self.assertIn("+after", (directory / (snapshot + ".patch")).read_text())
        with tarfile.open(directory / (snapshot + ".tar.gz")) as archive:
            self.assertEqual(archive.extractfile("new").read(), b"new content\n")

    def test_stop_marker_prevents_dispatch(self):
        self.runner.snapshot = lambda: self.fail("No scheduling allowed after STOP")
        (self.runner.root / "STOP").touch()
        self.runner.execute()
        self.assertFalse(self.calls)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"; self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "symbolic-ref", "HEAD", "refs/heads/runner/test"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "initial"], check=True)
        self.home, self.batch = make_home(self.root, self.repo)
        self.args = ["--batch", str(self.batch), "--home", str(self.home)]

    def test_duplicate_controller_lock(self):
        with project_lock(self.root / "lock"):
            with self.assertRaises(RuntimeError):
                with project_lock(self.root / "lock"):
                    pass

    def test_validation_fingerprint_survives_commit_but_detects_edits(self):
        path = self.repo / "file.txt"
        path.write_text("validated")
        before = fingerprint(self.repo)
        subprocess.run(["git", "-C", str(self.repo), "add", "file.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "test"], check=True)
        self.assertEqual(before, fingerprint(self.repo))
        path.write_text("not validated")
        self.assertNotEqual(before, fingerprint(self.repo))

    def test_validate_config_is_offline_and_reports_runner_identity(self):
        with patch.object(LinearClient, "call", side_effect=AssertionError("no Linear access")), \
                patch("sys.stdout") as stdout:
            main(["validate-config", *self.args])
        report = json.loads("".join(call.args[0] for call in stdout.write.call_args_list))
        self.assertEqual(report["resolution_pending"], {"project": "Fixture project", "assignee": "me"})
        self.assertEqual(set(report["runner"]), {"release", "commit", "dirty"})
        self.assertFalse((self.root / "state").exists())

    def test_run_resolves_names_pins_config_and_guards_changes(self):
        def resolved(name, **args):
            return {"list_projects": {"projects": [{"id": "p", "name": "Fixture project"}]},
                    "get_user": {"id": "owner"}}[name]
        with patch.object(LinearClient, "call", side_effect=resolved) as call, patch.object(Runner, "execute") as execute:
            main(["run", *self.args])
        execute.assert_called_once()
        self.assertEqual([c.args[0] for c in call.call_args_list], ["list_projects", "get_user"])
        pinned_path = self.root / "state" / "fixture" / "resolved-config.json"
        pinned = json.loads(pinned_path.read_text())
        self.assertEqual(pinned["resolution"]["ids"], {"project_id": "p", "assignee_id": "owner"})
        before = pinned_path.read_bytes()
        write_json(pinned_path.parent / "state.json", {"phase": "idle", "history": []})  # the run began: the pin binds
        (self.home / "guidance.md").write_text("Changed scope")
        with patch.object(LinearClient, "call", side_effect=AssertionError("no Linear access")), \
                patch.object(Runner, "execute") as execute, patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                main(["run", *self.args])
            execute.assert_not_called()
        self.assertEqual(pinned_path.read_bytes(), before)

    def test_a_batch_that_was_only_dry_run_adopts_an_edited_guidance_file_by_another_dry_run(self):
        # W-378: no step needs a file of the state directory to be edited or removed by hand.
        linear = FakeLinear()
        state = self.root / "state" / "fixture"
        def dry_run():
            printed = io.StringIO()
            with patch.object(cli_module, "LinearClient", return_value=linear), \
                    contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
                main(["dry-run", *self.args])
            return printed.getvalue(), json.loads((state / "resolved-config.json").read_text())["config_sha256"]
        first, pinned = dry_run()
        self.assertNotIn("has not run yet", first)
        self.assertFalse((state / "state.json").exists())
        files = sorted(p.name for p in state.iterdir())
        (self.home / "guidance.md").write_text("Implement a tiny fixture only, and one corrected sentence.")
        second, adopted = dry_run()
        self.assertIn("This batch has not run yet, so the configuration pinned at", second)
        self.assertNotEqual(adopted, pinned)
        self.assertEqual(adopted, config_fingerprint(pin_resolution(load_config(self.batch, self.home), linear)[0]))
        self.assertIn("DEV-1", second)  # it selects the first issue, as the first dry-run did
        self.assertIn("DEV-1", first)
        self.assertEqual(sorted(p.name for p in state.iterdir()), files)
        self.assertFalse((state / "state.json").exists())
        third, again = dry_run()  # nothing changed: the pin stays, with no word
        self.assertEqual((again, "has not run yet" in third), (adopted, False))

    def test_a_pinned_batch_keeps_its_pin_when_its_reason_is_edited_and_status_shows_the_edit(self):
        # W-443: the four keys are a record for people, so correcting one needs no `recover repin-config`.
        held = json.loads(self.batch.read_text())
        lineage = {"purpose": "Repair the two defects.", "follows": "fixture-first",
                   "reason": "The review of the first batch found them.", "from_issues": ["DEV-7"]}
        self.batch.write_text(json.dumps(dict(held, **lineage)))
        linear = FakeLinear()
        config, _ = pin_resolution(load_config(self.batch, self.home), linear)
        write_resolved(config)
        runner = Runner(config, linear); runner.verify_config(); runner.save()  # the batch has state: the pin binds
        pinned_path = self.root / "state" / "fixture" / "resolved-config.json"
        pinned = pinned_path.read_bytes()

        def dry_run():
            printed, status = io.StringIO(), 0
            with patch.object(cli_module, "LinearClient", return_value=linear), \
                    contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
                try:
                    main(["dry-run", *self.args])
                except SystemExit as stop:
                    status = stop.code
            return printed.getvalue(), status
        edited = dict(lineage, reason="The review of the first batch found them, and the owner asked for both.")
        self.batch.write_text(json.dumps(dict(held, **edited)))
        self.assertEqual(config_fingerprint(pin_resolution(load_config(self.batch, self.home), linear)[0]),
                         config_fingerprint(config))
        printed, status = dry_run()
        self.assertEqual(status, 0)
        self.assertIn("Dry run: selected=DEV-1; ready", printed)
        self.assertNotIn("repin-config", printed)
        self.assertEqual(pinned_path.read_bytes(), pinned)  # no new pin either
        out = io.StringIO()
        with patch.object(LinearClient, "call", side_effect=AssertionError("no Linear access")), \
                contextlib.redirect_stdout(out):
            main(["status", *self.args, "--json"])
        self.assertEqual(json.loads(out.getvalue())["lineage"], edited)
        # A key the engine does read is still refused.
        self.batch.write_text(json.dumps(dict(held, **edited, supervision={"on_block": "continue_independent"})))
        refused, status = dry_run()
        self.assertEqual(status, 2)
        self.assertIn("recover repin-config", refused)

    def test_state_changed_config_is_refused_without_rewrite(self):
        linear = FakeLinear()
        config, _ = pin_resolution(load_config(self.batch, self.home), linear)
        runner = Runner(config, linear); runner.verify_config(); runner.save()
        Runner(config, linear).verify_config()
        changed = copy.deepcopy(config); changed["policy"]["phases"]["max_repairs"] = 1
        with self.assertRaisesRegex(RuntimeError, "Configuration/guidance changed"):
            Runner(changed, linear).verify_config()
        with self.assertRaisesRegex(RuntimeError, "different project"):
            Runner(dict(config, issues=["DEV-9"]), linear)

    def test_unfingerprinted_state_is_not_rewritten_or_reported(self):
        state = self.root / "state" / "fixture" / "state.json"
        write_json(state, {"phase": "queue_complete", "history": [{"issue_id": "DEV-1"}]})
        before = state.read_bytes()
        with patch.object(cli_module, "pin_resolution", side_effect=lambda config, linear: pin_resolution(config, FakeLinear())), \
                patch.object(Runner, "run_session") as codex, patch.object(Runner, "report_pause") as report, patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                main(["run", *self.args])
            codex.assert_not_called(); report.assert_not_called()
        self.assertEqual(state.read_bytes(), before)
        self.assertFalse((state.parent / "resolved-config.json").exists())

    def test_dry_run_failure_cannot_post_linear_updates(self):
        with patch.object(cli_module, "pin_resolution", side_effect=lambda config, linear: pin_resolution(config, FakeLinear())), \
                patch.object(Runner, "execute", side_effect=RuntimeError("offline")), patch.object(Runner, "report_pause") as report:
            with self.assertRaises(SystemExit):
                main(["dry-run", *self.args])
            report.assert_not_called()

    def test_stop_and_status_need_no_linear(self):
        with patch.object(LinearClient, "call", side_effect=AssertionError("no Linear access")), patch("sys.stdout"):
            main(["stop", *self.args])
            marker = self.root / "state" / "fixture" / "STOP"
            # W-303: the marker says where it came from; a second stop leaves it as it is.
            self.assertRegex(marker.read_text(), r"^Stop requested with `runner\.py stop` at 20\d\d-.*\.\n$")
            marker.write_text("Held by the owner.\n")
            main(["stop", *self.args])
            self.assertEqual(marker.read_text(), "Held by the owner.\n")
            main(["status", *self.args])
        self.assertEqual(marker.read_text(), "Held by the owner.\n")

    def test_retired_paths_are_unknown(self):
        # W-490: `launch --clear-stop` clears STOP with a record, and a paused issue continues
        # through a recorded recovery (`recover resume`) and a launch.
        for argv in (["clear-stop", *self.args], ["run", "--resume", *self.args]):
            with self.subTest(argv=argv[0]), patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
                main(argv)
            self.assertEqual(raised.exception.code, 2)


class PureFunctionTests(unittest.TestCase):
    """Pure functions and a report in a temporary directory: no repository, home or Runner (W-494)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_commit_body_keeps_substantive_commit_mentions_and_drops_stale_state(self):
        kept = ("The commit names the four goldens. Suggested commit message points: preserve the cache effect. "
                "The committed fixture documents the result. The report quotes Changes are uncommitted. "
                "The focused option check passes.")
        summary = ("The commit names the four goldens. Changes are uncommitted. "
                   "Suggested commit message points: preserve the cache effect. "
                   "The committed fixture documents the result. The report quotes Changes are uncommitted. "
                   "The focused option check passes; nothing was committed.")
        for review_fix in (False, True):
            with self.subTest(review_fix=review_fix):
                message = runner_module.commit_message(
                    {"issue_id": "W-817", "last_result": {"summary": summary}}, review_fix=review_fix)
                self.assertEqual(" ".join(message.split("\n\n")[1].split()), kept)
        for state in ("Changes are uncommitted.", "The worktree remains uncommitted!",
                      "Nothing has been committed.", "No commit was made.",
                      # W-823's summary ended this way, and 3.5.2 kept it in the commit body.
                      "Nothing is committed.", "Changes are not committed.", "No commit is made."):
            with self.subTest(state=state):
                message = runner_module.commit_message({"issue_id": "W-817", "last_result": {"summary": state}})
                self.assertEqual(message.split("\n\n"), ["feat(w-817): implement validated issue deliverables",
                                                        "Linear-Issue: W-817"])

    def test_w947_commit_body_drops_a_trailing_commit_state_phrase_and_keeps_the_sentence(self):
        # The openings of starfinder commits 7fa5278, b871074 and 68e4761 (batch s214-fix4..6).
        cases = [
            ("I've made the A1 and A2 changes, uncommitted on runner/s214-fix4-20261123 (base 770be92). "
             "The changed tests pass on the stand-in.",
             "I've made the A1 and A2 changes. The changed tests pass on the stand-in."),
            ("Implemented W-939 (option C), uncommitted in the worktree. `starfinder deconvolve wisdom` exits 2 "
             "for `--border-quality` other than 2 or any `--tile-size`, before deconwolf, the store or the lock.",
             "Implemented W-939 (option C). `starfinder deconvolve wisdom` exits 2 "
             "for `--border-quality` other than 2 or any `--tile-size`, before deconwolf, the store or the lock."),
            ("W-936 is implemented and left uncommitted. The `build-deconwolf` stage now sets "
             "`SOURCE_DATE_EPOCH` 1741767906.",
             "W-936 is implemented. The `build-deconwolf` stage now sets `SOURCE_DATE_EPOCH` 1741767906."),
        ]
        for summary, expected in cases:
            for review_fix in (False, True):
                with self.subTest(summary=summary[:30], review_fix=review_fix):
                    message = runner_module.commit_message(
                        {"issue_id": "W-947", "last_result": {"summary": summary}}, review_fix=review_fix)
                    self.assertNotIn("uncommitted", message)
                    self.assertEqual(" ".join(message.split("\n\n")[1].split()), expected)
                    self.assertTrue(message.endswith("Linear-Issue: W-947"))
        # Other senses of the words stay, in a sentence's middle or about something else.
        kept = ("The test checks that the fixture file is uncommitted. The repair, left uncommitted on top of "
                "456084d, adds the regression. A commit message is not committed text.")
        message = runner_module.commit_message({"issue_id": "W-947", "last_result": {"summary": kept}})
        self.assertEqual(" ".join(message.split("\n\n")[1].split()), kept)

    def test_w947_commit_body_keeps_paragraphs_and_bullets_on_their_own_lines(self):
        # 7fa5278's summary, shortened; its phase result keeps the line breaks.
        summary = (
            "The DW5 tests skip here because this host has no `dw`; the coordinating session runs them in the "
            "image after the merge.\n\n"
            "What changed:\n"
            "- **The command (A1).** `starfinder deconvolve wisdom` now takes `--psf FILE` instead of "
            "`--psf-shape` (no compatibility shim). It plans with that PSF file, and the key's `psf_shape_zyx` "
            "is the file's shape.\n"
            "- **The check in the command (A2).** A single parser, `reported_shapes`, reads the `image: [..], "
            "psf: [..], job: [..]` line from deconwolf's stdout and turns X, Y, Z into Z, Y, X.\n"
            "  A continuation line of the second bullet, left uncommitted on the branch.\n")
        for review_fix in (False, True):
            with self.subTest(review_fix=review_fix):
                message = runner_module.commit_message(
                    {"issue_id": "W-947", "last_result": {"summary": summary}}, review_fix=review_fix)
                self.assertTrue(all(len(line) <= 72 for line in message.splitlines()))
                title, body, trailer = message.split("\n\n", 2)[0], message.split("\n\n", 1)[1].rsplit("\n\n", 1)[0], \
                    message.rsplit("\n\n", 1)[1]
                self.assertEqual(trailer, "Linear-Issue: W-947")
                paragraphs = body.split("\n\n")
                self.assertEqual(len(paragraphs), 2)
                self.assertTrue(paragraphs[0].startswith("The DW5 tests skip here"))
                lines = paragraphs[1].splitlines()
                self.assertEqual(lines[0], "What changed:")
                self.assertEqual([line[:2] for line in lines if line.startswith("- ")], ["- ", "- "])
                self.assertTrue(lines[1].startswith("- **The command (A1).** "))
                second = next(i for i, line in enumerate(lines) if line.startswith("- **The check in"))
                self.assertGreater(second, 1)
                self.assertTrue(all(line.startswith("  ") for line in lines[2:second]))
                self.assertNotIn("uncommitted", message)
                self.assertEqual(" ".join(body.split()), " ".join(
                    summary.replace(", left uncommitted on the branch", "").split()))
        # An unbreakable token longer than 72 characters stays whole on its line.
        token = "x" * 90
        message = runner_module.commit_message({"issue_id": "W-947", "last_result": {"summary": f"- See {token} now"}})
        self.assertIn(f"- See\n  {token}\n  now", message)

    def test_commit_body_has_no_600_character_cut_even_with_one_long_sentence(self):
        for summary in ("Verified the output. " * 60,
                        "Validated " + "the report output and its cache effect " * 30 + "successfully."):
            for review_fix in (False, True):
                with self.subTest(single_sentence=summary.startswith("Validated"), review_fix=review_fix):
                    self.assertGreater(len(summary.strip()), 600)
                    message = runner_module.commit_message(
                        {"issue_id": "W-817", "last_result": {"summary": summary}}, review_fix=review_fix)
                    self.assertEqual(" ".join(message.split("\n\n")[1].split()), summary.strip())
                    self.assertTrue(all(len(line) <= 72 for line in message.splitlines()))
                    self.assertTrue(message.endswith("Linear-Issue: W-817"))

    def test_w807_repair_summary_keeps_both_requested_commit_message_points(self):
        # The saved W-807 repair phase-result summary, whose filter and cut prompted W-817.
        summary = (
            "The repair, left uncommitted on top of 456084d, adds the regression the review asked for. "
            "In `test_the_report_task_reads_what_the_fov_segment_and_assign_tasks_wrote` the tasks themselves "
            "write the records on tiny_sample, with no hand-written record. The hand-written-records test "
            "is kept and its docstring corrected. Only test/test_workflow_report_tasks.py changed. "
            "Suggested repair commit message points: (1) The cut-off sentence of 456084d, "
            "\"I did not run the controller's …\", meant that I did not run the controller's full checks "
            "(pytest-quick, pytest-fast-tier, pytest-extended, pytest-nextflow) or the a19-parity check, "
            "which does not apply because no assignment or segmentation code changed, and ran only focused tests. "
            "(2) The four plan goldens test_workflow_plan/after-fusion.json, molecules-only.json, per-fov.json "
            "and supplied-xml.json changed only in the `blocks` list of the report task, which now includes "
            "`assignment`. The effect is that every report task gets a new cache token, so an engine that "
            "compares it reruns each existing report task once. The ruling accepting that edit stands.")
        self.assertGreater(len(summary), 600)
        message = runner_module.commit_message({"issue_id": "W-807", "last_result": {"summary": summary}},
                                               review_fix=True)
        self.assertEqual(" ".join(message.split("\n\n")[1].split()), summary)

    def test_delivery_integrity_accepts_only_evidenced_empty_outcomes(self):
        from linear_runner.engine.delivery import check_outcome, check_passed
        self.assertEqual([check_outcome(0), check_outcome(5), check_outcome(5, True), check_outcome(1, True)],
                         ["passed", "failed", "empty", "failed"])
        self.assertTrue(check_passed({"exit_code": 0}))  # records written before the status field
        self.assertTrue(check_passed({"exit_code": 5, "status": "empty", "allow_empty": True}))
        self.assertFalse(check_passed({"exit_code": 5, "status": "empty", "allow_empty": False}))
        self.assertFalse(check_passed({"exit_code": 5, "status": "failed", "allow_empty": True}))
        self.assertFalse(check_passed({"exit_code": 1, "status": "empty", "allow_empty": True}))

    def test_usage_deduplicates_resumed_counters(self):
        records = [{"session_id": s, "execution_evidence": {"usage_events": [{"usage": {"input_tokens": i, "cached_input_tokens": c}}]}}
                   for s, i, c in [("a", 100, 80), ("a", 160, 130), ("b", 50, 30)]]
        self.assertEqual(usage_totals(records)["totals"]["input_tokens"], 210)
        self.assertEqual(usage_totals(records)["totals"]["cached_input_tokens"], 160)

    def test_missing_telemetry_is_unknown_not_zero(self):
        totals = usage_totals([{"session_id": "missing", "execution_evidence": {}}])
        self.assertIsNone(totals["totals"]["input_tokens"])
        self.assertEqual(totals["covered"], 0)

    def test_budget_figures_judge_uncached_input_when_it_is_known(self):
        from linear_runner.engine.runner import budget_figures
        usage = {"input_tokens": 6_250_000, "cached_input_tokens": 6_210_000, "output_tokens": 20_000}
        self.assertEqual(budget_figures(usage), dict(usage, input_tokens=40_000))
        self.assertEqual(usage["input_tokens"], 6_250_000)  # the usage itself is unchanged
        for missing in ({"cached_input_tokens": None}, {"input_tokens": None}):
            self.assertEqual(budget_figures(dict(usage, **missing))["input_tokens"],
                             dict(usage, **missing)["input_tokens"])

    def test_report_snapshots_escape_content_and_preserve_versions(self):
        from linear_runner.reporting.report import render_report
        session = {"session_id": "s1", "execution_evidence": {"usage_events": [{"usage": {
            "input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 300, "reasoning_output_tokens": 100}}]}}
        summary = {"outcome": "blocked", "history": [], "scope": "fixture", "error": "<script>alert(1)</script>",
                   "usage": usage_totals([session])}
        path = self.root / "report.html"
        first = render_report(path, summary, [])
        summary["outcome"] = "complete"
        second = render_report(path, summary, [])
        self.assertNotEqual(first["report"], second["report"])
        self.assertTrue(Path(first["report"]).exists())
        html = path.read_text()
        self.assertNotIn("<script>", html)
        self.assertNotIn(second["evidence_sha256"], html.split("Reproducibility appendix")[0])
        self.assertIn("<tr><td>Runner sessions</td><td>1,200</td><td>800</td><td>300</td></tr>", html)

    def test_execution_evidence_uses_only_cli_metadata(self):
        events = [
            {"type": "thread.started", "model": "reported-model"},
            {"type": "item.completed", "item": {"type": "agent_message", "model": "fake", "text": "I used model fake"}},
            {"type": "item.completed", "item": {"type": "mcp_tool_call", "status": "completed", "result": {"isError": True}}},
            {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 1}},
            {"type": "item.completed", "item": {"type": "mcp_tool_call", "status": "completed"}},
            {"type": "turn.failed"},
        ]
        evidence = execution_evidence(events)
        self.assertEqual(evidence["observed_models"], [{"event_index": 0, "event_type": "thread.started", "model": "reported-model"}])
        self.assertEqual(evidence["completed_tool_calls"], 3)
        self.assertEqual(evidence["failed_tool_calls"], 2)
        self.assertEqual(evidence["error_events"], 1)
        self.assertIsNone(evidence["usage_events"])
        self.assertIsNone(evidence["billed_cost"])


if __name__ == "__main__":
    unittest.main()
