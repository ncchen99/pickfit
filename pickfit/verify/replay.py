"""Replay: a fresh box reruns the recorded steps, with the smoke tests offline (P3.5).

No model is involved. The plan comes from the log verdict: the cited steps and
the checks that passed, each as the exact command the agent ran (in a bash box, a
step without the looking around chained into it: install_command). In a new box:

1. write the README and the sample files, as the agent had them;
2. run the steps in order with the network on; stop at the first failure. What pickfit
   granted the agent's box on request (grants.py: a system package, a service) it gives
   this box again, in the same order and between the same steps; a grant that cannot be
   given again fails the replay;
3. run the checks' setup commands (input files, background servers) online; a
   setup that fails fails the checks that need it, not the others;
4. cut the network and run every check: install online, smoke test offline;
5. turn the network back on and rerun any check that failed offline; one that
   passes then is marked as needing the network. A check that "passed" offline
   while its output shows a network error (a DNS failure printed under exit 0)
   is rerun online the same way, and a check that stands on a model endpoint the
   box reaches over the network (pickfit's metered key) is never tried offline;
   both are marked as needing the network.
6. GUI launches and operations run last, the same way (offline, then online for
   a failure): each one stops every process of the box user, background setups
   included. An operation first reruns its recorded actions with a fresh nonce
   (no model); if pickfit's check fails that way, the operating loop runs again
   on the same goal and the same check must pass (gui_operate.py).
7. once the level is settled, rerun each failed feature check once, online, after
   its setup: a failure is kept only if it repeats (features.py). These reruns
   never change the level.

The replay passes when every step succeeds and the passing checks still
support a passed level; that level caps the run's level.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pickfit.verify import gui
from pickfit.verify.audio import ListenArgs, run_listen
from pickfit.verify.box import Box, BoxError, ExecResult
from pickfit.verify.gui_operate import OperateArgs, run_operation
from pickfit.verify.features import failed_run
from pickfit.verify.task import prepare_box
from pickfit.verify.mcp import is_mcp
from pickfit.verify.verdict import (
    GUI_KINDS,
    MCP_KINDS,
    TRUSTED_KINDS,
    ResolvedCheck,
    evaluate_check,
    gui_op_problems,
    install_command,
    mcp_problems,
    mic_problems,
    supported_level,
)

if TYPE_CHECKING:
    from pickfit.verify.agent import CommandRecord
    from pickfit.verify.grants import Grant, Provided
    from pickfit.verify.task import VerifyTask
    from pickfit.verify.verdict import LogVerdict

COMMAND_TIMEOUT_S = 600
BACKGROUND_WAIT_S = 90
FAILED_RERUN_MAX_S = 120  # a failed feature check is rerun once; a hang must not hold the box
# What a tool prints when it could not reach the network, whatever its exit code. aar (E4, 12/16) printed its DNS
# error and exited 0 offline, so the replay took it as an offline pass and never tried it online. Only failures to
# reach a host: a refused connection to 127.0.0.1 is the tool's own business.
NETWORK_ERRORS = re.compile(
    r"temporary failure in name resolution|name or service not known|could not resolve host|"
    r"getaddrinfo\s+(?:enotfound|eai_again)|\beai_again\b|nodename nor servname provided|"
    r"no address associated with hostname|failed to lookup address information|"
    r"network is unreachable|\benetunreach\b", re.IGNORECASE)
ONLINE_ONLY = "not tried offline: it uses a model endpoint the box reaches over the network"


def network_error(ran: RanCommand) -> str | None:
    """The first network failure a run's output shows, or None."""
    found = NETWORK_ERRORS.search(f"{ran.stdout}\n{ran.stderr}")
    return found.group(0) if found else None


def network_bound(plan: ReplayPlan, grants: Sequence[Grant]) -> set[int]:
    """Command ids of the checks that stand on a model endpoint reached over the network (a model_endpoint grant
    that is not the box's own stand-in): an offline try of them shows nothing but the missing network. A check
    stands on one when it ran after the grant and it or its setup shows one of the grant's markers; when no check
    after it shows one (the tool read its key from a file), every check after it does, as grants.feature_fidelity
    counts it."""
    commands = {c.command_id: c.command for c in (*plan.setups, *plan.steps, *(k.run for k in plan.checks))}
    found: set[int] = set()
    for grant in grants:
        if grant.kind != "model_endpoint" or grant.fidelity == "stand_in":
            continue
        after = [c for c in plan.checks if c.run.command_id > grant.after_command]
        shown = {c.run.command_id for c in after
                 if any(m in "\n".join(commands.get(i, "") for i in (*c.setup_ids, c.run.command_id))
                        for m in grant.markers)}
        found |= shown or {c.run.command_id for c in after}
    return found


def replay_timeout(recorded_s: float | None) -> int:
    """A rerun gets 4x the recorded time plus 30 s (at least 60 s, at most 10 minutes).

    A check that hangs with the network off (it took 0.5 s online) must not hold the
    replay for the full 10 minutes, twice.
    """
    if recorded_s is None:
        return COMMAND_TIMEOUT_S
    return int(min(COMMAND_TIMEOUT_S, max(60, recorded_s * 4 + 30)))


@dataclass(frozen=True)
class ReplayCommand:
    command_id: int
    tool: str  # run_command, run_background, launch_gui, operate_gui or listen
    command: str
    port: int | None = None
    wait_s: int | None = None
    seconds: float | None = None  # how long it took for the agent
    operate: dict[str, Any] | None = None  # operate_gui: the spec and the recorded actions
    listen: dict[str, Any] | None = None  # listen: the spec (audio.ListenArgs); fresh words are spoken again


@dataclass(frozen=True)
class ReplayCheck:
    run: ReplayCommand
    setup_ids: tuple[int, ...]
    expected_exit_code: int
    expected_signal: str
    kind: str


@dataclass(frozen=True)
class ReplayPlan:
    steps: tuple[ReplayCommand, ...]
    setups: tuple[ReplayCommand, ...]  # setup commands that are not checks themselves, in id order
    checks: tuple[ReplayCheck, ...]
    failed: tuple[ReplayCheck, ...] = ()  # failed feature checks, rerun once to see the failure repeat
    failed_setups: tuple[ReplayCommand, ...] = ()  # what only those need first

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def plan_from(verdict: LogVerdict, commands: list[CommandRecord], rerun_failed: Sequence[int] = (),
              tidy_steps: bool = False) -> ReplayPlan:
    """The steps and the passing checks of a log verdict, as commands to rerun.

    rerun_failed: command ids of failed feature checks, rerun once after the checks.
    tidy_steps: each run_command step without its looking around (install_command; bash boxes), so the
    install guide, which takes the replayed steps, holds only what installs, and this replay shows it
    is enough. Setups and checks run as the agent ran them: their output is what they show.
    """
    by_id = {c.command_id: c for c in commands if c.command_id is not None}

    def command(cid: int) -> ReplayCommand:
        c = by_id[cid]
        operate = None
        if c.tool == "operate_gui" and c.operate:
            operate = {"spec": c.operate["spec"], "actions": c.operate.get("actions") or [],
                       "model": c.operate.get("model")}
        listen = c.listen["spec"] if c.tool == "listen" and c.listen else None
        return ReplayCommand(cid, c.tool, c.command, c.port, c.wait_s, c.seconds, operate, listen)

    def step(cid: int) -> ReplayCommand:
        c = command(cid)
        return replace(c, command=install_command(c.command)) if tidy_steps and c.tool == "run_command" else c

    checks = [c for c in verdict.checks if c.passed]
    check_ids = {c.command_id for c in checks}
    setup_ids = sorted({s for c in checks for s in c.setup_ids} - check_ids - set(verdict.step_ids))
    steps = set(verdict.step_ids)
    claimed = {c.command_id: c for c in verdict.checks}
    failed = []
    for cid in rerun_failed:
        if cid not in by_id or cid in check_ids:
            continue
        check = claimed.get(cid)
        own = tuple(s for s in (check.setup_ids if check else []) if s not in steps and s in by_id and s < cid)
        failed.append(ReplayCheck(command(cid), own, check.expected_exit_code if check else 0,
                                  check.expected_signal if check else "", check.kind if check else "example"))
    failed_setups = sorted({s for f in failed for s in f.setup_ids} - set(setup_ids) - check_ids - steps)
    return ReplayPlan(
        steps=tuple(step(i) for i in verdict.step_ids),
        setups=tuple(command(i) for i in setup_ids),
        checks=tuple(ReplayCheck(command(c.command_id), tuple(s for s in c.setup_ids if s not in steps),
                                 c.expected_exit_code, c.expected_signal, c.kind) for c in checks),
        failed=tuple(failed), failed_setups=tuple(command(i) for i in failed_setups))


@dataclass
class RanCommand:
    command_id: int
    command: str
    exit_code: int
    seconds: float
    timed_out: bool
    stdout: str
    stderr: str
    network: bool  # whether the network was on
    screenshot: str | None = None  # launch_gui, operate_gui: the PNG of the app's first window
    gui: dict[str, Any] | None = None  # launch_gui, operate_gui: what the launch showed (gui.GuiLaunch)
    operate: dict[str, Any] | None = None  # operate_gui: how it went (gui_operate.Operation)
    listen: dict[str, Any] | None = None  # listen: how it went (audio.Listening)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass
class CheckResult:
    command_id: int
    command: str
    kind: str
    expected_exit_code: int
    expected_signal: str
    passed: bool
    offline: bool  # passed with the network off
    run: RanCommand | None = None  # the run that decided it (offline, or the online retry)
    problems: list[str] = field(default_factory=list)
    offline_problems: list[str] = field(default_factory=list)  # why it failed offline, when retried
    setup: list[ReplayCommand] = field(default_factory=list)  # what ran first, in order


@dataclass
class FailedRerun:
    """A failed feature check, rerun once online in the fresh box."""

    command_id: int
    command: str
    reproduced: bool  # it failed again
    run: RanCommand | None = None  # None when its setup failed first
    setup: list[ReplayCommand] = field(default_factory=list)
    error: str | None = None


@dataclass
class ReplayResult:
    passed: bool
    level: str | None
    offline: bool  # every passing check passed with the network off
    steps: list[RanCommand] = field(default_factory=list)
    setups: list[RanCommand] = field(default_factory=list)
    checks: list[CheckResult] = field(default_factory=list)
    failed: list[FailedRerun] = field(default_factory=list)  # failed feature checks, rerun once
    error: str | None = None
    seconds: float = 0.0
    box: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0  # operations: the operator's and the screen reader's calls
    grants: list[dict[str, Any]] = field(default_factory=list)  # what pickfit gave this box again, in order

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Replayer:
    """Runs one ReplayPlan in one fresh, started Box."""

    def __init__(self, box: Box, *, log: Callable[[str], None] = print,
                 command_timeout_s: int = COMMAND_TIMEOUT_S, evidence_dir: Path | None = None,
                 operator: dict[str, Any] | None = None, grants: Sequence[Grant] = (),
                 give: Callable[[Box, Grant], Provided] | None = None) -> None:
        self.box = box
        # What the agent's box was granted, and how pickfit gives a fresh box the same (grants.regrant).
        self.pending = sorted(grants, key=lambda g: g.after_command)
        self.granted = tuple(self.pending)  # pending is used up as grants are given; this stays
        self.give = give
        self.log = log
        # A box that allows longer commands (a macOS GUI box: GUI_COMMAND_S) gives its install steps that long too.
        self.timeout = max(command_timeout_s, getattr(getattr(box, "limits", None), "max_command_s", 0) or 0)
        self.evidence_dir = evidence_dir  # where launch_gui and operate_gui screenshots go
        self.operator = operator or {}  # operate_gui: run_operation's model, read_screen, scope and test seams
        self.launches = 0
        self.cost_usd = 0.0

    def _operate(self, cmd: ReplayCommand) -> RanCommand:
        """The recorded actions with a fresh nonce; if pickfit's check fails that way, the loop on the same goal.

        Offline, only the recorded actions run: a goal that needs the network fails there for that reason, and
        the online retry runs the loop if the actions do not pass again.
        """
        if not self.box.display or not cmd.operate:
            raise BoxError("an operation needs a box with a display and its recorded spec")
        args = OperateArgs.model_validate(cmd.operate["spec"])
        first = None
        attempts = (cmd.operate.get("actions") or [], None) if self.box.network_enabled else \
            (cmd.operate.get("actions") or [],)
        for actions in attempts:
            self.launches += 1
            tag = f"replay-{cmd.command_id}-{self.launches}"
            if actions is None:
                self.log(f"  replay [{cmd.command_id}] the recorded actions did not pass: operating again")
            result, op, png = run_operation(self.box, args, tag, actions=actions, first=first,
                                            evidence_dir=self.evidence_dir, log=self.log, **self.operator)
            self.cost_usd += op.cost_usd
            if actions is not None:
                op.model = cmd.operate.get("model")  # who chose the actions when they were recorded
            if op.passed or actions is None or op.stop == "no_window":
                break
            first = op
        ran = self._ran(cmd, result)
        ran.gui, ran.operate = op.launch, op.to_dict()
        if png and self.evidence_dir is not None:
            path = self.evidence_dir / f"{tag}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(png)
            ran.screenshot = str(path)
        return ran

    def _listen(self, cmd: ReplayCommand) -> RanCommand:
        """The recorded command again, with fresh words spoken into the microphone and the same check."""
        if not self.box.audio or not cmd.listen:
            raise BoxError("a listen needs a box with the simulated microphone and its recorded spec")
        self.launches += 1
        result, heard = run_listen(self.box, ListenArgs.model_validate(cmd.listen),
                                   f"replay-{cmd.command_id}-{self.launches}", log=self.log)
        ran = self._ran(cmd, result)
        ran.listen = asdict(heard)
        return ran

    def rerun(self, cmd: ReplayCommand, max_s: int | None = None, *, install: bool = False) -> RanCommand:
        """install: an install step gets the full command time, not replay_timeout's: the agent's cited step can
        have been quick only because a failed try before it filled a download cache (thundertalk 11/1: a cask
        install recorded at 10 s needed over 70 s in the fresh box). It runs online, before any check."""
        if cmd.tool == "operate_gui":
            return self._operate(cmd)
        if cmd.tool == "listen":
            return self._listen(cmd)
        if cmd.tool == "launch_gui":
            if not self.box.display:
                raise BoxError("a GUI launch needs a box with a display")
            self.launches += 1
            tag = f"replay-{cmd.command_id}-{self.launches}"
            launch = getattr(self.box, "launch_gui", None)  # a box with its own display (TartBox) launches its way
            result, shown, png = (launch(cmd.command, tag, cmd.wait_s or 30) if launch
                                  else gui.launch(self.box, cmd.command, tag, cmd.wait_s or 30))
            ran = self._ran(cmd, result)
            ran.gui = shown.to_dict()
            if png and self.evidence_dir is not None:
                path = self.evidence_dir / f"{tag}.png"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(png)
                ran.screenshot = str(path)
            return ran
        if cmd.tool == "run_background":
            wait = min(cmd.wait_s or 30, BACKGROUND_WAIT_S)
            result = self.box.exec(self.box.background(cmd.command, cmd.port, wait, f"replay-{cmd.command_id}"),
                                   wait + 15)
        else:
            limit = self.timeout if install else min(self.timeout, replay_timeout(cmd.seconds))
            result = self.box.exec(cmd.command, min(limit, max_s or self.timeout))
        return self._ran(cmd, result)

    def _ran(self, cmd: ReplayCommand, result: ExecResult) -> RanCommand:
        ran = RanCommand(cmd.command_id, cmd.command, result.exit_code, result.seconds, result.timed_out,
                         result.stdout, result.stderr, self.box.network_enabled)
        status = "timed out" if ran.timed_out else f"exit {ran.exit_code}"
        net = "online" if ran.network else "offline"
        self.log(f"  replay [{cmd.command_id}] {_one_line(cmd.command)} → {status} · {ran.seconds:.1f}s · {net}")
        return ran

    def _check(self, check: ReplayCheck) -> tuple[RanCommand, bool, list[str]]:
        ran = self.rerun(check.run)
        ok, problems = evaluate_check(ran, check.expected_exit_code, check.expected_signal,
                                      trusted_only=check.kind in TRUSTED_KINDS)
        if check.kind in MCP_KINDS:
            problems += mcp_problems(check.kind, ran.stdout)
        if check.kind == "mic":
            problems += mic_problems(ran.exit_code, ran.stdout)
        if check.kind == "gui_op":
            problems += gui_op_problems(ran.exit_code, ran.stdout)
        return ran, ok and not problems, problems

    def run(self, plan: ReplayPlan, task: VerifyTask) -> ReplayResult:
        began = time.monotonic()
        result = ReplayResult(passed=False, level=None, offline=False,
                              box={"runner": self.box.runner, "image": self.box.image,
                                   "start_s": getattr(self.box, "start_s", None), "gpu": self.box.gpu_name,
                                   "audio": self.box.audio})
        try:
            self._run(plan, task, result)
        except BoxError as err:
            result.passed, result.error = False, f"box error: {err}"
        result.seconds = round(time.monotonic() - began, 1)
        result.cost_usd = round(self.cost_usd, 6)
        verdict = "passed" if result.passed else f"failed ({result.error})"
        self.log(f"  replay {verdict} · level {result.level} · offline {result.offline} · {result.seconds:.0f}s")
        return result

    def _regrant(self, result: ReplayResult, before: int | None = None) -> bool:
        """Give this box each grant the agent's box got before its command `before` (None: every one left), in
        order; False, with the replay's error set, when one is not given."""
        while self.pending and (before is None or self.pending[0].after_command < before):
            grant = self.pending.pop(0)
            if self.give is None:
                result.error = f"grant {grant.kind} {grant.name}: nothing gives it to the fresh box"
                return False
            given = self.give(self.box, grant)
            result.grants.append({**grant.to_dict(), "granted": given.granted, "message": given.message})
            self.log(f"  replay grant {grant.kind} {grant.name} → {'given' if given.granted else 'not given'}")
            if not given.granted:
                result.error = (f"grant {grant.kind} {grant.name} was not given again in the fresh box: "
                                f"{_one_line(given.message)}")
                return False
        return True

    def _run(self, plan: ReplayPlan, task: VerifyTask, result: ReplayResult) -> None:
        box = self.box
        box.set_network(True)
        prepare_box(box, task)
        if not plan.steps:
            result.error = "no steps to replay"
            return
        for step in plan.steps:
            if not self._regrant(result, before=step.command_id):
                return
            ran = self.rerun(step, install=True)
            result.steps.append(ran)
            if not ran.ok:
                result.error = f"step {step.command_id} exited {ran.exit_code}: {_one_line(step.command)}"
                return
        if not self._regrant(result):  # the rest, while the network is still on
            return
        broken: dict[int, str] = {}  # setup id -> why it failed
        for setup in plan.setups:
            ran = self.rerun(setup)
            result.setups.append(ran)
            if not ran.ok:
                broken[setup.command_id] = f"setup {setup.command_id} exited {ran.exit_code}: {_one_line(setup.command)}"
        known = {c.command_id: c for c in (*plan.setups, *(k.run for k in plan.checks))}
        by_id = {c.run.command_id: c for c in plan.checks}
        # GUI launches and operations last: each stops every box-user process, background setups included.
        online_only = network_bound(plan, self.granted)
        for phase in ([c for c in plan.checks if c.kind not in GUI_KINDS],
                      [c for c in plan.checks if c.kind in GUI_KINDS]):
            box.set_network(False)
            outcomes: list[CheckResult | None] = []  # None: tried online only, after the offline pass
            for check in phase:
                setup = [known[i] for i in check.setup_ids if i in known]
                failed_setup = [broken[i] for i in check.setup_ids if i in broken]
                if failed_setup:  # it cannot run as recorded: failed, without running it
                    outcomes.append(CheckResult(
                        check.run.command_id, check.run.command, check.kind, check.expected_exit_code,
                        check.expected_signal, passed=False, offline=False, problems=failed_setup, setup=setup))
                    continue
                if check.run.command_id in online_only:
                    outcomes.append(None)
                    continue
                ran, ok, problems = self._check(check)
                said = network_error(ran) if ok else None
                if said:  # a pass the missing network made: tried again online like a failure
                    ok, problems = False, [f"its output shows a network error offline ({said!r})"]
                outcomes.append(CheckResult(
                    check.run.command_id, check.run.command, check.kind, check.expected_exit_code,
                    check.expected_signal, passed=ok, offline=ok, run=ran, problems=problems, setup=setup))
            failed = [c for c in outcomes if c is not None and not c.passed and c.run is not None]
            if failed or None in outcomes:
                box.set_network(True)
                for outcome in failed:
                    ran, ok, problems = self._check(by_id[outcome.command_id])
                    outcome.offline_problems, outcome.problems = outcome.problems, problems
                    outcome.run, outcome.passed = ran, ok
                for n, check in enumerate(phase):
                    if outcomes[n] is None:
                        ran, ok, problems = self._check(check)
                        outcomes[n] = CheckResult(
                            check.run.command_id, check.run.command, check.kind, check.expected_exit_code,
                            check.expected_signal, passed=ok, offline=False, run=ran, problems=problems,
                            offline_problems=[ONLINE_ONLY], setup=[known[i] for i in check.setup_ids if i in known])
            result.checks += [c for c in outcomes if c is not None]
        box.set_network(True)
        plan_checks = sorted(plan.checks, key=lambda c: c.kind in GUI_KINDS)  # the order result.checks has
        background = {s.command_id for s in plan.setups if s.tool == "run_background"}
        resolved = [ResolvedCheck(
            command_id=c.command_id, command=c.command, tool="", setup_ids=[], expected_signal=c.expected_signal,
            expected_exit_code=c.expected_exit_code, exit_code=c.run.exit_code if c.run else None,
            passed=c.passed, kind=c.kind) for c in result.checks]
        serves = any(c.passed and (set(by.setup_ids) & background or by.run.tool == "run_background")
                     for c, by in zip(result.checks, plan_checks))
        result.level = supported_level(True, resolved, serves, mcp=is_mcp(task))
        result.passed = result.level is not None
        passing = [c for c in result.checks if c.passed]
        result.offline = bool(passing) and all(c.offline for c in passing)
        if not result.passed:
            result.error = "no check passed in the replay" + (f" ({'; '.join(broken.values())})" if broken else "")
            return
        self._rerun_failed(plan, result)

    def _rerun_failed(self, plan: ReplayPlan, result: ReplayResult) -> None:
        """Rerun each failed feature check once, online, after the setup it needs; the level is settled."""
        known = {c.command_id: c for c in (*plan.setups, *plan.failed_setups, *(k.run for k in plan.checks))}
        done = {s.command_id for s in plan.setups}
        for check in plan.failed:
            setup = [known[i] for i in check.setup_ids if i in known]
            broken = None
            for cmd in setup:
                if cmd.command_id in done:
                    continue
                done.add(cmd.command_id)
                if not self.rerun(cmd, FAILED_RERUN_MAX_S).ok:
                    broken = f"setup {cmd.command_id} failed"
                    break
            if broken:
                result.failed.append(FailedRerun(check.run.command_id, check.run.command, False, setup=setup,
                                                 error=broken))
                continue
            ran = self.rerun(check.run, FAILED_RERUN_MAX_S)
            result.failed.append(FailedRerun(check.run.command_id, check.run.command,
                                             failed_run(ran, check.expected_exit_code), ran, setup))


def judged_launch(checks: list[CheckResult]) -> CheckResult | None:
    """The GUI launch a run stands on: the first that passed, else the last that ran (the judge and the record
    both use this one). Without a launch_gui, an operation's start is its launch: its window screenshot is the
    one taken before the first action."""
    launches = [c for c in checks if c.kind == "gui" and c.run is not None]
    if not launches:
        launches = [c for c in checks if c.kind == "gui_op" and c.run is not None and c.run.screenshot]
    return next((c for c in launches if c.passed), launches[-1] if launches else None)


def _one_line(text: str, limit: int = 100) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"
