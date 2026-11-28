# linear-runner

A sequential controller for explicitly authorized Linear issue batches. Deterministic
Python owns scheduling, gates, Linear synchronization, checks, the Git commit and
publication. A model CLI (Codex CLI or Claude Code) is invoked only for three bounded
phases: implementation, repair and an independent read-only review. No extra Python
packages are required.

The engine has no project-specific prompts, owner, workspace or toolchain. Policy lives
in the public `registry/`; everything private (hosts, workspaces, projects, batches)
lives in a private configuration home outside this repository. Your own workflow and
authorization rules belong in project or batch guidance files. One command,
`runner.py launch`, runs a preflight (model-free except one tiny start check per model
backend, reused while the backend is unchanged), starts a host supervisor and exits; no
outer model session is needed to start, continue or recover a batch.

Requires Python 3.10+, Git, a POSIX host (tested on Linux), an authenticated Codex CLI (and,
for Claude-backed pools, Claude Code with a claude.ai subscription: its login or a long-lived
token, see "Claude authentication") and a Linear
credential reachable through an environment variable or the Codex credential cache. CLI event
parsing was established on Codex CLI 0.154.0 and Claude Code 2.1.281; probe changed versions
before unattended use.

## Layout

The code is one Python package, `linear_runner/`, with no dependencies outside the standard
library. `runner.py` at the checkout root is the only entry point you run; it forwards to
`linear_runner/cli.py`. Data the code reads (`registry/`, `schema/`, `templates/`) stays at
the checkout root, which is also `${runner_root}`.

| Path | Contents |
| --- | --- |
| `runner.py` | Entry point for every command (`validate-config`, `dry-run`, `run`, `launch`, `supervise`, `recover`, `status`, `watch`, `wait`, `stop`, `watchdog`, `insert-issues`, `sync-linear-template`, and the offline `report` and `measure`; `--version`); launch units and comment commands run it by path |
| `render_samples.py` | Entry point that writes (or `--check`s) `docs/template-samples.md` |
| `docs/parallel-checks.md` | Design note for running a validation's checks at the same time (`W-617`, implemented in 3.4.0) |
| `CHANGELOG.md` | One entry per release, each with its project impact and canary tier (see "Releases") |
| `interface-migrations.json` | Machine-readable migrations of the runner-project interface (see "Interface version") |
| `linear_runner/version.py` | The current release (`RELEASE`), `--version` and the batch `runner_version` check |
| `linear_runner/cli.py` | The command line: argument parsing and dispatch of every command |
| `linear_runner/config.py` | Layered loading, schema validation, `${variable}` substitution, name resolution pinning, the configuration fingerprint and runner identity |
| `linear_runner/engine/runner.py` | The per-issue state machine: gates, model phases, checks and validation, the controller commit, delivery, review, publication and terminal reporting |
| `linear_runner/engine/delivery.py` | Check outcomes and the generic, config-driven delivery integrity step |
| `linear_runner/engine/inert.py` | Inert changes: whether a changed file can alter a test result (a `.py` file equal in AST without docstrings, documentation no test reads), decided from the repository alone (see "Lifecycle" step 4) |
| `linear_runner/engine/intake.py` | Worker intake packets (compact, schema 2) |
| `linear_runner/engine/lint.py` | Criterion wording a project lists as ambiguous (`criterion_lint`, see "Writing issues") |
| `linear_runner/engine/parity.py` | Base-parity checks: one command on the issue's base revision and on the result |
| `linear_runner/backends/__init__.py` | The model-backend interface (`SessionRequest`, `Backend`) and the backend registry |
| `linear_runner/backends/codex.py` | Everything Codex-specific: the `codex exec` argv, its JSONL events, execution evidence and the host model catalog |
| `linear_runner/backends/claude.py` | Everything Claude Code-specific: the `claude -p` argv and isolation flags, its stream-json events, execution evidence and the probe-verified model list |
| `linear_runner/linear/client.py` | Direct HTTPS JSON-RPC client for the official Linear MCP endpoint; append-only comments with read-back |
| `linear_runner/linear/updates.py` | Template rendering, draft lint, hidden event markers and the exactly-once event ledger |
| `linear_runner/linear/messages.py` | Builds each human-review comment from saved state |
| `linear_runner/linear/template.py` | The Linear issue template "Runner issue contract" (`runner.py sync-linear-template`) |
| `linear_runner/linear/attention.py` | Stop classification, needs-input mechanisms and the out-of-band notifier |
| `linear_runner/supervision/launcher.py` | Launch preflight with identity-keyed reuse; `systemd-user` and `foreground` host backends |
| `linear_runner/supervision/backend_start.py` | The `backend_start.<backend>` preflight step: start each selectable model backend once in the batch worktree |
| `linear_runner/supervision/supervisor.py` | The generic supervisor a launched unit runs: scheduling, lifecycle read-back, checkpoints, reporting |
| `linear_runner/supervision/recovery.py` | Named, recorded recovery commands and the hash-chained recovery log |
| `linear_runner/supervision/watchdog.py` | Model-free check for a vanished or stalled supervisor (`runner.py watchdog`, run by a launch-started timer) |
| `linear_runner/supervision/wait.py` | Model-free, read-only wait for a launched batch to stop (`runner.py wait`) |
| `linear_runner/supervision/rules.py` | One-line decision rules written in issue descriptions |
| `linear_runner/reporting/records.py` | Reads saved session, check and intake records from evidence roots and deduplicates copies |
| `linear_runner/reporting/trajectory.py` | Deterministic trajectory/usage/attempts/validation-audit/batch-comparison report (`runner.py report`, and `terminal-trajectory.*` at the terminal step) |
| `linear_runner/reporting/measure.py` | Offline context-cost measurement: intake components, prompt/tool-output bytes, per-call context growth (`runner.py measure`) |
| `linear_runner/reporting/board.py` | The compact record of a batch for a progress board (`runner.py status --board`): model-free and read-only |
| `linear_runner/reporting/report.py` | Standalone terminal HTML/JSON report |
| `linear_runner/reporting/render_samples.py` | Builds one sample comment per template for `docs/template-samples.md` |
| `mods/runner-board/` | The progress board: a Claude Code mod that draws batches, their issues and how batches follow (see "Progress board"); `.claude-plugin/marketplace.json` at the root lists it for `claude plugin install` |
| `templates/` | Human-review Linear comment templates and the worker/reviewer draft templates |
| `registry/` | Public policy defaults; each file's `notes` explain its values |
| `schema/` | JSON schemas for every registry file and configuration layer |
| `examples/home/` | Placeholder private home: site, workspace, project and batch files |
| `prompts/` | Generic worker guidance |
| `testdata/` | Fictional runner records for the renderer and measurement tests, and the `status --board` example (`testdata/board/`) that the runner's tests keep current |
| `tests/` | Offline tests, laid out like the package (`tests/engine/`, `tests/backends/`, ...); shared fixtures in `tests/fixtures.py`; `tests/test_public_tree.py` fails on private identifiers in any tracked file |

Run the tests from the checkout root; they need no network, Linear, model CLI or systemd:

```bash
python3 -m unittest -v                          # everything
python3 -m unittest tests.engine.test_runner    # one module (or tests.engine.test_runner.EngineTests)
python3 render_samples.py --check               # docs/template-samples.md is current
```

## Configuration layers

Layers are loaded and merged in this order; later layers never repeat earlier policy.

1. **Registry** — `registry/*.json` in this repository.
2. **Private registry overrides** — optional `<home>/registry/<name>.json`, deep-merged
   onto the matching public file (objects merge, lists and scalars replace).
3. **Site** — `<home>/site.json`: host bindings.
4. **Workspace** — `<home>/workspaces/<slug>.json`: one Linear workspace.
5. **Project** — `<home>/projects/<name>.json`: one repository and Linear project.
6. **Batch** — any file passed with `--batch`: one authorized queue.

The private home is `--home`, else `$LINEAR_RUNNER_HOME`, else `~/.config/linear-runner`.
Every file is validated offline against `schema/`; unknown keys, unknown registry files
and bad references (for example a profile naming an unregistered model or an effort that
model does not allow) are errors.

| Registry file | Holds |
| --- | --- |
| `models.json` | Effort IDs the CLIs accept; models policy may select, the backend that runs each and their allowed efforts |
| `labels.json` | Task-kind labels and profile labels (exactly one of each per issue) |
| `profiles.json` | Profile order, review floors, phase overrides, escalation target, routing version, the `review_routing` low-risk rule |
| `pools.json` | Ordered `{backend, model, effort}` pools per task kind (or `*`), profile and phase (see "Model backends and pools") |
| `phases.json` | Per-phase soft budgets and timeouts, the largest per-issue timeout a batch may set (`max_timeout_seconds`), the validation and review repair limits (`max_repairs`, `max_review_repairs`, each ≤ 2), the default and the largest per-check timeout (`check_timeout_seconds`, `max_check_timeout_seconds`), `bounded_sessions` thresholds |
| `linear.json` | Default workflow state names and whether a milestone is required |
| `interface.json` | The runner-project interface version (see "Interface version"); not a policy layer, so a private registry cannot override it |

| Layer | Fields |
| --- | --- |
| Site | `executables` (must include `codex`, and `claude` when a pool uses the Claude backend), `variables`, `state_root`, `artifact_root`, `model_catalog`, optional `claude` (`auth`: exactly one of `oauth_token_file` or `oauth_token_env`; see "Claude authentication"), optional `launcher`, optional `attention` |
| Workspace | `slug` (matches the file name), `auth` (exactly one of `token_env` or `credentials_file`, optional `timeout_seconds`; with `credentials_file`, optional `refresh_command`, `auto_refresh` (`false`), `min_lifetime_minutes` (0: off) and `warn_lifetime_minutes` (720), see "Running a batch"), `assignee` (`"me"` or an exact name/email; default `"me"`), optional `states` renames, optional `attention` |
| Project | optional `interface_version`, `workspace`, `linear_project` (exact Linear project name), `repo`, `artifact_owner`, `retention`, optional `backup_status`, `guidance_files`, optional `context_files`, optional `criterion_lint` (see "Writing issues"), `contract_file`, optional `intake_mode` (only `compact`), `identity_files`, `check_environment`, optional `check_directories` (see "Lifecycle" step 4), `checks` (each: `name`, `kind`, `tier`, `inputs`, `cwd`, `command`, optional `allow_empty`, `timeout_seconds`, `last_issue`, `inert_changes`, `base_parity`, `environment`, `unset_environment`), optional `documents_read_by_tests` and `schema_documentation` (see "Lifecycle" step 4), `delivery_checks`, `delivery_integrity` |
| Batch | optional `interface_version`, `id`, `project`, `issues` (ordered allowlist), `terminal_issue`, `branch`, optional `worktree` (defaults to the project `repo`), `guidance_files` (appended after the project's), `required_done`, `human_gates`, `supervision`, `context_controls`, `model_overrides`, `phase_overrides` (per-issue phase timeouts, see "Lifecycle"), `check_overrides` (extended checks to run at a named issue, see "Lifecycle" step 4), `variables` (values for site `variables` in this batch only, see below), `runner_version` (see "Releases"), `purpose`, `follows`, `reason`, `from_issues` (the batch's record for people, see below) |

Supervisor, launcher and delivery-integrity fields:

| Layer.field | Key | Default | Meaning |
| --- | --- | --- | --- |
| site `launcher` | `backend` | `systemd-user` | `systemd-user` or `foreground` (in-process; tests and debugging) |
| | `python` | the interpreter running `launch` | Interpreter for the supervisor unit; `${name}` allowed |
| | `cpu_list` | none | Wrap the supervisor in `taskset -c <list>` |
| | `environment` | `{}` | Extra `--setenv` values for the unit, for example `PATH` |
| | `unit_prefix` | `linear-runner` | Unit name is `<prefix>-<batch id>-<launch id>.service` |
| | `startup_timeout_seconds` | 30 | How long `launch` waits to confirm the supervisor started |
| | `backend_start_timeout_seconds` | 180 | Timeout of each preflight backend start check (`backend_start.<backend>`) |
| | `stop_on_exit` | `true` | Write the STOP marker when the supervisor exits (also via `ExecStopPost`) |
| batch `supervision` | `stop_after` | `[]` | Planned checkpoints: stop after these issues are accepted |
| | `on_block` | `stop` | Pause the batch on an issue-level block; `continue_independent` opts in to deferring the issue and continuing with independent issues |
| | `report_issues` | `[]` | Extra issues that receive the batch-finished and batch-paused comments |
| | `decision_rules` | `honor` | `ignore` disables rule blocks in issue descriptions |
| | `baseline_checks` | `false` | Run the default-tier checks on the clean baseline during launch preflight |
| workspace `attention` | `owner_mention` | `""` | Optional text (for example `@handle`) put as its own paragraph under the first sentence of comments that need action |
| | `needs_input.mechanism` | `mention` | How a stopped issue is marked: `label`, `state` or `mention` (see "Stops") |
| | `needs_input.label` | `Needs input` | Label added on a stop and removed when a recovery runs (must exist in the team) |
| | `needs_input.state` | `Blocked` | Workflow state for the `state` mechanism (must exist in the team) |
| site `attention` | `command_prefix` | `python3 ${runner_root}/runner.py` | How commands in comments start; `${name}` allowed |
| | `notifier.backend` | `none` | `none`, `command` or `linear-mention-only` |
| | `notifier.command` | `[]` | argv run once per stop and watchdog alert; message on stdin, `{subject}` replaced |
| | `notifier.timeout_seconds` | 30 | Notifier command timeout |
| | `watchdog.stall_minutes` | 120 | Watchdog alert after this long without recorded progress |
| | `watchdog.interval_minutes` | 10 | How often the launch-started timer runs the watchdog |
| | `watchdog.paused_minutes` | 60 | Remind once (comment and notifier) when a stop has waited this long without a recorded recovery; `0` turns it off |
| | `lint.max_chars` / `max_lines` / `max_first_sentence_chars` | 1500 / 30 / 240 | Limits for worker and reviewer drafts |
| | `outbox.poll_seconds` / `settle_seconds` | 15 / 3 | Outbox poll interval while the model runs; drafts younger than this are left for the next poll |
| project `delivery_integrity` | `manifest` | required | Renderer manifest, relative to the issue's `delivery/` directory |
| | `revision_field` | required | Manifest field that must equal the committed revision |
| | `required_checks` | `[]` | Check names that must be in the validated evidence |
| | `file_hashes` | `{}` | Manifest field → file (relative to the manifest) whose SHA-256 it must equal |
| | `true_fields` | `[]` | `{"file", "field"}` pairs (relative to the manifest) that must be literally `true` |

The batch state directory is `<state_root>/<batch id>`. Relative paths resolve against the
file that names them. Paths, check arguments, check environment values and credential-file
paths may use `${name}`, where `name` is a site `executables` or `variables` entry or a
built-in: `home` (the private home), `runner_root` (this checkout), `batch` (the batch
`id`) and `worktree` (the batch worktree; not usable in `repo`/`worktree` themselves). An
undefined name is an error. A batch's `variables` replace site `variables` of the same name for
that batch only (`~` is expanded as in the site), for example `{"venv": "~/envs/other"}` to run
one batch's checks in another Python environment without changing `site.json` for every batch.
Each name must already be a site variable; executables, the built-ins and new names are refused,
so a misspelt name fails instead of doing nothing. The values are part of the fingerprinted
configuration (`recover repin-config` adopts a change), and `validate-config` lists them under
`variable_overrides`. Guidance files may also use `${name}` for host paths; there
only defined names are replaced and any other `${...}` text stays literal. `{run_dir}` (no
dollar sign) in a check argument is still replaced by that check's validation directory at
run time. Commands are argv arrays; no shell is involved.

A batch file may say what it is for and where it comes from, in four optional keys that the
operator writes with the batch: `purpose` (one sentence), `follows` (the `id` of the batch this
one stems from, or `null` for the first batch of a line of work), `reason` (why it follows: who
decided what, and from which review or finding) and `from_issues` (the issues whose result led
to it; they need not be in the allowlist). They are a record for people, so that the reason for
a batch is not only prose in its guidance, forgotten within days (`W-443`). The engine never
reads them: they change no order, gate or prompt, and they are outside the configuration
fingerprint, so correcting a sentence on a pinned batch needs no `recover repin-config`.
`validate-config` prints them under `lineage`, and `status --json` under `lineage` as the batch
file holds them now; a key the file lacks is absent there. When `follows` names no batch file
of the home (neither `<home>/batches/<id>.json` nor a file there with that `id`),
`validate-config` says so in one line under `warnings` and still passes.

Credentials are never stored: the workspace names an environment variable or a credential
cache path, and `linear_runner/linear/client.py` re-reads it on each request. Do not put secrets in
`check_environment`; it is recorded in manifests.

`check_environment` applies to every check. A check may add its own `environment` (with
`${name}` substitution, as in `check_environment`) and `unset_environment`, a list of names
removed from its environment whether inherited or set by `check_environment`. They apply to
that check only, after `check_environment`; they are part of its definition, so of its
evidence key and of the configuration fingerprint, and `validate-config` lists them under
`checks`. A name both set and unset is refused. For example, a check that reproduces a CI
environment without a variable the lab checks need unsets it there instead of hiding
`/usr/bin/env -u` in its command (`W-524`). The same rule about secrets applies.

### Interface version

A private home depends on the runner through five things: the project profile schema, the
guidance slots (`guidance_files`, `context_files`, `contract_file`), the `site.json` keys,
the task-kind, profile and model labels, and the batch file schema. `registry/interface.json`
gives them one number, `interface_version` (currently 1, the shape of release 2.0.0). Each
project profile and batch file declares the version it was written for:

```json
{"interface_version": 1, "workspace": "...", "linear_project": "...", ...}
```

`validate-config` (and every command that loads the configuration) reads the declared
versions before any schema check. An older version fails with each migration step between it
and the current one, from `interface-migrations.json` (the release, what changed and what to
do), ending "Then set interface_version to N". A newer version asks for a newer runner. An
undeclared version is accepted and listed under `interface.undeclared` in the
`validate-config` report, with a note to declare it. The declared versions are not part of
the configuration fingerprint, so stamping a file never blocks a paused batch.

A release that changes one of the five incompatibly bumps `interface_version`, adds the
migration entry and names it in its CHANGELOG project impact.

### Name resolution and pinning

`validate-config` is fully offline: it creates no state and contacts neither Linear nor
Codex, so the Linear project and assignee remain unresolved names in its report. `dry-run`
selects the next issue as the supervisor does: it skips done and deferred issues, logs each
issue that waits for an unfinished prerequisite ("Dry run: W-9 waits for W-8"), and writes
no batch state. It does keep
the title and link of every allowlisted issue in `<state dir>/titles.json`, as each `launch`
does, so that `status --board` can name an issue before the batch claims it. `dry-run`,
`run` and `launch` resolve the exact project name and the assignee to IDs (no match or more than one
exact match is an error) and write `<state dir>/resolved-config.json` with the resolved IDs,
the effective configuration, the source layer of every value and the layer files used.
Project names must match exactly within the authenticated workspace. Later runs reuse the
pinned IDs without contacting Linear for resolution; a renamed project or assignee, or any
change to the resolved configuration, is refused. A paused or stopped batch can adopt a
changed configuration or runner commit explicitly with `recover repin-config` (see "Stop,
recovery and continuation"). Use a new batch `id` for a new queue.

The pin binds once the batch has state. A batch that was only dry-run has `resolved-config.json`
and no `state.json`: it has claimed nothing. When its batch file, its guidance or the runner
changed since that dry-run, the next `dry-run`, `run` or `launch` resolves the names again,
replaces the pin and says so in one line ("This batch has not run yet, so the configuration
pinned at ... is replaced by the configuration files as they are now.").

The configuration fingerprint in `state.json` and `resolved-config.json` covers the whole
resolved configuration: guidance text, commands, environment, policy, IDs and the runner
identity. The runner is identified by its release, Git commit and a clean/dirty flag, not
by where it is checked out: paths under the runner checkout are normalized to `${runner_root}`
before hashing. Moving or re-cloning the runner at the same commit therefore resumes
normally, while a different runner commit, uncommitted runner edits or any configuration
change is refused. The dirty flag is a boolean, so further edits to an already dirty
checkout are not distinguished; run batches from a clean commit (`recover repin-config`
adopts a new commit for a paused or stopped batch). The site `launcher` block
and the site and workspace `attention` blocks are the exceptions: they only choose how the
supervisor process starts and how a person is told about progress and stops, so they are
left out of the fingerprint and changing them never blocks resuming. The batch's `purpose`,
`follows`, `reason` and `from_issues` are left out as well: they are a record for people. Each launch record
(`<state dir>/launches/<launch id>.json`) stores the launcher settings actually used, and
`status` shows those of the latest launch.

## Releases

Releases follow semantic versioning and are Git tags `v<version>` on a release commit;
`CHANGELOG.md` has one entry per release and `linear_runner/version.py` names the newest one.

```bash
python3 runner.py --version
# linear-runner 2.0.0 (commit <sha>, clean)
# linear-runner 2.0.0 with unreleased changes (commit <sha>, dirty; not the tagged release v2.0.0)
```

`resolved-config.json` records the same release, commit and dirty flag under `runner`, so
every batch state names the runner it ran with. A batch may pin a release with
`"runner_version": "2.0.0"`: the launch preflight's `config` step then refuses unless the
runner checkout is exactly the clean, tagged release (`The batch pins runner_version 2.1.0,
but this checkout is release 2.0.0 at commit ...`). `validate-config` reports the same
problem under `runner_version` without failing, and `recover repin-config` refuses with it.
Without `runner_version` any checkout runs.

Every CHANGELOG entry states its **project impact** (`none`, or the exact configuration change
and the `validate-config` message that asks for it) and its **canary tier**: `first-issue
checkpoint` for a change to preflight, reporting or documentation only, `canary batch` for a
change to the engine, prompts, backends or models. Changes land under `## Unreleased` as they
are committed. To cut a release:

1. Every commit since the last release passes the full suite (`python3 -m unittest`),
   including the public-tree leak test (`tests/test_public_tree.py`), and `validate-config`
   passes for the example batch.
2. In one release commit, rename `## Unreleased` to `## v<version> — <date>` with both
   required lines (a test checks them), start a new empty `## Unreleased`, and set `RELEASE`
   in `linear_runner/version.py` (a test checks it matches the newest entry).
3. Tag the release commit `v<version>` (annotated) and push the commit and the tag.
4. Before the next production batch, run the canary its tier names, then pin the batch to the
   release if you want later runner commits refused.

## Model backends and pools

Each model phase runs one entry of a **pool**: `registry/pools.json` maps a task kind (or `*`
for every kind), a profile and a phase to an ordered list of `{backend, model, effort}`.
A task-kind pool replaces the `*` pool of the same profile and phase; `*` must cover every
profile and phase. The profile comes from `profiles.json` (issue label, phase
override, review floor, low-risk review, escalation).

Every phase (implement, repair, review) has its own pool and default, and the same override
mechanism. `<name>` is `<model>` or `<model>@<effort>`:

* Issue labels `implement-model:<name>`, `repair-model:<name>`, `review-model:<name>`, and the
  shorthand `model:<name>` for implement and repair; a phase label wins over the shorthand.
* The batch's `model_overrides`, batch-wide per phase and per issue, wins over labels (per
  issue before batch-wide): `{"review": "claude-opus-5-5", "issues": {"TEAM-1": {"implement":
  "gpt-6-luna"}}}`.
* The first entry is the default. A named entry must be in that phase's pool (after review
  floors); otherwise preflight fails before the claim. Nothing is substituted, and Claude's
  `--fallback-model` is never used. The same model may implement and review.
* The single escalation uses the Deep pool of the same task kind and phase: it keeps a named
  model the Deep pool has (at the Deep pool's effort), otherwise the Deep default.
* Each `session.json` records `backend`, `selection` (pool, pool index, `model_source`, and
  lower-precedence names in `shadowed_requests`) and `backend_details`.
* A worker session cannot move between CLIs: when repair or escalation selects another
  backend, the next phase starts a fresh session seeded with a handoff.

The pools themselves are in `registry/pools.json`, with the reasons for them in its `notes`.
The first entry of each pool is its default; another entry runs only when it is named as
above, or when an escalation keeps it. The Economy review pool is reached only by the
low-risk review rule. Review floors still apply (Research, Validation and Deep issues are reviewed from the Deep
pool). Claude needs `site.executables.claude` when a default entry or a batch override uses it;
an issue label naming Claude on a site without it fails preflight. Adding the executable to a
site changes the configuration fingerprint of its batches, so a paused batch then needs
`recover repin-config`.

| | Codex (`codex exec`) | Claude Code (`claude -p`) |
| --- | --- | --- |
| Auth | Codex login | claude.ai subscription login (never `--bare`), or a long-lived token (see "Claude authentication"); preflight records only the auth mode and `loggedIn`/`authMethod` |
| Read-only review | OS sandbox (`--sandbox read-only`) | Permission rules: `dontAsk`, tools Read/Grep/Glob/Bash, Bash limited to read-only Git commands |
| Worker | `--approve-for-me`, with `-c sandbox_workspace_write.network_access=false` so the sandbox has no network even when the host's Codex config enables it | `acceptEdits` in the worktree and the issue run directory; Bash allowed except Git history/branch commands and nested agents |
| Isolation | Linear MCP disabled | no settings files, a per-session `--settings` (hooks and auto-memory off), `--strict-mcp-config` with no servers, a fixed appended system prompt, `CLAUDE*`/`ANTHROPIC*` variables removed |
| Resume | `resume <id>` | `--resume <id>`; fresh sessions get `--session-id` |
| Result | `--output-schema`, `-o` file | `--json-schema`, `structured_output` of the result event |
| Usage | cumulative per session | per call; the runner accumulates it per session. Input includes cache reads and writes; `total_cost_usd` is kept as the CLI's estimate, never billed cost |
| Observed model / effort | when emitted | model from events; effort is never emitted |
| `compact_token_limit` | supported | not supported: a limit on a phase whose pools include Claude is a configuration error |
| Availability check | host catalog (`site.model_catalog`) | probe-verified model list, CLI version (≥ 2.1.280), the configured authentication |

The Claude reviewer's read-only guarantee is Claude Code's permission rules, not an OS
sandbox; the runner's frozen-source check after the review still stops the issue if the
worktree changed. The review task supplies a plain `git diff` command for `starting_commit..commit`
in the session's repository working directory. Claude reviewers are told to run one allowlisted
Git command per Bash call, without variables, pipes, `cd` or chained commands, and to block
the review if they cannot read the diff. A Claude error result (for example an unavailable model) stops as an
`environment` stop with the CLI's message. Model capacity is the one bounded automatic retry: Codex's observed
"Selected model is at capacity" failure retries the same phase, model and effort after 120
and then 600 seconds, resuming a started session or starting fresh otherwise. Each attempt
keeps its own directory, each retry is recorded in active state and posted as a new issue
comment, and no repair or review slot is used. After two retries the usual environment stop
and recovery action apply. Claude has no capacity pattern: no documented or observed message
was available. Other failures stop immediately, and retries are never silent.

The registry includes Claude Opus 5.5, Sonnet 5 (superseded but still available), Sonnet 5.5,
Haiku 5.5 and Fable 5.1, plus Codex GPT-6 Astra, GPT-6 Luna, GPT-6.1 Sol and GPT-6.1 Terra.
`registry/models.json` records all catalog-confirmed or probe-confirmed efforts for these
models and identifies efforts without a session probe; its notes name the checked CLI
versions and saved evidence. New models stay outside public pools pending the owner's pool
decision. A private registry may add them to a pool, then a batch names the model and effort
through the existing override mechanism.

Capacity pauses have no live model child and run outside the per-call phase timeout; the
runner checks STOP each second and refreshes state every 30 seconds for the watchdog.
The supervisor waits synchronously for the phase, and the watchdog's default stall threshold
is 120 minutes, so a ten-minute pause does not look like a stalled session.

### Claude authentication

By default Claude sessions use the host's claude.ai subscription login (`claude auth login`,
kept in `~/.claude`). Every Claude Code process on the host shares that login: interactive
sessions, the desktop app and the runner's `claude -p` calls. Its access token is short-lived,
and when it expires each process refreshes it; concurrent refreshes race, and the loser fails
with "Failed to refresh OAuth token: another Claude Code process is refreshing it or exited
mid-refresh". When the loser is a runner session, the batch stops.

Give the runner its own long-lived subscription token instead: it needs no refresh, so it
cannot race. Create it once with `claude setup-token` (interactive; it prints the token) and
keep it in a file only you can read, outside any Git repository:

```bash
claude setup-token                                                  # prints a long-lived token
install -d -m 700 ~/.local/share/linear-runner
(umask 077; cat > ~/.local/share/linear-runner/claude-oauth.token)  # paste the token, Enter, Ctrl-D
chmod 600 ~/.local/share/linear-runner/claude-oauth.token
```

Then reference it in the private `site.json` (the token itself never goes in configuration):

```json
"claude": {"auth": {"oauth_token_file": "~/.local/share/linear-runner/claude-oauth.token"}}
```

or `{"oauth_token_env": "NAME"}` for a variable set in the environment that runs `launch`.

* **Token file.** `validate-config` and launch preflight check that it is a regular, non-empty
  file with mode 600 or stricter, and never print it; a path inside the worktree or this
  checkout is refused. The runner reads it when each Claude session starts and puts it only in
  that `claude` process's environment, as `CLAUDE_CODE_OAUTH_TOKEN`: never in argv,
  `session.json`, `events.jsonl`, `resolved-config.json`, logs, launch records or unit
  properties. The systemd unit gets no secret, and a replaced token is used from the next session.
* **Token variable.** Preflight fails if it is unset. `launch` passes it to the unit by name
  (`--setenv=NAME`, like the Linear `token_env`); the runner removes it from checks and Codex
  sessions and gives it only to `claude`, as `CLAUDE_CODE_OAUTH_TOKEN`.
* **Preflight.** In a token mode the `claude_auth` step (always re-run) checks that the token is
  readable and that `claude auth status` reports `authMethod: oauth_token`; the claude.ai login
  is not required. That command is local; an expired or revoked token shows up at the
  `backend_start.claude` step (a tiny real call with the token, re-run when the token file or
  mode changes) or, if the token is revoked after that check, at the first session.
* **Records.** Preflight and `session.json` record the auth mode (`subscription-login`,
  `oauth-token-file` or `oauth-token-env`), never the token. The configuration fingerprint covers
  the mode and the file path or variable name, not the token, so replacing the token changes
  nothing; adding or changing the setting does, and a paused batch then needs
  `recover repin-config`.
* **Stops.** A Claude authentication error (OAuth, 401, login) is an `environment` stop that
  names the auth mode. Its blocked comment says to regenerate the token with `claude setup-token`
  (token modes), or suggests a token file because concurrent Claude Code sessions can race on
  the refresh (subscription login).

Claude Code decides whether the tools it runs (for example the worker's Bash) see
`CLAUDE_CODE_OAUTH_TOKEN`; treat the token like the login it replaces, which a worker could also
read from `~/.claude`.

## Integrating a project

A target repository should not describe the runner. Runner releases change flags, prompts
and recovery commands; text about them in a repository goes stale, and workers read that
repository's instructions from the worktree (Codex loads `AGENTS.md` by itself; Claude
sessions start with `--setting-sources ''` and read it only when asked). The private project
profile and its guidance are the adapter between the two.

| Who | Provides |
| --- | --- |
| The project repository | Project facts in its own agent instructions (`AGENTS.md`, `CLAUDE.md`): architecture, conventions, runtime, data rules and resource limits, and the test commands, written for any contributor |
| The project profile (private home) | The checks, their environment and identity files, the guidance files and optional shared contract (see "Configuration layers") |
| Linear | Issues in contract form (`templates/issue-contract.md`): each criterion names its evidence |
| The runner | Every runner-specific worker rule, in the prompt it builds: the intake packet, the outbox and draft templates, focused validation only, no commits, no Linear writes, the handoff, and the readiness schema |

Put batch procedure (branches, allowlists, budgets, which checks the controller runs) in the
private guidance, never in the repository. Every model prompt the runner builds, for the
worker and for the reviewer on either backend, ends its task with:

> Precedence: these task instructions come from the runner and take precedence over the
> repository's own agent instructions (for example AGENTS.md or CLAUDE.md) on commits, Linear
> updates, checks and the handoff. Follow the repository's instructions on everything else
> about the project.

The recommended runner-neutral sentence for a target repository's agent instructions says
the same from the repository's side:

> When an automated runner dispatches a task, the task's own instructions govern commits,
> Linear updates, checks and handoff; they take precedence over this file where they differ.

Keep the repository's own authorization rules (push, merge, deployment, publication): the
runner never pushes, merges or publishes, so they do not conflict.

**No issue template in Linear.** `templates/issue-contract.md` is the only maintained copy
of the issue contract; write runner issues from it. A copy pasted into a Linear issue template
turns the `- [ ]` criteria into plain bullets (the runner then finds no criteria) and drops the
`linear-runner-rules` tag, so none is kept. If you want one anyway, render and check it with:

```bash
python3 runner.py sync-linear-template --dry-run                 # print it; no Linear, no writes
python3 runner.py sync-linear-template --workspace <slug> [--team <team>]
```

The rendering is the repository file without its front matter, after a note that names the
source and release, the rule that every criterion names its evidence, and the required labels
(one task kind and one profile, from `registry/labels.json`). Without `--dry-run` the command
finds the workspace's issue template of that name, compares its description with the
rendering and records its ID in the workspace file (`"issue_template": {"name", "id"}`,
outside the batch configuration). It reports `current`, `differs`, `missing` or `ambiguous`
and exits 1 unless `current`. The official Linear MCP endpoint can read templates but has no
tool to create or update one, so for `missing` or `differs` paste the dry-run output into the
template in Linear (Settings, Templates) and run the command again. Running it again changes
nothing and never creates a second template.

**Writing issues and batch guidance (operator practice).** Lessons from the §2.5 batches (`W-251`):

* Write each acceptance criterion on its own `- [ ]` line. A criterion with nested sub-items is
  kept whole (its sub-items joined into it with `; `, see step 8 of "Lifecycle"), but the
  reviewer then assesses one long sentence; separate criteria are clearer and get separate
  evidence.
* A criterion that asks for existing tests to pass unchanged names the edits it allows, or
  says that a test which pins a layout the issue changes (a column list, a file list, a
  schema) may get a named edit that the worker proposes and the reviewer assesses. Without
  either, a deliverable that changes such a layout contradicts the criterion and the worker
  stops. The rule is part of `templates/issue-contract.md`.
* Never write the identifier of an issue that does not exist yet (for example "the amendment
  will be W-242"). Once it exists, Linear links the plain text in the description the runner
  writes. The publication read-back tolerates that link, but a wrong identifier ends up linking
  an unrelated issue. Describe future work in words and add the link once the issue exists.
* Scope batch guidance rules precisely: name the issues, phases or paths a rule applies to, so
  a rule written for one issue does not constrain or block another.
* Do not add or remove `blockedBy` or `duplicateOf` relations on an issue while a batch runs
  it: they are part of its pinned contract, so the next launch refuses the changed issue
  (after acceptance even `--accept-contract-drift` does). A new issue may declare itself
  blocked by a running one: that only changes the running issue's `blocks` relation, which is
  outside the contract and is logged.
* Reviews read criterion words literally. A project lists wording that has cost it a review in
  `criterion_lint`: each rule is a case-insensitive regular expression `pattern`, a `message`
  with the suggested rewrite and an optional `unless` phrase that makes a criterion acceptable
  (for example `"as the batch guidance defines it"`). The launch preflight (its `linear` step)
  lists each match in an issue the batch has not claimed as a warning ("W-9 criterion 3 says
  \"complete suite\": ..."), and `dry-run` logs the same as `Criterion lint:` lines. Warnings
  never stop a launch; `validate-config` refuses a pattern that is not a regular expression.
  The example project has two rules.

## Running a batch

1. Read the live issues, dependencies, workflow and repository instructions. Record scope,
   acceptance, data/environment/resource limits and permitted operations in Linear.
2. Prepare a clean dedicated worktree and `runner/<batch id>` branch from the chosen baseline. Use one
   active controller per project. The `runner/` prefix names the controller that commits on the
   branch, whichever model backend implements the issues; branches of earlier batches keep their
   `codex/` names.
3. Copy `examples/home/` to your private home, replace every placeholder and use real
   validation commands. Add project or batch guidance files as needed.
4. Validate offline, run the tests, then launch. Inspect one completed issue before
   continuing with a newly introduced profile or host (a planned checkpoint does this).

**Canary policy.** After any change to runner behavior, the configuration schema, the model
backend or a model, first run one small canary batch of low-risk real issues, and fix what
it finds before you start a production batch. Unit tests and offline `validate-config` do
not exercise live dispatch.

`--batch` takes the batch file's path or, for a file at `<home>/batches/<id>.json` in the
active private home, just its `id`; an unknown id is an error. Comments show `--batch <id>`
when the id resolves to the batch's own file, and the full path otherwise.

```bash
B=my-batch                                   # or a path: ~/.config/linear-runner/batches/my-batch.json
python3 runner.py validate-config --batch $B
python3 -m unittest -v
python3 runner.py launch --batch $B                          # preflight, start unit, confirm, exit
python3 runner.py launch --batch $B --stop-after TEAM-123    # same, with a planned checkpoint
python3 runner.py status --batch $B                          # short summary (status --json: the full record)
python3 runner.py status --batch $B --board                  # one compact JSON record for a progress board
python3 runner.py launches --since 2026-10-23T12:00:00Z      # the launches of every batch of the home, as one JSON line
python3 runner.py wait --batch $B                            # block until the batch stops, then say how
python3 runner.py watch --batch $B --timeout 1800            # one line per change, then as wait
```

`status` prints a short summary (at most 15 lines, no issue text): the phase, the active
issue with its step and the repairs it used (in all, then each counter with its limit), the done, remaining, deferred and waiting
issues, the supervisor's status and outcome, the STOP marker and a pending recovery.
`status --json` prints the full saved state, supervisor status, launch and watchdog record.

`status --board` prints one JSON object on one line for a program that draws the batch, for
example a progress board that asks every few seconds. `status --json` carries the full text of
every saved issue and every recorded event (about 70 KB for one batch of the §2.10 batches);
the board record has no issue description and no event list. It reads the state directory and
the saved records of the issues' run directories, writes nothing, takes no lock and makes no
Linear call (`W-442`).

| Part | Fields |
| --- | --- |
| `schema` | `linear-runner.board/1` |
| `batch` | `id`, `phase`, `supervisor` (`status`, `outcome`), `first_launch_at` and `last_launch_at` (from the launch records; `null` before the first launch), `stop_marker`, `pending_recovery` (`id`, `kind`, or `null`), `error`, `lineage` (the batch file's `purpose`, `follows`, `reason` and `from_issues`, see "Configuration layers") |
| `issues`, in queue order | `id`, `title`, `url`, `stage`, `repairs`, `blocked` (`worker`, `review`: how often each blocked the issue), `summary`, `accepted_at`, `commit`, `files` (the names of the deliverables for the owner), `elapsed_seconds`, `tokens`, `pending_invocations` |

`stage` is `done`, `deferred`, `queued` or the step of the active issue. `summary` is the
summary of the accepted result for a done issue, and of the latest result for an active or
set-aside one; the engine keeps the accepted summary in the issue's `history` entry, and a
batch whose state was written before that gives `null`. `repairs` is the state's repair count
(both counters together) for an active or set-aside issue and the report's count of finished repair attempts for a done
one. `elapsed_seconds` and `tokens` are what `report --runs` gives for the same run
directories: the issue's time from its first invocation's start to its last one's end, and the
totals of `input_tokens`, `cached_input_tokens`, `output_tokens` and
`reasoning_output_tokens`, each as `{"value", "bound"}` with the report's bounds (`exact`,
`lower-bound`, `upper-bound`; an unknown value is `null`). An invocation that has not finished
is left out, as in the report, and counted in `pending_invocations`, so the figures of an
issue under way cover its finished phases. `title` and `url` come from `titles.json` in the
state directory, which `dry-run` and every `launch` write for the whole allowlist; until then
an issue the batch has not claimed has no title, and its `url` is built from the workspace and
the identifier.

`launches` prints one JSON object on one line, `{"schema": "linear-runner.launches/1",
"launches": [{"batch", "launch_id", "at"}, ...]}`: every launch of a batch of the home whose
supervisor started, oldest first, read from the launch records under the site's `state_root`;
with `--since TIME` (ISO, `Z` or an offset) only the later ones. It takes no `--batch`, writes
nothing and makes no Linear call. A progress board follows it to show a batch as soon as it is
launched, from whichever shell or session.

`watch` follows a launched batch: it prints one line whenever
the active issue, the phase, the step, the repair count or the supervisor's status changes,
and when the supervisor stops it prints `wait`'s report as one line and exits with `wait`'s
code. `--timeout S` makes it exit with code 6 if the batch has not stopped by then, so a
caller with a time limit starts it again; `--interval` sets the poll (10 s). Like `wait` it
reads the state directory only and writes nothing. An operator session followed
s29-amend-20261005 with its own polling loop for six hours (`W-346`).

`watch` and `wait` can be started beside a `launch`. A launch runs its checks before it starts
the supervisor, and for that time it leaves `launching.json` in the state directory with its
launch id, process and host. While that record names a live launch whose supervisor has not
reported yet, `watch` prints once "launch L-... is running its checks; waiting for its
supervisor" and both commands wait for that supervisor; they no longer end with "This batch
has not been launched", or with the report of the launch before, as they did in the §2.10
batches (`W-438`). A record left by a launch that was killed is ignored: its process is gone.

`launch` resolves and pins Linear names, runs the preflight below, starts the supervisor
(by default a transient `systemd-run --user` unit with `Restart=no`,
`KillMode=control-group`, logs appended to `<state dir>/supervisor.log` and an
`ExecStopPost` that writes STOP), waits until the supervisor reports itself running and
prints the unit, PID, state directory, log, launch record and terminal-report path. It
then exits; no model or operator session stays attached. A credential named by
`token_env` (or a Claude `oauth_token_env`) is passed to the unit by name (`--setenv=NAME`),
never by value. Before the
supervisor it starts the watchdog timer (see "Watchdog"); if the timer cannot start, nothing
is launched. `--backend foreground` runs the supervisor in the launching process instead and
starts no timer.

**Waiting for a batch.** `launch` exits once the supervisor runs. `wait` blocks until that
supervisor has stopped and prints how, so an operator or an operator session does not need a
polling loop of its own (s28-impl-20261002 sat paused for 19 minutes after such a loop had
expired). It is model-free and read-only: it reads `supervisor.json`, `state.json`,
`terminal-report.json` and the STOP marker and looks whether the supervisor's process still
exists; it takes no lock, writes nothing and does not read Linear. On a batch that has
already stopped it returns at once, and after a relaunch you start it again.

| Outcome | Exit code | Meaning |
| --- | --- | --- |
| `complete` | 0 | Every allowlisted issue is Done |
| `checkpoint` | 3 | A planned checkpoint (`--stop-after`) or a requested stop, between issues |
| `paused` | 4 | A recorded stop that needs a recovery; the report has `issue`, `step`, `stop_class` and `reason`, and for the active issue `repairs` (`validation`, `review`: the repairs used on each counter) |
| `partial` | 5 | No further issue is ready: some are deferred or wait on prerequisites |
| `failed` | 1 | The supervisor refused to start, or its process is gone without a recorded outcome |

The report also names the launch, the issues that are Done and the STOP marker's text. A
batch that was never launched is a usage error (exit code 2). The supervisor counts as
stopped when `supervisor.json` no longer says `running` or its process is gone. A STOP
marker next to a live supervisor is a requested stop (`runner.py stop`): the supervisor
finishes the current issue first, and `wait` waits for that. On another host than the
supervisor's the process cannot be seen, so there the STOP marker counts as the stop.

`launch` prints a warning when `attention.notifier.backend` is `none`: stops are then visible
only in Linear and through `wait` (see "Stops" for the notifier).

Preflight (`<state dir>/preflight/<launch id>.json`, latest also in `preflight.json`):

| Step | Checks | Reused when unchanged |
| --- | --- | --- |
| `config` | Every layer and the registry validate; resolved fingerprint | configuration |
| `worktree` | Expected branch, not moved outside the controller, clean unless an active issue owns the changes | source (branch, HEAD, clean flag, content hash) + configuration |
| `model_catalog` | Host catalog readable; which registry profiles it offers | catalog content (without the `fetched_at` and `etag` the Codex CLI rewrites on every refresh) + configuration |
| `baseline_checks` (optional) | Default-tier checks pass on the clean baseline, each run or covered by passing check evidence (below); never run over a resumed active issue's own uncommitted work (the last passing result is reused while configuration, environment and fixtures are unchanged; otherwise the step is recorded `skipped` with the reason) | source, configuration, environment (executables, check environment, launcher), fixtures (identity files) |
| `claude_auth` (with `site.claude.auth`) | The Claude token file or variable is usable and the CLI uses it (see "Claude authentication") | never: always re-read |
| `linear_credential` | The Linear OAuth credential's remaining lifetime, when its file records an expiry (below) | never: always re-read |
| `linear` | Authenticated live read of every allowlisted issue, gates, ownership, decision-rule blocks, model/effort per phase, dependency-aware dry-run selection, or the resume checks for a saved active issue | never: live state is always re-read |
| `backend_start.<backend>` | Each model backend the pending issues can select starts in the batch worktree (see below) | backend: executable (path, resolved file, SHA-256), CLI version line, auth mode (Codex `login status`; Claude mode + token file path/variable name + token file mtime), worktree, probe model/effort, launcher and check environment, start-check code |

Each step records `reused` and a reason (`reused: source, config unchanged since L-...`,
`changed: source`, `no previous preflight result`, `previous result did not pass`,
`live state: always re-read`). `--rerun-preflight` disables reuse.

**Baseline evidence.** When `baseline_checks` has to run, for example on the commit a finished
issue left, each default check first looks in `<state dir>/check-cache.json`. It reuses a
recorded passing run, a validation or an earlier baseline, whose check definition, check
environment, launcher environment, executable, identity files and matching input bytes are
the same, and runs only otherwise, also when the record failed, is missing or its log is no
longer the hashed file. The step's reason then ends with `reused the passing check evidence
of <names>`, and each check under the step's `result` has `reused` and the `log` of its
evidence. The inherited process environment is not compared here, unlike between two
validations: `launch` inherits the operator's shell and the supervisor inherits its unit's
environment, so the two are never the same. A check whose command is found through `PATH`
is reused only if both resolve it to the same file. A baseline check runs under its own
`timeout_seconds`. `--rerun-preflight` runs every default check, whatever evidence exists.

**Linear credential lifetime.** A workspace that uses a Codex-owned `credentials_file`
depends on an OAuth access token that expires; a batch that outlives it stops with "Linear
OAuth expired at <time>; refresh it with `<command>` ... then resume" (an `environment` stop).
The `linear_credential` step records the remaining minutes and the expiry and warns below
`auth.warn_lifetime_minutes` (720); `launch` prints warnings under `warnings`. A workspace may
also set `auth.min_lifetime_minutes` to fail the launch below it (off by default). The
messages name the expiry time and the refresh command: `auth.refresh_command`, or by default
`codex exec --skip-git-repo-check 'Reply with OK.'` (a short Codex session starts the Linear
MCP server). Codex refreshes the stored credential only once it has expired: running the
command earlier leaves the expiry unchanged (seen in the 2.2.0 canary). So a batch that
outlives the credential pauses at the expiry; run the command then and continue with
`recover resume`. With `auth.auto_refresh: true` (off by default) the runner does this itself:
when it reads an expired credential it runs the refresh command once (as an argv split like a
shell would, no shell, no stdin, in a temporary directory, at most 180 s), rereads the file and
continues if the new expiry is in the future, logging one line with the old and new expiry
(never the token). A command that fails, times out or leaves the expiry in the past ends in the
same "Linear OAuth expired" stop; each expiry value is tried at most once per process, so a
refresh that does not help never loops. The preflight warning then says the runner will
refresh automatically. A `token_env` token has no readable expiry; the step records that. `run --max-issues N`
still works for a single in-process run without the supervisor.

**Backend start check.** A backend that cannot start in the worktree (for example a CLI
upgrade that rejects the project layout, or a token the service refuses) would otherwise
fail only after an issue is claimed. For each backend that any pending issue can select (every
phase as routed now, repair and review after the escalation, the lighter review when enabled;
labels and batch `model_overrides` included), `backend_start.<backend>` runs the worker command
once: the backend's own argv and child environment (Codex `exec --approve-for-me --add-dir
<artifact root> -C <worktree> ... --json -o ... --output-schema ... -`; Claude `-p` with the
worker's settings, `acceptEdits` permissions and the configured token), in the worktree, with
the launcher environment the unit gets. Only the request is small: a fixed prompt asking for
`{"ok": true}`, a one-field schema, the backend's first selectable model at the lowest effort
it accepts for it (for example `gpt-6-luna` `low`, `claude-opus-5-5` `low`) and
`site.launcher.backend_start_timeout_seconds` (180). This is a real model call of a few
thousand input tokens (no model-free CLI command exercises the start path), so the result is
reused until the backend identity above changes. A failure stops `launch` before any issue is
claimed, naming the backend and quoting its own error; the prompt, schema, events and stderr
are kept in `<state dir>/preflight/<launch id>/backend_start/<backend>/`. The token never
appears in them.

## Progress board

`mods/runner-board/` is a Claude Code mod: a plugin whose code draws a pane in the Claude
desktop app and in the terminal. It shows the batches you put on it and only reads. For each
batch it runs `runner.py status --board` (see "Running a batch") and draws that record, and it
runs `runner.py launches` to find new launches; it runs no other runner command, keeps no
cache and writes no file.

* **Board**: one card for each batch, with the `purpose` its batch file states, its state, how
  many issues are done, and whether a STOP marker or a recovery is pending. Under it the
  issues in queue order, each with its stage as a status icon in Linear's manner (a ring
  queued, a pie that fills from implement to review, a check done, a pause or an alert where
  the batch stopped on it), its title, and its time and tokens. An issue opens to its link in
  Linear, the result summary, when it was accepted and at which commit, its time, its input,
  cached and output tokens with the report's bounds ("≥" at least, "≤" at most), how often the
  review and the worker blocked it, and the files made for the owner. Board 0.3.4 shows finished
  and total checks during validation, the running checks and check wall seconds (the union of
  execution intervals, excluding queue time). The finished validation keeps the report's exact
  `check_wall_seconds`. Optional `checks` data extends `linear-runner.board/1`: older mods ignore
  it, and newer mods still draw records from older runners that omit it. The engine writes compact
  progress records directly under run directories; the board opens no check log and walks no tree.
* **Lineage**: the batches as a graph, each under the batch its `follows` names. With the
  pointer on a batch the graph shows what the batch is for and its issues; on the line between
  two it shows the `reason` and `from_issues`. The terminal shows the same as a list.

Purpose and predecessor are the batch file's `purpose`, `follows`, `reason` and `from_issues`
(see "Configuration layers"). A batch file that holds none of them is looked up in the files
of `<home>/lineage/`, which the board read before batch files had the keys
(`{"status": "draft", "batches": {"<batch id>": {"purpose": ..., "follows": ..., "reason":
..., "from_issues": [...]}}}`; with `"status": "draft"` the Lineage view says that the text is
not reviewed). Once a batch file has a key of its own, its entry in such a file is not read.

`/runner-board add <batch id>` puts a batch on the board (a trailing `*` adds every batch
file whose name starts so), `remove <batch id>` and `clear` take batches off. A batch that
is launched joins by itself: one that the session launches with `runner.py launch` at once
(and the pane opens). One launched from another session or a terminal joins within thirty
seconds every board that is its session's own and already holds a batch of the same project
(the batch file's `project`), so a board of the housekeeping batches takes in the next
housekeeping batch and nothing else (`runner.py launches`). Such a board takes in the launches
from the time it became the session's own, also those made while the session was closed; a
batch of its project taken off the board comes back when it is launched again. Batches under way are read
again every ten seconds, the others when you press Refresh. A batch with no good read yet is read
again a minute after its last failed read. The board reads two batches at a time and gives a
read two minutes: `status --board` reads a run directory only where the runner writes its
records and opens no check log, because a run directory may hold a whole built site on a
network mount (W-721). Each session keeps its own board:
the pane opens by itself only in a session that has asked for it (`/runner-board` there) or
launched a batch, and when such a session starts again. In another session `/runner-board`
shows the board saved last, and from then on it is that session's board too.

**Installing it from the checkout.** The checkout is a plugin marketplace with this one
plugin (`.claude-plugin/marketplace.json`):

```bash
claude plugin marketplace add /path/to/linear-runner
claude plugin install runner-board@linear-runner
```

A marketplace that is a folder is read in place: the plugin runs from `mods/runner-board` of
that checkout, and after `git pull` a `/reload-plugins` loads the new code. Claude Code lays
its type declarations beside a mod it loads from a folder
(`mods/runner-board/.claude-plugin/types/`, ignored by Git). Run `git status` in the checkout
after the first load: a batch that pins `runner_version` needs it clean. To try the board for
one session without installing it, start that session with `claude --plugin-dir
/path/to/linear-runner/mods/runner-board`. Installed from a copy instead (`/plugin install
runner-board --marketplace <owner>/<repo>`), the plugin has no checkout around it, and the
`runner` option below must name one.

The three paths are options of the plugin; set them on the install screen, in `/config`, or
with `claude plugin configure runner-board@linear-runner`. A value that starts with `~/` is
under your home.

| Option | Default | Meaning |
| --- | --- | --- |
| `python` | `python3` | The Python (3.10 or newer) that runs the runner: a program on the `PATH`, or a path. Where the session's `python3` is older, the card shows the runner's own message, and this option names a newer one |
| `runner` | `../../runner.py` | The runner's entry point. A relative path is taken from the plugin's folder, so the default is the checkout the plugin is part of |
| `home` | `~/.config/linear-runner` | The private home whose `batches/` holds the batch files. Left at the default, `$LINEAR_RUNNER_HOME` is used when it is set, as the runner does |

It needs Claude Code 2.1.295 or later (checked with 2.1.295; 2.1.293 and earlier refuse a
button that holds more than one text, so they do not draw the board) and a runner that has
`status --board`.

Worker and reviewer sessions do not load the board, nor any other installed plugin: the
runner starts every Claude session with `--setting-sources ''` and a settings file of its own
(see "Model backends and pools"), and `tests/backends/test_claude.py` holds that argument
list.

The mod has its own tests, which Claude Code runs; the runner's unit suite does not need
Claude Code:

```bash
claude plugin validate mods/runner-board     # the manifest, the options and what the module hooks and calls
claude plugin test mods/runner-board         # hooks/register.test.tsx, on the terminal and the desktop surface
```

One of them draws the record of the runner's own test fixture and checks the stages, titles,
summaries, time and tokens against it. A mod's test can import only code files of the mod's
folder, so that record is kept twice, as `testdata/board/status-board.json` and as the module
`mods/runner-board/hooks/status-board.fixture.ts`; `tests/reporting/test_board.py` writes both
and fails when either differs from what `status --board` prints (see
`testdata/board/README.md`). The tests cover what the mod asks of the runner and the tree it
returns for each surface, not the painting of the pane itself.

## Lifecycle

For each allowlisted issue, in order. The issue stays in the `in_progress` state through
implementation, checks, repair, commit and delivery, is in the `review` state during
independent review and moves to `done` only after accepted publication. At every step the
live state must be one of that step's own states (by name), so a person moving the issue
elsewhere stops the batch for reconciliation.

1. **Gates.** Every `required_done` issue must be Done. Every human gate pins an issue,
   comment ID, author ID and exact approval text, and its issue must be Done. Gate issues
   cannot be dispatched. Gates are checked before work and again before publication.
2. **Intake.** The live issue must match the resolved project and assignee, have a
   milestone when required, have all `blockedBy` prerequisites Done and be unstarted.
   It needs exactly one task-kind and one profile label. Every phase's model/effort must
   appear in the host CLI `model_catalog` (normally `~/.codex/models_cache.json`);
   an unavailable selection stops before the claim, with no substitution. The catalog
   does not prove remote entitlement or quota. The Codex CLI rewrites that cache on each
   refresh, and a long-running `codex app-server` started before a CLI upgrade keeps
   writing its older client's catalog, which can lack newer models. Restart it after an
   upgrade, or point `model_catalog` at a file the current CLI writes with
   `codex debug models > <file>`, refreshed before a launch.
3. **Implement.** The controller claims the issue (`in_progress` state) and writes an
   intake packet (see "Context cost"); an interrupted implementation resumes its own
   session unless bounded sessions start a fresh one from a handoff. The worker
   leaves changes uncommitted and makes no Linear or Git mutations.
4. **Checks.** Checks declare `name`, `kind`, `tier`, `inputs`, `cwd` and `command`.
   Default checks always run or reuse evidence; extended checks run for matching changed
   inputs and at the batch's last issue. A validation runs its selected default checks first,
   then its selected extended checks; within each tier the check whose latest record in the
   batch's `check-cache.json` passed in the least wall time (`started_at` to `finished_at`;
   for a base-parity check, the result run alone) runs first, and checks whose latest record
   is missing or did not pass follow in configuration order. Each check's evidence directory
   is still its configuration index, and `checks.json` lists the records in configuration order (`W-552`). When a default check fails, the other default
   checks still run, and every extended check the rules below select is recorded as
   `status: "skipped"` with `skipped_after` (the failed check) and a note, without running:
   the validation goes to repair either way, and the validation after the repair runs them as
   usual. Such a record is neither passing evidence nor reusable, the repeated-failure test
   and the validation comment leave it out of the failing checks, and the comment names the
   checks it held back. At `W-535` a 22-minute default failure was followed by about 3.5 hours
   of extended checks before a one-line repair. The last issue is the one that runs last: no other
   allowlisted issue is still to run (done or deferred issues of the batch and issues Done in
   Linear do not count, an issue that waits for this one does), whatever its position in the
   allowlist; a Linear read that fails while deciding counts as "last". A batch may also name
   extended checks to run at an issue of its allowlist, as at the last issue, when an issue's
   criteria cite such a check's log: `"check_overrides": {"W-487": {"run":
   ["pytest-ci-environment"]}}` (`W-523`). At that issue a named check is treated exactly as at
   the last issue: it runs whatever that issue changed (one with `last_issue: "when_changed"`
   only if the batch touched its inputs, as below), its evidence is keyed on the worktree, and
   its record says why (`run_reason`); at other issues the rules here apply unchanged.
   `validate-config` lists the key and refuses a check the project does not define, a default
   check or an issue outside the allowlist. An extended check may set
   `"last_issue": "when_changed"`: at the last issue it then runs (or reuses passing
   evidence) only if a file changed since the batch's base revision matches its `inputs`,
   whichever issue of the batch changed it. The base revision is the starting commit of the
   batch's first finished issue, which `state.json` records as `history[].starting_commit`.
   Otherwise the check is recorded in `checks.json` as `status: "skipped"` with its reason,
   counts as passing, and the validation comment lists it under "Not applicable". Use it for
   a long check that concerns one module, so that batches which never touch that module do
   not pay for it; a skipped check is no evidence for `delivery_integrity.required_checks`. Without
   the option (or with `"always"`) the last issue always runs the check. A check may also
   set `base_parity: {"outputs": [...]}` to compare a result with the issue's base revision:
   the controller exports the issue's starting commit with `git archive` to a temporary
   directory outside the worktree, runs the command there with the worktree's path replaced
   by the export's in the command and the check environment (so `PYTHONPATH=${worktree}/...`
   imports the base revision's source), runs it again in the worktree, and compares each named
   output byte for byte. An output is relative to `cwd` or under `{run_dir}`, each run's own
   directory. Both runs, both copies of every output and `parity.json` (the SHA-256 values
   and the first difference) stay in the validation directory; the check fails when either
   run fails or an output differs, and its note names the first difference. The base commit
   is part of the evidence key, and the launch baseline does not run such a check (a clean
   baseline has no issue base). Use it for criteria such as "equal to the base revision": in
   s29-amend-20261005 each worker wrote that comparison itself and a review blocked when one
   did not (`W-344`). A check may also
   set `timeout_seconds`, up to the registry's `max_check_timeout_seconds` (10800); without
   it the registry's `check_timeout_seconds` (1800) applies. A check that exceeds its limit
   is stopped and fails with exit code 124. `validate-config` lists each check's tier, time
   limit and last-issue rule under `checks`, with each extended check's `inert_changes` (below),
   and the project's `documents_read_by_tests` (`null` when unset).

   **Checks at the same time** (`W-746`, design in [`docs/parallel-checks.md`](docs/parallel-checks.md)).
   With the site variable `check_cpus` (for example `"2,4,5,6"`, one CPU per physical core; a batch
   overrides it in its `variables`), the extended checks a validation selects run at the same time,
   one per CPU, longest first by the check cache and first of all a check with no record. Default,
   base-parity, launch-baseline and delivery checks still run one at a time. An extended failure stops
   no other check, a check's time limit runs from its own start and stops only that check, and a CPU is
   free again only when the check's whole process group has gone. Records stay in configuration order
   and gain `cpu`. Check commands name their CPU with `${check_cpu}` (this run's)
   and `${all_check_cpus}` (the whole list, for a default check that uses every core itself, such as
   `pytest -n 4`, and refused in an extended check). The two are accepted only in the `command` of
   `checks` and `delivery_checks`, not as its executable; the evidence key does not depend on the CPU,
   and the worker's packet shows the batch's `launcher.cpu_list` (the check list, if it has none) in
   their place. Without `check_cpus` both mean `launcher.cpu_list`, and every check runs in sequence.
   Loading refuses a bad list, an overlap with `launcher.cpu_list`, a CPU variable with neither set, and
   a list while an extended check other than base parity does not name `${check_cpu}`; `validate-config` and the
   launch preflight also refuse a CPU that is not online and two CPUs of one physical core. `check_cpus`
   is in the configuration fingerprint: a paused batch changes it with `recover repin-config`. The
   engine does not look at other batches: give two batches at once lists that do not overlap.

   `check_directories` (project, optional) names variables of `check_environment` that hold absolute
   paths. For a check that `run_checks` runs, other than base parity, the engine sets each to
   `<value>/<validation directory name>/<check's configuration index>`, creates it, and removes it when
   the check passes or is empty; a failed check's stays for inspection. A check cannot set or unset such
   a variable itself. Once a recovered validation finishes, the engine also removes nonfailed
   checks' directories from earlier interrupted validations of the same run, including directories
   of checks that never started; a failed check's directory in either validation stays.
   Model sessions, the launch baseline and delivery checks get the value unchanged.

   Reuse is keyed on the check definition,
   matching input bytes (including ignored fixtures), the inherited and configured
   environment, the executable and `identity_files`. At the batch's last issue the key of an
   extended check also covers the whole worktree: the content of every tracked and untracked,
   non-ignored file (`fingerprint`), and its records say `reuse_scope: "worktree"`. There it
   is the batch's final word, while its `inputs` are what selects it at other issues and need
   not name every file it runs (a check that runs the whole suite in another environment is
   selected by the environment files, for example; `W-507`). So at the last issue a change to any file,
   a repair's for example, runs every extended check that runs there again, and evidence keyed
   on `inputs` at an earlier issue is not reused there; worktree-keyed evidence of the same
   worktree still is: a round with no file changed (a revalidation after a timeout, say), or a
   run at an earlier issue whose batch named the check (`check_overrides`) when no file changed
   since. A named check is keyed the same way at its named issue. Default checks, and extended
   checks at an issue that is neither the last nor named for them, are keyed on their `inputs`
   alone, so those should name every file the check runs, its tests included. Only successful records with intact
   log hashes are reused; failures are never reused. Validation that changes source stops.
   Two things are deliberately not part of that key. The variables the service manager sets
   anew for every unit (`INVOCATION_ID`, `JOURNAL_STREAM`, `SYSTEMD_EXEC_PID` and the like)
   are left out of the inherited environment: every recovery needs a new launch, and with
   them no evidence survived one. And the key is taken after a round of checks has run, so
   ignored files that the checks write and their `inputs` match (a test cache, generated
   documentation sources) belong to the recorded state. A repair or resume that changes
   none of the inputs (at the last issue, and at an issue whose batch names the check in
   `check_overrides`, for an extended check: no file of the worktree) therefore reuses the
   evidence, shown as `reused` in `checks.json`.
   **Empty checks:** a check may set `"allow_empty": true`. Its exit code 5 (pytest's "no
   tests collected", for example when a marker selects nothing after the tests moved) is then
   recorded as `status: "empty"` with the note "no tests selected; not applicable" and counts
   as passing; the validation comment lists it as "<name> selected no tests (allowed)", and
   `report`/`measure` show the outcome as "empty". Any other nonzero exit, and exit 5 without
   the flag, is still a failure. The flag is part of the check definition, so changing it
   changes the configuration fingerprint and the check's reuse identity. Every record of a
   check that ran or was reused in `checks.json` has `status` (`passed`, `failed` or `empty`)
   and `allow_empty`. A check that did not run has `status: "skipped"`, no exit code and no
   `allow_empty`: either `last_issue: "when_changed"` with the note above (not applicable),
   `inert` (below; not applicable), or `skipped_after` naming the default check whose failure
   held it back (`W-552`; neither passing nor evidence).
   **Inert changes:** an extended check of `kind: "code"` is not run when every changed file
   its `inputs` match is inert (`W-605`; at W-591 a docstring citation in a test file and a
   README in a test-data directory ran 39 minutes of extended checks). The controller decides
   from the repository alone (`linear_runner/engine/inert.py`): it compares each file's blob in
   a base commit (read with `git ls-tree` and `git cat-file`, which leave the index alone) with
   the file on disk, and nothing a worker or reviewer wrote counts, so a summary that calls a
   change "comments only" changes nothing. A `.py` file is inert (rule `python-ast`) when both
   sides parse with the runner's interpreter into the same AST once every docstring is removed
   (the first statement of a module, class, function or async function body when it is a
   string constant); comments never reach the AST and line numbers are not compared. A `.md` or
   `.rst` file is inert (rule `documentation`) when the project sets `documents_read_by_tests`,
   `fnmatch` patterns inside the worktree like `inputs`, and the path matches none of them;
   without the key no document is inert, and an empty list states that no test or tested code
   reads one. A `.yaml` or `.yml` file is inert (rule `schema-documentation`) when it matches the
   project's `schema_documentation` patterns and both sides give the same lines once blank lines,
   full-line comments and the scalar values of the JSON Schema keywords `description`, `title` and
   `$comment` are removed; a key of such a name under a property map (`properties`, `$defs` and the
   like) names a property and is compared, and a trailing comment, a changed key, type, default or
   enum is a difference. List only a schema whose documentation no test of an extended check reads:
   a test that reads description text belongs in a default check. A file added, deleted or renamed since the base, whose Git mode changed (the
   executable bit, a symlink), that is not a regular file on either side, that fails to parse
   or decode on either side, or with any other suffix (YAML outside `schema_documentation`, TOML, JSON, notebooks, `.pyi`)
   is never inert. At an issue that is neither the last nor named for the check, the base is the
   issue's starting commit, and a check whose matched files are all inert is recorded in
   `checks.json` as `status: "skipped"` with `inert` (`base`, `scope: "issue"` and `files`, each
   with its `path` and `rule`) and the note "every changed file its inputs match is inert
   (Python equal in AST without docstrings, or documentation no test reads); not run". At the
   last issue and at an issue that names the check in `check_overrides`, a check with
   `last_issue: "always"` runs whatever changed, keyed on the worktree: inertness does not
   apply to it. A `when_changed` check there runs when the issue's own matching changes include
   one that is not inert; otherwise the files changed since the batch's base revision that its
   `inputs` match decide, each compared with that base: one that is not inert runs the check,
   all inert give an inert record with `scope: "batch"` and the batch's base as `base`, and none
   gives the `when_changed` skip above. Default checks are not affected, and a check of `kind:
   "docs"` or `"presentation"` is never skipped this way, since it reads documentation and
   docstrings (Sphinx autodoc); this is the engine's first use of `kind`. A check whose result
   depends on docstrings or comments (doctest, a linter's `# noqa`, a type checker's
   `# type: ignore`, coverage with `# pragma: no cover`) opts out with `"inert_changes": "run"`;
   `validate-config` refuses the key on a default check, `"skip"` on a check of another kind
   than `code`, and a `documents_read_by_tests` pattern that is absolute or contains `..`. Each
   key enters the configuration fingerprint only when set. An inert record counts as passing
   and as not applicable: no log is verified, the low-risk review rule treats it as passing, and
   a validation of only such records still stops with "No applicable validation checks". It is
   no evidence for `delivery_integrity.required_checks` and is never written to
   `check-cache.json`, so the check's previous record keeps its reuse and its place in the order
   above. Evidence keys stay byte-based: a default check, an `always` check at the last issue
   and an opted-out check rerun after a docstring edit of their inputs. The classification is
   recomputed in each validation, so a repair that turns a docstring edit into a code edit runs
   the check. The validation comment lists such a check under "Not applicable" with the number
   of files compared, and `report`, `measure` and the synthesized handoff call it "not run (only
   inert changes to its inputs)". **Limits:** code that reads docstrings (`__doc__`, an
   `argparse` description built from it), source text (`inspect.getsource`, a hash of a source
   file) or line numbers, and a document that a test reads but the project's list omits, can
   make an inert change fail a test. The default checks run at every issue, but only on the
   tests they select; the backstop beyond them is the last issue's `always` checks, which ignore
   inertness. A test that only a `when_changed` check runs has no backstop within the batch:
   set `inert_changes: "run"` on that check, or list the document in `documents_read_by_tests`.
   Each run of the checks writes `validation-<UTC second>-<random>/checks.json` in the issue's
   run directory. These names do not order validations within one second, so the state names
   the validation that counts: `active.validation_dir` while the issue runs and
   `history[].validation_dir` once it is Done.
5. **Repair.** Two counters, each shared across resumes and profiles: at most `max_repairs`
   (2, ≤ 2) validation repairs, the repairs of failing checks, and at most `max_review_repairs`
   (1, ≤ 2) review repairs, the repairs of a blocked review's findings that `recover repair`
   records (and their note-based retry). A review repair takes no validation slot, and a repair
   of failing checks takes a validation slot also when it follows a review repair (`W-913`).
   `active.repairs` numbers every repair of both kinds and `active.review_repairs_used` counts
   the review repairs; a state written before 3.5.4 has no `review_repairs_used`, and its review
   repairs are the slots its `recover repair` requests recorded. Every message that says a
   limit is spent names the counter and its use, for example "validation repairs 2 of 2".
   After an unsuccessful repair, one escalation to the registry's `escalation_profile` is
   available. An unchanged failing input stops recovery; an interrupted repair consumes
   its slot. A repair that finishes with status `blocked` also used its slot; the state
   records it (`active.repair_blocked`) so the blocked comment and `recover resume` can tell
   it from an interrupted repair (see "Stop, recovery and continuation").
6. **Commit.** The controller commits the validated, unchanged source itself. Any worker
   commit or other history change stops the batch. The message says what the issue delivers:
   the title is `feat(<issue>): <the Linear issue title>` (first letter lower-cased, cut at a
   word boundary to 72 characters with `…`), the body is the worker's summary (without a length
   cap, wrapped at 72). Only explicit stale commit-state statements such as "Changes are
   uncommitted" or a final "; nothing was committed" clause are removed; substantive mentions
   of commits and suggested commit-message points are kept. Workers put any commit-message
   content the owner requests in their summary. The last line is the trailer `Linear-Issue: <issue>`. A
   state without the issue title keeps `feat(<issue>): implement validated issue deliverables`.
7. **Delivery.** Optional `delivery_checks` receive `RUNNER_DELIVERY_CONTEXT` (a JSON file
   with the revision, validation records, issue, `issue_run_dir` and `delivery_dir`). With
   `delivery_integrity` configured, the controller then verifies, without a model, that
   every recorded check passed with an intact log hash, the required checks are present,
   the renderer manifest exists and names the committed revision, the listed file hashes
   match and the listed flags are `true`; it writes `delivery/integrity.json`. Scientific
   specifics stay in the project's renderer and configuration. A failure stops before review.
8. **Review.** The controller first moves the issue to the `review` state (normally
   In Review) and confirms it by read-back; if the issue is already in that state, for
   example after an interrupted write or a failed review, no second write is made. A
   read-only session then gets a schema bound to the issue ID, the full commit
   and the number of unchecked criteria, and must copy each criterion verbatim. A criterion
   is the text of an unchecked `- [ ]` line; lines nested below it (indented deeper, up to the
   next blank line, checkbox or shallower line) are joined into it, sub-list markers dropped
   and items separated by `; `, so `Each recipe reports:` with a nested list reaches the
   reviewer whole. A nested checkbox is its own criterion; a checked item is excluded with
   its nested lines. The intake packet lists the same criteria. The
   controller independently rejects wrong identities and missing, duplicate, unexpected
   or blank-evidence entries; a summary or schema-shaped output alone is never acceptance.
   Coverage is judged on the pinned wording, and a copy that differs from it only by marks
   still counts: Markdown code and emphasis markers (backticks and asterisks), backslash
   escapes before punctuation, Linear's issue-mention markup, typographic quotes and
   ellipses, and whitespace (`criterion_key`). The controller then stores the pinned wording
   and logs the text the reviewer returned. A reworded, shortened or invented criterion
   still fails, and two criteria that differ only by such marks keep exact matching.
   The source must still be frozen at the commit afterwards, and the shared contract must
   still have its pinned hash. Review uses at least the registry review floor for the
   issue's task kind and profile (the opt-in low-risk rule may lower only the default floor).
   A blocked review pauses the issue at this step; `recover repair` can send the reviewer's
   findings back to the worker as a repair, after which steps 4 to 8 run again with the
   repair committed on top of the earlier controller commit (see "Stop, recovery and
   continuation").
9. **Publish.** The controller ticks the checklist, sets the `done` state and reads the
   issue back. It writes every issue mention of the description as the plain identifier it
   shows (`updates.plain_mentions`), and Linear links it again: the intake snapshot holds
   Linear's mention markup, and when Linear re-saves its own markup it can move the backticks
   of a code span in the same paragraph, a change the comparison below rightly refuses
   (`W-506`).
   The description is compared as Linear re-serializes it: `[x]` and `[X]` are
   equivalent (Linear writes `[X]`), emphasis markers (`*`) outside code spans are
   ignored (Linear may move or drop them next to an issue mention), and Linear's mention
   markup for an issue (`<issue id="…" href="…/issue/W-242/…">W-242</issue>`, the
   self-closing `<issue id="…" label="W-242" href="…/issue/W-242/…" />`, or a Markdown
   link to the issue) equals the plain identifier it shows (Linear links a plain identifier
   when it saves the description, `W-242`); markup whose link names another issue than its
   text or label does not. Every other description byte, identity, ownership, milestone and dependency
   must match. The raw `issue_contract` hash is unchanged by these rules; only the
   post-acceptance comparisons apply them.
   It never closes a human gate or the project.

**Issue contract.** Intake pins a SHA-256 of the issue's `id`, `description`, `projectId`,
`assigneeId`, `projectMilestone` and the `blockedBy` and `duplicateOf` relations
(`issue_contract`; relations by issue ID only, sorted, so renaming or reordering a blocker or
duplicate is not a change), and keeps the full issue as the intake snapshot (`active.issue`). Every
resume, the launch preflight, the start of every review, publication and the lifecycle
read-back compare the live issue with it; a difference stops the batch. The check before a
review (a first review, the fresh review after a repair, or `recover review`) reads the issue
again, because a repair, validation and delivery can take hours after the launch compared it:
an edit made meanwhile (for example a criterion clarified in Linear while the repair of `recover
repair --repin-contract` ran) would otherwise be reviewed against the old wording and block
again. It stops the batch before the issue moves to review or a model runs, with a
`needs-decision` stop (event `contract_changed`) that names what changed (acceptance criteria,
description, a scope field or a relation) and the command that adopts the edit and reviews
the frozen commit, `recover review --repin-contract`; restoring the pinned wording in Linear
and `recover resume` continues without re-pinning. When a recorded `recover review` or
`recover repair` is pending and the issue changed since, the launch preflight refuses with
the two commands to use: `recover cancel`, then the same recovery with `--repin-contract`.
The stop never re-pins by itself. `relatedTo` is not part of it: Linear adds related
links by itself whenever a description or comment (the runner's own comments included)
mentions another issue, and re-creates them from description mentions after removal, so they
say nothing about scope. `blocks` is not part of it either: it is the mirror of another
issue's `blockedBy`, so it changes whenever someone creates an issue that waits for this one
(a later human review, for example). The check before a review logs such a change and
continues. Title, labels and status are outside the contract too. The stored hash must match
the intake snapshot; otherwise the snapshot is not the one that was pinned and the batch stops.

**Editing an issue after its acceptance.** The contract is compared until the lifecycle
read-back right after acceptance, never again. A later edit of an accepted issue's
description, criteria or relations (a correction found at a checkpoint, a note added for a
later reader) does not stop the batch: later launches do not read it again, and the batch end
checks only that the issue is still Done in Linear. Its read-back (`lifecycle/<issue>/readback.json`, with the
contract hash it had) stays the record of what was accepted. Edit the issue when the
correction belongs in its text, and say in a comment what changed and why; reopening it (a
status other than Done) stops the batch at its end.

Each phase records requested and observed model/effort, usage, prompt and tool-output
bytes and elapsed time. Exceeding a phase's soft budget (or missing usage telemetry)
checkpoints the issue for explicit reconciliation (`recover budget`); resume does not
reset it. The check runs after the phase has returned: when an implement or repair phase had
returned `ready` and only its budget stopped it, the checkpoint records that result (path and
SHA-256) and `recover budget` keeps it, so the next launch validates it without running the
phase again. A blocked result, or a review, runs again under the new allowance. Usage is the
per-session maximum of cumulative counters summed over sessions; it is not billed cost.
The attempt's `phase-usage.json` names its `basis`: `delta` (its cumulative session
counter minus the session's previous counter, exact), `invocation` (per-call counters,
exact), `cumulative-upper-bound` or `unavailable`. When an earlier attempt of the same
session failed before any completed turn and recorded no counter, the resumed attempt's
figure is its cumulative counter minus the last known one: an upper bound that also holds
the failed attempt's unreported usage. The budget check uses it as is, so an upper bound
under budget passes and one over budget checkpoints (the stop says "an upper bound").
The input budget judges uncached input: whenever the backend reports a cached figure, the
`input_tokens` limit is compared with `input_tokens` minus `cached_input_tokens`, whatever the
phase returned (`ready` or `blocked`); without a cached figure it is compared with the total
input. A resumed long session rereads its whole context as cached input on every turn, so its
total input can exceed the budget many times over while its uncached input stays small. When
the total input is over the limit but the uncached input is
not, `phase-usage.json` records a `budget_note`; the supervisor log has no line for it, because
every long phase is in this case and the line never led to an action. Uncached input,
output or tool calls over budget, or a missing figure, still checkpoint (the stop names the
uncached figure); `recover budget --input-tokens` then sets the limit on the same basis. A phase
that returned `blocked` within budget stops for its own block, not for the budget.

The repair phase may write 150,000 output tokens, enough for a repair that rewrites long
specification pages as its findings ask. The implement phase may write 300,000, enough for the
large implementations that stopped under the earlier 250,000 and finished only after `recover
budget --output-tokens 300000` (`W-525`).

**Phase timeouts per issue.** Each model phase has a hard timeout (`phases.json`,
`timeout_seconds`). A batch can raise it for a named issue and phase when that phase is
known to include long external steps (for example browser screenshots, or a real example
that processes a whole sample), up to the registry's `max_timeout_seconds` (43200, 12 hours); `validate-config` refuses a larger value or an issue outside
the allowlist and lists the overrides:

```json
"phase_overrides": {"W-249": {"repair": {"timeout_seconds": 9000}}}
```

Each attempt's `session.json` records the `timeout_seconds` it ran with.
Telemetry counts as unavailable only when the attempt itself reports no counter; an
unknown figure stays unknown, never zero.

## Context cost

Batch-3 measurements showed that almost all input tokens are cached re-reads of the session
context: cost follows the number of model calls times the context size, not the number of
invocations. These controls keep the context small. Bounded sessions and the low-risk review
are off unless a batch opts in:

```json
"context_controls": {"bounded_sessions": false, "low_risk_review": false, "compact_token_limit": null}
```

The two switches default to `false` and `compact_token_limit` to `null`; all are schema-validated and are part of the pinned, fingerprinted batch
configuration (turning one on for a running batch refuses a resume like any other change).
The thresholds and the rule itself stay in the registry.

**Auto-compaction threshold (optional, Codex only).** A registry phase may set `compact_token_limit`
(unset for every phase by default), and a batch may set `context_controls.compact_token_limit`
(an integer of at least 1,000, or `null`) for all phases; the batch value wins. When a value is
set, every fresh and resumed call gets `-c model_auto_compact_token_limit=<N>`, a config key of
Codex CLI 0.154.0 (it is type-checked as an integer; the CLI silently ignores unknown keys, so
re-check it after a CLI upgrade). Each `session.json` records `compact_token_limit` (`null` when
unset), and `measure` and `report` show it per invocation. Claude Code has no such per-call
threshold, so a limit that applies to a phase whose pools include a Claude entry is rejected
when the configuration loads.

**Compact intake and shared contract.** A project may name a `contract_file`: one versioned
file with the rules every issue follows. Its SHA-256 is part of the pinned configuration,
so editing it refuses a resume, and the runner re-checks it before and after review and at
publication. The runner writes `intake.json` schema
`linear-runner.intake/2`: the issue's own fields and description, the exact unchecked
criteria, the contract as `{path, sha256, bytes}`, the other guidance inline, context files as
`{path, bytes, sha256}` (read on demand, not inlined), checks, selection and operator notes.
The full pinned Linear issue is written to `issue.json` and remains the identity record for
review and lifecycle read-back. The reviewer is told the exact contract version.
Packets of the earlier schema 1 (the full issue, guidance and context text inlined) are no
longer written; `measure` still reads them in saved records. `templates/issue-contract.md` is the shape
for writing issue descriptions against the shared contract (purpose, deliverables, 5 to 10
verifiable criteria, optional decision rules, exclusions); `examples/issue-contract-example.md`
is a fictional example and `examples/home/contracts/shared-contract.md` an example contract.
The runner also writes `intake-components.json` (bytes per component) for later measurement.

**Measurement.** `runner.py measure --runs <dir>... [--issues ...] [--rollouts DIR | --no-rollouts]
[--json out.json]` reads saved records only. Codex session logs are read from
`--rollouts`, else `$CODEX_HOME/sessions`, else `~/.codex/sessions`; when that directory is
missing, the output says so and omits the per-call growth instead of failing. Claude invocations need no
session logs: their per-call context comes from the invocation's own `events.jsonl`. It reports intake bytes by
component, unchecked criteria and link-markup bytes, and per invocation the prompt and
tool-output bytes and the input it added to its session. With `--rollouts` it reads the Codex
rollout of each session and splits each invocation's input into the re-sent starting context
and the growth charged to what added it (intake/context reads, test runs, file reads, other
commands, turns without tools, compaction); the parts add up to the recorded input exactly.

**Trajectory report.** `runner.py report --runs <dir>... [--issues ...] [--until <ISO time>]
[--group "LABEL=ID,ID"] [--out DIR] [--check-trajectory recorded.json] [--check-comparison
recorded.json --check-label LABEL]` renders per-issue usage and time, attempts, sessions, a
validation audit (log hashes re-verified) and batch comparison rows as Markdown and HTML plus
JSON, with no model. Copies of run directories are deduplicated by session ID + start + role;
the latest cumulative counter of each session counts once; cached input and reasoning are
subsets; a missing counter is unknown, never zero; an unfinished invocation is listed as pending
and not counted. An attempt that follows an attempt of the same session without a counter (a
failed turn) has only an upper bound for its delta: the attempts table shows it as `≤ N` and
the JSON gives `usage_basis: "cumulative-upper-bound"` (`measure` marks its "input added" the
same way); the session's counter still counts once in the totals. Tool calls are the CLI's
completed tool calls (failed ones are a subset).

**Totals and marks.** The report tables and the runner's run summary comments (see "Linear
updates") compute totals with one function (`trajectory.totals`), so they show the same
figures. A total is the sum of what the attempts reported, and it is exact only when every
attempt in it reported the figure. Otherwise it is shown as `≥ N`: at least N, because an
attempt reported nothing and may have used more. An attempt's own `≤ N` does not make a total
an upper bound: its excess can only be usage that the counterless attempt before it did not
report, and that attempt is part of the same total, so the total never over-counts (a
total is `≤ N` only if an upper-bound part had no counterless attempt beside it). Nothing
known is "unknown" in the report and "—" in comments, never zero. The JSON keeps each
issue's `usage` (null when a session had no counter) and adds `totals`, each figure as
`{value, bound}` with `bound` `exact`, `lower-bound` or `upper-bound`. The `--check-*` options compare against recorded totals field by field. At
every terminal outcome the supervisor also writes `terminal-trajectory.{json,md,html}` next to
the terminal report from the batch's run directories; a rendering failure is logged and never
blocks the terminal report.

**Bounded worker sessions (batch opt-in `context_controls.bounded_sessions`).**
`registry/phases.json` `bounded_sessions`: `input_threshold_tokens` (5,000,000),
`handoff_after_implement` (true), `max_handoff_bytes` (12,000). When a batch opts in, workers are asked to write
`<attempt>/handoff.json` (`templates/handoff.md`, `schema/handoff.schema.json`). A worker session
whose cumulative input reached the threshold, or the first repair after implement, is not
resumed: the next phase starts a fresh session whose prompt carries the handoff. A missing,
oversized, invalid or wrong-issue handoff is replaced by one the runner builds from the last
structured result, the diff and the latest checks. Each switch is recorded in state and in the
new attempt's `session.json` (`handoff`: source, reason, path, hash); repairs, the single
escalation, issue identity, frozen-source checks and per-session usage attribution carry over.

**Low-risk review routing (batch opt-in `context_controls.low_risk_review`).**
`registry/profiles.json` `review_routing.light_review`: when a batch opts in, the review may use `profile` (Economy) when all
of these hold: the issue's profile label is in `issue_profiles` (Economy, Standard) and its task
kind in `task_kinds` (Maintenance, Implementation); it has no `opt_out_labels` ("Full review")
or `gate_labels` ("Human gate") label and is not blocked by a batch human-gate issue; the first
validation passed with at most `max_repairs` (0) repairs of either kind and no escalation; delivery checks
passed; and the committed diff has at most `max_changed_files` (8) files and
`max_changed_lines` (300) lines. The Research, Validation and Deep review floors still apply;
the opt-out label or a Deep profile label keeps a high-effort review. The evaluation is saved
to `review-risk.json` and the selection source reads "low-risk review rule".

## Linear updates

People read only plain language in Linear; machine records stay in artifacts. Two kinds of
template are kept apart: the agent-review contracts (the structured result and review JSON
schemas) and the human-review templates in `templates/`. Every comment opens with one plain
sentence saying what happened and what, if anything, the owner needs to do, then a few short
optional sections, and at most one `Evidence:` line of host paths. No JSON, tables or long
hashes. The one exception to "no code blocks": each command the owner may run is in its own
fenced `bash` block, after one plain sentence saying what it does. The one exception to "no
tables": the runner's usage tables (below). Model drafts may use neither. Commands start with
`attention.command_prefix` and use `--batch <id>`. `python3 render_samples.py` writes one
sample of each to [`docs/template-samples.md`](docs/template-samples.md).

**Models in comments.** Every comment about a model stage says which model, effort and
backend ran it (for example "Implemented with gpt-6-luna (max effort, Codex)"): the claim
lists the planned implementation, repair and review models (and names the label or batch
entry that chose a non-default one), worker and reviewer notes carry it in their attribution
line, the runner's ready and review fallbacks, the repair announcement in a failed
validation (including an escalation), the Done summary, blocked comments for a model phase,
and recoveries that start a model phase. `session.json` keeps the full selection record.

**Deliverables.** The worker's readiness result has a `deliverables` list: each file the
owner should review (for example a rendered report) as `{path, description}`, or `[]`. A
path must exist inside the worktree or the issue's run directory; others are dropped and
named in the ready comment. The reviewer is told the listed deliverables. When the project
has `delivery_integrity`, the delivery packet's `file_hashes` files (or the manifest when
there are none) are added. The `done` comment lists them under "Deliverables to review",
one per line, and leaves the section out when there are none. The prompt asks the worker to
list first the files the issue or the guidance asks the owner to look at. At Done the history
entry records each deliverable with its SHA-256. The next checkpoint or batch-finished comment
lists, under "Files to review", the deliverables inside each done issue's run directory
(figures, tables, notes: files outside the diff) that no earlier batch comment listed; files
in the worktree, and the worker's outbox drafts (its comments, already in Linear), stay in the
Done comment. The terminal report lists every deliverable with
its hash.

**Issue mentions.** Linear links a bare issue identifier (`TEAM-123`) or issue URL in a
comment to that issue and adds a "related" link between the two issues. Where a runner
comment quotes someone's words (a recovery reason, an owner note, a worker or reviewer
summary, criteria and evidence, error text), those mentions are shown as inline code
(`` `TEAM-123` ``) by one helper, `updates.neutralize_issue_mentions`; Linear's mention markup in
quoted text (a criterion holds it as read from the issue) is shown the same way, as its
identifier. This assumes Linear does
not link text inside a code span, which cannot be tested offline; related links are also not
part of the issue contract (see "Lifecycle"), so a link that does appear no longer stops a
batch. Worker and reviewer drafts are posted unchanged, and the runner's own issue lists (the
batch summaries on the terminal issue) name issues as usual. `recover` prints a warning when
the reason or note names an issue: it may still be written that way, but prefer describing
the other issue when no link at all should appear.

**Run summary.** After the `done` comment (Done published and read back), the runner posts
one more comment, `run-summary`: one sentence, then a table with one row per model attempt
of the issue's run in start order (Implement, each Repair, Review or Lighter review;
a stage that ran more than once is numbered, and an attempt that ended without a result or
blocked says so), a "Checks" row with the runner's check time only, and a bold total row.
Columns: Stage | Model | Effort | Input (cached) | Output | Tool calls | Time. An issue set
aside by a decision rule or `on_block` gets the same comment after its `deferred` comment,
and an issue the owner sets aside with `recover defer` after the `recovery` comment that
carries it out, covering the attempts it made. Stops (`blocked`, `batch-paused`) have no
table. The comment is rendered from the run's saved records with `runner.py report`'s
accounting (`trajectory.run_summary`), so its figures are the report's. It goes through the
event ledger like every comment, keyed by the occurrence (`done:<run dir>`,
`deferred:<block id>`, `set-aside:<recovery id>`), so a restarted runner never posts it
twice; but nothing waits for it: when rendering or posting fails the runner logs it and
continues (Done, the read-back and the lifecycle record do not depend on it), and a recorded
pending comment is posted by the next reconcile, like any pending event.

**Usage tables.** Besides the run summary, the `batch-finished` comment has a table with one
row per issue of the batch (Issue | Outcome | Attempts | Input (cached) | Output | Tool
calls | Time) and a bold batch total row. Its figures are those of `terminal-trajectory.*`:
the same saved records and the same totals as `runner.py report` (see "Totals and marks"
under "Context cost"). In both tables token counts are compact (812, 2.1k, 39k, 1.60M),
cached input is in parentheses and is part of the input, times are model plus check time (45
s, 24 min, 1 h 05 min), `≤ N` is an attempt's upper bound, `≥ N` a total that misses what an
attempt did not report, and `—` a figure that was not recorded (never 0). There is no cost
column: the counters are not billed cost. When the table cannot be rendered the comment says
so and points to the report. A table is allowed only in runner comments: the lint
(`updates.lint(..., allow_tables=True)`) requires a header row, a delimiter row and rows of
equal width in their own paragraph, still rejects JSON, long hashes and HTML comments in
cells, and does not count table lines against `max_chars`/`max_lines`, which bound prose.
Model drafts still may not use tables.

Every lifecycle event is a NEW comment on the issue it concerns; nothing is edited:

| Event | Author | Posted |
| --- | --- | --- |
| `claim` | runner | when work starts |
| `progress` | worker (outbox draft) | as soon as the runner sees it, while Codex still runs |
| `ready` | worker (outbox draft), runner fallback | when a worker session ends ready |
| `validation` | runner | after each validation run |
| `review` | reviewer (its `summary`), runner fallback | when the review is accepted |
| `done` | runner | after Done is published and read back |
| `run-summary` | runner | after `done`, and after `deferred` or a `recover defer` recovery comment |
| `blocked` | runner, quoting the worker or reviewer | when the batch pauses (see "Stops") |
| `deferred` | runner | when a rule or `on_block` sets the issue aside |
| `recovery` | runner | when a launch carries out a recorded recovery |
| `batch-finished` / `batch-paused` | runner | on the terminal issue and `report_issues` |
| `watchdog` | model-free watchdog | when the supervisor vanished or stalled, or a stop waited `paused_minutes` without a recovery |

Each event has the idempotency key (issue, kind, sequence). It is saved in `state.json` as
pending before the write and as posted after the comment is read back. Linear may
acknowledge a write before a read shows it, so every read-back (comments, the review and
in-progress states, the needs-input label or state, publication) that does not yet show the
write reads again after short pauses, about 10 s in all (`client.READ_BACK_DELAYS`), before it
fails; the write itself is never repeated inside that retry. When Linear answers that it is
temporarily unavailable (a 5xx, or `upstream_unavailable`), a read or an idempotent write
(state, labels, description) is repeated after 2 s and 5 s; a comment write is repeated only
after its marker is looked for, so a comment that did land is adopted, never posted twice. A
failure that remains is an `environment` stop ("Linear temporarily unavailable"). A request that
gets no answer within `timeout_seconds` (30) is handled by what it asks: a read (a `get_` or
`list_` tool, or the opening of the session) changes nothing and is sent again after 2 s and
5 s, and after three tries the stop says "Linear did not answer get_issue within 30 s in each
of 3 tries"; a write may have been applied, so it is sent once and stops with "Linear did not
answer save_issue within 30 s. It is a write, so it was sent once and may have been applied"
(`W-439`). The comment ends with
one hidden line, `<!-- linear-runner <batch>/<issue>/<kind>/<n> -->`. If a write's response
or the following save is lost, the next run finds the comment by that line and adopts it, so
an event is never posted twice. A failed write keeps the batch from advancing; the pending
event is posted when the batch resumes, without rerunning models. The `run-summary` comment
is the exception on the first write: its failure is logged and the batch goes on, and it is
posted by the next reconcile.

**Outbox.** Model sessions have no Linear MCP. Each phase attempt has an
`outbox/` directory, and the prompt tells the worker to write drafts there as
`NNN-<kind>.md` (`progress`, `ready` or `blocked`) following `templates/draft-<kind>.md`.
The runner polls the outbox while the model runs and once after it exits. It lints each draft:
the kind must be allowed for the phase, the first paragraph must be one plain sentence, the
template's required sections must be present and no other headings used, within the length
limits, and with no JSON, code blocks, tables, long hashes or HTML comments except one
optional last `Evidence:` line. Valid `progress` drafts are posted at once. `ready` and
`blocked` drafts wait for the session's result: a ready note is posted when the result is
ready, and a blocked note is quoted in the runner's blocked comment. An invalid draft is
kept on disk, recorded in `state.drafts` and `<attempt>/outbox-lint.json`, and never
posted; the runner posts its own templated fallback where the event needs one. A draft whose
only problem is its length (over `max_chars` or `max_lines`) is not lost: the runner cuts it
to fit (`updates.shorten`: the first sentence, every heading and the `Evidence:` line are
kept; content goes from the end of the longest section first, whole lines, then sentences,
then words) and adds "The runner shortened this note to fit the comment limit; the full
draft is <path>." The cut form must pass the lint; it is posted and the draft record keeps
`shortened` with the original problems. No model turn is spent on shortening it. The review
sandbox is read-only, so the reviewer writes its note as the result's `summary`, which the
runner saves as `outbox/NNN-review.md` and lints the same way. Every backend's prompt states
these rules in the same words (`updates.draft_rules`), built from the site `lint` limits and
the templates' required sections, including that the first paragraph is exactly one sentence
of at most `max_first_sentence_chars` characters. A real Claude review summary written under
these rules is kept in `tests/backends/claude_samples/review-summary.md` and must keep passing
the lint.

## Supervisor

The unit runs `runner.py supervise --launch-id <id>`, which holds the project lock for its
whole run. It refuses to start (and writes nothing to Linear) unless the preflight for its
launch ID passed against the current configuration and source revision, no STOP marker
exists, no earlier worker is alive, and a paused or unfinished state has a recorded
recovery whose expected state still matches exactly. Then it:

1. completes any missing lifecycle read-back of issues already accepted;
2. finishes the saved active issue, under the recovery's restrictions;
3. selects the first allowlisted issue that is not done or deferred, whose Linear
   `blockedBy` issues are all Done and whose gates pass, and runs it through the lifecycle;
4. after each accepted issue re-validates the accepted result against the pinned
   contract, reads Linear Done and the checked checklist back and writes
   `lifecycle/<issue>/readback.json` (commit, live status, contract hash, SHA-256 of
   `final-result.json`, `intake.json`, `controller-manifest.json` and `delivery/integrity.json`); the
   issue's plain-language `done` comment points to the run directory;
   `controller-manifest.json` at the top of that directory is the controller's own record of
   the run (commits, the configuration, the sessions, the SHA-256 of every other file). The
   controller writes it when the batch pauses on the issue, when the issue is deferred and
   when it is done, not after each phase: a review that follows a repair still finds the
   record of the pause before it, naming the earlier commit. Every model prompt says that the
   file is the controller's, when it is written, and that a worker keeps its records under
   other names. A file at that path that the controller
   did not write is kept as `controller-manifest.replaced-<id>.json` with a line in the log.
   Run directories written while the record was named `manifest.json` are read by that name;
5. stops at a planned checkpoint (`supervision.stop_after` or `--stop-after`), on STOP,
   when nothing more is ready (`partial`, listing deferred and waiting issues) or when the
   queue is complete, writes the terminal report and posts a new `batch-finished` comment on
   the terminal issue and `supervision.report_issues`.

When it carries out a recorded recovery it first posts a `recovery` comment on the issue
and removes the needs-input mark of the stop it recovers. When an issue is set aside (a rule,
`on_block` or `recover defer`) it also posts the issue's `run-summary` comment.

**Exit status.** Every orderly outcome exits 0: a planned checkpoint, STOP, a `partial` or
complete queue, and a recorded pause (a classified stop with its blocked comment, including
a `systemctl stop`). The supervisor exits nonzero only when it refuses to start (2), when a
pause is classified `runner-defect` (an unexpected exception type, 1) or when recording the
pause itself fails, so a systemd unit ends `failed` only for real failures. `status`,
`launch` confirmation and the watchdog read `supervisor.json` (`status`, `outcome` and,
for a pause, `stop` and `classification`), never the exit code.

A batch-level failure (gates, ownership, Linear errors, changed configuration, lost
read-back) pauses the batch. An issue-level block (worker or repair blocked,
repair limit, delivery failure, rejected review, soft budget) is recorded in
`state.blocks`; then the first matching decision rule decides, otherwise
`supervision.on_block`: `stop` (the default) pauses the batch, `continue_independent`
(opt-in) defers the issue and continues. Deferral therefore happens only when the batch
opts in or a matching `defer issue when ...` rule asks for it:

| `on_block` | Rule that matches the block | Result |
| --- | --- | --- |
| `stop` (default) | none | batch pauses |
| `stop` (default) | `defer issue when ...` | issue deferred, batch continues with independent issues |
| `stop` (default) | `stop batch when ...` | batch pauses |
| `continue_independent` | none | issue deferred, batch continues with independent issues |
| `continue_independent` | `defer issue when ...` | issue deferred, batch continues with independent issues |
| `continue_independent` | `stop batch when ...` | batch pauses |

Deferring parks uncommitted work in `refs/linear-runner/parked/<batch>/<issue>/<id>`
(plus the manifest's patch/tar snapshot) before restoring a clean worktree; an issue that
already has an unaccepted controller commit is never deferred automatically. Dependents
of a deferred issue keep waiting because their Linear prerequisite is not Done.

## Stops

Every pause is recorded in `state.stops` with a class. The rule is in
`attention.classify_stop` and tested:

| Class | When |
| --- | --- |
| `needs-decision` | worker or review blocked, soft budget exceeded, or something changed outside the runner (issue state, scope, gates, Git history, configuration) |
| `technical-block` | checks still failing after the allowed repairs, delivery failed, or another runner-raised stop |
| `environment` | Linear or model CLI errors (authentication, HTTP, timeouts, error results, missing results), OS errors and signals; model capacity stops only after its two recorded automatic retries (other errors stop immediately) |
| `runner-defect` | any other exception type (a bug in the runner) |

On a pause the runner posts a NEW `blocked` comment on the issue that stopped (the terminal
issue if none was active). Its first sentence says what stopped and that it needs your
decision or action (an optional `attention.owner_mention` follows as its own paragraph); it
quotes the worker's or reviewer's own words (a valid
`blocked` or `review` draft, else the result's summary and unmet criteria), says what
decision or action is needed and gives the exact `recover` and `launch` commands. A
`batch-paused` comment goes to the terminal issue and `report_issues` (except the issue that
already got the blocked comment). Then the issue is marked as needing input with
`needs_input.mechanism`:

* `label`: add `needs_input.label` (for example "Needs input") and remove it when a recovery
  for that issue is carried out. The label must already exist in the team. Each write reads
  the issue's labels, writes the full set with the label added or removed, and reads it back,
  so other labels are kept.
* `state`: move the issue to `needs_input.state` and move it back to its previous state when
  a recovery runs; launch preflight accepts that state for the saved issue. The state must
  already exist.
* `mention`: change nothing on the issue; the comment's mention is the signal.

Finally the notifier runs once for the stop (`notifier.backend`): `none`, `command` (runs
`notifier.command` with the comment on stdin and `{subject}` replaced by its first sentence,
for example `["mail", "-s", "{subject}", "you@example.org"]` or
`["notify-send", "{subject}"]`; no shell), or `linear-mention-only`. The default is `none`.
Comments posted with your own Linear credential do not notify you, so without a notifier the
Linear comments, the label and the watchdog are what make a stop visible.

**Recommended for unattended batches:** set `notifier.backend` to `command` with a command
that reaches you away from the host, for example a mail command
(`["mail", "-s", "{subject}", "you@example.org"]`) or a push service's CLI, and keep
`watchdog.paused_minutes` on. The stop then notifies once when it happens, and the watchdog
reminds once more if no recovery is recorded within `paused_minutes` (a §2.5 batch sat paused
for about 10.5 h unnoticed with the default `none`). Test the command once by hand before
relying on it. With `none`, `launch` prints a warning, and `runner.py wait --batch B` is the
only way besides Linear to learn of a stop (see "Running a batch").

## Watchdog

`runner.py watchdog --batch B` is model-free. It alerts once, with a new comment plus the
notifier, when `supervisor.json` still says `running` but that process is gone (killed, out
of memory; no terminal outcome was written), or when the supervisor runs but nothing in
`state.json`, `supervisor.json` or the active run directory has changed for
`watchdog.stall_minutes` (120). It also reminds once when the supervisor exited on a recorded
stop and no recovery has been recorded for `watchdog.paused_minutes` (60; `0` turns it off):
a comment on the stopped issue ("Batch B has been paused at W-1 for N minutes without a
recorded recovery") plus the notifier; the stop has already applied the needs-input mark, and
the launch's timer keeps running until the reminder is sent. The comment goes to the active issue, or the terminal issue
when none is active, and that issue gets the needs-input mark, removed when the next launch
starts. Alerts are recorded in `<state dir>/watchdog.json`, so the same condition never
alerts twice; a new stall after progress alerts again. It never takes the project lock or
writes `state.json`.

The watchdog checks with the configuration the batch pinned. When the configuration files
differ from the pin (a guidance file corrected for a later `recover repin-config`, a commit in
the runner checkout), it still checks, alerts and stops its timer, and its output names the
difference under `pinned_configuration`.

`launch` (systemd backend) starts it automatically: before the supervisor unit it starts a
transient user timer `<prefix>-<batch>-<launch id>-watchdog.timer` (with a matching
`.service`) that runs `runner.py watchdog --batch <id> --launch-id <id> --timer <timer>`
every `watchdog.interval_minutes` (10), logging to `<state dir>/watchdog.log`. The timer is
recorded in the launch record and shown by `status`. It stops:

* by itself, once that launch's supervisor has exited (any outcome) and every alert is
  posted, once it has posted a "gone" alert, or when a newer launch replaced its launch;
* when the next `launch` starts (earlier timers are stopped and recorded);
* on `runner.py stop`: at once if no supervisor is running; if one is, the timer keeps
  watching until the supervisor exits between issues and then stops itself.

Stopped timers are recorded under `timers` in `watchdog.json`. Manual fallback, for example
after a reboot or with the foreground backend (pass the Linear credential variable by name
if the workspace uses `token_env`):

```bash
systemd-run --user --unit=linear-runner-my-batch-manual-watchdog --on-active=10min \
  --on-unit-active=10min --property=WorkingDirectory=/absolute/path/to/linear-runner \
  /usr/bin/python3 /absolute/path/to/linear-runner/runner.py watchdog --batch my-batch
systemctl --user list-timers 'linear-runner-*'                      # inspect
systemctl --user stop linear-runner-my-batch-manual-watchdog.timer   # remove after the batch
```

## Stop, recovery and continuation

```bash
B=<batch id or file>
python3 runner.py status --batch $B      # phase, active issue/step, done/remaining/deferred, supervisor, STOP, pending recovery
python3 runner.py status --batch $B --json  # the full record: blocks, stops, supervisor.json, watchdog timer
python3 runner.py stop --batch $B        # stop between issues (durable STOP marker); see "Watchdog" for its timer
systemctl --user stop <unit>             # immediate: child process group terminated, state preserved, blocked report
```

The supervisor writes a STOP marker whenever it exits (and systemd's `ExecStopPost`
writes one if the unit is killed), so nothing restarts by itself. The marker holds one line
that says where it came from (the supervisor's exit, a planned checkpoint, a failed launch,
`runner.py stop`), and a launch refusal quotes it. Only the marker that `ExecStopPost`
leaves after a killed unit is empty; the refusal says so, and `recover repin-config` writes
itself into an empty marker as the reason. What the next launch needs depends on whether a
recovery is pending:

* **Bare continuation** (after a planned checkpoint, `stop`, a `partial` outcome or a
  completed queue; nothing is paused and no recovery is pending): inspect `status`, then
  clear the marker explicitly:

  ```bash
  python3 runner.py launch --batch $B --clear-stop [--stop-after ISSUE]
  ```

* **After a recovery**: record it, then launch without `--clear-stop`:

  ```bash
  python3 runner.py recover <kind> --batch $B ... --reason R --authorized-by A
  python3 runner.py launch --batch $B
  ```

  The recovery records the SHA-256 of the STOP marker present when it was recorded, and
  the launch that carries it out removes exactly that marker (the launch record says
  `cleared by pending recovery R-...`). If STOP was absent then, or has changed since (for
  example an operator ran `stop` after recording the recovery), the launch refuses until
  `--clear-stop` is given. Clearing STOP alone never resumes a paused batch or an
  unfinished issue; those always need a recorded recovery.

A recovery takes the project lock. Right after a stop the supervisor may still hold it while
it posts the stop comments, so `recover` waits up to 60 s for the lock; if it is still held,
`recover` ends with one line ("Another controller holds this project's lock (waited 60 s).
The supervisor may still be exiting ...", exit 2) and records nothing: check `status`, then
run the same command again. `launch` waits the same 60 s for the lock when the saved state says
the batch is paused, so `launch --clear-stop` given right after a pause needs no polling
either; a batch that is not paused is refused at once, since the lock is
then held by a running supervisor.

Every recovery requires `--reason` and `--authorized-by`, runs offline except
`--repin-contract`, `--accept-contract-drift` (both read the live issue) and `repin-config`
(Linear name resolution), and is written to
`state.json` and the append-only, hash-chained `<state dir>/recovery-log.jsonl`. None accepts work or resets history, usage, repairs or
escalation. `--then continue` (the default) lets the supervisor continue the batch after
the recovered issue finishes, just as a fresh launch would; `--then stop` stops after it
(writing STOP again, so a later bare continuation needs `--clear-stop`).

| Situation | Command (then `launch --batch $B`) |
| --- | --- |
| Resume the active issue from its saved step (for example a blocked worker) | `recover resume --batch $B --reason R --authorized-by A [--note-file F] [--then stop]` |
| A repair finished `blocked`, or was interrupted, or checks still fail at `validate`, and you fixed the check configuration or environment: re-run the checks on the current source, no model, no repair slot | `recover revalidate --batch $B --reason R --authorized-by A [--then stop]` |
| A repair finished `blocked` and the worker should try again with your note (uses the next repair slot) | `recover resume --batch $B --note-file F --reason R --authorized-by A` |
| Re-run only the independent review of the frozen commit | `recover review --batch $B --reason R --authorized-by A [--redeliver] [--repin-contract] [--note-file F]` |
| The independent review blocked and the reviewer is right: send its findings back to the worker as a repair (uses the next repair slot), then validate, commit on top and review afresh | `recover repair --batch $B --reason R --authorized-by A [--repin-contract] [--note-file F] [--then stop]` |
| Soft-budget checkpoint | `recover budget --batch $B --phase P --input-tokens N --output-tokens N --tool-calls N --reason R --authorized-by A` |
| Publication or its read-back failed after acceptance | `recover publish --batch $B --reason R --authorized-by A` |
| After acceptance (step `publish` or `done`) the contract check stops, but the issue changed only outside the accepted criteria and scope | `recover publish --batch $B --accept-contract-drift --reason R --authorized-by A` |
| Set an issue aside and continue with the others | `recover defer --batch $B --issue ISSUE [--restore-worktree] [--keep-commit] --reason R --authorized-by A` |
| Restore a deferred, parked issue | `recover resume --batch $B --issue ISSUE --reason R --authorized-by A` |
| Withdraw a recovery that was not launched (works even after the configuration changed) | `recover cancel --batch $B --reason R --authorized-by A` |
| Adopt a changed configuration and/or a newer runner commit (paused or stopped batch; applied at once, then record the recovery the state needs) | `recover repin-config --batch $B --reason R --authorized-by A` |
| Add issues at the end of a paused, checkpointed or complete batch (see "Adding issues to a batch") | `recover repin-config --append-issues --batch $B --reason R --authorized-by A`, then `launch --clear-stop` |
| Insert issues before, or reorder, issues the batch has not claimed | `insert-issues --batch $B --issues W-9 --before W-5`, then `recover repin-config --reorder-unclaimed ...`, then `launch --clear-stop` |
| A lifecycle post failed after acceptance | `recover resume --batch $B --reason R --authorized-by A` |

Details: `--note-file` text is stored under the issue's `operator-notes/` with its hash
and appended to later model prompts. To a worker (implement, repair) a note does not change
the acceptance criteria. The review reads an owner's decision or reading of a criterion
recorded in a note as how that criterion applies to this issue: it applies the decision as
recorded, under the authorization the note carries, even while the owner's later
confirmation is pending (the owner may still revise it), and names each decision it applied
under Concerns. At W-487 a review refused three such readings because they awaited
confirmation, and the operator had to edit the criteria in Linear and repin them (`W-522`).
`revalidate` needs an active issue stopped at `repair` or `validate` whose checks already
ran (a repair that finished `blocked` or was interrupted, or checks that still failed). The
launch that carries it out sets the step back to `validate` and runs the checks on the
current worktree source without any model call; the repair count and escalation stay as
they are. Passing checks continue to commit, delivery, review and publication; failing
checks enter the normal repair loop with the repairs that are left (an unchanged failure
still stops at once). Only the repair and review model phases may run after it. At a repair
that finished `blocked`, a plain `resume` is refused with a pointer to `revalidate` or to
`resume --note-file F`, which gives the worker one more repair (the next slot, with the
single escalation) and is refused once every repair is used. An interrupted repair cannot
be resumed; `revalidate` or `defer` are its recoveries.
**Review findings back to the worker.** At a `review` stop after a blocked review, choose
between `recover review` and `recover repair` by whether the committed work has to change.
If the reviewer is wrong, or a criterion was unclear and you clarify it
(`--repin-contract`) or explain it in a note, `recover review` re-runs only the review of the
same frozen commit; no model other than the reviewer runs and no repair slot is used. If
the reviewer is right (for example it found a real defect or incomplete notes), `recover
repair` sends its findings back to the worker. It is refused at any other step, when every
review repair is used (`max_review_repairs`; validation repairs do not count), while a
soft-budget checkpoint is pending and when the latest review saved no result, or one for
another commit, or one without an unmet criterion or blocked status. It records the review result's path and SHA-256 (and the optional `--note-file`); the launch
that carries it out moves the active issue from `review` to `repair`
(`active.review_repairs`), moves the Linear issue back to In Progress and runs one repair in
the worker's issue session under the usual rules (the same session unless the bounded-session
rules start a fresh one from a handoff, the next slot of `max_review_repairs`, the single
escalation after an earlier repair of either kind, the repair budget and timeout). The repair prompt gives every unmet
criterion with the reviewer's evidence, the reviewer's summary and limitations, and the
owner's note, as problems the independent reviewer found in the committed work, to fix
within the issue's scope on top of the clean committed source. It also says that the
reviewer's evidence may name examples: the worker checks each unmet criterion as a whole,
fixes every instance it finds and lists in its notes what it checked. The review prompt
and the review result stay as they are; the reviewer is not asked for an exhaustive list.
When you write a `--note-file`, state the criterion, not only the reviewer's examples. Then
the full checks run
(failures enter the normal repair loop), the repair is committed as a new controller commit
on top of the earlier one (`fix(<issue>): address review findings (<issue title>)`; the earlier
commit is never amended), delivery runs again (the earlier packet is kept as
`delivery-superseded-<id>`) and a fresh review session assesses
`<starting commit>..<new commit>`, i.e. every controller commit of the issue.
`history[].commits` lists them; `history[].commit` is the accepted one. A repair from a
review that finishes `blocked` is handled like any blocked repair (`revalidate`, or `resume
--note-file`, which repeats the review findings with the new note). The run summary and
`report` label it "Repair N (from review)". When the review showed that a criterion needs
clarifying *and* the work has to change, edit the criterion in Linear and add
`--repin-contract`: the recovery adopts the edited issue first, the repair prompt gives the
current criteria next to the findings, and the fresh review assesses the clarified criteria,
with no separate `recover review --repin-contract` round.

`--repin-contract` adopts an edited live issue before acceptance only, keeping the
previous intake and issue beside it. After acceptance the one re-pin is `recover publish
--accept-contract-drift`: it reads the live issue and re-pins the contract only if the
acceptance criteria (the checklist items the reviewer accepted) and every scope field
(`description`, `projectId`, `assigneeId`, `projectMilestone`, and the issue IDs of the
`blockedBy` and `duplicateOf` relations) are byte-identical to the accepted snapshot; the
description may differ only as publication does (ticks, Linear's emphasis markers and issue-mention markup, as in
step 9 of "Lifecycle"). Otherwise it refuses and
names the changed fields: a changed criterion or scope needs a new independent review
(`recover review --repin-contract`), which runs only at the review step. **Known limitation:**
no recovery moves an accepted issue (step `publish` or `done`) back to the review step, so
after acceptance a changed criterion or scope field can only be restored in Linear, or the
issue deferred. On success it keeps the accepted description pinned, stores the previous snapshot
as `issue-before-<R-id>.json` (and `issue-json-before-<R-id>.json`), and records the old and
new contract hashes and the changed field names in `active.contract_repins`, the recovery
record and the recovery log. Like every `publish` recovery it runs no model. `--redeliver` re-runs delivery for the frozen commit
and keeps the old packet as `delivery-superseded-<id>`. `review` allows only the review
model phase, `repair` only the repair and review phases, and `publish` none. `budget` moves the checkpoint into
`budget_reconciliations` and records the new limits as that phase's allowance for this
issue; when the stopped implement or repair phase had returned `ready`, it also keeps that
result (`active.held_result`) and the next launch validates it with no model call. `cancel`
checks no configuration: it runs against the pinned `resolved-config.json`, so it works after
the configuration files were edited, and everything the cancelled recovery already recorded (a
note, a re-pinned contract, an allowance, a kept result) stays.
`defer --restore-worktree` parks uncommitted work in a Git ref; `--keep-commit`
continues on top of an unaccepted controller commit. A parked issue can be restored only
when HEAD has not moved since it was parked, or when it was parked cleanly at `implement`.

**Re-pinning the configuration.** `recover repin-config` is how a paused or stopped batch
adopts an edited private configuration (for example a check that gains `allow_empty`) and/or
a newer runner commit, which otherwise refuse every resume. It is allowed only while no
supervisor or worker is alive and the batch is paused or has a STOP marker, and only when no
recovery is pending (that recovery was recorded against the old configuration: cancel it,
re-pin, record it again; `cancel` works whatever the configuration files now say). It reloads every layer, resolves the Linear project and assignee
names live and requires them to resolve to the pinned IDs, then:

* refuses any change to the batch identity, which needs a new batch `id`: the batch id, the
  issue allowlist and its order, the project file, the Linear project, workspace and
  assignee names, the resolved project and assignee IDs, the worktree, the branch and the
  state directory (the exceptions are `--append-issues` and `--reorder-unclaimed`, below);
* refuses a changed check definition (or check environment) while the active issue is at
  `commit`, `delivery`, `review`, `publish` or `done`, whose evidence was validated by the
  pinned checks (finish or defer it first);
* refuses, before it changes anything, when the batch pins a `runner_version` that this
  checkout is not (another release, an untagged commit or uncommitted changes). The message
  names both values and the two ways out, as the launch preflight's does: `The batch pins
  runner_version 2.4.0, but this checkout is release 2.4.1 at commit ...; check out the tag
  v2.4.0 or change the batch's runner_version`. To adopt a new release, edit the batch
  file's `runner_version` first, then re-pin once;
* keeps the previous pin as `resolved-config-before-<R-id>.json`, writes the new
  `resolved-config.json` and the new fingerprint into `state.json`, and removes the reuse
  cache entries of checks whose definition changed (the old cache is kept as
  `check-cache-before-<R-id>.json`); history, usage, repairs, escalation, blocks and stops
  are untouched;
* records the old and new fingerprints, the runner commit and dirty flag old → new and each
  changed key, for example `checks[pytest-extended].allow_empty: absent → true`, in
  `state.config_repins`, `state.recoveries` and the recovery log.

It is applied when recorded and is never pending, so it composes with the one pending
recovery: record `repin-config` first, then the recovery the state needs, then launch. For
a check that should have allowed an empty selection:

```bash
python3 runner.py recover repin-config --batch $B --reason R --authorized-by A
python3 runner.py recover revalidate --batch $B --reason R --authorized-by A
python3 runner.py launch --batch $B
```

A stopped batch with nothing paused needs only `repin-config` and then `launch --clear-stop`.
To undo a re-pin, restore the files and re-pin again; every pin stays recorded.

**Adding issues to a batch.** A follow-up issue (a notebook that presents the batch's work,
a rename found in review) does not need its own batch, branch and worktree. While the batch
is paused, at a checkpoint or complete, add the issues at the end of `issues` in the batch
file, set `terminal_issue` if it changes, and adopt the edit:

```bash
python3 runner.py recover repin-config --append-issues --batch $B --reason R --authorized-by A
python3 runner.py launch --batch $B --clear-stop
```

`--append-issues` accepts only the pinned allowlist followed by further, distinct issues.
An inserted, reordered, removed or replaced issue is refused, and so is an
appended issue without the flag (the message names the flag). The record names the appended
issues with its reason and authorizer. Earlier issues keep their history, usage, repairs and
evidence. The added issues run on the same branch, on top of the accepted commits. The issue
that now runs last takes over the last-issue rule of the extended checks (it need not be the
last entry: an earlier issue that waits for an added one in Linear runs after it), and the new
`terminal_issue` gets the batch-finished comment; an earlier completion record is dropped,
so the batch reports complete again once the added issues are Done. Other configuration
edits in the same re-pin (guidance, `phase_overrides` for the new issues) are adopted with
it. Start a new batch instead when the follow-up needs another base revision or branch.

When an added issue must run before an issue the batch has not claimed yet (a change the last
issue builds on), insert it there and adopt the edit with `--reorder-unclaimed`:

```bash
python3 runner.py insert-issues --batch $B --issues W-9 --before W-5 --implement-timeout 10800
python3 runner.py recover repin-config --reorder-unclaimed --batch $B --reason R --authorized-by A
python3 runner.py launch --batch $B --clear-stop
```

`insert-issues` edits only the batch file (`issues`, the inserted issues' `phase_overrides`
with `--implement-timeout`, and `terminal_issue` with `--terminal-issue`), refuses an issue
already listed, an unknown `--before` and a terminal issue outside the allowlist, restores the
file when the edit would not load, and prints the `repin-config` command to run next.
`--reorder-unclaimed` keeps the allowlist up to its last claimed issue (done, active or
deferred) exactly as pinned; after it, issues may be inserted and the unclaimed issues
reordered. It never removes an issue, and it refuses to move an issue that is started in
Linear. The record names the inserted issues (`appended_issues`) and the earlier issues whose
order changed (`moved_issues`). Before this option, the only way to get the order was to make
the later issue wait for the added one in Linear (s29-amend-20261005, `W-343`).

Verify no previous child is alive before recovering (recoveries and launch refuse a live
recorded PID). Never delete state or reset the worktree to clear a failure. The lock
protects one state directory on one host only; the transient unit survives logout (with
lingering enabled) but not a reboot, and it never restarts itself.

State written by an earlier runner version has a different configuration fingerprint and
is refused; adopt the new runner with `recover repin-config` while the batch is paused or
stopped, or finish it with the runner version that created it. Never edit state.

## Decision rules

An issue description may pre-authorize what the supervisor does when that issue blocks.
Put one fenced block with the info string `linear-runner-rules` in the description, with
one rule per line:

````markdown
```linear-runner-rules
# defer the viewer issue instead of stopping everything
defer issue when worker blocked 2 times on the same criterion
stop batch when review blocked 1 time
```
````

Grammar:

```text
<action> when <event> <N> time|times [on the same criterion | on "<exact criterion text>"]

action  defer issue | stop batch
event   worker blocked   (implementation or repair returned blocked)
        review blocked   (the independent review was rejected)
N       a whole number, at least 1: "1 time", "2 times", ...
```

* The latest `N` blocks of that event are examined. `on the same criterion` also requires
  them to share at least one unsatisfied criterion; `on "<text>"` requires each of them to
  leave that criterion unsatisfied, and the text must match an unchecked criterion of the
  issue exactly (including case and markup).
* Keywords are case-insensitive and may be separated by any spaces. Blank lines and lines
  starting with `#` are ignored.
* Any other line fails launch preflight, and the issue is not dispatched, with a message
  naming the line, for example
  `linear-runner-rules line 2: 'defer issue when worker blocked 2 time': write '1 time' or '2 times'`.
* Rules are read from the issue as pinned at intake; a later edit needs
  `--repin-contract`. The first rule whose condition matches exactly applies; otherwise
  `supervision.on_block` decides (see the table under "Supervisor"). Under the default
  `on_block: stop`, a `defer issue` rule is how an issue opts in to being set aside; in a
  batch that sets `continue_independent`, a `stop batch` rule keeps an issue that must not
  be skipped from being deferred.
* Each rule has a stable id derived from its normalized text (`rule-<12 hex>`). Every
  application is recorded in `state.rule_applications` and the recovery log with the id,
  the normalized text, the blocks it matched and the matched criteria.
* Rules cannot accept work, drop a criterion or change scope. `supervision.decision_rules:
  "ignore"` disables them for a batch.

Parallel workers, distributed leasing, automatic restart and scientific acceptance are
not implemented. Tests use temporary Git repositories with fake Codex, Linear, notifier,
process and launcher boundaries; they make no network calls, send no mail and never run
`systemd-run`.

## License

MIT License; see [LICENSE](LICENSE).
