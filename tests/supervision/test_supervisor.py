"""Launch, generic supervisor, recovery commands, decision rules and delivery integrity.

Real Git, checks and state files; fake Codex, Linear and launcher boundaries. No network,
no systemd-run and no live batch.
"""
import contextlib
import copy
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from linear_runner.config import ConfigError, load_config, pin_resolution, write_resolved
from tests.fixtures import CHECKOUT, TEST_REGISTRY, FakeLinear, fake_codex, fake_codex_calls, make_home, make_repo
from linear_runner.supervision.launcher import ForegroundBackend, LaunchError, SystemdUserBackend, launch, preflight
from linear_runner.supervision import launcher as launcher_module
from linear_runner.supervision import recovery
from linear_runner.supervision import wait as wait_module
from linear_runner.supervision.recovery import RecoveryError, verify_log
from linear_runner.supervision.rules import RuleError, evaluate, parse_rules
from linear_runner import cli as cli_module
from linear_runner.engine import runner as runner_module
from linear_runner.reporting import board as board_module
from linear_runner.cli import main
from linear_runner.engine.runner import Runner, git, project_lock, review_criteria, write_json
from linear_runner.supervision.supervisor import SupervisorRefused, supervise

RULES = "# defer this issue instead of stopping everything\ndefer issue when worker blocked 2 times on the same criterion"


def rule_block(text=RULES):
    return "\n\n```linear-runner-rules\n" + text + "\n```\n"


class Harness(unittest.TestCase):
    """Three-issue batch on a real Git worktree with fake Codex and Linear."""
    BATCH = {}
    SITE = {}
    PROJECT = {}
    REGISTRY = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.repo = self.root / "repo"; self.repo.mkdir()
        make_repo(self.repo)
        batch = dict({"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3"}, **self.BATCH)
        self.home, self.batch = make_home(self.root, self.repo, batch=batch, site=self.SITE or None,
                                          project=self.PROJECT or None, registry=self.REGISTRY)
        self.linear = FakeLinear()
        self.linear.add_issue("DEV-2"); self.linear.add_issue("DEV-3")
        self.calls, self.prompts, self.hooks, self.resumed = [], [], {}, []

    def codex(self, prompt, directory, **kwargs):
        directory = Path(directory)
        phase, issue = directory.name.split("-")[0], directory.parent.parent.name
        self.calls.append((issue, phase)); self.prompts.append(prompt); self.resumed.append(kwargs.get("resume"))
        directory.mkdir(parents=True)
        if phase in ("implement", "repair"):
            (self.repo / "result.txt").write_text("ready")
            (self.repo / f"{issue}.txt").write_text(f"{issue} attempt {len(self.calls)}")
        session = kwargs.get("resume") or f"{issue}-{phase}-{len(self.calls)}"
        write_json(directory / "session.json", {"session_id": session, "requested_model": kwargs["model"],
                   "requested_reasoning_effort": kwargs["effort"], "exit_code": 0,
                   "execution_evidence": {"usage_events": [{"usage": {"input_tokens": 100, "output_tokens": 5}}]}})
        criteria = review_criteria(self.linear.issue(issue))
        result = {"issue_id": issue, "status": "ready", "commit": git(self.repo, "rev-parse", "HEAD"), "summary": "Ready",
                  "acceptance": [{"criterion": c, "satisfied": True, "evidence": "fixture evidence"} for c in criteria],
                  "limitations": []}
        hook = self.hooks.get((issue, phase))
        if hook:
            hook(result)
        return result, [], session

    def blocked(self, times=None):
        """Hook: the model reports every criterion unsatisfied (``times`` attempts, or always)."""
        state = {"left": times}
        def hook(result):
            if state["left"] is None or state["left"] > 0:
                result["status"] = "blocked"
                for entry in result["acceptance"]:
                    entry.update(satisfied=False, evidence="not yet")
                if state["left"] is not None:
                    state["left"] -= 1
        return hook

    def systemd_fake(self, unit_state="active", start_supervisor=True):
        """A systemd user backend whose units start (or report ``unit_state``) and whose
        supervisor reports running; returns it and the argv list it records."""
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            if argv[0] == "systemd-run":
                if start_supervisor and "supervise" in argv:
                    launch_id = argv[argv.index("--launch-id") + 1]
                    write_json(self.state_dir / "supervisor.json", {"launch_id": launch_id, "pid": 4242, "status": "running"})
                return subprocess.CompletedProcess(argv, 0, "", "Running as unit: fixture.service\n")
            return subprocess.CompletedProcess(argv, 0, f"MainPID=4242\nActiveState={unit_state}\nSubState=running\n"
                                                        "ExecMainStatus=0\nResult=success\n", "")
        clock = iter(range(0, 100))
        return SystemdUserBackend(run=run, sleep=lambda s: None, clock=lambda: next(clock)), calls

    def make_runner(self):
        config, fresh = pin_resolution(load_config(self.batch, self.home), self.linear)
        if fresh:
            write_resolved(config)
        runner = Runner(config, self.linear)
        runner.run_session = self.codex
        return runner

    def launch(self, **kwargs):
        runner = self.make_runner()
        def run(spec):
            return supervise(runner.config, self.linear, launch_id=spec["launch_id"], stop_after=spec["stop_after"],
                             scope=spec["scope"], runner=self.make_runner())
        self.output = []
        return launch(runner.config, self.linear, backend=ForegroundBackend(run), runner=runner,
                      out=self.output.append, **kwargs)

    def recover(self, kind, **kwargs):
        runner = self.make_runner()
        kwargs.setdefault("reason", "fixture reason")
        kwargs.setdefault("authorized_by", "Owner")
        with project_lock(runner.root / "controller.lock"):
            return getattr(recovery, f"recover_{kind}")(runner, **kwargs)

    @property
    def state_dir(self):
        return self.root / "state" / "fixture"

    def state(self):
        return json.loads((self.state_dir / "state.json").read_text())

    def done(self):
        return [h["issue_id"] for h in self.state()["history"]]


class LaunchAndSupervisorTests(Harness):
    def test_launch_runs_queue_with_lifecycle_readbacks_and_reports(self):
        entry = self.launch()
        self.assertEqual(entry["started"], {"pid": os.getpid(), "exit_code": 0, "outcome": "complete"})
        self.assertEqual([c for c in self.calls], [(i, p) for i in ("DEV-1", "DEV-2", "DEV-3") for p in ("implement", "review")])
        state = self.state()
        self.assertEqual(state["phase"], "queue_complete")
        for issue in ("DEV-1", "DEV-2", "DEV-3"):
            record = json.loads((self.state_dir / "lifecycle" / issue / "readback.json").read_text())
            run = Path(record["run_dir"])
            self.assertEqual(record["live"]["statusType"], "completed")
            self.assertEqual(record["files_sha256"]["final-result.json"],
                             runner_module.hashlib.sha256((run / "final-result.json").read_bytes()).hexdigest())
            self.assertTrue(state["lifecycle"][issue]["synced_at"])
            # One NEW plain-language comment per lifecycle event on the owning issue.
            expected = ["claim", "ready", "validation", "review", "done", "run-summary"]
            self.assertEqual(self.linear.kinds(issue), expected + (["batch-finished"] if issue == "DEV-3" else []))
        self.assertTrue(self.linear.last("DEV-3", "batch-finished").startswith(
            "Batch fixture finished: all 3 issues are Done, so no action is needed."))
        self.assertTrue((self.state_dir / "STOP").exists())  # durable hold on exit
        status = json.loads((self.state_dir / "supervisor.json").read_text())
        self.assertEqual((status["launch_id"], status["status"], status["outcome"]), (entry["launch_id"], "exited", "complete"))
        self.assertTrue((self.state_dir / "launches" / f"{entry['launch_id']}.json").is_file())
        launch_record = json.loads((self.state_dir / "launches" / f"{entry['launch_id']}.json").read_text())
        self.assertIsNone(launch_record["watchdog_timer"])  # the foreground backend starts no timer
        self.assertTrue(json.loads((self.state_dir / "preflight.json").read_text())["passed"])
        summary = json.loads(self.output[0])
        self.assertEqual(summary["state_dir"], str(self.state_dir))
        self.assertEqual(summary["pid"], os.getpid())

    def test_planned_checkpoint_and_continuation(self):
        entry = self.launch(stop_after=["DEV-1"])
        self.assertEqual(entry["started"]["outcome"], "checkpoint")
        self.assertEqual(self.done(), ["DEV-1"])
        self.assertIn("Planned checkpoint after DEV-1", (self.state_dir / "STOP").read_text())
        self.assertEqual(self.linear.others["DEV-2"]["statusType"], "unstarted")
        with self.assertRaisesRegex(LaunchError, "STOP marker present"):
            self.launch()  # a bare continuation (no pending recovery) needs --clear-stop
        # Continuation after the checkpoint: one command, a new CLI checkpoint after DEV-2.
        entry = self.launch(stop_after=["DEV-2"], clear_stop=True)
        self.assertEqual((entry["started"]["outcome"], self.done()), ("checkpoint", ["DEV-1", "DEV-2"]))
        cleared = json.loads((self.state_dir / "launches" / f"{entry['launch_id']}.json").read_text())["cleared_stop"]
        self.assertEqual((cleared["text"].split(" (")[0], cleared["by"]), ("Planned checkpoint after DEV-1", "--clear-stop"))
        entry = self.launch(clear_stop=True)
        self.assertEqual((entry["started"]["outcome"], self.done()), ("complete", ["DEV-1", "DEV-2", "DEV-3"]))
        self.assertEqual([c["issue"] for c in self.state()["checkpoints_reached"]], ["DEV-1", "DEV-2"])
        self.assertEqual(self.calls.count(("DEV-1", "implement")), 1)

    def test_batch_planned_checkpoint_field(self):
        home, batch = make_home(self.root, self.repo, batch={"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3",
                                                              "supervision": {"stop_after": ["DEV-2"]}})
        self.batch = batch
        self.assertEqual(self.launch()["started"]["outcome"], "checkpoint")
        self.assertEqual(self.done(), ["DEV-1", "DEV-2"])

    def test_preflight_records_reuse_and_rerun_reasons(self):
        self.launch(stop_after=["DEV-1"])
        first = json.loads((self.state_dir / "preflight.json").read_text())
        self.assertEqual({n: s["reason"] for n, s in first["steps"].items()},
                         {"config": "no previous preflight result", "worktree": "no previous preflight result",
                          "model_catalog": "no previous preflight result", "linear": "live state: always re-read",
                          "linear_credential": "live state: always re-read",
                          "backend_start.codex": "no previous preflight result"})
        self.launch(stop_after=["DEV-2"], clear_stop=True)
        second = json.loads((self.state_dir / "preflight.json").read_text())["steps"]
        self.assertTrue(second["config"]["reused"]); self.assertTrue(second["model_catalog"]["reused"])
        self.assertTrue(second["backend_start.codex"]["reused"])
        self.assertEqual(second["config"]["reused_from"], first["launch_id"])
        self.assertEqual(second["worktree"]["reason"], "changed: source")
        self.assertFalse(second["linear"]["reused"])
        catalog = self.root / "models.json"
        offered = json.loads(catalog.read_text())
        offered["models"].append({"slug": "nova", "supported_reasoning_levels": [{"effort": "high"}]})
        catalog.write_text(json.dumps(offered))
        self.launch(stop_after=["DEV-3"], clear_stop=True)
        third = json.loads((self.state_dir / "preflight.json").read_text())["steps"]
        self.assertEqual(third["model_catalog"]["reason"], "changed: model_catalog")
        self.assertTrue(third["config"]["reused"])

    def test_invalid_state_or_marker_is_refused_before_any_linear_write(self):
        (self.state_dir).mkdir(parents=True)
        (self.state_dir / "STOP").write_text("held")
        with self.assertRaisesRegex(LaunchError, "STOP"):
            self.launch(clear_stop=False)
        self.assertFalse(self.calls); self.assertFalse(self.linear.posts); self.assertFalse(self.linear.writes)
        # A supervisor cannot run without the launch preflight bound to its launch ID.
        runner = self.make_runner()
        (self.state_dir / "STOP").unlink()
        with self.assertRaisesRegex(SupervisorRefused, "No launch preflight"):
            supervise(runner.config, self.linear, launch_id="L-unknown", runner=runner)
        self.assertFalse((self.state_dir / "STOP").exists())

    def test_supervisor_refuses_changed_source_after_preflight(self):
        runner = self.make_runner()
        record = preflight(runner.config, runner, launch_id="L-fixture")
        self.assertTrue(record["passed"])
        (self.repo / "README.md").write_text("changed"); git(self.repo, "commit", "-qam", "outside")
        with self.assertRaisesRegex(SupervisorRefused, "Source revision changed|branch moved"):
            supervise(runner.config, self.linear, launch_id="L-fixture", runner=self.make_runner())

    def test_gate_failure_is_batch_level_and_pauses(self):
        home, batch = make_home(self.root, self.repo, batch={"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3",
                                                              "required_done": ["READY-1"]})
        self.batch = batch
        self.linear.others["READY-1"] = {"id": "READY-1", "statusType": "started"}
        with self.assertRaisesRegex(LaunchError, "READY-1 is not Done"):
            self.launch()
        self.assertFalse(self.calls)


class SupervisorExitTests(Harness):
    def supervise_cli(self):
        """Run ``runner.py supervise`` for a passed preflight; return its exit code (0 on return)."""
        runner = self.make_runner()
        preflight(runner.config, runner, launch_id="L-exit")
        args = ["supervise", "--batch", str(self.batch), "--home", str(self.home), "--launch-id", "L-exit"]
        fake = self
        class Engine(Runner):
            def __init__(self, config, linear=None):
                super().__init__(config, fake.linear)
                self.run_session = fake.codex
        with patch("linear_runner.supervision.supervisor.Runner", Engine), patch.object(cli_module, "LinearClient", lambda *a, **k: self.linear), \
                patch.object(cli_module, "pin_resolution", side_effect=lambda c, l: pin_resolution(c, self.linear)), \
                patch("signal.signal"), patch("sys.stderr"):
            try:
                main(args)
            except SystemExit as raised:
                return raised.code
        return 0

    def test_orderly_pause_exits_zero_and_a_runner_defect_exits_nonzero(self):
        self.hooks[("DEV-1", "implement")] = self.blocked()
        self.assertEqual(self.supervise_cli(), 0)
        state = self.state()
        self.assertEqual((state["phase"], state["stops"][-1]["class"]), ("paused", "needs-decision"))
        self.assertTrue((self.state_dir / "STOP").exists())  # still held after an orderly pause
        self.assertEqual(json.loads((self.state_dir / "supervisor.json").read_text())["outcome"], "blocked")

    def test_runner_defect_is_recorded_and_still_exits_nonzero(self):
        def defect(result):
            raise KeyError("a runner bug")
        self.hooks[("DEV-1", "implement")] = defect
        self.assertEqual(self.supervise_cli(), 1)
        state = self.state()
        self.assertEqual((state["phase"], state["stops"][-1]["class"]), ("paused", "runner-defect"))
        status = json.loads((self.state_dir / "supervisor.json").read_text())
        self.assertEqual((status["status"], status["outcome"], status["classification"]),
                         ("exited", "blocked", "runner-defect"))
        self.assertEqual(self.linear.kinds("DEV-1"), ["claim", "blocked"])

    def test_completed_queue_exits_zero(self):
        self.assertEqual(self.supervise_cli(), 0)
        self.assertEqual(self.state()["phase"], "queue_complete")


class SystemdBackendTests(Harness):
    SITE = {"launcher": {"backend": "systemd-user", "python": "${python}", "cpu_list": "0",
                         "environment": {"PATH": "/usr/bin:/bin"}, "startup_timeout_seconds": 5}}

    def test_systemd_argv_inherits_credentials_by_name_and_confirms_startup(self):
        backend, calls = self.systemd_fake()
        runner = self.make_runner()
        with patch.dict(os.environ, {"TEST_LINEAR_TOKEN": "secret-token-value"}):
            entry = launch(runner.config, self.linear, backend=backend, runner=runner, out=lambda text: None,
                           stop_after=["DEV-1"])
        argv = next(c for c in calls if "supervise" in c)
        self.assertEqual(argv[:2], ["systemd-run", "--user"])
        unit = argv[2].split("=", 1)[1]
        self.assertTrue(unit.startswith("linear-runner-fixture-L-") and unit.endswith(".service"))
        for expected in ("--property=Restart=no", "--property=KillMode=control-group",
                         f"--property=StandardOutput=append:{self.state_dir / 'supervisor.log'}",
                         f"--property=WorkingDirectory={CHECKOUT}",
                         "--setenv=PATH=/usr/bin:/bin", "--setenv=TEST_LINEAR_TOKEN"):
            self.assertIn(expected, argv)
        self.assertTrue(any(a.startswith("--property=ExecStopPost=") and a.endswith(str(self.state_dir / "STOP")) for a in argv))
        command = argv[argv.index("-c") - 1:]
        self.assertTrue(command[0].endswith("taskset")); self.assertEqual(command[1:3], ["-c", "0"])
        self.assertEqual(command[3:6], [sys.executable, str(CHECKOUT / "runner.py"), "supervise"])
        self.assertTrue(Path(command[4]).is_file())  # ExecStart runs the checkout's runner.py entry point
        self.assertEqual(command[-2:], ["--stop-after", "DEV-1"])
        self.assertEqual(calls[2][:3], ["systemctl", "--user", "show"])
        self.assertEqual(entry["confirmation"]["supervisor"]["pid"], 4242)
        record = (self.state_dir / "launches" / f"{entry['launch_id']}.json").read_text()
        self.assertNotIn("secret-token-value", record)
        self.assertFalse(self.calls)  # nothing was dispatched by the launcher itself

    def test_launch_starts_a_watchdog_timer_first_and_records_it(self):
        backend, calls = self.systemd_fake()
        runner = self.make_runner()
        entry = launch(runner.config, self.linear, backend=backend, runner=runner, out=lambda text: None)
        timer_argv = calls[0]
        unit = f"linear-runner-fixture-{entry['launch_id']}-watchdog"
        self.assertEqual(timer_argv[:7], ["systemd-run", "--user", f"--unit={unit}", "--on-active=10min",
                                          "--on-unit-active=10min", "--timer-property=AccuracySec=30s",
                                          f"--property=WorkingDirectory={CHECKOUT}"])
        self.assertIn("--setenv=PATH=/usr/bin:/bin", timer_argv)
        command = timer_argv[timer_argv.index(sys.executable):]
        self.assertEqual(command, [sys.executable, str(CHECKOUT / "runner.py"), "watchdog",
                                   "--batch", "fixture", "--home", str(self.home), "--launch-id", entry["launch_id"],
                                   "--timer", unit + ".timer"])
        self.assertIn("supervise", calls[1])  # the supervisor starts only after the timer
        record = json.loads((self.state_dir / "launches" / f"{entry['launch_id']}.json").read_text())
        self.assertEqual((record["watchdog_timer"]["timer"], record["watchdog_timer"]["interval_minutes"]),
                         (unit + ".timer", 10))
        with patch("sys.stdout") as stdout:
            main(["status", "--batch", "fixture", "--home", str(self.home), "--json"])
        report = json.loads("".join(call.args[0] for call in stdout.write.call_args_list))
        self.assertEqual((report["watchdog"]["timer"], report["watchdog"]["stopped"]), (unit + ".timer", None))
        self.assertEqual(report["launch"]["watchdog_timer"]["unit"], unit)
        # A later launch stops the earlier timer and records it.
        write_json(self.state_dir / "supervisor.json", dict(json.loads((self.state_dir / "supervisor.json").read_text()),
                                                            status="exited", outcome="stopped"))
        second, calls2 = self.systemd_fake()
        entry2 = launch(runner.config, self.linear, backend=second, runner=self.make_runner(), out=lambda text: None)
        self.assertEqual(calls2[0], ["systemctl", "--user", "stop", unit + ".timer"])
        self.assertEqual(entry2["stopped_earlier_timers"], [unit + ".timer"])
        ledger = json.loads((self.state_dir / "watchdog.json").read_text())
        self.assertIn("superseded by launch", ledger["timers"][unit + ".timer"]["reason"])

    def test_failed_timer_start_starts_no_supervisor(self):
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "no user bus")
        runner = self.make_runner()
        with self.assertRaisesRegex(LaunchError, "Watchdog timer did not start"):
            launch(runner.config, self.linear, backend=SystemdUserBackend(run=run, sleep=lambda s: None),
                   runner=runner, out=lambda text: None)
        self.assertEqual(len(calls), 1)
        self.assertFalse(any("supervise" in c for c in calls))

    def test_supervisor_refusal_after_startup_fails_the_launch(self):
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            if argv[0] == "systemd-run" and "supervise" in argv:
                launch_id = argv[argv.index("--launch-id") + 1]
                write_json(self.state_dir / "supervisor.json", {"launch_id": launch_id, "pid": 4242, "status": "refused",
                                                                "error": "STOP marker present"})
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 0, "ActiveState=inactive\n", "")
        runner = self.make_runner()
        with self.assertRaisesRegex(LaunchError, "refused to start: STOP marker present"):
            launch(runner.config, self.linear, backend=SystemdUserBackend(run=run, sleep=lambda s: None),
                   runner=runner, out=lambda text: None)

    def test_failed_unit_is_reported_and_holds_the_batch(self):
        backend, calls = self.systemd_fake(unit_state="failed", start_supervisor=False)
        runner = self.make_runner()
        with self.assertRaisesRegex(LaunchError, "stopped before the supervisor started"):
            launch(runner.config, self.linear, backend=backend, runner=runner, out=lambda text: None)
        self.assertIn("failed", (self.state_dir / "STOP").read_text())
        record = json.loads(next((self.state_dir / "launches").glob("*.json")).read_text())
        self.assertIn("stopped before", record["error"])
        timer = record["watchdog_timer"]["timer"]  # a failed launch stops its timer at once
        self.assertIn(["systemctl", "--user", "stop", timer], calls)
        self.assertIn("launch failed", json.loads((self.state_dir / "watchdog.json").read_text())["timers"][timer]["reason"])


class RecoveryScenarioTests(Harness):  # on_block defaults to stop

    def test_review_only_recovery_with_redelivery(self):
        self.hooks[("DEV-1", "review")] = self.blocked(times=1)
        entry = self.launch()
        # A recorded pause is an orderly outcome: the supervisor exits 0.
        self.assertEqual((entry["started"]["exit_code"], entry["started"]["outcome"]), (0, "blocked"))
        state = self.state()
        self.assertEqual((state["phase"], state["active"]["step"]), ("paused", "review"))
        status = json.loads((self.state_dir / "supervisor.json").read_text())
        self.assertEqual((status["status"], status["outcome"], status["classification"], status["stop"]),
                         ("exited", "blocked", "needs-decision", state["stops"][-1]["id"]))
        self.assertEqual(state["blocks"]["DEV-1"][0]["event"], "review_blocked")
        with self.assertRaisesRegex(LaunchError, "STOP marker present"):
            self.launch()
        with self.assertRaisesRegex(LaunchError, "paused"):
            self.launch(clear_stop=True)  # clearing STOP alone never resumes a paused batch
        record = self.recover("review", redeliver=True)
        self.assertEqual(record["then"], "continue")
        self.assertEqual(record["details"]["prior_reviews"][0].split("-")[0], "review")
        entry = self.launch()  # no --clear-stop: the recovery was recorded against this marker
        self.assertEqual(entry["started"]["outcome"], "complete")
        self.assertEqual(self.calls[:3], [("DEV-1", "implement"), ("DEV-1", "review"), ("DEV-1", "review")])
        self.assertEqual(self.done(), ["DEV-1", "DEV-2", "DEV-3"])
        launch_record = json.loads((self.state_dir / "launches" / f"{entry['launch_id']}.json").read_text())
        self.assertEqual(launch_record["cleared_stop"]["by"], f"pending recovery {record['id']}")
        run = Path(self.state()["history"][0]["run_dir"])
        self.assertEqual(len(list(run.glob("delivery-superseded-*"))), 1)
        self.assertTrue((run / "delivery" / "context.json").is_file())
        consumed = self.state()["recoveries"][0]["consumed"]
        self.assertEqual(consumed["launch_id"], entry["launch_id"])
        events = [e["event"] for e in verify_log(self.state_dir)]
        self.assertEqual(events, ["recorded", "consumed"])

    def test_stop_written_after_the_recovery_still_needs_clear_stop(self):
        self.hooks[("DEV-1", "review")] = self.blocked(times=1)
        self.launch()
        self.recover("review", then="stop")
        (self.state_dir / "STOP").write_text("Operator hold written after the recovery.")
        with self.assertRaisesRegex(LaunchError, "changed after recovery R-"):
            self.launch()
        entry = self.launch(clear_stop=True)
        self.assertEqual((entry["started"]["outcome"], self.done()), ("checkpoint", ["DEV-1"]))  # --then stop

    def test_review_recovery_repins_an_authorized_criterion_clarification(self):
        self.hooks[("DEV-1", "review")] = self.blocked(times=1)
        self.launch()
        self.linear.data["description"] = "- [ ] Produce validated output (lifecycle evidence is checked after review)"
        self.recover("review")
        with self.assertRaisesRegex(LaunchError, "changed since intake"):
            self.launch()
        with self.assertRaisesRegex(RecoveryError, "--authorized-by"):
            self.recover("cancel", authorized_by="")
        self.recover("cancel", reason="recorded without the clarified criterion")
        self.assertEqual(self.state()["recoveries"][0]["cancelled"]["reason"], "recorded without the clarified criterion")
        record = self.recover("review", repin=True)
        self.assertEqual(record["details"]["contract"]["new_criteria"],
                         ["Produce validated output (lifecycle evidence is checked after review)"])
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        run = Path(self.state()["history"][0]["run_dir"])
        self.assertEqual(len(list(run.glob("intake-before-R-*.json"))), 1)
        self.assertTrue((self.state_dir / "lifecycle" / "DEV-1" / "readback.json").is_file())
        self.assertEqual(self.linear.data["description"], "- [x] Produce validated output (lifecycle evidence is checked after review)")
        self.assertEqual([e["event"] for e in verify_log(self.state_dir)], ["recorded", "cancelled", "recorded", "consumed"])

    def test_review_recovery_cannot_start_other_model_phases(self):
        runner = self.make_runner()
        runner.allowed_phases = {"review"}
        with self.assertRaisesRegex(RuntimeError, "does not authorize a implement"):
            runner.model_phase({"issue": self.linear.data}, "implement", "prompt")

    def test_soft_budget_reconciliation_with_recorded_allowance(self):
        registry = copy.deepcopy(TEST_REGISTRY)
        registry["phases"]["phases"]["implement"]["budget"]["input_tokens"] = 50
        self.home, self.batch = make_home(self.root, self.repo, registry=registry,
                                          batch={"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3"})
        self.launch()
        active = self.state()["active"]
        self.assertEqual(active["budget_exceeded"]["observed"]["input_tokens"], 100)
        with self.assertRaisesRegex(RecoveryError, "recover budget"):
            self.recover("resume")
        with self.assertRaisesRegex(RecoveryError, "for phase 'implement'"):
            self.recover("budget", phase="review", limits={"input_tokens": 500, "output_tokens": 50, "tool_calls": 10})
        with self.assertRaisesRegex(RecoveryError, "explicitly"):
            self.recover("budget", phase="implement", limits={"input_tokens": 500})
        record = self.recover("budget", phase="implement", then="stop",
                              limits={"input_tokens": 500, "output_tokens": 50, "tool_calls": 10})
        self.assertEqual(record["details"]["previous_limits"]["input_tokens"], 50)
        self.assertEqual(record["details"]["observed"]["input_tokens"], 100)
        active = self.state()["active"]
        self.assertNotIn("budget_exceeded", active)
        self.assertEqual(active["budget_reconciliations"][0]["checkpoint"]["observed"]["input_tokens"], 100)
        # The implement phase had returned ready; only the budget stopped it (split-20260925, W-198).
        kept = record["details"]["kept_ready_result"]
        self.assertEqual(active["held_result"]["path"], kept["path"])
        self.assertEqual(kept["sha256"], hashlib.sha256(Path(kept["path"]).read_bytes()).hexdigest())
        def no_model_call(result):
            raise AssertionError("the kept implement result must not run the phase again")
        self.hooks[("DEV-1", "implement")] = no_model_call
        self.assertEqual(self.launch()["started"]["outcome"], "checkpoint")
        self.assertIn("only the budget stopped it, so its result is kept", self.linear.last("DEV-1", "recovery"))
        self.assertEqual(self.calls, [("DEV-1", "implement"), ("DEV-1", "review")])
        run = Path(self.state()["history"][0]["run_dir"])
        self.assertEqual(len(list(run.glob("implement-*/session.json"))), 1)
        self.assertEqual(json.loads((run / "final-result.json").read_text())["status"], "ready")

    def test_a_blocked_phase_over_its_budget_runs_again_after_the_allowance(self):
        registry = copy.deepcopy(TEST_REGISTRY)
        registry["phases"]["phases"]["implement"]["budget"]["input_tokens"] = 50
        self.home, self.batch = make_home(self.root, self.repo, registry=registry,
                                          batch={"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3"})
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        self.assertNotIn("ready_result", self.state()["active"]["budget_exceeded"])
        record = self.recover("budget", phase="implement", then="stop",
                              limits={"input_tokens": 500, "output_tokens": 50, "tool_calls": 10})
        self.assertNotIn("kept_ready_result", record["details"])
        self.assertEqual(self.launch()["started"]["outcome"], "checkpoint")
        self.assertEqual(self.calls, [("DEV-1", "implement"), ("DEV-1", "implement"), ("DEV-1", "review")])
        self.assertEqual(self.resumed[1], "DEV-1-implement-1")  # same session, usage not reset

    def test_publish_only_recovery_runs_no_model(self):
        original = self.linear.call
        def interrupted(name, **args):
            if args.get("state") == "Done":
                raise RuntimeError("interrupted write")
            return original(name, **args)
        self.linear.call = interrupted
        self.launch()
        self.assertEqual(self.state()["active"]["step"], "publish")
        self.linear.call = original
        path = self.state_dir / "state.json"
        saved = path.read_text()
        tampered = json.loads(saved)
        tampered["active"]["accepted_result"]["acceptance"][0]["evidence"] = " "
        path.write_text(json.dumps(tampered))
        with self.assertRaisesRegex(RecoveryError, "does not validate"):
            self.recover("publish")
        path.write_text(saved)
        self.recover("publish", then="stop")
        before = list(self.calls)
        entry = self.launch()
        self.assertEqual((entry["started"]["outcome"], self.calls), ("checkpoint", before))
        self.assertEqual(self.linear.data["statusType"], "completed")
        self.assertTrue((self.state_dir / "lifecycle" / "DEV-1" / "readback.json").is_file())

    def pause_at_publish(self):
        """Run DEV-1 to acceptance, then fail the Done write: the batch pauses at publish."""
        original = self.linear.call
        def interrupted(name, **args):
            if args.get("state") == "Done":
                raise RuntimeError("interrupted write")
            return original(name, **args)
        self.linear.call = interrupted
        self.launch()
        self.linear.call = original
        self.assertEqual(self.state()["active"]["step"], "publish")

    def test_paused_batch_with_a_new_related_link_publishes_without_a_new_batch(self):
        # The canary shape: Linear added a related link while the batch was paused at publication.
        self.linear.data["relations"] = {"blocks": [], "blockedBy": [], "duplicateOf": None,
                                         "relatedTo": [{"id": "DEV-3", "title": "Terminal issue"}]}
        self.pause_at_publish()
        self.linear.data["relations"]["relatedTo"].append({"id": "DEV-9", "title": "Filed later, mentions DEV-1"})
        self.recover("publish", then="stop")
        before = list(self.calls)
        entry = self.launch()
        self.assertEqual((entry["started"]["outcome"], self.calls, self.done()), ("checkpoint", before, ["DEV-1"]))
        self.assertEqual(self.linear.data["statusType"], "completed")
        self.assertTrue((self.state_dir / "lifecycle" / "DEV-1" / "readback.json").is_file())

    def test_accept_contract_drift_repins_changes_outside_the_accepted_scope_without_a_model(self):
        self.pause_at_publish()
        before = self.state()["active"]
        self.linear.data["title"] = "Renamed after acceptance"
        self.linear.data["relations"]["relatedTo"] = [{"id": "DEV-9", "title": "Filed later, mentions DEV-1"}]
        with self.assertRaisesRegex(RecoveryError, "--reason"):
            self.recover("publish", accept_drift=True, reason=" ")
        record = self.recover("publish", accept_drift=True, then="stop")
        drift = record["details"]["accepted_contract_drift"]
        self.assertEqual(drift["old_contract"], before["contract"])
        self.assertIn("relations.relatedTo", drift["changed_fields"])
        self.assertIn("title", drift["changed_fields"])
        self.assertNotIn("description", drift["changed_fields"])
        active = self.state()["active"]
        self.assertEqual(active["contract"], drift["new_contract"])
        self.assertEqual(active["issue"]["description"], before["issue"]["description"])  # accepted text stays pinned
        self.assertEqual(runner_module.issue_contract(active["issue"]), drift["new_contract"])
        repin = active["contract_repins"][0]
        self.assertEqual((repin["authorized_by"], repin["reason"], repin["step"]), ("Owner", "fixture reason", "publish"))
        self.assertEqual(json.loads(Path(drift["previous_issue"]).read_text()), before["issue"])
        logged = verify_log(self.state_dir)[-1]
        self.assertEqual((logged["event"], logged["kind"]), ("recorded", "publish"))
        self.assertEqual(logged["details"]["accepted_contract_drift"], drift)
        calls = list(self.calls)
        entry = self.launch()
        self.assertEqual((entry["started"]["outcome"], self.calls, self.done()), ("checkpoint", calls, ["DEV-1"]))
        self.assertEqual(self.linear.data["description"], "- [x] Produce validated output")
        self.assertIn("re-pinned it without a new review", self.linear.last("DEV-1", "recovery"))

    def test_accept_contract_drift_refuses_changed_criteria_or_scope(self):
        self.pause_at_publish()
        self.linear.others["NEW-1"] = {"id": "NEW-1", "statusType": "completed"}
        saved = copy.deepcopy(self.linear.data)
        cases = [({"description": "- [ ] Produce validated output quickly"}, "acceptance criteria, description"),
                 ({"description": "- [ ] Produce validated output\n\nAlso add a plot."}, "description"),
                 ({"projectMilestone": {"id": "later"}}, "projectMilestone"),
                 ({"projectId": "other"}, "projectId"),
                 ({"assigneeId": "someone"}, "assigneeId"),
                 ({"relations": {"blockedBy": [{"id": "NEW-1"}]}}, "relations.blockedBy"),
                 ({"relations": {"blockedBy": [], "duplicateOf": {"id": "DEV-3"}}}, "relations.duplicateOf")]
        state = self.state()
        for change, named in cases:
            with self.subTest(change=change):
                self.linear.data = dict(copy.deepcopy(saved), **change)
                with self.assertRaisesRegex(RecoveryError, rf"accepted changed \({named}\).*recover review "
                                                           "--repin-contract"):
                    self.recover("publish", accept_drift=True)
                self.assertEqual(self.state(), state)  # nothing recorded, nothing re-pinned
        self.assertFalse((self.state_dir / recovery.LOG_NAME).exists())
        self.linear.data = saved
        with self.assertRaisesRegex(RecoveryError, "only before independent acceptance.*--accept-contract-drift"):
            self.recover("resume", repin=True)
        with self.assertRaisesRegex(RecoveryError, "past independent acceptance.*--accept-contract-drift"):
            self.recover("review", repin=True)

    def test_accepted_scope_ignores_linear_emphasis_reserialization(self):
        # W-229: Linear moved emphasis markers next to a mention inside an accepted criterion.
        accepted = dict(self.linear.data, description='- [ ] State *Accepted (*<issue id="fixture">DEV-2</issue>'
                                                      '*, at* `abc1234`*)*')
        live = dict(accepted, description='- [X] State *Accepted (*<issue id="fixture">DEV-2</issue>, at `abc1234`*)*')
        self.assertEqual(recovery.accepted_scope_changes(accepted, live), [])
        changed = dict(live, description=live["description"].replace("`abc1234`", "`abc9999`"))
        self.assertEqual(recovery.accepted_scope_changes(accepted, changed), ["acceptance criteria", "description"])

    def test_accepted_scope_equates_linear_mention_markup(self):
        # W-242: Linear linked a plain identifier in an accepted criterion when publication saved it.
        accepted = dict(self.linear.data, description="- [ ] Draft the amendment as DEV-42 for review")
        mention = ('- [X] Draft the amendment as <issue id="fixture-uuid" href="https://linear.app/example/issue/'
                   'DEV-42/draft">DEV-42</issue> for review')
        self.assertEqual(recovery.accepted_scope_changes(accepted, dict(accepted, description=mention)), [])
        other = mention.replace(">DEV-42<", ">DEV-43<").replace("/DEV-42/", "/DEV-43/")
        self.assertEqual(recovery.accepted_scope_changes(accepted, dict(accepted, description=other)),
                         ["acceptance criteria", "description"])

    def test_accept_contract_drift_at_done_keeps_the_published_checklist(self):
        original = self.linear.post_comment
        def flaky(issue, body, marker, **kwargs):
            if "/done/" in marker:
                raise RuntimeError("Linear offline during the done post")
            return original(issue, body, marker, **kwargs)
        self.linear.post_comment = flaky
        self.launch()
        self.linear.post_comment = original
        self.assertEqual(self.state()["active"]["step"], "done")
        self.linear.data["description"] = self.linear.data["description"].replace("[x]", "[X]")
        self.linear.data["relations"]["relatedTo"] = [{"id": "DEV-9", "title": "mentions DEV-1"}]
        record = self.recover("publish", accept_drift=True, then="stop")
        self.assertIn("relations.relatedTo", record["details"]["accepted_contract_drift"]["changed_fields"])
        self.assertNotIn("description", record["details"]["accepted_contract_drift"]["changed_fields"])
        calls = list(self.calls)
        self.assertEqual(self.launch()["started"]["outcome"], "checkpoint")
        self.assertEqual((self.calls, self.done()), (calls, ["DEV-1"]))

    def test_resume_blocked_worker_with_recorded_note(self):
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        self.assertEqual(self.state()["blocks"]["DEV-1"][0]["unsatisfied"], ["Produce validated output"])
        note = self.root / "note.md"; note.write_text("Try the simple adapter first; record anything deferred.")
        with self.assertRaisesRegex(RecoveryError, "--reason"):
            self.recover("resume", reason="  ", note_file=str(note))
        self.assertIsNone(self.state().get("pending_recovery"))
        record = self.recover("resume", note_file=str(note), then="continue")
        self.assertEqual(record["authorized_by"], "Owner")
        with self.assertRaisesRegex(RecoveryError, "already pending"):
            self.recover("resume")
        entry = self.launch()
        self.assertEqual(entry["started"]["outcome"], "complete")
        self.assertEqual(self.calls[:3], [("DEV-1", "implement"), ("DEV-1", "implement"), ("DEV-1", "review")])
        self.assertEqual(self.resumed[1], "DEV-1-implement-1")
        self.assertIn("Try the simple adapter first", self.prompts[1])
        self.assertIn("authorized by Owner", self.prompts[2])  # the reviewer sees the recorded note too
        run = Path(self.state()["history"][0]["run_dir"])
        self.assertEqual(json.loads((run / "intake.json").read_text())["operator_notes"][0]["authorized_by"], "Owner")

    def test_defer_active_issue_and_continue_with_independent_issue(self):
        self.hooks[("DEV-2", "implement")] = self.blocked()
        self.launch()
        self.assertEqual((self.done(), self.state()["active"]["issue_id"]), (["DEV-1"], "DEV-2"))
        self.assertTrue(git(self.repo, "status", "--porcelain"))
        with self.assertRaisesRegex(RecoveryError, "uncommitted"):
            self.recover("defer", issue="DEV-2")
        record = self.recover("defer", issue="DEV-2", restore_worktree=True)
        ref = record["details"]["park"]["parked_ref"]
        self.assertIn("DEV-2.txt", git(self.repo, "show", "--stat", ref))
        self.assertFalse(git(self.repo, "status", "--porcelain"))
        entry = self.launch()
        self.assertEqual(entry["started"]["outcome"], "partial")
        self.assertEqual(self.done(), ["DEV-1", "DEV-3"])
        self.assertEqual(self.linear.others["DEV-2"]["statusType"], "started")  # never accepted or reset
        report = json.loads((self.state_dir / "terminal-report.json").read_text())
        self.assertEqual((report["outcome"], list(report["deferred"])), ("partial", ["DEV-2"]))

    def test_defer_refuses_while_another_issue_is_active(self):
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        with self.assertRaisesRegex(RecoveryError, "DEV-1 is active"):
            self.recover("defer", issue="DEV-2")
        self.assertNotIn("deferred", self.state())
        self.assertIsNone(self.state().get("pending_recovery"))

    def test_dependents_of_a_deferred_issue_wait(self):
        self.linear.others["DEV-3"]["relations"] = {"blockedBy": [{"id": "DEV-2"}]}
        self.hooks[("DEV-2", "implement")] = self.blocked()
        self.launch()
        self.recover("defer", issue="DEV-2", restore_worktree=True)
        self.launch()
        report = json.loads((self.state_dir / "terminal-report.json").read_text())
        self.assertEqual(report["waiting"], {"DEV-3": ["DEV-2"]})
        self.assertNotIn(("DEV-3", "implement"), self.calls)

    def test_parked_issue_can_be_restored_and_resumed(self):
        self.linear.others["DEV-2"]["relations"] = {"blockedBy": [{"id": "DEV-1"}]}
        self.linear.others["DEV-3"]["relations"] = {"blockedBy": [{"id": "DEV-1"}]}
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        worktree = (self.repo / "DEV-1.txt").read_text()
        self.recover("defer", issue="DEV-1", restore_worktree=True)
        self.assertFalse((self.repo / "DEV-1.txt").exists())
        self.assertEqual(self.launch()["started"]["outcome"], "partial")
        self.recover("resume", issue="DEV-1", then="continue")
        self.assertEqual((self.repo / "DEV-1.txt").read_text(), worktree)
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.done(), ["DEV-1", "DEV-2", "DEV-3"])

    def test_interrupted_done_post_is_reconciled_without_model_work(self):
        original = self.linear.post_comment
        def flaky(issue, body, marker, **kwargs):
            if "/done/" in marker:
                raise RuntimeError("Linear offline during the done post")
            return original(issue, body, marker, **kwargs)
        self.linear.post_comment = flaky
        self.launch()
        state = self.state()
        self.assertEqual((self.done(), state["phase"], state["active"]["step"]), ([], "paused", "done"))
        self.assertEqual(state["events"]["DEV-1/done/1"]["status"], "pending")
        self.linear.post_comment = original
        self.recover("resume", then="continue")
        calls = list(self.calls)
        self.launch(stop_after=["DEV-2"])
        self.assertEqual(self.calls[:len(calls)], calls)
        self.assertEqual(self.calls.count(("DEV-1", "review")), 1)
        self.assertEqual(self.linear.kinds("DEV-1").count("done"), 1)
        self.assertTrue(self.state()["lifecycle"]["DEV-1"]["synced_at"])

    def test_expected_state_mismatch_refuses_the_recovery(self):
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        self.recover("resume")
        path = self.state_dir / "state.json"
        state = json.loads(path.read_text()); state["history"].append({"issue_id": "DEV-9"}); path.write_text(json.dumps(state))
        with self.assertRaisesRegex(LaunchError, "State changed since recovery"):
            self.launch()

    def test_recovery_log_is_hash_chained(self):
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        self.recover("resume")
        self.launch()
        entries = verify_log(self.state_dir)
        self.assertEqual([e["event"] for e in entries], ["recorded", "consumed"])
        self.assertEqual(entries[0]["reason"], "fixture reason")
        log = self.state_dir / recovery.LOG_NAME
        log.write_text(log.read_text().replace("fixture reason", "edited reason"))
        with self.assertRaisesRegex(RecoveryError, "line 2 does not continue the hash chain"):
            verify_log(self.state_dir)


# Exit code from a file outside the worktree (missing: 1): an "environment" the owner can fix.
ENV_CHECK = "import sys; from pathlib import Path; p = Path(sys.argv[1]); sys.exit(int(p.read_text()) if p.exists() else 1)"


class RevalidateTests(Harness):
    """A repair that finished blocked, an interrupted repair and `recover revalidate`."""

    def setUp(self):
        super().setUp()
        self.flag = self.root / "environment-exit-code"
        self.setUp_checks()

    def pause_at_blocked_repair(self):
        self.hooks[("DEV-1", "repair")] = self.blocked(times=1)
        entry = self.launch()
        self.assertEqual(entry["started"]["outcome"], "blocked")
        state = self.state()
        self.assertEqual((state["phase"], state["active"]["step"], state["active"]["repairs"]), ("paused", "repair", 1))
        self.assertEqual(state["active"]["repair_blocked"], 1)
        return state

    def test_blocked_repair_offers_revalidate_and_a_note_based_resume(self):
        self.pause_at_blocked_repair()
        body = self.linear.last("DEV-1", "blocked")
        self.assertNotIn("interrupted", body)
        self.assertIn("re-run the checks on the current source without a model (no repair slot is used):\n\n```bash\n"
                      "python3 ", body)
        self.assertIn("recover revalidate --batch fixture", body)
        self.assertIn("recover resume --note-file <note file> --batch fixture", body)
        self.assertIn("recover defer --issue DEV-1 --restore-worktree", body)
        self.assertIn("if their configuration or environment was wrong, fix it and re-run the checks", body)
        with self.assertRaisesRegex(RecoveryError, r"finished with status blocked.*recover revalidate.*--note-file F.*"
                                                   r"\(1 of 2 repairs left\)"):
            self.recover("resume")
        self.assertIsNone(self.state().get("pending_recovery"))

    def test_revalidate_after_fixing_the_environment_uses_no_model_and_no_repair_slot(self):
        self.pause_at_blocked_repair()
        self.flag.write_text("0")  # the owner fixed the environment
        with self.assertRaisesRegex(RecoveryError, "--authorized-by"):
            self.recover("revalidate", authorized_by=" ")
        record = self.recover("revalidate")
        self.assertEqual((record["kind"], record["details"]["step"], record["details"]["repair"]), ("revalidate", "repair", "blocked"))
        self.assertEqual((record["details"]["previously_failing"], record["details"]["repairs_used"]), (["environment"], 1))
        before = list(self.calls)
        entry = self.launch()  # no --clear-stop: the recovery was recorded against this marker
        self.assertEqual(entry["started"]["outcome"], "complete")
        self.assertEqual(before, [("DEV-1", "implement"), ("DEV-1", "repair")])
        self.assertEqual(self.calls[2], ("DEV-1", "review"))  # revalidation itself called no model
        run = Path(self.state()["history"][0]["run_dir"])
        self.assertEqual(len(list(run.glob("repair-*"))), 1)
        self.assertEqual(len(list(run.glob("validation-*"))), 2)
        state = self.state()
        self.assertEqual(self.done(), ["DEV-1", "DEV-2", "DEV-3"])
        recorded = state["recoveries"][0]
        self.assertEqual(recorded["consumed"]["launch_id"], json.loads(self.output[-1])["launch_id"])
        self.assertEqual([e["event"] for e in verify_log(self.state_dir)], ["recorded", "consumed"])
        self.assertEqual(self.linear.kinds("DEV-1"), ["claim", "ready", "validation", "blocked", "recovery", "validation",
                                                      "review", "done", "run-summary"])
        self.assertIn("re-runs the checks for DEV-1 on the current source without a model",
                      self.linear.last("DEV-1", "recovery"))

    def test_failing_revalidation_enters_the_repair_loop_with_the_remaining_budget(self):
        self.pause_at_blocked_repair()
        self.flag.write_text("2")  # a different failure after the owner's change
        def fixes(result):
            self.flag.write_text("0")
        self.hooks[("DEV-1", "repair")] = fixes
        self.recover("revalidate", then="stop")
        entry = self.launch()
        self.assertEqual(entry["started"]["outcome"], "checkpoint")  # --then stop
        self.assertEqual(self.calls, [("DEV-1", "implement"), ("DEV-1", "repair"), ("DEV-1", "repair"),
                                      ("DEV-1", "review")])
        run = Path(self.state()["history"][0]["run_dir"])
        self.assertEqual(self.done(), ["DEV-1"])
        self.assertEqual(len(list(run.glob("repair-*"))), 2)
        self.assertEqual(self.linear.last("DEV-1", "done").count("2 repairs"), 1)

    def test_unchanged_failure_after_revalidation_stops_without_a_repair(self):
        self.pause_at_blocked_repair()
        self.recover("revalidate")
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        state = self.state()
        self.assertEqual((state["active"]["step"], state["active"]["repairs"], state["stops"][-1]["event"]),
                         ("validate", 1, "checks_failed"))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(state["active"]["revalidations"][0]["from_step"], "repair")
        body = self.linear.last("DEV-1", "blocked")
        self.assertIn("recover revalidate --batch fixture", body)
        self.recover("revalidate")  # a revalidate stop at validate may itself be revalidated
        self.flag.write_text("0")
        self.assertEqual(self.launch()["started"]["outcome"], "complete")

    def test_note_based_resume_retries_the_blocked_repair_in_the_next_slot(self):
        self.pause_at_blocked_repair()
        note = self.root / "note.md"; note.write_text("The environment flag file is expected to hold 0.")
        def fixes(result):
            self.flag.write_text("0")
        self.hooks[("DEV-1", "repair")] = fixes
        record = self.recover("resume", note_file=str(note))
        self.assertEqual(record["details"]["repair_retry"], {"repairs_used": 1, "max_repairs": 2})
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.calls[:4], [("DEV-1", "implement"), ("DEV-1", "repair"), ("DEV-1", "repair"),
                                          ("DEV-1", "review")])
        self.assertIn("The environment flag file is expected to hold 0.", self.prompts[2])
        self.assertIn("one more repair of the failing checks, with the owner's note", self.linear.last("DEV-1", "recovery"))

    def test_note_based_resume_needs_a_repair_slot(self):
        registry = copy.deepcopy(TEST_REGISTRY)
        registry["phases"]["max_repairs"] = 1
        self.home, self.batch = make_home(self.root, self.repo, registry=registry,
                                          batch={"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3"})
        self.setUp_checks()
        self.pause_at_blocked_repair()
        body = self.linear.last("DEV-1", "blocked")
        self.assertIn("recover revalidate", body)
        self.assertNotIn("--note-file", body)  # no repair slot is left
        note = self.root / "note.md"; note.write_text("Try again.")
        with self.assertRaisesRegex(RecoveryError, "all 1 repairs are used"):
            self.recover("resume", note_file=str(note))

    def setUp_checks(self):
        """Add the ``environment`` check; its inputs (README.md) never change, so its failure
        identity changes only with its exit code."""
        path = self.home / "projects" / "fixture.json"
        project = json.loads(path.read_text())
        project["checks"].append({"name": "environment", "kind": "code", "tier": "default", "inputs": ["README.md"],
                                  "cwd": ".", "command": ["${python}", "-c", ENV_CHECK, str(self.flag)]})
        path.write_text(json.dumps(project))

    def test_interrupted_repair_keeps_its_wording_and_can_be_revalidated(self):
        def interrupted(result):
            raise RuntimeError("Codex failed or did not finish a turn; see the attempt")
        self.hooks[("DEV-1", "repair")] = interrupted
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        state = self.state()
        self.assertEqual((state["active"]["step"], state["stops"][-1]["event"], state["stops"][-1]["class"]),
                         ("repair", None, "environment"))
        body = self.linear.last("DEV-1", "blocked")
        self.assertIn("An interrupted repair cannot be resumed, but you can re-run the checks", body)
        self.assertIn("recover revalidate --batch fixture", body)
        self.assertNotIn("--note-file", body)
        with self.assertRaisesRegex(RecoveryError, "was interrupted and consumed its slot"):
            self.recover("resume", note_file=str(self.batch))
        self.assertEqual(self.recover("revalidate")["details"]["repair"], "interrupted")
        self.flag.write_text("0")
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.state()["history"][0]["issue_id"], "DEV-1")

    def test_revalidate_needs_a_repair_or_validate_stop_after_checks(self):
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        with self.assertRaisesRegex(RecoveryError, r"at step 'implement'; this recovery needs \['repair', 'validate'\]"):
            self.recover("revalidate")
        path = self.state_dir / "state.json"
        state = json.loads(path.read_text())
        state["active"]["step"] = "validate"
        path.write_text(json.dumps(state))
        with self.assertRaisesRegex(RecoveryError, "has not run its checks yet"):
            self.recover("revalidate")
        args = ["--batch", str(self.batch), "--home", str(self.home)]
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            main(["recover", "revalidate", *args, "--authorized-by", "Owner"])


class ReviewRepairTests(Harness):
    """`recover repair`: a blocked independent review's findings go back to the worker."""
    CRITERIA = ["Read and write gene IDs losslessly in CSV and Parquet", "Record the worker notes"]
    SUMMARY = "CSV rejects the valid literal gene ID <NA> while Parquet preserves it; the worker notes are incomplete."
    EVIDENCE = ["io/csv.py maps the literal <NA> to a missing value, so the CSV round trip drops it",
                "notes.md stops after the CSV section and says nothing about Parquet"]

    def setUp(self):
        super().setUp()
        self.linear.data["description"] = "\n".join(f"- [ ] {c}" for c in self.CRITERIA)
        self.reviews = 0
        self.hooks[("DEV-1", "review")] = self.review

    def review(self, result):
        """The first review blocks with the W-199 findings; later reviews accept."""
        self.reviews += 1
        if self.reviews == 1:
            result.update(status="blocked", summary=self.SUMMARY, limitations=["Parquet was checked by reading code"])
            for entry, evidence in zip(result["acceptance"], self.EVIDENCE):
                entry.update(satisfied=False, evidence=evidence)

    def pause_at_blocked_review(self):
        entry = self.launch()
        self.assertEqual(entry["started"]["outcome"], "blocked")
        state = self.state()
        self.assertEqual((state["phase"], state["active"]["step"], state["stops"][-1]["event"]),
                         ("paused", "review", "review_blocked"))
        return state

    def note(self, text="Keep <NA> as a literal gene ID in both formats; do not change the Parquet path."):
        path = self.root / "note.md"
        path.write_text(text)
        return str(path)

    def test_findings_go_back_to_the_worker_and_a_fresh_review_accepts_a_new_commit(self):
        paused = self.pause_at_blocked_review()["active"]
        start, first = paused["starting_commit"], paused["commit"]
        self.assertEqual(git(self.repo, "rev-list", f"{start}..HEAD").split(), [first])
        record = self.recover("repair", note_file=self.note())
        review = record["details"]["review"]
        self.assertEqual((record["kind"], record["details"]["commit"], review["status"], review["unsatisfied"]),
                         ("repair", first, "blocked", self.CRITERIA))
        self.assertEqual(review["sha256"], hashlib.sha256(Path(review["result"]).read_bytes()).hexdigest())
        self.assertEqual(review["stop"]["event"], "review_blocked")
        self.assertEqual(self.state()["active"]["step"], "review")  # the launch carries it out
        entry = self.launch()  # no --clear-stop: the recovery was recorded against this marker
        self.assertEqual(entry["started"]["outcome"], "complete")
        self.assertEqual(self.calls[:4], [("DEV-1", "implement"), ("DEV-1", "review"), ("DEV-1", "repair"),
                                          ("DEV-1", "review")])
        # The repair ran in the worker's issue session; each review is a new session.
        self.assertEqual(self.resumed[:4], [None, None, "DEV-1-implement-1", None])
        state = self.state()
        history = state["history"][0]
        second = history["commit"]
        # A new controller commit on top of the first, which is unchanged; nothing was amended.
        self.assertNotEqual(second, first)
        self.assertEqual(git(self.repo, "rev-list", f"{start}..{second}").split(), [second, first])
        self.assertEqual(git(self.repo, "rev-parse", f"{second}^"), first)
        self.assertEqual(history["commits"], [first, second])
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", second), "fix(dev-1): address independent review findings")
        self.assertFalse(git(self.repo, "status", "--porcelain"))
        # The fresh review saw the whole issue diff at the new commit.
        self.assertIn(f"{start}..{second}", self.prompts[3])
        self.assertIn(f"An earlier independent review of commit {first} was blocked", self.prompts[3])
        run = Path(history["run_dir"])
        self.assertEqual(json.loads((run / "final-result.json").read_text())["commit"], second)
        self.assertEqual(len(list(run.glob("delivery-superseded-*"))), 1)  # the first commit's packet is kept
        self.assertEqual(json.loads((run / "delivery" / "context.json").read_text())["commit"], second)
        self.assertEqual(len(list(run.glob("validation-*"))), 2)
        repair = next(run.glob("repair-*"))
        self.assertEqual(json.loads((repair / "session.json").read_text())["repair_source"], "review")
        # Linear: back to In Progress for the repair, In Review again for the fresh review, then Done.
        self.assertEqual(self.linear.writes[:5], ["In Progress", "In Review", "In Progress", "In Review", "Done"])
        kinds = self.linear.kinds("DEV-1")
        self.assertEqual(kinds[kinds.index("blocked"):], ["blocked", "recovery", "ready", "validation", "review", "done",
                                                          "run-summary"])
        recovery_body = self.linear.last("DEV-1", "recovery")
        self.assertIn("The independent reviewer's findings on the committed work go back to the worker as a repair "
                      "of DEV-1", recovery_body)
        self.assertIn("The reviewer marked 2 acceptance criteria as not met", recovery_body)
        self.assertIn("It needed 1 repair for findings of the independent review before it was accepted.",
                      self.linear.last("DEV-1", "done"))
        self.assertEqual([e["event"] for e in verify_log(self.state_dir)], ["recorded", "consumed"])
        self.assertEqual(state["recoveries"][0]["consumed"]["launch_id"], entry["launch_id"])

    def test_the_blocked_review_comment_offers_the_repair(self):
        self.pause_at_blocked_review()
        body = self.linear.last("DEV-1", "blocked")
        self.assertIn("If it is, send its findings back to the worker as a repair", body)
        self.assertIn("(you can add --note-file with a note for the worker, or --repin-contract after clarifying a "
                      "criterion):\n\n```bash\npython3 ", body)
        commands = [line.split(" --batch")[0].split("runner.py ")[1] for line in body.splitlines() if "runner.py" in line]
        self.assertEqual(commands, ["recover repair", "recover review", "launch",
                                    "recover defer --issue DEV-1 --restore-worktree"])

    def test_the_active_state_moves_to_a_repair_and_refreshes_the_frozen_identity(self):
        paused = self.pause_at_blocked_review()["active"]
        self.recover("repair", then="stop")
        seen = {}
        def capture(result):
            active = self.state()["active"]
            seen.update(step=active["step"], repairs=active["repairs"], request=active["review_repairs"][-1],
                        retry=active.get("repair_retry"))
        self.hooks[("DEV-1", "repair")] = capture
        def second_review(result):
            active = self.state()["active"]
            seen.update(commit=active["commit"], fingerprint=active["validated_fingerprint"],
                        commits=active["controller_commits"])
            self.review(result)
        self.hooks[("DEV-1", "review")] = second_review
        self.assertEqual(self.launch()["started"]["outcome"], "checkpoint")  # --then stop
        self.assertEqual((seen["step"], seen["repairs"], seen["retry"]), ("repair", 1, None))
        self.assertEqual((seen["request"]["repair"], seen["request"]["reviewed_commit"]), (1, paused["commit"]))
        self.assertNotEqual(seen["commit"], paused["commit"])
        self.assertNotEqual(seen["fingerprint"], paused["validated_fingerprint"])
        self.assertEqual(seen["commits"], [paused["commit"], seen["commit"]])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), seen["commit"])

    def test_repair_prompt_has_each_finding_the_summary_and_the_owner_note(self):
        self.pause_at_blocked_review()
        self.recover("repair", note_file=self.note())
        self.launch()
        prompt = self.prompts[2]
        self.assertIn("the independent reviewer found these problems in the committed work; fix them within the "
                      "issue's scope", prompt.lower())
        for criterion, evidence in zip(self.CRITERIA, self.EVIDENCE):
            self.assertIn(f"Criterion: {criterion}\n   Reviewer evidence: {evidence}", prompt)
        self.assertIn("> " + self.SUMMARY, prompt)
        self.assertIn("- Parquet was checked by reading code", prompt)
        self.assertIn("Keep <NA> as a literal gene ID in both formats; do not change the Parquet path.", prompt)
        self.assertIn("leave them uncommitted", prompt)
        # W-303: the first W-296 repair fixed the tests the review named, and the second review
        # found more of the same kind. The reviewer is not asked for an exhaustive list.
        self.assertIn("The reviewer's evidence may name examples, not every instance of a problem. For each unmet "
                      "criterion, check the whole criterion across the issue's work, not only the files, tests or "
                      "lines the reviewer names; fix every instance you find, and list in your notes what you checked "
                      "and what you changed. Change only what the unmet criteria need; do not expand scope", prompt)
        review_prompt = self.prompts[1]
        self.assertNotIn("examples", review_prompt)
        self.assertNotIn("every instance", review_prompt)

    def test_a_changed_review_result_stops_before_the_repair(self):
        self.pause_at_blocked_review()
        record = self.recover("repair")
        self.saved_result = Path(record["details"]["review"]["result"]).read_bytes()
        Path(record["details"]["review"]["result"]).write_text("{}")
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        self.assertEqual(self.calls, [("DEV-1", "implement"), ("DEV-1", "review")])
        state = self.state()
        self.assertIn("missing or changed since `recover repair` recorded it", state["stops"][-1]["error"])
        self.assertEqual(state["active"]["repairs"], 0)  # no repair slot was used
        # Restoring the recorded result, a plain resume dispatches the repair.
        Path(record["details"]["review"]["result"]).write_bytes(self.saved_result)
        self.assertTrue(self.recover("resume")["details"]["repair_retry"]["review_repair"])
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.calls[2:4], [("DEV-1", "repair"), ("DEV-1", "review")])

    def test_refusals(self):
        # Not at the review step.
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        with self.assertRaisesRegex(RecoveryError, "needs the review step after a blocked review; DEV-1 is at step "
                                                   "'implement'"):
            self.recover("repair")
        self.recover("resume")
        self.pause_at_blocked_review()
        path = self.state_dir / "state.json"
        saved = json.loads(path.read_text())
        # No review repair slot left (W-913: validation repairs take none of them).
        state = copy.deepcopy(saved); state["active"].update(repairs=2, review_repairs_used=1)
        path.write_text(json.dumps(state))
        with self.assertRaisesRegex(RecoveryError, "All 1 review repairs of DEV-1 are used.*recover review.*recover defer"):
            self.recover("repair")
        # A pending soft-budget checkpoint.
        state = copy.deepcopy(saved); state["active"]["budget_exceeded"] = {"phase": "review"}
        path.write_text(json.dumps(state))
        with self.assertRaisesRegex(RecoveryError, "recover budget"):
            self.recover("repair")
        # The blocked review's result cannot be found.
        path.write_text(json.dumps(saved))
        result = Path(saved["active"]["stages"][-1]["attempt"]) / "phase-result.json"
        kept = result.read_bytes(); result.unlink()
        with self.assertRaisesRegex(RecoveryError, "saved no result"):
            self.recover("repair")
        # A review that accepted every criterion has no findings to send back.
        accepted = json.loads(kept); accepted["status"] = "ready"
        for entry in accepted["acceptance"]:
            entry["satisfied"] = True
        result.write_text(json.dumps(accepted))
        with self.assertRaisesRegex(RecoveryError, "no findings to send back"):
            self.recover("repair")
        result.write_bytes(kept)
        self.assertIsNone(self.state().get("pending_recovery"))
        self.assertEqual(self.recover("repair")["kind"], "repair")

    def test_a_repair_stopped_only_by_its_budget_is_validated_without_a_model_call(self):
        """split-20260925 (W-199): a ready repair hit its soft budget; after `recover budget` the
        runner stopped with "Repair interrupted". The kept result now goes straight to validation."""
        registry = copy.deepcopy(TEST_REGISTRY)
        registry["phases"]["phases"]["repair"]["budget"]["input_tokens"] = 50
        self.home, self.batch = make_home(self.root, self.repo, registry=registry,
                                          batch={"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3"})
        codex = self.codex
        def heavier_repair(prompt, directory, **kwargs):
            # A resumed session's counters are cumulative: make the repair's own usage 200 tokens.
            result = codex(prompt, directory, **kwargs)
            if Path(directory).name.startswith("repair-"):
                meta = json.loads((Path(directory) / "session.json").read_text())
                meta["execution_evidence"]["usage_events"][0]["usage"]["input_tokens"] = 300
                write_json(Path(directory) / "session.json", meta)
            return result
        self.codex = heavier_repair
        self.pause_at_blocked_review()
        self.recover("repair")
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        active = self.state()["active"]
        self.assertEqual((active["step"], active["repairs"], active["budget_exceeded"]["phase"]), ("repair", 1, "repair"))
        self.assertIn("ready_result", active["budget_exceeded"])
        record = self.recover("budget", phase="repair", limits={"input_tokens": 500, "output_tokens": 50, "tool_calls": 10})
        self.assertTrue(record["details"]["kept_ready_result"])
        def no_model_call(result):
            raise AssertionError("the kept repair result must not run the phase again")
        self.hooks[("DEV-1", "repair")] = no_model_call
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.calls[:4], [("DEV-1", "implement"), ("DEV-1", "review"), ("DEV-1", "repair"),
                                          ("DEV-1", "review")])
        history = self.state()["history"][0]
        self.assertEqual(len(history["commits"]), 2)  # the repair was committed on top
        self.assertEqual(len(list(Path(history["run_dir"]).glob("repair-*"))), 1)

    def test_repair_repins_a_clarified_criterion_without_a_separate_review(self):
        """split-20260925 (W-199): after a criterion was clarified, `recover repair` needed a
        `recover review --repin-contract` round first. `--repin-contract` now does it in one."""
        self.pause_at_blocked_review()
        clarified = ["Read and write gene IDs losslessly in CSV and Parquet; CSV rejects control characters",
                     "Record the worker notes"]
        self.linear.data["description"] = "\n".join(f"- [ ] {c}" for c in clarified)
        with self.assertRaisesRegex(LaunchError, "changed since intake"):
            self.recover("repair"); self.launch()
        self.recover("cancel")
        record = self.recover("repair", repin=True)
        self.assertEqual(record["details"]["contract"]["new_criteria"], clarified)
        self.assertEqual(record["details"]["contract"]["old_criteria"], self.CRITERIA)
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertIn("The acceptance criteria are first re-pinned to the edited issue.",
                      self.linear.last("DEV-1", "recovery"))
        self.assertEqual(self.calls[:4], [("DEV-1", "implement"), ("DEV-1", "review"), ("DEV-1", "repair"),
                                          ("DEV-1", "review")])
        self.assertIn("The owner clarified the acceptance criteria after this review", self.prompts[2])
        self.assertIn(json.dumps(clarified), self.prompts[2])
        self.assertIn(json.dumps(clarified), self.prompts[3])  # the fresh review assesses the clarified criteria
        self.assertEqual(self.linear.data["description"], "\n".join(f"- [x] {c}" for c in clarified))

    def test_a_criterion_edited_during_the_repair_pauses_before_the_fresh_review(self):
        """W-263: after `recover repair --repin-contract` the owner edited a criterion while the
        repair ran; the fresh review assessed the old pinned wording and blocked again. The runner
        now stops before that review and names `recover review --repin-contract`."""
        self.pause_at_blocked_review()
        self.recover("repair", repin=True)
        clarified = ["Read and write gene IDs losslessly in CSV and Parquet; CSV rejects control characters",
                     "Record the worker notes"]
        def edit(result):
            self.linear.data["description"] = "\n".join(f"- [ ] {c}" for c in clarified)
        self.hooks[("DEV-1", "repair")] = edit
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        self.assertEqual(self.calls, [("DEV-1", "implement"), ("DEV-1", "review"), ("DEV-1", "repair")])
        state = self.state()
        stop = state["stops"][-1]
        self.assertEqual((state["phase"], state["active"]["step"], stop["event"], stop["class"]),
                         ("paused", "review", "contract_changed", "needs-decision"))
        self.assertIn("DEV-1: the live acceptance criteria or scope changed after the contract was pinned "
                      "(acceptance criteria)", stop["error"])
        self.assertIn("runner.py recover review --repin-contract --batch fixture --home ", stop["error"])
        self.assertEqual(self.linear.writes[:3], ["In Progress", "In Review", "In Progress"])
        self.assertNotIn("In Review", self.linear.writes[2:])  # the fresh review never started
        body = self.linear.last("DEV-1", "blocked")
        commands = [line.split(" --batch")[0].split("runner.py ")[1] for line in body.splitlines() if "runner.py" in line]
        self.assertEqual(commands[:2], ["recover review --repin-contract", "recover resume"])
        # The named recovery adopts the edit; the fresh review assesses the edited criteria.
        record = self.recover("review", repin=True)
        self.assertEqual(record["details"]["contract"]["new_criteria"], clarified)
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.calls[3], ("DEV-1", "review"))
        self.assertIn(json.dumps(clarified), self.prompts[3])
        self.assertEqual(self.linear.data["description"], "\n".join(f"- [x] {c}" for c in clarified))

    def test_a_pending_repair_or_review_names_its_repin_command_when_the_issue_changed(self):
        self.pause_at_blocked_review()
        for kind in ("repair", "review"):
            with self.subTest(kind=kind):
                self.linear.data["description"] = "\n".join(f"- [ ] {c}" for c in self.CRITERIA)
                record = self.recover(kind)
                self.linear.data["description"] += " (clarified)"
                with self.assertRaisesRegex(LaunchError, rf"DEV-1 scope/dependencies/ownership changed since intake "
                                                         rf"\(acceptance criteria\); if the edit is authorized, "
                                                         rf"withdraw recovery {record['id']} with `python3 \S+ "
                                                         rf"recover cancel --batch fixture .*` and record it again "
                                                         rf"with `python3 \S+ recover {kind} --repin-contract "
                                                         rf"--batch fixture "):
                    self.launch()
                self.recover("cancel")

    def test_command_line_records_the_repair(self):
        self.pause_at_blocked_review()
        args = ["--batch", str(self.batch), "--home", str(self.home), "--reason", "fixture", "--authorized-by", "Owner"]
        with patch.object(cli_module, "LinearClient", return_value=self.linear), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            main(["recover", "repair", *args, "--note-file", self.note(), "--then", "stop", "--repin-contract"])
        record = json.loads(out.getvalue())
        self.assertEqual((record["kind"], record["then"]), ("repair", "stop"))
        self.assertEqual(record["details"]["contract"]["new_criteria"], self.CRITERIA)
        self.assertEqual(self.state()["pending_recovery"]["kind"], "repair")


EMPTY_CHECK = {"name": "pytest-extended", "kind": "code", "tier": "default", "inputs": ["README.md"], "cwd": ".",
               "command": ["${python}", "-c", "raise SystemExit(5)"]}


class RepairCounterTests(Harness):
    """Validation repairs (``max_repairs``) and review repairs (``max_review_repairs``) on separate
    counters (W-913). The ``environment`` check fails with the exit code the flag file holds
    (missing: 1), so each repair hook picks the next validation's outcome; its inputs include
    ``DEV-1.txt``, which every implementation and repair rewrites, so no passing record is reused."""

    def setUp(self):
        super().setUp()
        self.flag = self.root / "environment-exit-code"
        self.setUp_checks()
        self.reviews, self.blocking_reviews = 0, 1
        self.hooks[("DEV-1", "review")] = self.review

    def setUp_checks(self):
        path = self.home / "projects" / "fixture.json"
        project = json.loads(path.read_text())
        project["checks"].append({"name": "environment", "kind": "code", "tier": "default",
                                  "inputs": ["README.md", "DEV-1.txt"], "cwd": ".",
                                  "command": ["${python}", "-c", ENV_CHECK, str(self.flag)]})
        path.write_text(json.dumps(project))

    def rebuild(self, registry, batch=None):
        self.home, self.batch = make_home(self.root, self.repo, registry=registry, batch=dict(
            {"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3"}, **(batch or {})))
        self.setUp_checks()

    def review(self, result):
        """The first ``blocking_reviews`` reviews block with an unmet criterion; later ones accept."""
        self.reviews += 1
        if self.reviews <= self.blocking_reviews:
            result["status"] = "blocked"
            for entry in result["acceptance"]:
                entry.update(satisfied=False, evidence="The reviewer found a defect in the committed work")

    def repairs(self, *outcomes):
        """Each repair, in order, leaves the next check exit code (0 passes), or ``"blocked"``."""
        outcomes = iter(outcomes)
        def hook(result):
            outcome = next(outcomes)
            if outcome == "blocked":
                self.blocked()(result)
            else:
                self.flag.write_text(str(outcome))
        self.hooks[("DEV-1", "repair")] = hook

    def repair_sessions(self, run):
        return [json.loads(p.read_text()) for p in Path(run).glob("repair-*/session.json")]

    def validation_comments(self):
        return [b for b, k in zip(self.linear.bodies("DEV-1"), self.linear.kinds("DEV-1")) if k == "validation"]

    def test_two_validation_repairs_then_a_review_repair_on_its_own_counter(self):
        self.repairs(2, 0, 0)  # a new failure, then passing checks; the review repair keeps them passing
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        state = self.state()
        active = state["active"]
        self.assertEqual((active["step"], active["repairs"], active["review_repairs_used"], state["stops"][-1]["event"]),
                         ("review", 2, 0, "review_blocked"))
        self.assertEqual(runner_module.repair_counts(active), {"validation": 2, "review": 0})
        self.assertEqual([c.splitlines()[0] for c in self.validation_comments()[:2]], [
            "1 of 2 checks failed for DEV-1; the runner is starting validation repair 1 of 2, so no action is needed yet.",
            "1 of 2 checks failed for DEV-1; the runner is starting validation repair 2 of 2, so no action is needed yet."])
        # 3.5.3 refused here ("All 2 repairs of DEV-1 are used"); the review counter is untouched.
        body = self.linear.last("DEV-1", "blocked")
        self.assertIn("as a repair that uses the next review repair slot (review repairs 0 of 1 are used so far)", body)
        self.assertIn("recover repair --batch fixture", body)
        record = self.recover("repair")
        self.assertEqual((record["details"]["counter"], record["details"]["counters"], record["details"]["max_review_repairs"]),
                         ("review", {"validation": [2, 2], "review": [0, 1]}, 1))
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.calls[:6], [("DEV-1", "implement"), ("DEV-1", "repair"), ("DEV-1", "repair"),
                                          ("DEV-1", "review"), ("DEV-1", "repair"), ("DEV-1", "review")])
        run = self.state()["history"][0]["run_dir"]
        counters = sorted((s.get("repair_source") or "", s["repair_counter"]["text"]) for s in self.repair_sessions(run))
        self.assertEqual(counters, [("", "validation repairs 1 of 2"), ("", "validation repairs 2 of 2"),
                                    ("review", "review repairs 1 of 1")])
        [review_repair] = [s for s in self.repair_sessions(run) if s.get("repair_source") == "review"]
        self.assertEqual(review_repair["repair_counter"],
                         {"counter": "review", "used": 1, "limit": 1, "text": "review repairs 1 of 1"})
        self.assertIn("It needed 3 repairs, 1 of them for findings of the independent review",
                      self.linear.last("DEV-1", "done"))

    def test_a_review_repair_takes_no_validation_slot(self):
        self.flag.write_text("0")
        self.repairs(3, 0)  # the review repair breaks a check; the validation repair after it fixes it
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        self.recover("repair")
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.calls[:5], [("DEV-1", "implement"), ("DEV-1", "review"), ("DEV-1", "repair"),
                                          ("DEV-1", "repair"), ("DEV-1", "review")])
        self.assertEqual(self.validation_comments()[-2].splitlines()[0],
                         "1 of 2 checks failed for DEV-1; the runner is starting validation repair 1 of 2, so no action "
                         "is needed yet.")
        sessions = self.repair_sessions(self.state()["history"][0]["run_dir"])
        by_counter = {s["repair_counter"]["counter"]: s for s in sessions}
        self.assertEqual(by_counter["validation"]["repair_counter"]["text"], "validation repairs 1 of 2")
        self.assertEqual(by_counter["review"]["repair_counter"]["text"], "review repairs 1 of 1")
        # The single escalation still follows any earlier repair, here the review repair.
        self.assertNotEqual(by_counter["review"]["selection"]["profile"], "Deep")
        self.assertEqual(by_counter["validation"]["selection"]["profile"], "Deep")

    def test_a_review_repair_after_a_validation_repair_escalates_and_both_count_for_low_risk_review(self):
        registry = copy.deepcopy(TEST_REGISTRY)
        registry["profiles"]["review_routing"] = {"light_review": {
            "profile": "Economy", "issue_profiles": ["Economy", "Standard"], "task_kinds": ["Implementation"],
            "max_changed_files": 8, "max_changed_lines": 300, "max_repairs": 1, "opt_out_labels": ["Full review"],
            "gate_labels": ["Human gate"]}}
        self.rebuild(registry, batch={"context_controls": {"low_risk_review": True}})
        self.repairs(0, 0)
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        active = self.state()["active"]
        self.assertEqual(runner_module.repair_counts(active), {"validation": 1, "review": 0})
        self.assertNotIn("escalation", active)
        self.assertFalse([f for f in active["review_risk"]["failed"] if "repair(s)" in f])
        self.recover("repair", then="stop")
        self.blocking_reviews = 2  # the fresh review blocks too, so the state of the review repair stays
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        active = self.state()["active"]
        self.assertEqual(self.calls, [("DEV-1", "implement"), ("DEV-1", "repair"), ("DEV-1", "review"),
                                      ("DEV-1", "repair"), ("DEV-1", "review")])
        self.assertEqual((active["repairs"], runner_module.repair_counts(active)), (2, {"validation": 1, "review": 1}))
        self.assertEqual((active["escalation"], active["escalation_reason"]),
                         ("Deep", "A prior bounded repair was used before this repair of the review findings"))
        self.assertEqual([s["profile"] for s in active["stages"] if s["phase"] == "repair"], ["Economy", "Deep"])
        self.assertIn("2 repair(s) > 1", active["review_risk"]["failed"])  # repairs of both kinds count

    def test_past_either_limit_the_refusal_names_the_spent_counter(self):
        # A second `recover repair` with max_review_repairs 1.
        self.flag.write_text("0")
        self.repairs(0)
        self.blocking_reviews = 2
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        self.recover("repair")
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        state = self.state()
        self.assertEqual((state["active"]["step"], runner_module.repair_counts(state["active"])),
                         ("review", {"validation": 0, "review": 1}))
        body = self.linear.last("DEV-1", "blocked")
        self.assertIn("Every review repair is used (review repairs 1 of 1), so the findings cannot go back", body)
        self.assertNotIn("recover repair --batch", body)
        with self.assertRaisesRegex(RecoveryError, r"All 1 review repairs of DEV-1 are used \(review repairs 1 of 1\)"):
            self.recover("repair")

    def test_a_third_validation_repair_is_refused_with_the_validation_counter(self):
        self.repairs(2, 3)  # each repair leaves a new failure
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        state = self.state()
        stop = state["stops"][-1]
        self.assertEqual((stop["event"], stop["error"]),
                         ("checks_failed", "Validation repair limit exhausted (validation repairs 2 of 2); failing: "
                                           "environment"))
        self.assertEqual(self.calls, [("DEV-1", "implement"), ("DEV-1", "repair"), ("DEV-1", "repair")])
        self.assertIn("validation repairs 2 of 2", self.linear.last("DEV-1", "blocked"))
        report = wait_module.report(self.state_dir, json.loads((self.state_dir / "supervisor.json").read_text()))
        self.assertEqual((report["outcome"], report["repairs"]), ("paused", {"validation": 2, "review": 0}))
        self.assertIn("validation repairs 2 of 2", report["reason"])

    def test_a_note_based_retry_of_a_blocked_review_repair_needs_a_review_slot(self):
        self.flag.write_text("0")
        self.repairs("blocked")
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        self.recover("repair")
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        state = self.state()
        self.assertEqual((state["active"]["step"], state["active"]["repair_blocked"]), ("repair", 1))
        self.assertIn("The worker cannot try again with a note: review repairs 1 of 1 are used.",
                      self.linear.last("DEV-1", "blocked"))
        note = self.root / "note.md"; note.write_text("Try again.")
        with self.assertRaisesRegex(RecoveryError, r"all 1 review repairs are used \(review repairs 1 of 1\)"):
            self.recover("resume", note_file=str(note))

    def test_a_paused_state_written_by_3_5_3_loads_and_its_review_repair_keeps_its_slot(self):
        # One validation repair, a blocked review, then `recover repair` whose repair finished blocked:
        # 3.5.3 counted both in `repairs` (2 of its 2 shared slots) and wrote the same state without
        # `review_repairs_used` or the stages' `repair_counter`, which this fixture removes.
        self.repairs(0, "blocked", 0)
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        self.recover("repair")
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        path = self.state_dir / "state.json"
        state = json.loads(path.read_text())
        active = state["active"]
        del active["review_repairs_used"]
        for stage in active["stages"]:
            stage.pop("repair_counter", None)
        path.write_text(json.dumps(state))
        self.assertEqual((active["step"], active["repairs"], active["repair_blocked"], active["review_repairs"][-1]["repairs"]),
                         ("repair", 2, 2, [2]))
        # The counts it shows: 1 validation repair of 2 and 1 review repair of 1 (2 repairs in all).
        self.assertEqual(runner_module.repair_counts(active), {"validation": 1, "review": 1})
        report = wait_module.report(self.state_dir, json.loads((self.state_dir / "supervisor.json").read_text()))
        self.assertEqual((report["outcome"], report["step"], report["repairs"]),
                         ("paused", "repair", {"validation": 1, "review": 1}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["status", "--batch", str(self.batch), "--home", str(self.home)])
        self.assertIn("Active: DEV-1 at step repair, repairs used 2 (validation repairs 1 of 2, review repairs 1 of 1)",
                      out.getvalue())
        config = load_config(self.batch, self.home)
        record = board_module.record(config, cli_module.status_report(config))
        self.assertEqual((record["issues"][0]["stage"], record["issues"][0]["repairs"]), ("repair", 2))
        # recover: the review repair's retry has no review slot; revalidation keeps both counts.
        note = self.root / "note.md"; note.write_text("Try again.")
        with self.assertRaisesRegex(RecoveryError, r"all 1 review repairs are used \(review repairs 1 of 1\)"):
            self.recover("resume", note_file=str(note))
        self.flag.write_text("4")  # the checks fail on revalidation: a validation slot is still left
        record = self.recover("revalidate")
        self.assertEqual((record["details"]["repairs_used"], record["details"]["counters"]),
                         (2, {"validation": [1, 2], "review": [1, 1]}))
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.calls[:6], [("DEV-1", "implement"), ("DEV-1", "repair"), ("DEV-1", "review"),
                                          ("DEV-1", "repair"), ("DEV-1", "repair"), ("DEV-1", "review")])
        sessions = self.repair_sessions(self.state()["history"][0]["run_dir"])
        self.assertIn("validation repairs 2 of 2", [s.get("repair_counter", {}).get("text") for s in sessions])


class RepinConfigTests(Harness):
    """`recover repin-config`: a paused batch adopts a changed configuration and runner commit."""

    def setUp(self):
        super().setUp()
        self.identity = {"commit": "a" * 40, "dirty": False}
        patcher = patch("linear_runner.config.runner_identity", side_effect=lambda *args: dict(self.identity))
        patcher.start(); self.addCleanup(patcher.stop)
        self.edit_project(lambda project: project["checks"].append(dict(EMPTY_CHECK)))

    def edit_project(self, change):
        path = self.home / "projects" / "fixture.json"
        project = json.loads(path.read_text()); change(project); path.write_text(json.dumps(project))

    def edit_batch(self, change):
        batch = json.loads(self.batch.read_text()); change(batch); self.batch.write_text(json.dumps(batch))

    def allow_empty(self, project):
        next(c for c in project["checks"] if c["name"] == "pytest-extended")["allow_empty"] = True

    def repin(self, **kwargs):
        kwargs.setdefault("reason", "pytest-extended may select nothing after the tests moved")
        kwargs.setdefault("authorized_by", "Owner")
        config = load_config(self.batch, self.home)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with project_lock(self.state_dir / "controller.lock"):
            return recovery.recover_repin_config(config, self.linear, **kwargs)

    def test_an_empty_stop_marker_gets_the_repin_as_its_reason(self):
        # s28-impl-20261002 (W-303): the refusal after a re-pin read "STOP marker present ('')".
        self.launch()  # pauses: the fixture's extended check selects nothing
        marker = self.state_dir / "STOP"
        marker.write_text("")  # as the unit's ExecStopPost or an earlier `runner.py stop` leaves it
        with self.assertRaisesRegex(LaunchError, r"STOP marker present \(it is empty and names no reason: it was "
                                                 r"written by the unit's ExecStopPost or by `runner.py stop` of a "
                                                 r"runner before 2\.5\.0\); inspect `status`"):
            self.launch()
        self.edit_project(self.allow_empty)
        record = self.repin()
        self.assertRegex(marker.read_text(), rf"^The batch was stopped when recovery {record['id']} \(repin-config\) "
                                             r"re-pinned its configuration at 20\d\d-.*\.\n$")
        self.assertEqual(record["stop_marker_sha256"], hashlib.sha256(marker.read_bytes()).hexdigest())
        with self.assertRaisesRegex(LaunchError, rf"STOP marker present \('The batch was stopped when recovery "
                                                 rf"{record['id']} \(repin-config\) re-pinned its configuration at "):
            self.launch()
        # A marker that names its reason is left alone.
        marker.write_text("Held by the owner.\n")
        self.identity = {"commit": "c" * 40, "dirty": False}
        self.repin()
        self.assertEqual(marker.read_text(), "Held by the owner.\n")

    def test_canary_sequence_repin_then_revalidate_then_launch(self):
        self.hooks[("DEV-1", "repair")] = self.blocked(times=1)
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        before = self.state()
        self.assertEqual((before["active"]["step"], before["active"]["repairs"]), ("repair", 1))
        old_sha = before["config_sha256"]
        # The owner allows the empty selection and updates the runner.
        self.edit_project(self.allow_empty)
        self.identity = {"commit": "b" * 40, "dirty": False}
        with self.assertRaisesRegex(Exception, "changed since .* was pinned.*recover repin-config"):
            self.recover("revalidate")
        args = ["--batch", str(self.batch), "--home", str(self.home), "--reason", "allow the empty extended tier",
                "--authorized-by", "Owner"]
        with patch.object(cli_module, "LinearClient", lambda *a, **k: self.linear), \
                patch("sys.stdout") as stdout:
            main(["recover", "repin-config", *args])
        record = json.loads("".join(call.args[0] for call in stdout.write.call_args_list))
        details = record["details"]
        self.assertEqual(record["kind"], "repin-config")
        self.assertEqual(details["old_config_sha256"], old_sha)
        self.assertEqual(details["runner"], {"old": {"commit": "a" * 40, "dirty": False},
                                             "new": {"commit": "b" * 40, "dirty": False}})
        self.assertEqual(details["changes"], ["checks[pytest-extended].allow_empty: absent → true",
                                              f'runner.commit: "{"a" * 40}" → "{"b" * 40}"'])
        self.assertEqual((details["changed_checks"], details["active"]), (["pytest-extended"], {"issue": "DEV-1", "step": "repair"}))
        state = self.state()
        self.assertEqual(state["config_sha256"], details["new_config_sha256"])
        self.assertIsNone(state.get("pending_recovery"))  # applied, never pending
        self.assertEqual(state["config_repins"][0]["changes"], details["changes"])
        self.assertEqual((state["history"], state["active"]["repairs"], state["blocks"]),
                         (before["history"], 1, before["blocks"]))  # nothing erased or reset
        pinned = json.loads((self.state_dir / "resolved-config.json").read_text())
        self.assertEqual(pinned["config_sha256"], details["new_config_sha256"])
        self.assertEqual(json.loads(Path(details["previous_resolved_config"]).read_text())["config_sha256"], old_sha)
        with self.assertRaisesRegex(LaunchError, "paused"):
            self.launch(clear_stop=True)  # a paused batch still needs the recovery its state calls for
        revalidate = self.recover("revalidate")
        self.assertEqual(revalidate["config_sha256"], details["new_config_sha256"])
        entry = self.launch()
        self.assertEqual(entry["started"]["outcome"], "complete")
        self.assertEqual(self.calls[:3], [("DEV-1", "implement"), ("DEV-1", "repair"), ("DEV-1", "review")])
        # The validation DEV-1 was accepted on, as the state records it: validation directory names
        # do not sort by time within one second (W-192).
        final = json.loads((Path(self.state()["history"][0]["validation_dir"]) / "checks.json").read_text())
        self.assertEqual([(r["name"], r["status"]) for r in final], [("output", "passed"), ("pytest-extended", "empty")])
        latest = json.loads((self.state_dir / "preflight.json").read_text())
        self.assertEqual(latest["identities"]["config"]["fingerprint"], details["new_config_sha256"])
        entries = verify_log(self.state_dir)
        self.assertEqual([(e["event"], e.get("kind")) for e in entries],
                         [("recorded", "repin-config"), ("recorded", "revalidate"), ("consumed", "revalidate")])
        self.assertEqual(entries[0]["details"]["changes"], details["changes"])

    def test_cancel_withdraws_a_pending_recovery_after_the_configuration_changed(self):
        """split-20260925: with a recovery pending and the batch edited, `cancel` refused
        (configuration changed) and `repin-config` refused (a recovery is pending)."""
        self.hooks[("DEV-1", "repair")] = self.blocked(times=1)
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        pending = self.recover("revalidate")
        self.edit_project(self.allow_empty)
        with self.assertRaisesRegex(RecoveryError, "is pending"):
            self.repin()
        args = ["--batch", str(self.batch), "--home", str(self.home), "--reason", "recorded before allow_empty",
                "--authorized-by", "Owner"]
        with patch.object(cli_module, "LinearClient", return_value=self.linear), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            main(["recover", "cancel", *args])
        self.assertEqual(json.loads(out.getvalue())["id"], pending["id"])
        state = self.state()
        self.assertIsNone(state["pending_recovery"])
        self.assertEqual(state["recoveries"][0]["cancelled"]["reason"], "recorded before allow_empty")
        self.repin()
        self.recover("revalidate")
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual([(e["event"], e.get("kind")) for e in verify_log(self.state_dir)],
                         [("recorded", "revalidate"), ("cancelled", None), ("recorded", "repin-config"),
                          ("recorded", "revalidate"), ("consumed", "revalidate")])

    def test_repinned_evidence_is_the_accepted_validation_when_validations_share_a_second(self):
        """W-192, made deterministic: every runner id falls in one UTC second and each later id
        sorts *before* the earlier ones, as a fast run produces about half the time. The newest
        directory name is then the pre-repin validation; the state must still name the
        post-repin one that DEV-1 was accepted on."""
        counter = itertools.count()
        same_second = lambda: f"20260101T000000Z-{0xFFFFFFFF - next(counter):08x}"
        with patch.object(runner_module, "run_id", same_second):
            self.hooks[("DEV-1", "repair")] = self.blocked(times=1)
            self.assertEqual(self.launch()["started"]["outcome"], "blocked")
            self.edit_project(self.allow_empty)
            self.repin()
            revalidate = self.recover("revalidate")
            self.assertEqual(self.launch(stop_after=["DEV-1"])["started"]["outcome"], "checkpoint")
        statuses = lambda directory: [(r["name"], r["status"])
                                      for r in json.loads((Path(directory) / "checks.json").read_text())]
        run = Path(self.state()["history"][0]["run_dir"])
        by_name = sorted(run.glob("validation-*"))
        self.assertEqual(len(by_name), 2)  # before the repin, and after the revalidation
        # The name-newest directory is the validation revalidate started from, before the repin.
        self.assertEqual(revalidate["details"]["previous_validation"], str(by_name[-1]))
        self.assertEqual(statuses(by_name[-1]), [("output", "passed"), ("pytest-extended", "failed")])
        accepted = self.state()["history"][0]["validation_dir"]
        self.assertEqual(accepted, str(by_name[0]))
        self.assertEqual(statuses(accepted), [("output", "passed"), ("pytest-extended", "empty")])

    def test_identity_changes_are_refused(self):
        self.launch(stop_after=["DEV-1"])
        cases = [
            (lambda: self.edit_batch(lambda b: b.update(issues=["DEV-2", "DEV-1", "DEV-3"])), "the issue allowlist and its order"),
            (lambda: self.edit_batch(lambda b: b.update(branch="runner/other")), "the branch"),
            (lambda: self.edit_batch(lambda b: b.update(worktree=str(self.root / "other"))), "the worktree"),
            (lambda: self.edit_project(lambda p: p.update(linear_project="Other project")), "the Linear project"),
        ]
        for change, label in cases:
            original = (self.batch.read_text(), (self.home / "projects" / "fixture.json").read_text())
            with self.subTest(label=label):
                change()
                self.edit_project(self.allow_empty)
                with self.assertRaisesRegex(RecoveryError, f"cannot change .*{label}.*new batch id"):
                    self.repin()
            self.batch.write_text(original[0]); (self.home / "projects" / "fixture.json").write_text(original[1])
        self.edit_project(self.allow_empty)
        self.linear.resolve_project = lambda name: "another-project-id"
        with self.assertRaisesRegex(RecoveryError, "resolves the project/assignee names to"):
            self.repin()
        self.assertFalse(list(self.state_dir.glob("resolved-config-before-*")))
        self.assertNotIn("config_repins", self.state())

    def test_append_issues_extends_a_finished_batch(self):
        # W-282: a follow-up issue (a notebook, a rename) needed its own batch, branch and worktree.
        self.edit_project(self.allow_empty)
        entry = self.launch()
        self.assertEqual((entry["started"]["outcome"], self.done()), ("complete", ["DEV-1", "DEV-2", "DEV-3"]))
        before = self.state()
        self.linear.add_issue("DEV-4")
        self.edit_batch(lambda b: b.update(issues=["DEV-1", "DEV-2", "DEV-3", "DEV-4"], terminal_issue="DEV-4"))
        with self.assertRaisesRegex(RecoveryError, "The allowlist gained DEV-4 at its end; pass --append-issues"):
            self.repin(reason="Add the follow-up notebook")
        self.assertEqual(self.state(), before)
        record = self.repin(reason="Add the follow-up notebook", append_issues=True)
        self.assertEqual((record["kind"], record["details"]["appended_issues"]), ("repin-config", ["DEV-4"]))
        self.assertIn("issues", " ".join(record["details"]["changes"]))
        state = self.state()
        self.assertEqual(state["identity"]["issues"], ["DEV-1", "DEV-2", "DEV-3", "DEV-4"])
        self.assertEqual(state["history"], before["history"])  # history, usage and evidence stay
        self.assertEqual(state["config_repins"][-1]["appended_issues"], ["DEV-4"])
        logged = verify_log(self.state_dir)[-1]
        self.assertEqual((logged["authorized_by"], logged["reason"]), ("Owner", "Add the follow-up notebook"))
        calls = len(self.calls)
        entry = self.launch(clear_stop=True)
        self.assertEqual((entry["started"]["outcome"], self.done()), ("complete", ["DEV-1", "DEV-2", "DEV-3", "DEV-4"]))
        self.assertEqual(self.calls[calls:], [("DEV-4", "implement"), ("DEV-4", "review")])
        # The new terminal issue gets the batch-finished comment.
        self.assertTrue(self.linear.last("DEV-4", "batch-finished"))

    def test_append_issues_at_a_checkpoint_and_its_refusals(self):
        self.edit_project(self.allow_empty)
        self.launch(stop_after=["DEV-1"])
        self.assertEqual(self.done(), ["DEV-1"])
        self.linear.add_issue("DEV-4")
        refused = [(["DEV-1", "DEV-2", "DEV-4", "DEV-3"], "the issue allowlist and its order"),   # inserted
                   (["DEV-2", "DEV-1", "DEV-3", "DEV-4"], "the issue allowlist and its order"),   # reordered
                   (["DEV-1", "DEV-2", "DEV-4"], "the issue allowlist and its order")]            # replaced
        original = self.batch.read_text()
        for issues, label in refused:
            with self.subTest(issues=issues):
                self.edit_batch(lambda b: b.update(issues=issues, terminal_issue=issues[-1]))
                with self.assertRaisesRegex(RecoveryError, "--append-issues adopts issues added at the end"):
                    self.repin(append_issues=True)
                with self.assertRaisesRegex(RecoveryError, f"cannot change .*{label}.*new batch id"):
                    self.repin()
            self.batch.write_text(original)
        with self.assertRaisesRegex(RecoveryError, "--append-issues adopts issues added at the end"):
            self.repin(append_issues=True)  # the allowlist is unchanged
        self.edit_batch(lambda b: b.update(issues=["DEV-1", "DEV-2", "DEV-3", "DEV-4"], terminal_issue="DEV-4"))
        self.assertEqual(self.repin(append_issues=True)["details"]["appended_issues"], ["DEV-4"])
        entry = self.launch(clear_stop=True)
        self.assertEqual((entry["started"]["outcome"], self.done()), ("complete", ["DEV-1", "DEV-2", "DEV-3", "DEV-4"]))

    def test_reorder_unclaimed_inserts_an_issue_before_an_unclaimed_one(self):
        # W-343: in s29-amend-20261005 W-340 had to run before the unclaimed W-333, and only
        # --append-issues existed, so W-333 was made to wait for W-340 in Linear.
        self.linear.add_issue("DEV-4")
        self.edit_project(self.allow_empty)
        self.launch(stop_after=["DEV-1"])
        self.assertEqual(self.done(), ["DEV-1"])
        before = self.state()
        self.edit_batch(lambda b: b.update(issues=["DEV-1", "DEV-2", "DEV-4", "DEV-3"]))
        with self.assertRaisesRegex(RecoveryError, "cannot change .*the issue allowlist and its order"):
            self.repin()
        record = self.repin(reason="DEV-4 must land before DEV-3", reorder_unclaimed=True)
        self.assertEqual((record["details"]["appended_issues"], record["details"]["moved_issues"]), (["DEV-4"], []))
        state = self.state()
        self.assertEqual(state["identity"]["issues"], ["DEV-1", "DEV-2", "DEV-4", "DEV-3"])
        self.assertEqual(state["history"], before["history"])
        self.assertEqual(state["config_repins"][-1]["appended_issues"], ["DEV-4"])
        entry = self.launch(clear_stop=True)
        self.assertEqual((entry["started"]["outcome"], self.done()), ("complete", ["DEV-1", "DEV-2", "DEV-4", "DEV-3"]))

    def test_reorder_unclaimed_moves_unclaimed_issues_and_its_refusals(self):
        self.linear.add_issue("DEV-4")
        self.edit_project(self.allow_empty)
        self.launch(stop_after=["DEV-1"])
        original = self.batch.read_text()
        refused = [(["DEV-2", "DEV-1", "DEV-3"], r"keeps the allowlist up to its last claimed issue \(DEV-1\)"),
                   (["DEV-4", "DEV-1", "DEV-2", "DEV-3"], r"position 1 holds DEV-4 instead of DEV-1"),
                   (["DEV-1", "DEV-3"], "never removes an issue; the batch file drops DEV-2"),
                   (["DEV-1", "DEV-2", "DEV-3"], "the batch file changes neither")]
        for issues, message in refused:
            with self.subTest(issues=issues):
                self.edit_batch(lambda b: b.update(issues=issues))
                state = self.state()
                with self.assertRaisesRegex(RecoveryError, message):
                    self.repin(reorder_unclaimed=True)
                self.assertEqual(self.state(), state)
                self.assertFalse(list(self.state_dir.glob("resolved-config-before-*")))
            self.batch.write_text(original)
        # A deferred issue counts as claimed: nothing before it may move.
        state = self.state(); state["deferred"] = {"DEV-2": {"event": "review_blocked"}}
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.edit_batch(lambda b: b.update(issues=["DEV-1", "DEV-3", "DEV-2"]))
        with self.assertRaisesRegex(RecoveryError, r"last claimed issue \(DEV-2\)"):
            self.repin(reorder_unclaimed=True)
        state["deferred"] = {}; (self.state_dir / "state.json").write_text(json.dumps(state))
        # An unclaimed issue that is started in Linear is not moved.
        self.edit_batch(lambda b: b.update(issues=["DEV-1", "DEV-3", "DEV-2"]))
        self.linear.others["DEV-3"].update(status="In Progress", statusType="started")
        with self.assertRaisesRegex(RecoveryError, "DEV-2 is started in Linear|DEV-3 is started in Linear"):
            self.repin(reorder_unclaimed=True)
        self.linear.others["DEV-3"].update(status="Todo", statusType="unstarted")
        record = self.repin(reorder_unclaimed=True)
        self.assertEqual((record["details"]["appended_issues"], record["details"]["moved_issues"]), ([], ["DEV-3", "DEV-2"]))
        entry = self.launch(clear_stop=True)
        self.assertEqual((entry["started"]["outcome"], self.done()), ("complete", ["DEV-1", "DEV-3", "DEV-2"]))

    def test_insert_issues_edits_only_the_batch_file(self):
        def insert(*extra):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(["insert-issues", "--batch", str(self.batch), "--home", str(self.home), *extra])
            return json.loads(out.getvalue())
        before = json.loads(self.batch.read_text())
        report = insert("--issues", "DEV-4", "DEV-5", "--before", "DEV-3", "--implement-timeout", "10800")
        after = json.loads(self.batch.read_text())
        self.assertEqual(after["issues"], ["DEV-1", "DEV-2", "DEV-4", "DEV-5", "DEV-3"])
        self.assertEqual(after["phase_overrides"], {i: {"implement": {"timeout_seconds": 10800}} for i in ("DEV-4", "DEV-5")})
        self.assertEqual({k: v for k, v in after.items() if k not in ("issues", "phase_overrides")},
                         {k: v for k, v in before.items() if k not in ("issues", "phase_overrides")})
        self.assertIn("--reorder-unclaimed", report["next"])
        load_config(self.batch, self.home)  # the edited file still loads (validate-config)
        report = insert("--issues", "DEV-6", "--terminal-issue", "DEV-6")
        after = json.loads(self.batch.read_text())
        self.assertEqual((after["issues"][-1], after["terminal_issue"]), ("DEV-6", "DEV-6"))
        self.assertIn("--append-issues", report["next"])
        edited = self.batch.read_text()
        for extra in (["--issues", "DEV-2"], ["--issues", "DEV-7", "--before", "DEV-9"],
                      ["--issues", "DEV-7", "--terminal-issue", "DEV-8"]):
            with self.subTest(extra=extra), patch("sys.stderr"), self.assertRaises(SystemExit):
                insert(*extra)
            self.assertEqual(self.batch.read_text(), edited)

    def test_preconditions(self):
        with self.assertRaisesRegex(RecoveryError, "no pinned state"):
            self.repin()
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        with self.assertRaisesRegex(RecoveryError, "unchanged since they were pinned"):
            self.repin()
        self.edit_project(self.allow_empty)
        with self.assertRaisesRegex(RecoveryError, "--authorized-by"):
            self.repin(authorized_by="")
        # A recovery recorded against the pinned configuration must be cancelled first.
        self.edit_project(lambda p: next(c for c in p["checks"] if c["name"] == "pytest-extended").pop("allow_empty"))
        self.recover("resume")
        self.edit_project(self.allow_empty)
        with self.assertRaisesRegex(RecoveryError, "is pending .* cancel it"):
            self.repin()
        self.edit_project(lambda p: next(c for c in p["checks"] if c["name"] == "pytest-extended").pop("allow_empty"))
        self.recover("cancel")
        self.edit_project(self.allow_empty)
        # Only while paused or stopped, and never with a live supervisor.
        write_json(self.state_dir / "supervisor.json", {"launch_id": "L-live", "pid": os.getpid(), "status": "running"})
        with self.assertRaisesRegex(RecoveryError, "still running"):
            self.repin()
        write_json(self.state_dir / "supervisor.json", {"launch_id": "L-live", "pid": os.getpid(), "status": "exited"})
        path = self.state_dir / "state.json"
        state = json.loads(path.read_text()); state["phase"] = "supervising"; path.write_text(json.dumps(state))
        (self.state_dir / "STOP").unlink()
        with self.assertRaisesRegex(RecoveryError, "paused or stopped"):
            self.repin()
        (self.state_dir / "STOP").write_text("held")
        self.assertEqual(self.repin()["details"]["changed_checks"], ["pytest-extended"])

    def test_changed_check_evidence_is_invalidated_and_the_batch_continues(self):
        self.edit_project(self.allow_empty)
        self.assertEqual(self.launch(stop_after=["DEV-1"])["started"]["outcome"], "checkpoint")
        cache = json.loads((self.state_dir / "check-cache.json").read_text())
        self.assertEqual(sorted(cache), ["output", "pytest-extended"])
        self.edit_project(lambda p: p["checks"][0].update(inputs=["result.txt", "README.md"]))
        record = self.repin()
        details = record["details"]
        self.assertEqual((details["changed_checks"], details["invalidated_check_evidence"], details["active"]),
                         (["output"], ["output"], None))
        self.assertEqual(sorted(json.loads((self.state_dir / "check-cache.json").read_text())), ["pytest-extended"])
        self.assertEqual(len(list(self.state_dir.glob("check-cache-before-R-*.json"))), 1)
        self.assertEqual(details["changes"], ['checks[output].inputs: ["result.txt"] → ["result.txt", "README.md"]'])
        # A stopped batch continues on the re-pinned configuration; history is kept.
        entry = self.launch(clear_stop=True)
        self.assertEqual((entry["started"]["outcome"], self.done()), ("complete", ["DEV-1", "DEV-2", "DEV-3"]))
        self.assertEqual(self.state()["history"][0]["issue_id"], "DEV-1")

    def test_changed_checks_are_refused_after_validation(self):
        self.edit_project(lambda p: p["checks"].remove(next(c for c in p["checks"] if c["name"] == "pytest-extended")))
        self.hooks[("DEV-1", "review")] = self.blocked(times=1)
        self.launch()
        self.assertEqual(self.state()["active"]["step"], "review")
        self.edit_project(lambda p: p["checks"][0].update(inputs=["result.txt", "README.md"]))
        with self.assertRaisesRegex(RecoveryError, "at step 'review' with evidence validated by the pinned checks"):
            self.repin()
        # A change that leaves the checks alone (here only the runner commit) is fine there.
        self.edit_project(lambda p: p["checks"][0].update(inputs=["result.txt"]))
        self.identity = {"commit": "c" * 40, "dirty": True}
        record = self.repin()
        self.assertEqual(record["details"]["changes"], [f'runner.commit: "{"a" * 40}" → "{"c" * 40}"',
                                                        "runner.dirty: false → true"])
        self.recover("review")
        self.assertEqual(self.launch()["started"]["outcome"], "complete")


class OnBlockPolicyTests(Harness):
    BATCH = {"supervision": {"on_block": "continue_independent", "report_issues": ["TRACK-1"]}}

    def test_default_stop_without_a_rule_pauses_the_batch(self):
        home, batch = make_home(self.root, self.repo, batch={"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3"})
        self.batch = batch
        self.assertEqual(self.make_runner().config["supervision"]["on_block"], "stop")
        self.hooks[("DEV-1", "implement")] = self.blocked()
        self.assertEqual(self.launch()["started"], {"pid": os.getpid(), "exit_code": 0, "outcome": "blocked"})
        state = self.state()
        self.assertEqual((state["phase"], state["active"]["issue_id"], self.done()), ("paused", "DEV-1", []))
        self.assertNotIn("deferred", state)
        self.assertEqual(self.calls, [("DEV-1", "implement")])

    def test_explicit_continue_independent_defers_and_independent_issues_continue(self):
        self.linear.others["DEV-3"]["relations"] = {"blockedBy": [{"id": "DEV-1"}]}
        self.hooks[("DEV-1", "implement")] = self.blocked()
        entry = self.launch()
        self.assertEqual(entry["started"]["outcome"], "partial")
        self.assertEqual(self.done(), ["DEV-2"])
        state = self.state()
        self.assertEqual(state["deferred"]["DEV-1"]["policy"], "on_block=continue_independent")
        self.assertTrue(state["deferred"]["DEV-1"]["park"]["parked_ref"].startswith("refs/linear-runner/parked/fixture/DEV-1/"))
        self.assertNotIn("rule_applications", state)
        self.assertEqual([e["event"] for e in verify_log(self.state_dir)], ["deferred"])
        self.assertEqual(self.linear.kinds("DEV-1"), ["claim", "deferred", "run-summary"])
        self.assertTrue(self.linear.last("DEV-1", "deferred").startswith("DEV-1 was set aside after it blocked"))
        self.assertEqual(self.linear.kinds("TRACK-1"), ["batch-finished"])
        self.assertEqual(self.linear.kinds("DEV-3")[-1], "batch-finished")
        self.assertIn("Set aside: DEV-1.", self.linear.last("TRACK-1", "batch-finished"))

    def test_batch_level_failures_still_stop(self):
        self.linear.others["DEV-2"]["assigneeId"] = "someone-else"
        entry = self.launch()
        self.assertEqual((entry["started"]["exit_code"], entry["started"]["outcome"]), (0, "blocked"))
        self.assertEqual(self.done(), ["DEV-1"])
        self.assertEqual(self.state()["phase"], "paused")


class DecisionRuleTests(Harness):  # on_block defaults to stop

    def test_default_stop_with_matching_defer_rule_defers(self):
        self.linear.data["description"] += rule_block()
        self.hooks[("DEV-1", "implement")] = self.blocked()
        self.launch()
        self.assertEqual(self.state()["phase"], "paused")  # one block does not match min_count 2
        self.recover("resume", then="continue")
        entry = self.launch()
        self.assertEqual(entry["started"]["outcome"], "partial")
        state = self.state()
        application = state["rule_applications"][0]
        rule = parse_rules(rule_block())[0]
        self.assertTrue(rule["id"].startswith("rule-"))
        self.assertEqual((application["rule"]["text"], application["blocks"], application["matched_criteria"]),
                         ("defer issue when worker blocked 2 times on the same criterion", ["DEV-1#1", "DEV-1#2"],
                          ["Produce validated output"]))
        self.assertEqual((state["deferred"]["DEV-1"]["rule"], state["deferred"]["DEV-1"]["rule_text"]),
                         (rule["id"], rule["text"]))
        self.assertEqual(self.done(), ["DEV-2", "DEV-3"])
        self.assertEqual([e["event"] for e in verify_log(self.state_dir)],
                         ["recorded", "consumed", "rule_applied", "deferred"])

    def test_stop_batch_rule_overrides_the_continue_default(self):
        self.linear.data["description"] += rule_block("stop batch when worker blocked 1 time")
        self.hooks[("DEV-1", "implement")] = self.blocked()
        home, batch = make_home(self.root, self.repo, batch={"issues": ["DEV-1", "DEV-2", "DEV-3"], "terminal_issue": "DEV-3",
                                                              "supervision": {"on_block": "continue_independent"}})
        self.batch = batch  # the policy alone would defer DEV-1
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        self.assertEqual((self.state()["phase"], self.done()), ("paused", []))
        self.assertEqual(self.state()["rule_applications"][0]["rule"]["text"], "stop batch when worker blocked 1 time")

    def test_invalid_rule_block_fails_preflight(self):
        self.linear.others["DEV-2"]["description"] += rule_block("# fine\naccept issue when worker blocked 1 time")
        with self.assertRaisesRegex(LaunchError, "invalid decision rules: linear-runner-rules line 2: "
                                                 "'accept issue when worker blocked 1 time' is not a rule"):
            self.launch()

    def test_parse_valid_lines(self):
        text = ("# comments and blank lines are ignored\n\n"
                "Defer Issue when Worker Blocked 2 times on the same criterion\n"
                "stop batch  when review blocked 1 time\n"
                'defer issue when review blocked 3 times on "A <issue id="x">DEV-2</issue>"\n'
                "defer issue when worker blocked 1 time")
        rules = parse_rules("- [ ] A <issue id=\"x\">DEV-2</issue>" + rule_block(text), ['A <issue id="x">DEV-2</issue>'])
        self.assertEqual([r["text"] for r in rules], [
            "defer issue when worker blocked 2 times on the same criterion",
            "stop batch when review blocked 1 time",
            'defer issue when review blocked 3 times on "A <issue id="x">DEV-2</issue>"',
            "defer issue when worker blocked 1 time"])
        self.assertEqual([(r["when"], r["then"]["action"]) for r in rules[:3]], [
            ({"event": "worker_blocked", "min_count": 2, "same_criterion": True}, "defer_issue"),
            ({"event": "review_blocked", "min_count": 1}, "stop_batch"),
            ({"event": "review_blocked", "min_count": 3, "criterion": 'A <issue id="x">DEV-2</issue>'}, "defer_issue")])
        # The id depends only on the normalized text, so it is stable across spacing and case.
        self.assertEqual(parse_rules(rule_block("DEFER ISSUE  when worker blocked 2 TIMES on the same criterion"))[0]["id"],
                         rules[0]["id"])
        self.assertEqual(parse_rules("No rules here"), [])

    def test_each_invalid_form_names_the_line(self):
        cases = [("accept issue when worker blocked 1 time", "line 1: 'accept issue when worker blocked 1 time' is not a rule"),
                 ("defer issue when tests failed 1 time", "is not a rule; expected: <action> when <event>"),
                 ("defer issue when worker blocked twice", "is not a rule"),
                 ("defer issue when worker blocked 0 times", "the count must be at least 1"),
                 ("defer issue when worker blocked 2 time", "write '1 time' or '2 times'"),
                 ("defer issue when worker blocked 1 times", "write '1 time' or '2 times'"),
                 ("defer issue when worker blocked 1 time on the same criteria", "is not a rule"),
                 ("defer issue when worker blocked 1 time on A", "is not a rule"),
                 ('defer issue when worker blocked 1 time on "a"', '"a" is not an unchecked criterion'),
                 ("defer issue when worker blocked 1 time\ndefer issue when worker blocked 1 time", "line 2: .* repeats an earlier rule"),
                 ('{"version": 1}', "line 1: '{\"version\": 1}' is not a rule")]
        for text, error in cases:
            with self.subTest(text=text), self.assertRaisesRegex(RuleError, error):
                parse_rules(rule_block(text), ["A"])
        with self.assertRaisesRegex(RuleError, "more than one"):
            parse_rules(rule_block() + rule_block())
        with self.assertRaisesRegex(RuleError, "no well-formed"):
            parse_rules("see linear-runner-rules below")

    def test_evaluate_exact_matches(self):
        rules = parse_rules(rule_block(RULES), ["A", "B"])
        blocks = [{"id": "1", "event": "worker_blocked", "unsatisfied": ["A", "B"]},
                  {"id": "2", "event": "review_blocked", "unsatisfied": ["A"]},
                  {"id": "3", "event": "worker_blocked", "unsatisfied": ["B"]}]
        self.assertIsNone(evaluate(rules, blocks[:2]))
        self.assertEqual(evaluate(rules, blocks)["matched_criteria"], ["B"])
        self.assertIsNone(evaluate(rules, [dict(blocks[0], unsatisfied=["A"]), dict(blocks[2])]))
        exact = parse_rules(rule_block('stop batch when review blocked 1 time on "A"'), ["A"])
        self.assertEqual(evaluate(exact, blocks)["rule"]["then"]["action"], "stop_batch")
        self.assertIsNone(evaluate(parse_rules(rule_block('stop batch when review blocked 1 time on "B"'), ["B"]), blocks))


RENDERER = """
import hashlib, json, os, pathlib
context = pathlib.Path(os.environ['RUNNER_DELIVERY_CONTEXT']); data = json.loads(context.read_text())
packet = context.parent / 'packet'; packet.mkdir()
(packet / 'review.html').write_text('<p>report</p>')
commit = data['commit'] if os.environ.get('FIXTURE_REVISION') != 'wrong' else 'f' * 40
(packet / 'manifest.json').write_text(json.dumps({'code_commit': commit,
    'report_sha256': hashlib.sha256((packet / 'review.html').read_bytes()).hexdigest()}))
(packet / 'browser.json').write_text(json.dumps({'passed': True}))
"""
INTEGRITY = {"required_checks": ["output"], "manifest": "packet/manifest.json", "revision_field": "code_commit",
             "file_hashes": {"report_sha256": "review.html"}, "true_fields": [{"file": "browser.json", "field": "passed"}]}


class DeliveryIntegrityTests(Harness):
    PROJECT = {"delivery_checks": [{"cwd": ".", "command": ["${python}", "-c", RENDERER]}], "delivery_integrity": INTEGRITY}

    def test_generic_integrity_passes_and_is_hashed_into_lifecycle(self):
        self.launch(stop_after=["DEV-1"])
        run = Path(self.state()["history"][0]["run_dir"])
        integrity = json.loads((run / "delivery" / "integrity.json").read_text())
        self.assertTrue(integrity["passed"])
        self.assertEqual(integrity["validation_checks"], ["output"])
        self.assertIn("review.html", integrity["files_sha256"])
        readback = json.loads((self.state_dir / "lifecycle" / "DEV-1" / "readback.json").read_text())
        self.assertIn("delivery/integrity.json", readback["files_sha256"])
        context = json.loads((run / "delivery" / "context.json").read_text())
        self.assertEqual(context["issue_run_dir"], str(run))
        done = self.linear.last("DEV-1", "done")
        self.assertIn(f"**Deliverables to review**\n- {run / 'delivery' / 'packet' / 'review.html'} — file from the "
                      "delivery packet", done)

    def test_wrong_revision_blocks_before_review(self):
        with patch.dict(os.environ, {"FIXTURE_REVISION": "wrong"}):
            self.launch()
        state = self.state()
        self.assertEqual((state["phase"], state["active"]["step"]), ("paused", "delivery"))
        self.assertEqual(state["blocks"]["DEV-1"][0]["event"], "delivery_failed")
        self.assertNotIn(("DEV-1", "review"), self.calls)

    def test_verify_delivery_rejects_each_integrity_failure(self):
        from linear_runner.config import file_sha256 as sha256
        from linear_runner.engine.delivery import DeliveryError, verify_delivery
        directory = self.root / "delivery"; (directory / "packet").mkdir(parents=True)
        log = self.root / "check.log"; log.write_text("ok")
        records = [{"name": "output", "exit_code": 0, "log": str(log), "sha256": sha256(log)}]
        packet = directory / "packet"
        (packet / "review.html").write_text("x")
        write_json(packet / "browser.json", {"passed": True})
        def manifest(**changes):
            write_json(packet / "manifest.json", dict({"code_commit": "c" * 40, "report_sha256": sha256(packet / "review.html")}, **changes))
        manifest()
        self.assertEqual(verify_delivery(INTEGRITY, directory, "c" * 40, records)["commit"], "c" * 40)
        cases = [
            (lambda: None, dict(INTEGRITY, required_checks=["docs"]), "required check"),
            (lambda: log.write_text("edited"), INTEGRITY, "log is missing or altered"),
            (lambda: manifest(code_commit="d" * 40), INTEGRITY, "committed revision"),
            (lambda: manifest(report_sha256="0"), INTEGRITY, "SHA-256"),
            (lambda: write_json(packet / "browser.json", {"passed": "yes"}), INTEGRITY, "is not true"),
            (lambda: (packet / "manifest.json").unlink(), INTEGRITY, "manifest is missing"),
            (lambda: None, dict(INTEGRITY, manifest="../outside.json"), "escapes"),
        ]
        for mutate, spec, error in cases:
            with self.subTest(error=error):
                log.write_text("ok"); manifest(); write_json(packet / "browser.json", {"passed": True})
                mutate()
                with self.assertRaisesRegex(DeliveryError, error):
                    verify_delivery(spec, directory, "c" * 40, records)


class BackendStartTests(Harness):
    """The ``backend_start.<backend>`` preflight step with the fake Codex executable."""

    def plan(self, **values):
        return fake_codex(self.root, **values)[1]

    def test_a_backend_that_cannot_start_stops_the_launch_before_any_claim(self):
        error = "Failed to read project hooks config file .codex/hooks.json: Not a directory (os error 20)"
        for values, expected in (({"start_error": error}, "Failed to read project hooks config file"),
                                 ({"start_error": None, "stderr_error": "Error: unknown option --approve-for-me"},
                                  "Error: unknown option --approve-for-me")):
            with self.subTest(values=values):
                self.plan(**values)
                with self.assertRaisesRegex(LaunchError, r"Preflight step 'backend_start\.codex' failed: Codex \(codex "
                                            rf"backend\) could not start in {self.repo}: .*{expected}"):
                    self.launch()
                self.assertFalse(self.calls)  # no model phase ...
                self.assertFalse(self.linear.writes); self.assertFalse(self.linear.posts)  # ... no claim or comment
                self.assertEqual(self.linear.data["status"], "Todo")
                self.assertFalse((self.state_dir / "state.json").exists())  # nothing dispatched or saved
                self.assertFalse((self.state_dir / "supervisor.json").exists())
                record = json.loads((self.state_dir / "preflight.json").read_text())
                step = record["steps"]["backend_start.codex"]
                self.assertFalse(record["passed"])
                self.assertEqual(step["status"], "failed")
                self.assertIn(expected, step["error"])

    def test_start_check_runs_the_worker_command_in_the_worktree_and_is_reused_while_unchanged(self):
        plan = self.plan()
        runner = self.make_runner()
        config = runner.config
        launches = itertools.count()

        def check(config=config, **kwargs):
            record = preflight(config, runner, launch_id=f"L-{next(launches)}", **kwargs)
            self.assertTrue(record["passed"])
            return record["steps"]["backend_start.codex"]

        first = check()
        self.assertEqual((first["status"], first["reused"], first["reason"]),
                         ("passed", False, "no previous preflight result"))
        calls = fake_codex_calls(plan)
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertEqual(calls[0]["cwd"], str(self.repo))
        self.assertEqual(argv[:4], ["exec", "--approve-for-me", "--add-dir", config["artifact_root"]])  # worker flags
        self.assertEqual(argv[argv.index("-C") + 1], str(self.repo))
        # The first selectable Codex model, at the lowest effort its catalog lists.
        self.assertEqual(argv[argv.index("--model") + 1], "astra")
        self.assertIn('model_reasoning_effort="medium"', argv)
        self.assertEqual(first["result"]["result"], {"ok": True})
        self.assertEqual(first["result"]["selection"]["from"], "DEV-1 implement (Implementation/Standard/implement)")
        self.assertEqual(first["result"]["usage_events"][0]["usage"], {"input_tokens": 12, "output_tokens": 3})

        second = check()
        self.assertEqual((second["reused"], second["reused_from"]), (True, "L-0"))
        self.assertEqual(len(fake_codex_calls(plan)), 1)  # not started again

        other = self.root / "other-codex"
        shutil.copy(fake_codex(self.root)[0], other)
        worktree = self.root / "other-worktree"
        git(self.repo, "worktree", "add", "-q", "-b", "runner/other", str(worktree))
        for change in ("version", "login", "executable", "worktree", "rerun"):
            with self.subTest(change=change):
                kwargs, changed = {}, config
                if change == "version":
                    self.plan(version="0.157.0")
                elif change == "login":
                    self.plan(login="Logged in using an API key")
                elif change == "executable":
                    changed = dict(config, codex=str(other))
                elif change == "worktree":
                    changed = dict(config, worktree=str(worktree))
                else:
                    kwargs = {"force": True}
                before = len(fake_codex_calls(plan))
                step = check(changed, **kwargs)
                self.assertFalse(step["reused"])
                self.assertEqual(step["reason"], "rerun requested (--rerun-preflight)" if change == "rerun"
                                 else "changed: backend:codex")
                self.assertEqual(len(fake_codex_calls(plan)), before + 1)
                if change == "worktree":
                    self.assertEqual(fake_codex_calls(plan)[-1]["cwd"], str(worktree))
                check(changed)  # the new result is reused in turn
                self.assertEqual(len(fake_codex_calls(plan)), before + 1)

    def test_no_pending_issue_starts_no_backend(self):
        for issue in (self.linear.data, *self.linear.others.values()):
            issue.update(status="Done", statusType="completed")
        runner = self.make_runner()
        record = preflight(runner.config, runner, launch_id="L-done")
        self.assertNotIn("backend_start.codex", record["steps"])
        self.assertEqual(fake_codex_calls(self.root / "fake-codex-plan.json"), [])


class PreflightBaselineTests(Harness):
    BATCH = {"supervision": {"baseline_checks": True}}
    PROJECT = {"identity_files": ["../fixture.lock"]}

    def test_baseline_checks_are_reused_only_for_unchanged_identities(self):
        (self.root / "home" / "fixture.lock").write_text("v1")
        (self.repo / "result.txt").write_text("ready"); git(self.repo, "add", "."); git(self.repo, "commit", "-qm", "fixture")
        runner = self.make_runner()
        first = preflight(runner.config, runner, launch_id="L-one")["steps"]["baseline_checks"]
        self.assertEqual((first["status"], first["reused"]), ("passed", False))
        second = preflight(runner.config, runner, launch_id="L-two")["steps"]["baseline_checks"]
        self.assertTrue(second["reused"]); self.assertEqual(second["reused_from"], "L-one")
        (self.root / "home" / "fixture.lock").write_text("v2")
        third = preflight(runner.config, runner, launch_id="L-three")["steps"]["baseline_checks"]
        self.assertEqual((third["reused"], third["reason"]), (False, "changed: fixtures"))
        (self.repo / "result.txt").write_text("broken"); git(self.repo, "commit", "-qam", "break")
        runner = self.make_runner()
        runner.state["last_commit"] = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(LaunchError, "Baseline check 'output' failed"):
            preflight(runner.config, runner, launch_id="L-four")
        record = json.loads((self.state_dir / "preflight.json").read_text())
        self.assertEqual(record["steps"]["baseline_checks"]["reason"], "changed: source")
        self.assertFalse(record["passed"])


class CatalogIdentityTests(Harness):
    """The model catalog step is reused while the catalog offers the same (W-303): the Codex
    CLI rewrites ``fetched_at`` and ``etag`` in its cache, and every launch of
    s28-impl-20261002 reported ``changed: model_catalog``."""

    def test_a_refreshed_catalog_with_the_same_models_is_not_a_change(self):
        path = self.root / "models.json"
        catalog = json.loads(path.read_text())
        def step(launch_id, **changes):
            path.write_text(json.dumps(dict(catalog, **changes)))
            runner = self.make_runner()
            return preflight(runner.config, runner, launch_id=launch_id)["steps"]["model_catalog"]
        first = step("L-one", fetched_at="2026-10-02T22:03:31Z", etag='W/"one"', client_version="0.160.0")
        self.assertEqual(first["reason"], "no previous preflight result")
        second = step("L-two", fetched_at="2026-10-02T23:03:55Z", etag='W/"two"', client_version="0.160.0")
        self.assertEqual((second["reused"], second["reason"]),
                         (True, "reused: model_catalog, config unchanged since L-one"))
        third = step("L-three", fetched_at="2026-10-03T00:38:57Z", etag='W/"two"', client_version="0.160.0",
                     models=catalog["models"] + [{"slug": "nova", "supported_reasoning_levels": [{"effort": "high"}]}])
        self.assertEqual((third["reused"], third["reason"]), (False, "changed: model_catalog"))

    def test_the_catalog_hash_covers_everything_but_the_fetch_bookkeeping(self):
        from linear_runner.backends.codex import catalog_sha256
        path = self.root / "catalog.json"
        self.assertIsNone(catalog_sha256(path))
        def sha(text):
            path.write_text(text)
            return catalog_sha256(path)
        base = sha('{"models": [{"slug": "astra"}], "client_version": "1", "fetched_at": "a", "etag": "b"}')
        self.assertEqual(base, sha('{"etag": "c", "fetched_at": "d", "client_version": "1", "models": [{"slug": "astra"}]}'))
        self.assertNotEqual(base, sha('{"models": [{"slug": "luna"}], "client_version": "1"}'))
        self.assertNotEqual(base, sha('{"models": [{"slug": "astra"}], "client_version": "2"}'))
        self.assertEqual(sha("not json"), hashlib.sha256(b"not json").hexdigest())


class ResumeBaselineTests(Harness):
    """Baseline checks never run over the active issue's own uncommitted work (split-20260925)."""
    BATCH = {"supervision": {"baseline_checks": True}}

    def setUp(self):
        super().setUp()
        (self.repo / "result.txt").write_text("ready"); git(self.repo, "add", "."); git(self.repo, "commit", "-qm", "ready")

    def test_resuming_an_active_issue_reuses_the_last_passing_baseline(self):
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.assertEqual(self.launch()["started"]["outcome"], "blocked")
        self.assertTrue(git(self.repo, "status", "--porcelain"))  # DEV-1's unfinished work
        first = json.loads((self.state_dir / "preflight.json").read_text())
        self.assertEqual(first["steps"]["baseline_checks"]["status"], "passed")
        self.recover("resume")
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        second = json.loads(next(self.state_dir.glob(f"preflight/{self.state()['recoveries'][0]['consumed']['launch_id']}.json"))
                            .read_text())["steps"]["baseline_checks"]
        self.assertEqual((second["status"], second["reused"], second["reused_from"]),
                         ("passed", True, first["launch_id"]))
        self.assertEqual(second["reason"], "reused: the worktree holds DEV-1's own uncommitted work; the last passing "
                                           f"result is from {first['launch_id']}")

    def test_without_an_earlier_pass_the_baseline_is_skipped_and_recorded(self):
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        (self.state_dir / "preflight.json").unlink()
        self.recover("resume")
        runner = self.make_runner()
        step = preflight(runner.config, runner, launch_id="L-resume")["steps"]["baseline_checks"]
        self.assertEqual((step["status"], step["reason"]),
                         ("skipped", "the worktree holds DEV-1's own uncommitted work, and no earlier result passed"))
        self.assertFalse((self.state_dir / "preflight" / "L-resume" / "baseline").exists())

    def test_a_pass_under_another_configuration_is_not_reused(self):
        self.hooks[("DEV-1", "implement")] = self.blocked(times=1)
        self.launch()
        path = self.state_dir / "preflight.json"
        record = json.loads(path.read_text())
        record["steps"]["baseline_checks"]["identity"]["config"] = "0" * 64  # passed before a repin-config
        path.write_text(json.dumps(record))
        self.recover("resume")
        runner = self.make_runner()
        step = preflight(runner.config, runner, launch_id="L-repinned")["steps"]["baseline_checks"]
        self.assertEqual((step["status"], step["reason"]),
                         ("skipped", "the worktree holds DEV-1's own uncommitted work, and config changed since the "
                                     "last pass, so it is not reused; it runs again at the next launch on a clean "
                                     "worktree"))


class BaselineEvidenceTests(Harness):
    """The launch baseline reuses passing check evidence (W-303): four launches of
    s28-impl-20261002 reran the default checks on bytes whose validation had just passed."""
    BATCH = {"supervision": {"baseline_checks": True}}
    # Counts its runs outside the worktree; every issue's own file is among its inputs.
    PROJECT = {"checks": [{"name": "output", "kind": "code", "tier": "default", "inputs": ["result.txt", "DEV-*.txt"],
                           "cwd": ".", "command": ["${python}", "-c",
                                                   "from pathlib import Path; open('../output-runs.txt', 'a').write('run\\n'); "
                                                   "assert Path('result.txt').read_text() == 'ready'"]}]}

    def setUp(self):
        super().setUp()
        (self.repo / "result.txt").write_text("ready"); git(self.repo, "add", "."); git(self.repo, "commit", "-qm", "ready")

    def runs(self):
        return (self.root / "output-runs.txt").read_text().count("run")

    def baseline(self, launch_id=None):
        path = self.state_dir / (f"preflight/{launch_id}.json" if launch_id else "preflight.json")
        return json.loads(path.read_text())["steps"]["baseline_checks"]

    def test_a_relaunch_after_a_finished_issue_reuses_its_validation(self):
        # The supervisor's unit and the operator's shell never have the same environment.
        with patch.dict(os.environ, {"SET_IN_THE_UNIT": "1"}):
            self.assertEqual(self.launch(stop_after=["DEV-1"])["started"]["outcome"], "checkpoint")
        first = self.baseline()
        self.assertEqual((first["reason"], first["result"]["output"]["reused"]), ("no previous preflight result", False))
        self.assertEqual(self.runs(), 2)  # the first baseline, then DEV-1's validation with DEV-1.txt
        cache = json.loads((self.state_dir / "check-cache.json").read_text())["output"]
        validated = json.loads((Path(self.state()["history"][0]["validation_dir"]) / "checks.json").read_text())[0]
        self.assertEqual((cache["log"], validated["reused"]), (validated["log"], False))
        key, launch_key = self.make_runner().check_keys(self.make_runner().config["checks"][0])
        self.assertNotEqual(key, cache["key"])
        self.assertEqual(launch_key, cache["launch_key"])

        self.assertEqual(self.launch(stop_after=["DEV-2"], clear_stop=True)["started"]["outcome"], "checkpoint")
        second = self.baseline()
        self.assertEqual((second["status"], second["reused"]), ("passed", False))
        self.assertEqual(second["reason"], "changed: source; reused the passing check evidence of output")
        self.assertEqual(second["result"]["output"], {"exit_code": 0, "status": "passed", "log": validated["log"],
                                                      "sha256": validated["sha256"], "reused": True})
        self.assertFalse((self.state_dir / "preflight" / self.state()["checkpoints_reached"][-1]["launch_id"] / "baseline").exists())
        self.assertEqual(self.runs(), 3)  # only DEV-2's validation
        self.assertIn('"baseline_checks": "ran (changed: source; reused the passing check evidence of output)"',
                      self.output[-1])

    def test_an_earlier_baseline_is_reused_and_a_changed_failed_or_damaged_record_is_not(self):
        def step(launch_id):
            runner = self.make_runner()
            return preflight(runner.config, runner, launch_id=launch_id)["steps"]["baseline_checks"]
        def commit(name, text):
            (self.repo / name).write_text(text); git(self.repo, "add", "."); git(self.repo, "commit", "-qm", name)
        first = step("L-one")
        self.assertEqual((first["result"]["output"]["reused"], self.runs()), (False, 1))
        # Another commit that touches none of the check's inputs: the earlier baseline counts.
        commit("notes.txt", "unrelated")
        second = step("L-two")
        self.assertEqual(second["reason"], "changed: source; reused the passing check evidence of output")
        self.assertEqual((second["result"]["output"]["log"], self.runs()), (first["result"]["output"]["log"], 1))
        # --rerun-preflight reuses nothing.
        runner = self.make_runner()
        forced = preflight(runner.config, runner, launch_id="L-forced", force=True)["steps"]["baseline_checks"]
        self.assertEqual((forced["reason"], forced["result"]["output"]["reused"], self.runs()),
                         ("rerun requested (--rerun-preflight)", False, 2))
        # A changed input runs the check.
        commit("DEV-9.txt", "an input")
        third = step("L-three")
        self.assertEqual((third["reason"], third["result"]["output"]["reused"], self.runs()), ("changed: source", False, 3))
        # A log that is no longer the hashed file is no evidence.
        Path(third["result"]["output"]["log"]).write_text("edited")
        commit("notes.txt", "unrelated again")
        self.assertEqual((step("L-four")["result"]["output"]["reused"], self.runs()), (False, 4))
        # Neither is a failed record, nor a missing one.
        cache_path = self.state_dir / "check-cache.json"
        cache = json.loads(cache_path.read_text())
        cache["output"].update(status="failed", exit_code=1)
        cache_path.write_text(json.dumps(cache))
        commit("notes.txt", "unrelated, third time")
        self.assertEqual((step("L-five")["result"]["output"]["reused"], self.runs()), (False, 5))
        cache_path.unlink()
        commit("notes.txt", "unrelated, fourth time")
        self.assertEqual((step("L-six")["result"]["output"]["reused"], self.runs()), (False, 6))
        # A failing baseline still fails the launch and leaves no evidence behind.
        commit("result.txt", "broken")
        with self.assertRaisesRegex(LaunchError, "Baseline check 'output' failed"):
            step("L-seven")
        self.assertEqual(json.loads(cache_path.read_text())["output"]["status"], "passed")

    def test_a_baseline_check_runs_under_its_own_time_limit(self):
        runner = self.make_runner()
        runner.config["checks"][0].update(command=[sys.executable, "-c", "import time; time.sleep(30)"], timeout_seconds=1)
        with self.assertRaisesRegex(LaunchError, "Baseline check 'output' failed"):
            preflight(runner.config, runner, launch_id="L-slow")


class WhenChangedBatchBaseTests(Harness):
    """The last issue's ``when_changed`` rule compares against the whole batch (W-302): in
    s28-impl-20261002 it compared against the last issue's own starting commit."""
    COUNT = "open('../{}-runs.txt', 'a').write('run\\n')"
    EXTENDED = {"kind": "code", "tier": "extended", "last_issue": "when_changed", "cwd": "."}
    PROJECT = {"checks": [
        {"name": "output", "kind": "code", "tier": "default", "inputs": ["result.txt"], "cwd": ".",
         "command": ["${python}", "-c", "from pathlib import Path; assert Path('result.txt').read_text() == 'ready'"]},
        # Only DEV-1 writes DEV-1.txt, and no issue writes under untouched/.
        dict(EXTENDED, name="first-only", inputs=["DEV-1.txt"], command=["${python}", "-c", COUNT.format("first-only")]),
        dict(EXTENDED, name="untouched", inputs=["untouched/*"], command=["${python}", "-c", COUNT.format("untouched")])]}

    def records(self, issue):
        entry = next(h for h in self.state()["history"] if h["issue_id"] == issue)
        return {r["name"]: r for r in json.loads((Path(entry["validation_dir"]) / "checks.json").read_text())}

    def assert_last_issue_covers_the_batch(self):
        from linear_runner.engine.delivery import SKIPPED_NOTE
        self.assertEqual(self.done(), ["DEV-1", "DEV-2", "DEV-3"])
        self.assertEqual(sorted(self.records("DEV-2")), ["output"])
        last = self.records("DEV-3")
        # DEV-3 changed no matching file, but DEV-1 did: the check counts. It runs again, since
        # DEV-1's evidence is of another worktree (W-507).
        self.assertEqual((last["first-only"]["status"], last["first-only"]["reused"], last["first-only"]["reuse_scope"]),
                         ("passed", False, "worktree"))
        self.assertEqual((self.root / "first-only-runs.txt").read_text(), "run\nrun\n")
        self.assertEqual({k: last["untouched"][k] for k in ("status", "exit_code", "last_issue", "note", "reused")},
                         {"status": "skipped", "exit_code": None, "last_issue": "when_changed", "note": SKIPPED_NOTE,
                          "reused": False})
        self.assertFalse((self.root / "untouched-runs.txt").exists())

    def test_the_last_issue_counts_a_file_an_earlier_issue_changed(self):
        base = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        history = self.state()["history"]
        self.assertEqual(history[0]["starting_commit"], base)
        self.assertEqual([h["starting_commit"] for h in history[1:]], [h["commit"] for h in history[:2]])
        self.assert_last_issue_covers_the_batch()

    def finish_a_batch_paused_by_an_earlier_release(self, *, manifest):
        base = git(self.repo, "rev-parse", "HEAD")
        self.launch(stop_after=["DEV-2"])
        # Releases 2.4.0 and 2.4.1 wrote history entries without ``starting_commit``.
        state = self.state()
        for entry in state["history"]:
            del entry["starting_commit"]
        write_json(self.state_dir / "state.json", state)
        # Those releases kept the controller's record of a run as manifest.json (W-437).
        run = Path(state["history"][0]["run_dir"])
        (run / "controller-manifest.json").rename(run / "manifest.json")
        if not manifest:
            (run / "manifest.json").unlink()
        self.assertEqual(self.make_runner().batch_base({"starting_commit": git(self.repo, "rev-parse", "HEAD")}), base)
        self.assertEqual(self.launch(clear_stop=True)["started"]["outcome"], "complete")
        self.assert_last_issue_covers_the_batch()

    def test_a_state_without_starting_commits_takes_the_base_from_the_first_run_manifest(self):
        self.finish_a_batch_paused_by_an_earlier_release(manifest=True)

    def test_without_that_manifest_the_base_is_the_parent_of_the_first_controller_commit(self):
        self.finish_a_batch_paused_by_an_earlier_release(manifest=False)


class LastIssueByQueueTests(Harness):
    """The last issue is the one that runs last, not the last entry of the allowlist (W-342):
    in s29-amend-20261005 W-333 waited for the appended W-340, and the final run went to W-340."""
    PROJECT = {"checks": [
        {"name": "output", "kind": "code", "tier": "default", "inputs": ["result.txt"], "cwd": ".",
         "command": ["${python}", "-c", "from pathlib import Path; assert Path('result.txt').read_text() == 'ready'"]},
        # No issue writes under never/: the check runs only as the last issue's final word.
        {"name": "final", "kind": "code", "tier": "extended", "inputs": ["never/*"], "cwd": ".",
         "command": ["${python}", "-c", "pass"]}]}

    def checks_of(self, issue):
        entry = next(h for h in self.state()["history"] if h["issue_id"] == issue)
        return sorted(r["name"] for r in json.loads((Path(entry["validation_dir"]) / "checks.json").read_text()))

    def test_an_issue_that_waits_for_the_list_end_runs_last_and_gets_the_final_run(self):
        self.linear.others["DEV-2"]["relations"] = {"blockedBy": [{"id": "DEV-3"}]}
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.done(), ["DEV-1", "DEV-3", "DEV-2"])
        self.assertEqual([self.checks_of(i) for i in ("DEV-1", "DEV-3", "DEV-2")],
                         [["output"], ["output"], ["final", "output"]])

    def test_a_list_end_already_done_leaves_the_final_run_to_the_issue_before_it(self):
        self.linear.others["DEV-3"].update(status="Done", statusType="completed")
        self.assertEqual(self.launch()["started"]["outcome"], "complete")
        self.assertEqual(self.done(), ["DEV-1", "DEV-2"])
        self.assertEqual([self.checks_of(i) for i in ("DEV-1", "DEV-2")], [["output"], ["final", "output"]])


class CriterionLintTests(Harness):
    """Criterion wording the project lists as ambiguous (W-345): in s29-amend-20261005 "the
    controller's complete suite" passed two reviews and blocked a third."""
    PROJECT = {"criterion_lint": [{"pattern": "complete suite", "unless": "as the batch guidance defines it",
                                   "message": "name the selections"}]}

    def test_launch_lists_a_warning_per_match_in_unclaimed_issues_and_proceeds(self):
        self.linear.data["description"] = "- [ ] Produce validated output\n- [ ] Evidence: the complete suite."
        self.linear.others["DEV-2"]["description"] = ("- [ ] Evidence: the complete suite, as the batch guidance "
                                                      "defines it.")
        self.linear.others["DEV-3"]["description"] = "- [ ] Produce DEV-3 output"
        self.launch(stop_after=["DEV-1"])
        warnings = json.loads(self.output[-1])["warnings"]
        self.assertIn('DEV-1 criterion 2 says "complete suite": name the selections', warnings)
        self.assertEqual([w for w in warnings if "criterion" in w], ['DEV-1 criterion 2 says "complete suite": name the selections'])
        self.assertEqual(self.done(), ["DEV-1"])  # the launch proceeded
        # DEV-1 is done now: a claimed or done issue is no longer linted.
        self.linear.others["DEV-3"]["description"] = "- [ ] The COMPLETE SUITE passes"
        self.launch(clear_stop=True, stop_after=["DEV-2"])
        warnings = json.loads(self.output[-1])["warnings"]
        self.assertEqual([w for w in warnings if "criterion" in w], ['DEV-3 criterion 1 says "COMPLETE SUITE": name the selections'])

    def test_the_rules_are_checked_offline(self):
        project = json.loads((self.home / "projects" / "fixture.json").read_text())
        for rules, message in (([{"pattern": "(", "message": "m"}], r"criterion_lint\[0\]\.pattern: not a regular expression"),
                               ([{"pattern": "x", "message": ""}], "criterion_lint"),
                               ([{"pattern": "x"}], "criterion_lint")):
            with self.subTest(rules=rules):
                (self.home / "projects" / "fixture.json").write_text(json.dumps(dict(project, criterion_lint=rules)))
                with self.assertRaisesRegex(ConfigError, message):
                    load_config(self.batch, self.home)


class AcceptedIssueEditTests(Harness):
    """What a later edit of an accepted issue's text does (W-348): in s29-amend-20261005 a wrong
    number in an accepted issue was corrected by a comment, because the README did not say."""

    def test_an_accepted_issue_edited_after_its_read_back_does_not_stop_the_batch(self):
        self.launch(stop_after=["DEV-1"])
        readback = json.loads((self.state_dir / "lifecycle" / "DEV-1" / "readback.json").read_text())
        accepted = self.linear.issue("DEV-1")
        self.linear.data["description"] = accepted["description"] + "\n\nCorrection: a number in the purpose was wrong."
        self.linear.data["relations"] = {"blockedBy": [{"id": "DEV-9"}]}
        self.linear.others["DEV-9"] = {"id": "DEV-9", "statusType": "completed"}
        entry = self.launch(clear_stop=True)
        self.assertEqual((entry["started"]["outcome"], self.done()), ("complete", ["DEV-1", "DEV-2", "DEV-3"]))
        self.assertEqual(self.state().get("stops", []), [])
        # The read-back recorded at acceptance stays the record; it is not taken again.
        self.assertEqual(json.loads((self.state_dir / "lifecycle" / "DEV-1" / "readback.json").read_text()), readback)
        self.assertFalse(list((self.state_dir / "lifecycle" / "DEV-1").glob("readback-superseded-*")))
        # Only the Done status of an accepted issue is checked again: reopening it stops the batch end.
        self.linear.data.update(status="In Progress", statusType="started")
        runner = self.make_runner()
        with self.assertRaisesRegex(RuntimeError, "Linear acceptance read-back is not Done"):
            runner.snapshot()


class ReviewFilesTests(Harness):
    """Files a worker made for the owner (W-347): in s29-amend-20261005 the W-332 figures for the
    planned checkpoint were listed only among ten source files in the Done comment."""

    def test_deliverables_are_hashed_at_done_and_listed_once_in_the_batch_comments(self):
        original = self.codex
        outside = self.root / "outside.txt"; outside.write_text("not in the run directory")
        def codex(prompt, directory, **kwargs):
            result, events, session = original(prompt, directory, **kwargs)
            directory = Path(directory)
            if directory.name.startswith("implement") and directory.parent.parent.name == "DEV-1":
                figure = directory / "figures" / "plot.png"
                figure.parent.mkdir(); figure.write_bytes(b"png bytes")
                draft = directory / "outbox" / "001-ready.md"
                draft.parent.mkdir(exist_ok=True); draft.write_text("A draft of the ready comment.")
                result["deliverables"] = [{"path": str(figure), "description": "The figure the issue asks for"},
                                          {"path": str(draft), "description": "Draft of the ready update"},
                                          {"path": "result.txt", "description": "A worktree file"},
                                          {"path": str(directory / "missing.png"), "description": "Never written"},
                                          {"path": str(outside), "description": "Outside both"}]
            return result, events, session
        self.codex = codex
        self.launch(stop_after=["DEV-1"])
        [entry] = self.state()["history"]
        recorded = {Path(d["path"]).name: d for d in entry["deliverables"]}
        self.assertEqual(sorted(recorded), ["001-ready.md", "plot.png", "result.txt"])  # the record keeps it
        self.assertEqual(recorded["plot.png"]["sha256"], hashlib.sha256(b"png bytes").hexdigest())
        self.assertEqual(recorded["result.txt"]["sha256"], hashlib.sha256((self.repo / "result.txt").read_bytes()).hexdigest())
        checkpoint = self.linear.last("DEV-3", "batch-finished")
        self.assertIn("**Files to review**\n- DEV-1: " + recorded["plot.png"]["path"] + " — The figure the issue asks for",
                      checkpoint)
        self.assertNotIn("result.txt", checkpoint.split("**Files to review**")[1].split("**")[0])
        # W-351: an outbox draft is the worker's comment, already in Linear; it is not listed.
        self.assertNotIn("001-ready.md", checkpoint)
        self.assertNotIn("|", checkpoint.split("**Files to review**")[1].split("**")[0])
        self.launch(clear_stop=True)
        final = self.linear.last("DEV-3", "batch-finished")
        self.assertNotEqual(final, checkpoint)
        self.assertNotIn("Files to review", final)  # listed once; DEV-2 and DEV-3 have none
        report = (self.state_dir / "terminal-report.html").read_text()
        self.assertIn("<h2>Deliverables</h2>", report)
        self.assertIn(recorded["plot.png"]["path"], report)
        self.assertIn(recorded["result.txt"]["path"], report)


class StatusAndWatchTests(Harness):
    """A short ``status`` and the ``watch`` command (W-346): ``status`` printed every issue's
    description, and the operator of s29-amend-20261005 followed the batch with its own loop."""

    def test_status_is_short_by_default_and_json_on_request(self):
        self.hooks[("DEV-2", "review")] = self.blocked(times=1)
        self.launch()
        state = self.state()
        state["deferred"] = {"DEV-3": {"event": "review_blocked"}}
        write_json(self.state_dir / "state.json", state)
        self.assertIn("issue_cache", state)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["status", "--batch", str(self.batch), "--home", str(self.home)])
        lines = out.getvalue().splitlines()
        self.assertLessEqual(len(lines), 15)
        text = out.getvalue()
        self.assertNotIn("Produce DEV-", text)  # no issue description
        for expected in ("Batch fixture: phase paused", "Active: DEV-2 at step review, repairs used 0",
                         "Done (1): DEV-1", "Remaining (1): DEV-2", "Deferred: DEV-3",
                         "Supervisor: exited, outcome blocked", "STOP marker:", "Full record: status --json"):
            self.assertIn(expected, text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["status", "--batch", str(self.batch), "--home", str(self.home), "--json"])
        self.assertEqual(json.loads(out.getvalue()), json.loads(json.dumps(cli_module.status_report(load_config(self.batch, self.home)))))

    def test_watch_prints_one_line_per_change_and_ends_as_wait(self):
        from linear_runner.supervision import wait
        status_path, state_path = self.state_dir / "supervisor.json", self.state_dir / "state.json"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        running = {"launch_id": "L-live", "pid": os.getpid(), "host": os.uname().nodename, "status": "running"}
        write_json(status_path, running)
        steps = [{"phase": "implementing", "active": {"issue_id": "DEV-1", "step": "implement", "repairs": 0}, "history": []},
                 None,  # an unchanged poll prints nothing
                 {"phase": "validating", "active": {"issue_id": "DEV-1", "step": "validate", "repairs": 0}, "history": []},
                 {"phase": "reviewing", "active": {"issue_id": "DEV-1", "step": "review", "repairs": 0}, "history": []},
                 {"phase": "implementing", "active": {"issue_id": "DEV-2", "step": "implement", "repairs": 0},
                  "history": [{"issue_id": "DEV-1"}]},
                 "checkpoint"]
        write_json(state_path, steps[0])
        lines, naps = [], []
        def sleep(seconds):
            naps.append(seconds)
            step = steps[len(naps)]
            if step == "checkpoint":
                write_json(state_path, {"phase": "checkpoint", "history": [{"issue_id": "DEV-1"}]})
                write_json(status_path, dict(running, status="exited", outcome="checkpoint"))
            elif step:
                write_json(state_path, step)
        stamps = iter(f"t{i}" for i in range(20))
        report = wait.watch(self.state_dir, out=lines.append, sleep=sleep, poll_seconds=0, stamp=lambda: next(stamps))
        self.assertEqual(lines, ["t0 DEV-1 phase=implementing step=implement repairs=0 done=0 supervisor=running",
                                 "t1 DEV-1 phase=validating step=validate repairs=0 done=0 supervisor=running",
                                 "t2 DEV-1 phase=reviewing step=review repairs=0 done=0 supervisor=running",
                                 "t3 DEV-2 phase=implementing step=implement repairs=0 done=1 supervisor=running",
                                 "t4 - phase=checkpoint step=- repairs=0 done=1 supervisor=exited"])
        self.assertEqual((report["outcome"], wait.EXIT_CODES[report["outcome"]]), ("checkpoint", 3))
        self.assertEqual(report, wait.report(self.state_dir, json.loads(status_path.read_text())))

    def test_watch_times_out_with_its_own_code_and_writes_nothing(self):
        from linear_runner.supervision import wait
        self.state_dir.mkdir(parents=True, exist_ok=True)
        write_json(self.state_dir / "supervisor.json",
                   {"launch_id": "L-live", "pid": os.getpid(), "host": os.uname().nodename, "status": "running"})
        write_json(self.state_dir / "state.json", {"phase": "implementing", "history": []})
        before = {str(p): p.read_bytes() for p in self.state_dir.rglob("*") if p.is_file()}
        ticks = iter(range(100))
        lines = []
        report = wait.watch(self.state_dir, out=lines.append, sleep=lambda s: None, timeout=3, clock=lambda: next(ticks))
        self.assertIsNone(report)
        self.assertEqual(len(lines), 1)
        self.assertNotIn(wait.WATCH_TIMEOUT_EXIT, wait.EXIT_CODES.values())
        out = io.StringIO()
        with patch.object(wait, "POLL_SECONDS", 0), contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            main(["watch", "--batch", str(self.batch), "--home", str(self.home), "--timeout", "0", "--interval", "0"])
        self.assertEqual(stop.exception.code, wait.WATCH_TIMEOUT_EXIT)
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["outcome"], "timeout")
        self.assertEqual({str(p): p.read_bytes() for p in self.state_dir.rglob("*") if p.is_file()}, before)


class WaitTests(Harness):
    """``runner.py wait`` (W-303): s28-impl-20261002 sat paused for 19 minutes after the
    operator's own polling loop had expired."""

    def wait(self):
        """Run the command; return (exit code, printed report)."""
        out = io.StringIO()
        code = 0
        try:
            with contextlib.redirect_stdout(out):
                main(["wait", "--batch", str(self.batch), "--home", str(self.home)])
        except SystemExit as stop:
            code = stop.code
        return code, json.loads(out.getvalue())

    def snapshot(self):
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(self.state_dir.rglob("*")) if p.is_file()}

    def test_a_batch_that_was_never_launched_is_an_error(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as stop:
            main(["wait", "--batch", str(self.batch), "--home", str(self.home)])
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("This batch has not been launched", errors.getvalue())

    def test_checkpoint_then_complete_and_nothing_is_written(self):
        self.launch(stop_after=["DEV-1"])
        before = self.snapshot()
        code, report = self.wait()
        self.assertEqual((code, report["outcome"], report["done"], report["reason"]),
                         (3, "checkpoint", ["DEV-1"], "Planned checkpoint after DEV-1"))
        self.assertEqual(report["launch_id"], self.state()["checkpoints_reached"][0]["launch_id"])
        self.assertTrue(report["stop_marker"].startswith("Planned checkpoint after DEV-1"))
        self.assertEqual(self.snapshot(), before)
        # Started again after the relaunch, it reports that launch.
        self.launch(clear_stop=True)
        code, report = self.wait()
        self.assertEqual((code, report["outcome"], report["done"]), (0, "complete", ["DEV-1", "DEV-2", "DEV-3"]))
        self.assertNotEqual(report["launch_id"], self.state()["checkpoints_reached"][0]["launch_id"])

    def test_a_pause_names_the_issue_the_step_the_class_and_the_reason(self):
        self.hooks[("DEV-2", "review")] = self.blocked(times=1)
        self.launch()
        before = self.snapshot()
        code, report = self.wait()
        stop = self.state()["stops"][-1]
        self.assertEqual((stop["issue"], stop["step"], stop["class"]), ("DEV-2", "review", "needs-decision"))
        self.assertEqual((code, report["outcome"], report["supervisor"]["outcome"]), (4, "paused", "blocked"))
        self.assertEqual({k: report[k] for k in ("issue", "step", "stop_class", "reason", "stop", "done")},
                         {"issue": "DEV-2", "step": "review", "stop_class": "needs-decision", "reason": stop["error"],
                          "stop": stop["id"], "done": ["DEV-1"]})
        self.assertEqual(self.snapshot(), before)

    def test_a_partial_queue_has_its_own_outcome(self):
        self.linear.others["DEV-3"]["relations"] = {"blockedBy": [{"id": "DEV-9"}]}
        self.linear.others["DEV-9"] = {"id": "DEV-9", "statusType": "started"}
        self.launch()
        code, report = self.wait()
        self.assertEqual((code, report["outcome"], report["done"]), (5, "partial", ["DEV-1", "DEV-2"]))
        self.assertIn("waiting on prerequisites", report["reason"])

    def test_it_waits_while_the_supervisor_runs_also_after_a_requested_stop(self):
        from linear_runner.supervision import wait
        status_path = self.state_dir / "supervisor.json"
        running = {"launch_id": "L-live", "pid": os.getpid(), "host": os.uname().nodename, "status": "running"}
        write_json(status_path, running)
        naps = []
        def sleep(seconds):
            naps.append(seconds)
            if len(naps) == 1:
                (self.state_dir / "STOP").write_text("requested\n")  # `runner.py stop`: it stops between issues
            elif len(naps) == 3:
                write_json(status_path, dict(running, status="exited", outcome="stopped"))
        report = wait.wait(self.state_dir, sleep=sleep)
        self.assertEqual((naps, report["outcome"], report["stop_marker"]),
                         ([wait.POLL_SECONDS] * 3, "checkpoint", "requested"))
        self.assertEqual(wait.EXIT_CODES, {"complete": 0, "failed": 1, "checkpoint": 3, "paused": 4, "partial": 5})

    def test_a_vanished_or_refused_supervisor_is_a_failure(self):
        from linear_runner.supervision import wait
        status_path = self.state_dir / "supervisor.json"
        process = subprocess.Popen([sys.executable, "-c", "pass"]); process.wait()
        gone = {"launch_id": "L-gone", "pid": process.pid, "host": os.uname().nodename, "status": "running"}
        write_json(status_path, gone)
        report = wait.wait(self.state_dir, sleep=self.fail)
        self.assertEqual(report["outcome"], "failed")
        self.assertIn("process is gone and it recorded no outcome", report["reason"])
        write_json(status_path, dict(gone, status="refused", error="STOP marker present"))
        self.assertEqual({k: wait.wait(self.state_dir, sleep=self.fail)[k] for k in ("outcome", "reason")},
                         {"outcome": "failed", "reason": "STOP marker present"})
        # On another host the process cannot be seen: the STOP marker is the sign that it ended.
        write_json(status_path, dict(gone, host="another-host"))
        self.assertIsNone(wait.stopped(self.state_dir))
        (self.state_dir / "STOP").write_text("")
        self.assertEqual(wait.stopped(self.state_dir)["launch_id"], "L-gone")


class NotificationWarningTests(Harness):
    """``launch`` says so when no stop notification can leave the runner (W-303)."""

    def warnings(self):
        self.launch(stop_after=["DEV-1"])
        return json.loads(self.output[-1])["warnings"]

    def test_launch_warns_without_a_notification_backend(self):
        self.assertEqual(self.warnings(), [
            'No notification backend is configured (attention.notifier.backend is "none"): a stop will be visible '
            f"only in Linear and through `python3 {CHECKOUT}/runner.py wait --batch fixture`"])


class ConfiguredNotifierTests(NotificationWarningTests):
    SITE = {"attention": {"notifier": {"backend": "command", "command": ["/usr/bin/true", "{subject}"]}}}

    def test_launch_warns_without_a_notification_backend(self):
        self.assertEqual(self.warnings(), [])


class MentionOnlyNotifierTests(ConfiguredNotifierTests):
    SITE = {"attention": {"notifier": {"backend": "linear-mention-only"}}}


class LaunchInProgressTests(Harness):
    """W-438: `watch` and `wait` beside a launch that is still running its checks, and a launch of
    a batch whose supervisor is still exiting. In the §2.10 batches a `watch` started with the
    launch ended at once, and the operator polled `status` before every relaunch."""

    def marker(self):
        return self.state_dir / wait_module.LAUNCHING_NAME

    def launching(self, launch_id="L-new", pid=None):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        write_json(self.marker(), {"launch_id": launch_id, "pid": pid or os.getpid(), "host": os.uname().nodename,
                                   "started": 0, "at": "2026-01-01T00:00:00+00:00"})

    def supervisor(self, launch_id, status="exited", outcome="complete"):
        write_json(self.state_dir / "supervisor.json", {"launch_id": launch_id, "status": status, "outcome": outcome,
                                                        "pid": os.getpid(), "host": os.uname().nodename})

    def watch(self, on_sleep):
        lines, sleeps = [], []
        def sleep(seconds):
            sleeps.append(seconds)
            on_sleep(len(sleeps))
        report = wait_module.watch(self.state_dir, out=lines.append, sleep=sleep, stamp=lambda: "T")
        return lines, report

    def test_watch_waits_for_the_supervisor_of_a_first_launch(self):
        self.launching()
        def checks_end(count):
            if count == 2:
                self.supervisor("L-new"); self.marker().unlink()
        lines, report = self.watch(checks_end)
        self.assertEqual(lines[0], "T launch L-new is running its checks; waiting for its supervisor")
        self.assertEqual(len([line for line in lines if "running its checks" in line]), 1)  # said once
        self.assertTrue(lines[1].startswith("T - phase=None"))
        self.assertEqual((report["outcome"], report["launch_id"]), ("complete", "L-new"))

    def test_watch_beside_a_relaunch_does_not_report_the_launch_before(self):
        self.supervisor("L-old", outcome="blocked")
        self.launching()
        def checks_end(count):
            if count == 1:
                self.supervisor("L-new")  # the launch itself still confirms, then removes its record
        lines, report = self.watch(checks_end)
        self.assertEqual(lines[0], "T launch L-new is running its checks; waiting for its supervisor")
        self.assertEqual(report["launch_id"], "L-new")
        self.assertEqual(wait_module.wait(self.state_dir, sleep=lambda seconds: None)["launch_id"], "L-new")

    def test_without_a_live_launch_a_batch_is_reported_as_before(self):
        with self.assertRaisesRegex(wait_module.NotLaunched, "This batch has not been launched"):
            wait_module.watch(self.state_dir, out=lambda line: None)
        gone = subprocess.Popen([sys.executable, "-c", "pass"]); gone.wait()
        self.launching(pid=gone.pid)  # left by a launch that was killed
        with self.assertRaisesRegex(wait_module.NotLaunched, "This batch has not been launched"):
            wait_module.watch(self.state_dir, out=lambda line: None)
        self.supervisor("L-old", outcome="blocked")
        self.assertEqual(wait_module.wait(self.state_dir)["launch_id"], "L-old")

    def test_a_launch_names_itself_while_it_runs_and_not_afterwards(self):
        seen = []
        real = launcher_module.preflight
        def observed(config, runner, **kwargs):
            record = json.loads(self.marker().read_text())
            seen.append((record["launch_id"] == kwargs["launch_id"], record["pid"] == os.getpid(),
                         wait_module.launching(self.state_dir)["launch_id"] == kwargs["launch_id"]))
            return real(config, runner, **kwargs)
        with patch.object(launcher_module, "preflight", side_effect=observed):
            self.launch(stop_after=["DEV-1"])
        self.assertEqual(seen, [(True, True, True)])
        self.assertFalse(self.marker().exists())
        self.assertIsNone(wait_module.launching(self.state_dir))
        with self.assertRaisesRegex(LaunchError, "STOP marker present"):  # a refused launch leaves none either
            self.launch()
        self.assertFalse(self.marker().exists())

    def paused_batch(self):
        self.hooks[("DEV-1", "review")] = self.blocked(times=1)
        self.launch()
        self.assertEqual(self.state()["phase"], "paused")
        self.recover("review")

    def test_a_launch_of_a_paused_batch_waits_for_the_supervisor_that_is_still_exiting(self):
        self.paused_batch()
        release = threading.Event()
        def exiting_supervisor():
            with project_lock(self.state_dir / "controller.lock"):
                release.wait(5)
        holder = threading.Thread(target=exiting_supervisor); holder.start()
        self.addCleanup(holder.join); self.addCleanup(release.set)
        time.sleep(0.2)
        threading.Timer(0.5, release.set).start()
        self.assertEqual(self.launch()["started"]["outcome"], "complete")  # one call, no second try

    def test_a_lock_that_stays_held_refuses_after_the_stated_wait(self):
        self.paused_batch()
        with project_lock(self.state_dir / "controller.lock"), patch.object(launcher_module, "LAUNCH_LOCK_WAIT_SECONDS", 0.2):
            with self.assertRaisesRegex(LaunchError, r"Another controller holds this project's lock \(waited 0\.2 s\)\. "
                                                     r"The supervisor that paused this batch may still be exiting"):
                self.launch()
        self.assertFalse(self.marker().exists())

    def test_a_batch_that_is_not_paused_is_refused_at_once(self):
        self.launch(stop_after=["DEV-1"])
        self.assertNotEqual(self.state()["phase"], "paused")
        started = time.monotonic()
        with project_lock(self.state_dir / "controller.lock"):
            with self.assertRaisesRegex(LaunchError, r"Another controller holds this project's lock\. A supervisor or "
                                                     r"another command is running for this batch; see `status`"):
                self.launch(clear_stop=True)
        self.assertLess(time.monotonic() - started, 5)


class WatchdogAfterAPinChangeTests(Harness):
    """W-441: `watchdog` checks a batch whose configuration files changed after the pin. The timer of
    canary-w342-20261006 ended five ticks with "Configuration/guidance changed since ... was pinned"
    and exit status 2 after runner 2.6.1 was committed: no check, no alert."""

    def change_the_files(self):
        path = self.home / "projects" / "fixture.json"
        project = json.loads(path.read_text())
        project["checks"].append(dict(EMPTY_CHECK))
        path.write_text(json.dumps(project))
        with self.assertRaisesRegex(ConfigError, "Configuration/guidance changed"):
            pin_resolution(load_config(self.batch, self.home), self.linear)

    def watchdog(self, *arguments, alive=True):
        from linear_runner.supervision import watchdog
        check, self.stopped = watchdog.check, []
        def stop(command, **kwargs):
            self.stopped.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        def checked(config, linear, **kwargs):
            return check(config, self.linear, alive=lambda pid: alive, systemctl=stop, log=lambda message: None, **kwargs)
        out = io.StringIO()
        with patch.object(watchdog, "check", side_effect=checked), contextlib.redirect_stdout(out):
            main(["watchdog", "--batch", str(self.batch), "--home", str(self.home), *arguments])
        return json.loads(out.getvalue())

    def running_supervisor(self):
        def killed(result):
            raise SystemExit("supervisor killed")  # no terminal outcome is written
        self.hooks[("DEV-2", "implement")] = killed
        with self.assertRaises(SystemExit):
            self.launch()
        self.assertEqual(json.loads((self.state_dir / "supervisor.json").read_text())["status"], "running")

    def test_a_running_batch_is_checked_with_its_pinned_configuration(self):
        self.running_supervisor()
        self.change_the_files()
        report = self.watchdog(alive=True)
        self.assertEqual(report["status"], "ok")
        self.assertIn("this check used the pinned configuration, because the configuration files differ from it: "
                      "Configuration/guidance changed since", report["pinned_configuration"])
        self.assertNotIn("watchdog", self.linear.kinds("DEV-2"))

    def test_a_vanished_supervisor_is_still_alerted(self):
        self.running_supervisor()
        self.change_the_files()
        report = self.watchdog(alive=False)
        self.assertEqual((report["status"], report["condition"], report["issue"]), ("alerted", "gone", "DEV-2"))
        self.assertIn("pinned_configuration", report)
        self.assertIn("stopped without reporting an outcome while working on DEV-2",
                      self.linear.last("DEV-2", "watchdog"))

    def test_the_tick_still_stops_its_timer_once_the_launch_has_an_outcome(self):
        launch_id = self.launch()["launch_id"]
        self.assertEqual(json.loads((self.state_dir / "supervisor.json").read_text())["status"], "exited")
        self.change_the_files()
        report = self.watchdog("--launch-id", launch_id, "--timer", "fixture-watchdog.timer")
        self.assertEqual((report["status"], report["timer_stopped"]), ("ok", True))
        self.assertEqual(self.stopped, [["systemctl", "--user", "stop", "fixture-watchdog.timer"]])
        self.assertIn("pinned_configuration", report)

    def test_files_that_match_the_pin_add_no_field(self):
        self.running_supervisor()
        self.assertNotIn("pinned_configuration", self.watchdog(alive=True))


class CommandLineTests(Harness):
    def test_recover_requires_reason_and_authorizer(self):
        args = ["--batch", str(self.batch), "--home", str(self.home)]
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            main(["recover", "publish", *args, "--authorized-by", "Owner"])
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            main(["recover", "defer", *args, "--reason", "x", "--authorized-by", "Owner"])

    def test_recover_publish_accepts_the_contract_drift_flag(self):
        args = ["recover", "publish", "--batch", "b", "--reason", "r", "--authorized-by", "a"]
        parser = cli_module.build_parser()
        self.assertFalse(parser.parse_args(args).accept_contract_drift)
        self.assertTrue(parser.parse_args(args + ["--accept-contract-drift"]).accept_contract_drift)

    def test_recover_warns_about_issue_mentions_and_the_comment_neutralizes_them(self):
        RecoveryScenarioTests.pause_at_publish(self)
        args = ["--batch", str(self.batch), "--home", str(self.home), "--authorized-by", "Owner"]
        errors = io.StringIO()
        with patch.object(cli_module, "pin_resolution", side_effect=lambda c, l: pin_resolution(c, self.linear)), \
                contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
            main(["recover", "publish", *args, "--then", "stop",
                  "--reason", "Filing DEV-9 auto-added a related link to DEV-1"])
        self.assertIn("Warning: the reason names DEV-9, DEV-1.", errors.getvalue())
        self.assertEqual(self.state()["pending_recovery"]["kind"], "publish")  # a warning, not a refusal
        self.assertEqual(self.launch()["started"]["outcome"], "checkpoint")
        comment = self.linear.last("DEV-1", "recovery")
        self.assertIn("The reason given was: Filing `DEV-9` auto-added a related link to `DEV-1`.", comment)
        self.assertNotIn(" DEV-9 ", comment)
        errors = io.StringIO()
        with patch.object(cli_module, "pin_resolution", side_effect=lambda c, l: pin_resolution(c, self.linear)), \
                contextlib.redirect_stderr(errors), self.assertRaises(SystemExit):
            main(["recover", "cancel", *args, "--reason", "DEV-9 is not quoted anywhere"])
        self.assertNotIn("Warning", errors.getvalue())  # cancel posts no comment

    def test_recover_while_the_supervisor_holds_the_lock_ends_with_one_line(self):
        RecoveryScenarioTests.pause_at_publish(self)
        args = ["--batch", str(self.batch), "--home", str(self.home), "--authorized-by", "Owner", "--reason", "r"]
        errors = io.StringIO()
        with project_lock(self.state_dir / "controller.lock"), \
                patch.object(cli_module, "RECOVER_LOCK_WAIT_SECONDS", 0.2), \
                patch.object(cli_module, "pin_resolution", side_effect=lambda c, l: pin_resolution(c, self.linear)), \
                contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as raised:
            main(["recover", "publish", *args, "--then", "stop"])
        self.assertEqual(raised.exception.code, 2)
        [line] = errors.getvalue().splitlines()
        self.assertIn("Another controller holds this project's lock (waited 0.2 s). The supervisor may still be "
                      "exiting", line)
        self.assertIn("run the same recover command again", line)
        self.assertNotIn("Traceback", errors.getvalue())
        self.assertNotIn("pending_recovery", self.state())

    def test_project_lock_waits_for_a_lock_released_meanwhile(self):
        from linear_runner.engine.runner import LockBusy
        path = self.root / "wait.lock"
        with project_lock(path):
            with self.assertRaises(LockBusy):
                with project_lock(path):
                    pass
        # A holder that exits while the recovery waits: the lock is taken on a later try.
        holder = project_lock(path)
        holder.__enter__()
        pauses = []
        def sleep(seconds):
            pauses.append(seconds)
            holder.__exit__(None, None, None)
        with project_lock(path, wait_seconds=30, sleep=sleep):
            pass
        self.assertEqual(len(pauses), 1)
        # EACCES (flock emulated with POSIX locks) is a busy lock too, not a traceback.
        with patch("fcntl.flock", side_effect=PermissionError(13, "Permission denied")), \
                self.assertRaisesRegex(LockBusy, "Another controller"):
            with project_lock(path):
                pass

    def test_launch_refusal_writes_nothing_to_linear(self):
        args = ["--batch", str(self.batch), "--home", str(self.home)]
        self.state_dir.mkdir(parents=True); (self.state_dir / "STOP").write_text("held")
        fake = FakeLinear()
        with patch.object(cli_module, "pin_resolution", side_effect=lambda c, l: pin_resolution(c, fake)), \
                patch.object(cli_module.LinearClient, "call", side_effect=AssertionError("no Linear")), \
                patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
            main(["launch", *args, "--backend", "foreground"])
        self.assertEqual(raised.exception.code, 2)
        self.assertFalse(fake.posts)

    def test_launcher_change_does_not_block_resume_and_is_recorded(self):
        self.launch(stop_after=["DEV-1"])
        before = json.loads((self.state_dir / "resolved-config.json").read_text())["config_sha256"]
        site = json.loads((self.home / "site.json").read_text())
        site["launcher"] = {"cpu_list": "0", "environment": {"PATH": "/usr/bin:/bin"}, "startup_timeout_seconds": 9}
        (self.home / "site.json").write_text(json.dumps(site))
        entry = self.launch(clear_stop=True)
        self.assertEqual(entry["started"]["outcome"], "complete")
        self.assertEqual(self.make_runner().state["config_sha256"], before)
        self.assertEqual((entry["launcher"]["cpu_list"], entry["launcher"]["startup_timeout_seconds"]), ("0", 9))
        with patch("sys.stdout") as stdout:
            main(["status", "--batch", str(self.batch), "--home", str(self.home), "--json"])
        report = json.loads("".join(call.args[0] for call in stdout.write.call_args_list))
        self.assertEqual(report["launch"]["launcher"]["environment"], {"PATH": "/usr/bin:/bin"})
        self.assertEqual(report["launch"]["launch_id"], entry["launch_id"])

    def test_status_reports_supervisor_and_marker(self):
        self.launch(stop_after=["DEV-1"])
        with patch("sys.stdout") as stdout:
            main(["status", "--batch", str(self.batch), "--home", str(self.home), "--json"])
        report = json.loads("".join(call.args[0] for call in stdout.write.call_args_list))
        self.assertEqual(report["supervisor"]["outcome"], "checkpoint")
        self.assertIn("Planned checkpoint", report["stop_marker"])


if __name__ == "__main__":
    unittest.main()
