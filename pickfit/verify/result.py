"""Turn one verification (agent log, replay, judge) into a VerificationRun, and write it back.

The level is the weakest of three: what the agent's command log supports, what
the fresh-box replay supports, and the judge's reading of the screenshots (a
passed level needs the verdict "working"). A claim the replay or the judge does
not back becomes unverified ("other") with the reason in blocking_error, so it
is checked again instead of trusted. Steps and smoke tests are the commands as
the replay ran them; the model's own words only survive as pitfalls and the
tool version, and the version only if some output printed it.

The pipeline never makes a run failed; only a person's run (method human), or a
check of the published package by hand (artifact_check), can. A failed claim is
unverified: with the box limit its error shows, else "suspected_tool_fault",
with what the log, a fresh box and the structure probe found (failure.py) as
evidence in blocking_error and a failed smoke test.
A step that only works around the box (a shim) keeps a run from passing.
A passed run also records which advertised features its smoke tests exercised
(features.coverage): checked only when one of the replay's passing checks covers
it, a failed feature check only when it failed again in the fresh box.

A GUI app's run carries its launch tier (GuiCheck) and the operations the replay ran:
it is install on a launch, and function only when an operation passed pickfit's own
check in the replay and the feature judge saw it show a listed feature working
(tier action_checked).

An MCP server's run also carries the handshake the replay's probe check saw (tool
names, server name, whether it ran offline) and the probe's notes; a passed MCP
run without one is unverified, never install.

What the run's boxes were given beyond the plain box (grants.py) and, per feature,
the fidelity of what it was checked against go into the run once the schema has the
fields (loop/proposals/privileges-schema.patch); the run's grants.json has them in
full either way. A grant with shown_in_guide becomes a line of the install guide's
manual_steps (a `sudo apt-get install` line): something the user does first.

write_back() updates data/software/<slug>.json for a passed, replayed run, or an
unverified run whose reason describes the software; never for a failed run. The
run replaces the earlier run on the same OS, arch and method, except that a run
that did not pass is never written on an OS with a passed run, nor over a failed
run, and a weaker pass never replaces a stronger one. A passed run's
steps become that OS's install guide; existing scores are refreshed for the new
runs (refresh_scores, no model call).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pickfit.env import REPO_ROOT
from pickfit.ledger import taipei_now
from pickfit.schema import (
    COMMAND_MAX,
    GUI_PASSED_TIERS,
    PASSED_LEVELS,
    SETUP_MAX,
    Check,
    FeatureCheck,
    GuiCheck,
    GuiOperation,
    InstallGuide,
    InstallStep,
    Judge,
    McpHandshake,
    Pitfall,
    RunEvidence,
    SetupStep,
    SmokeTest,
    SoftwareRecord,
    Verification,
    VerificationRun,
    best_level,
    is_passed,
)
from pickfit.score import refresh_scores
from pickfit.verify.audio import MICROPHONE
from pickfit.verify.failure import (
    WRITTEN_REASONS,
    cited_workarounds,
    error_tail,
    failure_reason,
    own_error,
    structural_defect,
    tool_command,
)
from pickfit.verify.features import coverage
from pickfit.verify.grants import Grant, grants_of, guide_steps
from pickfit.verify.gui import DISPLAY_NOTE as GUI_DISPLAY
from pickfit.verify.mcp import FLAG_TEXT
from pickfit.verify.mcp import handshake as mcp_handshake
from pickfit.verify.mcp import pitfalls as mcp_pitfalls
from pickfit.verify.mcp import probe_kind
from pickfit.verify.replay import judged_launch
from pickfit.verify.verdict import MCP_KINDS, split_last, unread_scripts, weaker

if TYPE_CHECKING:
    from pickfit.verify.agent import CommandRecord, VerifyReport
    from pickfit.verify.failure import FailureCheck
    from pickfit.verify.judge import JudgeResult
    from pickfit.verify.replay import ReplayResult

DATA_DIR = REPO_ROOT / "data" / "software"
# VerificationRun.grants and FeatureCheck.fidelity come with loop/proposals/privileges-schema.patch; until it is
# applied a run keeps them in its own files only (grants.json beside the report).
_HAS_GRANTS = "grants" in VerificationRun.model_fields
_HAS_FIDELITY = "fidelity" in FeatureCheck.model_fields
GRANTS_MAX = 20

# First command of an install step -> install method (InstallMethod).
_METHOD_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("uv", re.compile(r"^\s*uv\s+tool\s+install\b")),
    ("pipx", re.compile(r"^\s*pipx\s+install\b")),
    ("pip", re.compile(r"^\s*(?:python3?\s+-m\s+)?(?:pip3?|uv\s+pip)\s+install\b")),
    ("npm", re.compile(r"^\s*(?:npm\s+(?:i|install)\b|npx\b|pnpm\s+add\b|yarn\s+global\b)")),
    ("cargo", re.compile(r"^\s*cargo\s+(?:install|binstall)\b")),
    ("go", re.compile(r"^\s*go\s+install\b")),
    ("script", re.compile(r"(?:curl|wget)\b[^|]*\|\s*(?:ba|z)?sh\b")),
    ("binary", re.compile(r"(?:curl|wget)\b.*(?:releases/download|\.tar\.gz|\.tgz|\.zip|\.tar\.xz)")),
    ("source", re.compile(r"^\s*git\s+clone\b")),
]


def infer_install_method(commands: list[str], claimed: str | None = None) -> str:
    for command in commands:
        for method, pattern in _METHOD_PATTERNS:
            if pattern.search(command):
                return method
    return claimed or "other"


def _rel(path: Path | str | None) -> str | None:
    """Repo-relative path for evidence, or None when the file lives outside the repo."""
    if path is None:
        return None
    try:
        rel = Path(path).resolve().relative_to(REPO_ROOT.resolve())
    except ValueError:
        return None
    return rel.as_posix()


def _clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _printed(version: str | None, outputs: list[str]) -> str | None:
    if not version:
        return None
    version = version.strip()
    return version[:60] if any(version in out for out in outputs) else None


def _record_check(command: str, kind: str | None = None) -> tuple[str, list[SetupStep]] | None:
    """A check as the record holds it: (command, setup that must run first), or None.

    A command over COMMAND_MAX that is `first && last` (or `;`, a newline) keeps
    `last` as the command and `first` as a setup step, which runs the same work.
    One that cannot be split is folded (fold_check) when its replay kind is given: until 12/13 such a check
    was dropped as "too long for the record" although it had passed (25 features in data/software).
    """
    if len(command) <= COMMAND_MAX:
        return command, []
    split = split_last(command)
    if split is not None:
        first, last = split
        if last and len(last) <= COMMAND_MAX and len(first) <= SETUP_MAX:
            return last, [SetupStep(command=first)]
    return fold_check(command, kind) if kind else None


CHECKS_DIR = "~/.pickfit/checks"  # outside the work dir, so a tool that reads its folder does not see the file
_ARGS = re.compile(r"""(?<=\s)--args\s+('[^']*'|"(?:\\.|[^"\\])*")""")


def fold_check(command: str, kind: str) -> tuple[str, list[SetupStep]] | None:
    """A check too long for the record, as a setup step that writes its long part to a file and a short command.

    An example (a plain shell check) becomes `bash ~/.pickfit/checks/<tag>.sh`, the file holding the command as it
    ran: the box runs every command with `bash -c` in the work dir, and the script runs in the same shell and dir. A
    probe tool call (mcp_call) keeps its probe line, so its kind is still read from the command, and moves its
    `--args` JSON into a file it passes with --args-file. Any other kind (a version check, a generation request, a
    launch, an operation, a listen) is read from its command text by the replay, so it is not folded. None when the
    result still does not fit.
    """
    tag = hashlib.sha256(command.encode()).hexdigest()[:10]
    end = f"PICKFIT_{tag.upper()}"
    if kind == "example":
        path, body = f"{CHECKS_DIR}/{tag}.sh", command
        short = f"bash {path}"
    elif kind == "mcp_call":
        found = list(_ARGS.finditer(command))
        if len(found) != 1:
            return None
        try:
            (body,) = shlex.split(found[0].group(1))
        except ValueError:
            return None
        path = f"{CHECKS_DIR}/{tag}.json"
        short = command[:found[0].start()] + f"--args-file {path}" + command[found[0].end():]
    else:
        return None
    if end in body or len(short) > COMMAND_MAX:
        return None
    setup = f"mkdir -p {CHECKS_DIR} && cat > {path} <<'{end}'\n{body}\n{end}"
    if len(setup) > SETUP_MAX:
        return None
    return short, [SetupStep(command=setup)]


def build_run(report: VerifyReport, replay: ReplayResult | None, judge: JudgeResult | None, *,
              evidence_dir: Path, screenshots: list[Path] | None = None,
              judge_cost_usd: float = 0.0, confirm: FailureCheck | None = None,
              checked_at: datetime | None = None, gui_app: bool = False, mcp: bool = False,
              feature_verdicts: dict[str, tuple[str, str]] | None = None, grants: Sequence[Grant] = (),
              fidelity: Mapping[str, str] | None = None) -> tuple[VerificationRun, list[str]]:
    """The VerificationRun for one verification, plus notes on why the level was lowered.

    checked_at is when its last box ran; it defaults to now, right after the boxes ran. A GUI app
    (gui_app) is function only on an operation the replay checked and the feature judge confirmed
    (tier action_checked); whatever else passed, it is install.
    mcp: the software is an MCP server; its run needs the handshake from the replay.
    grants: what the run's boxes were given (grants.run_grants); fidelity: feature label -> what its checks ran
    against (grants.feature_fidelity). Both are recorded only by a schema that has the fields.
    """
    notes: list[str] = []
    verdict = report.verdict or {}
    finish = report.finish or {}
    level = verdict.get("level") or "unverified"
    reason = verdict.get("unverified_reason") if level == "unverified" else None
    if not report.verdict:
        reason = "budget_exceeded" if report.stop_reason == "budget" else "other"
        notes.append(f"the agent did not finish ({report.stop_reason}{': ' + report.error if report.error else ''})")
    elif is_passed(verdict.get("claimed_level", "")) and not is_passed(level):
        problems = verdict.get("problems") or []
        notes.append("the command log does not support the claimed "
                     f"{verdict['claimed_level']}: {'; '.join(problems[:3]) or 'no passing check'}")
    blocking = finish.get("blocking_error")

    replayed = bool(replay and replay.passed)
    if is_passed(level):
        if not replayed:
            notes.append(f"replay did not pass: {replay.error if replay else 'not run'}")
            capped = bool(replay and "budget_exceeded:" in (replay.error or ""))  # the replay box's cost cap
            level, reason = "unverified", "budget_exceeded" if capped else "other"
        else:
            level = weaker(level, replay.level)
            if judge is None or judge.verdict != "working":
                seen = f"{judge.verdict}: {judge.observed}" if judge else "no judge verdict"
                notes.append(f"the screen judge did not confirm it ({seen})")
                level, reason = "unverified", "other"

    evidence: CommandRecord | None = None
    # A command that only works around the box makes the run neither the tool's pass nor its failure.
    purposes = {s["command_id"]: s.get("purpose") for s in finish.get("steps") or []}
    workarounds = cited_workarounds(verdict, report.commands, purposes)
    if workarounds:
        notes += workarounds
        if is_passed(level) or level == "failed":
            level, reason = "unverified", "other"
            blocking = "; ".join([*workarounds, *([blocking] if blocking else [])])
    elif level == "failed" or verdict.get("claimed_level") == "failed":
        # The pipeline never writes failed (a person's run does): a failed claim is the box's limit when
        # the error shows one, else a suspicion, with what the log, a fresh box and the probe found.
        suspect, why_not = tool_command(verdict, report.commands)
        limit = failure_reason(verdict, report.commands, blocking)
        found: list[str] = []
        if suspect is not None:
            error, why = own_error(suspect)
            found.append(f"command {suspect.command_id} exits {suspect.exit_code}"
                         + (f" with {error}" if error else f" ({why})"))
            evidence = suspect  # kept as a failed smoke test: the command, its exit code, its error
        else:
            found.append(f"nothing checked further ({why_not})")
        if confirm is not None:
            found.append("it failed again in a fresh box" if confirm.reproduced else f"fresh box: {confirm.error}")
            defect = structural_defect(confirm.structure)
            if defect:
                found.append(f"probe: {defect}")
        level, reason = "unverified", limit or "suspected_tool_fault"
        if limit:
            notes.append(f"the box, not the software, explains the failure ({limit})")
        else:
            note = f"suspected tool fault, not proven: {'; '.join(found)}"
            notes.append(note)
            blocking = f"{note}; {blocking}" if blocking else note

    by_id = {c.command_id: c for c in report.commands if c.command_id is not None}
    step_ids = verdict.get("step_ids") or []
    if replay and replay.steps:
        step_commands = [s.command for s in replay.steps]
    else:
        step_commands = [by_id[i].command for i in step_ids if i in by_id]
    steps: list[InstallStep] = []
    in_guide: list[int] = []  # the command ids of `steps`, in order
    for cid, command in zip(step_ids, step_commands):
        if len(command) > COMMAND_MAX:
            notes.append(f"step {cid} is longer than {COMMAND_MAX} characters")
            if is_passed(level):
                level, reason = "unverified", "other"
            continue
        steps.append(InstallStep(command=command, purpose=_clip(purposes.get(cid), 200)))
        in_guide.append(cid)

    smoke: list[SmokeTest] = []
    smoke_index: dict[int, int] = {}  # command_id -> its smoke test, for feature coverage
    if replay and replay.checks:
        for c in replay.checks:
            if c.run is None:
                continue
            setup = [SetupStep(command=s.command, background=s.tool == "run_background",
                               port=s.port if s.tool == "run_background" else None)
                     for s in c.setup if len(s.command) <= SETUP_MAX]
            fitted = _record_check(c.command, c.kind)
            if fitted is None or len(setup) < len(c.setup):
                notes.append(f"smoke test {c.command_id} is too long for the record")
                continue
            command, before = fitted
            smoke_index[c.command_id] = len(smoke)
            excerpt = _gui_result(c.run.stdout) if c.kind == "gui_op" else \
                _own_line(c.run.stdout, "mic result: ") if c.kind == "mic" else \
                _excerpt(c.run.stdout, c.run.stderr, c.expected_signal)
            smoke.append(SmokeTest(
                command=command, expected_signal=_clip(c.expected_signal, 300) or "",
                exit_code=c.run.exit_code, passed=c.passed,
                observed_excerpt=_clip(excerpt, 300),
                setup=setup + before, offline=c.offline if c.passed else None))
    else:
        for c in verdict.get("checks") or []:
            fitted = _record_check(c["command"])
            if fitted is None:
                continue
            command, before = fitted
            setup = [SetupStep(command=by_id[i].command, background=by_id[i].tool == "run_background",
                               port=by_id[i].port if by_id[i].tool == "run_background" else None)
                     for i in c["setup_ids"] if i in by_id and len(by_id[i].command) <= SETUP_MAX]
            smoke.append(SmokeTest(command=command, expected_signal=_clip(c["expected_signal"], 300) or "",
                                   exit_code=c["exit_code"], passed=c["passed"],
                                   observed_excerpt=_clip(c.get("observed_excerpt"), 300),
                                   setup=setup + before))
    failing = evidence
    fitted = _record_check(failing.command) if failing else None
    if failing and fitted and not any(t.command == fitted[0] for t in smoke):
        smoke.append(SmokeTest(command=fitted[0], expected_signal="", exit_code=failing.exit_code, passed=False,
                               observed_excerpt=_clip(error_tail(failing.stdout, failing.stderr, 4), 300),
                               setup=fitted[1]))
    if is_passed(level) and level != "install" and not any(t.passed for t in smoke):
        level = "unverified" if mcp else "install"
        reason = "other" if mcp else reason
        notes.append("no passing smoke test fits the record")
    gui = gui_check(report, replay, judge)
    if is_passed(level) and gui and gui.tier not in GUI_PASSED_TIERS:
        notes.append(f"the GUI launch reached only {gui.tier}")
        level, reason = "unverified", "other"
    handshake, probe_notes = _mcp_handshake(replay) if mcp else (None, [])
    if mcp and is_passed(level):
        if handshake is None:
            notes.append("no completed MCP handshake in the replay")
            level, reason = "unverified", "other"
        elif level == "service" and handshake.called_tool is None:
            level = "function"
            notes.append("no tool call passed in the replay; the handshake supports function")
    if level == "unverified" and notes and not blocking:
        blocking = "; ".join(notes)

    if level == "unverified" and reason is None:
        reason = "other"
    outputs = [f"{c.stdout}\n{c.stderr}" for c in report.commands]
    method = infer_install_method([s.command for s in steps], finish.get("install_method"))
    features = []
    if is_passed(level) and replay and report.features:
        features, feature_notes = coverage(report.features, smoke_index, smoke, replay.failed, _record_check,
                                           feature_verdicts)
        notes += feature_notes
        if _HAS_FIDELITY and fidelity:
            features = [f.model_copy(update={"fidelity": fidelity[f.feature]})
                        if f.feature in fidelity and f.status != "not_checked" else f for f in features]
    if gui is not None and replay is not None:
        gui = gui.model_copy(update={"operations": gui_operations(report, replay, smoke_index)})
        if gui.tier == "ui_rendered" and operated_feature(gui.operations, features):
            gui = gui.model_copy(update={"tier": "action_checked"})
    if is_passed(level) and level != "install" and (gui_app or gui):
        if gui is not None and gui.tier == "action_checked":
            level = weaker(level, "function")
        else:
            why = ("no operation passed pickfit's check in the replay" if not any(
                o.passed for o in (gui.operations if gui else [])) else
                "the feature judge did not see an operation show a listed feature working")
            notes.append(f"a GUI app's {level} needs an operation pickfit checked ({why}); recorded as install")
            level = "install"
    pitfalls = [Pitfall(readme_said=_clip(p["readme_said"], 300) or "-",
                        actually_needed=_clip(p["actually_needed"], 300) or "-", kind=_pitfall_kind(p))
                for p in finish.get("pitfalls") or []]
    # A downloaded script the install ran, or brought in, before anything read it: a note, not a block,
    # whatever the agent's own pitfalls say. Steps are numbered as the install guide lists them.
    for unread in unread_scripts(verdict.get("step_ids") or [], report.commands):
        at = f"install step {in_guide.index(unread.step_id) + 1}" if unread.step_id in in_guide else "an install step"
        if unread.how == "piped":
            said = f"{at} runs {unread.name} straight from the network"
            needed = "the box ran it without saving or reading it first"
        elif unread.how == "ran":
            said, needed = f"{at} runs {unread.name}", f"the box ran {unread.name}, downloaded, without reading it first"
        else:
            said = f"{at} runs {unread.via}, which may run {unread.name}"
            needed = f"the box had {unread.name} downloaded beside it, and nothing read it first"
        notes.append(f"{said}: unread")
        pitfalls.append(Pitfall(readme_said=_clip(said, 300) or "-", kind="note",
                                actually_needed=f"nothing to change; a note: {needed}, so pickfit did not inspect it"))
    pitfalls += probe_notes
    run = VerificationRun(
        id=report.run_id, level=level, unverified_reason=reason, os=report.box.get("os", "linux"),
        arch=report.box.get("arch", "x86_64"), method="sandbox", runner=report.box.get("runner"),
        image=_clip(report.box.get("image"), 120), checked_at=checked_at or taipei_now(),
        tool_version=_printed(finish.get("tool_version"), outputs),
        install_method=method if steps else None, replayed=replayed, steps=steps,
        smoke_tests=smoke,
        pitfalls=pitfalls,
        blocking_error=_clip(blocking, 500),
        judge=Judge(verdict=judge.verdict, observed=_clip(judge.observed, 300) or "", model=judge.model)
        if judge else None,
        evidence=RunEvidence(trace_path=_rel(evidence_dir / "report.json"),
                             log_path=_rel(evidence_dir / "app.log") if (evidence_dir / "app.log").exists() else None,
                             screenshot_paths=[p for p in map(_rel, screenshots or []) if p]),
        actor_model=report.model, cost_usd=round(report.cost_usd + judge_cost_usd, 6), features=features, gui=gui,
        mcp=handshake if is_passed(level) else None, gpu=_clip(report.box.get("gpu"), 80),
        microphone=MICROPHONE if report.box.get("audio") else None,
        **({"grants": [g.record() for g in grants][:GRANTS_MAX]} if _HAS_GRANTS and grants else {}))
    return run, notes


def _pitfall_kind(pitfall: dict[str, Any]) -> str | None:
    """Needing --no-sandbox is this box's doing (no user namespaces, no setuid helper), never the README's: such
    a pitfall the agent filed as readme_wrong (or left unfiled) is kind sandbox. tool_handled and note stand."""
    kind = pitfall.get("kind")
    if "--no-sandbox" in f"{pitfall.get('actually_needed') or ''}" and kind in (None, "readme_wrong"):
        return "sandbox"
    return kind


def gui_check(report: VerifyReport, replay: ReplayResult | None, judge: JudgeResult | None) -> GuiCheck | None:
    """The GUI launch's tier, recorded only when the judge read that launch's checked screenshot (the replay's
    judged_launch); a launch nothing judged leaves no GUI record (its outcome is in the notes and smoke tests)."""
    chosen = judged_launch(replay.checks) if replay else None
    if chosen is None or not chosen.passed or chosen.run is None or chosen.run.gui is None:
        return None
    screen = judge.screen if judge is not None else None
    if screen is None:
        return None
    launch, command = chosen.run.gui, chosen.command
    tier = launch.get("tier") or "none"
    if tier != "window":
        return None
    if screen in ("main_ui", "first_run"):
        tier = "ui_rendered"
    windows = launch.get("windows") or []
    title = max(windows, key=lambda w: w.get("width", 0) * w.get("height", 0)).get("title") if windows else None
    fitted = _clip(command, COMMAND_MAX)
    gpu = report.box.get("gpu")
    # gui_mac's launches name their own display; on pickfit's Xvfb a GPU box's note names the card.
    display = launch.get("display") or (GUI_DISPLAY.replace("no GPU", f"GPU {gpu}") if gpu else GUI_DISPLAY)
    return GuiCheck(tier=tier, screen=screen, command=fitted or "-", window_title=_clip(title, 200),
                    display=_clip(display, 120) or GUI_DISPLAY)


def _own_line(stdout: str, prefix: str) -> str:
    """pickfit's own line with this prefix, for the smoke test's excerpt."""
    return next((line for line in stdout.splitlines() if line.startswith(prefix)), "")


def _gui_result(stdout: str) -> str:
    """An operation's own result line (pickfit's), for the smoke test's excerpt."""
    return _own_line(stdout, "gui result: ")


def gui_operations(report: VerifyReport, replay: ReplayResult, smoke_index: dict[int, int]) -> list[GuiOperation]:
    """The replay's operations as the record keeps them, each tied to its smoke test."""
    labels = {f["number"]: f["feature"] for f in report.features if "number" in f}
    out: list[GuiOperation] = []
    for c in replay.checks:
        op = c.run.operate if c.kind == "gui_op" and c.run is not None else None
        if not op or c.command_id not in smoke_index:
            continue
        spec, check = op["check"], op.get("result") or {}
        shots = [p for p in (_rel(s.get("screenshot")) for s in op.get("steps") or []) if p][:25]
        observed = _gui_result(c.run.stdout).removeprefix("gui result: ") or check.get("why") or "not checked"
        out.append(GuiOperation(
            feature=_clip(labels.get(op.get("feature")), 80), goal=_clip(op["goal"], 600) or "-", check=spec["kind"],
            target=_clip(spec.get("path"), 300), expected=[e for e in (_clip(t, 200) for t in spec["contains"]) if e],
            format=spec.get("format"), passed=c.passed, observed=_clip(observed, 500) or "-",
            smoke_test=smoke_index[c.command_id], actions=len(op.get("actions") or []),
            replay="actions" if op.get("mode") == "actions" else "operated",
            operator_model=(op.get("model") or (op.get("first") or {}).get("model")), screenshots=shots))
    return out[:8]


def operated_feature(operations: list[GuiOperation], features: list[FeatureCheck]) -> bool:
    """A passed operation whose smoke test checks a listed feature (the feature judge confirmed it)."""
    return any(op.passed and any(f.status == "checked" and op.smoke_test in f.smoke_tests for f in features)
               for op in operations)


def _mcp_handshake(replay: ReplayResult | None) -> tuple[McpHandshake | None, list[Pitfall]]:
    """The handshake the replay's best passing probe check shows (a tool call first), and the probe's notes."""
    probes = [c for c in (replay.checks if replay else []) if c.passed and c.run and c.kind in MCP_KINDS]
    probes.sort(key=lambda c: (c.kind != "mcp_call", not c.offline))
    for check in probes:
        background = [s.command for s in check.setup if s.tool == "run_background"]
        found = mcp_handshake(check.run.stdout, check.command, offline=any(c.offline for c in probes),
                              background=background)
        if found is not None:
            # The same server's tool list in every probe: a pattern any passing probe matched is kept.
            seen = [mcp_handshake(c.run.stdout, c.command, offline=None, background=[
                s.command for s in c.setup if s.tool == "run_background"]) for c in probes if c is not check]
            codes = {code for h in [found, *seen] if h and h.description_flags for code in h.description_flags}
            if codes:
                found = found.model_copy(update={"description_flags": [c for c in FLAG_TEXT if c in codes]})
            return found, mcp_pitfalls(check.run.stdout)
    return None, []


def _excerpt(stdout: str, stderr: str, signal: str) -> str:
    lines = [ln.strip() for ln in f"{stdout}\n{stderr}".splitlines() if ln.strip()]
    key = " ".join(signal.split()).lower()
    for line in lines:
        if key and key in " ".join(line.split()).lower():
            return line
    return lines[-1] if lines else ""


def save_run(run: VerificationRun, evidence_dir: Path) -> Path:
    path = evidence_dir / "verification_run.json"
    path.write_text(run.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- write-back


def saved_grants(run: VerificationRun) -> list[Grant]:
    """A run's grants when the caller has none at hand: grants.json beside its report (in full), else the five
    fields the run itself records; none for a run from before grants were recorded."""
    trace = run.evidence.trace_path
    path = (REPO_ROOT / trace).with_name("grants.json") if trace else None
    if path is not None and path.is_file():
        return grants_of(json.loads(path.read_text(encoding="utf-8")))
    return [Grant.from_dict(g.model_dump()) for g in getattr(run, "grants", None) or []]


def install_guide(run: VerificationRun, grants: Sequence[Grant] | None = None) -> InstallGuide:
    """The Linux install guide a passed, replayed run supports.

    What pickfit gave the box that a user has to bring or do first (a system package installed as root, a database)
    is in manual_steps, one line per grant with shown_in_guide: the steps alone do not work without them.
    pickfit's MCP probe exists only in its boxes, so a probe check is never the guide's check or first
    task; an MCP server's guide points to the client config instead (the index builds it from run.mcp).
    A GUI launch shows a window, not text in the terminal: it is a first task, never the check.
    """
    users = [t for t in run.smoke_tests if probe_kind(t.command) is None]
    launch = run.gui.command if run.gui else None
    passing = [t for t in users if t.passed and t.expected_signal and t.command != launch]
    check = next((t for t in passing if t.exit_code == 0), passing[0] if passing else None)
    examples = [t for t in users
                if t.passed and not re.search(r"--?(?:version|help)\b|^\S+\s+-[Vh]$", t.command)]
    # The first task shown to users: a GUI app's own launch, else one that also worked with the network off.
    launched = next((t for t in examples if t.command == launch), None)
    example = launched or next((t for t in examples if t.offline), examples[0] if examples else None)
    return InstallGuide(
        basis="replayed", run_id=run.id, method=run.install_method or "other", steps=run.steps,
        manual_steps=guide_steps(saved_grants(run) if grants is None else grants,
                                 steps=[s.command for s in run.steps]),
        check=Check(command=check.command, expected_signal=check.expected_signal) if check else None,
        first_task=example.command[:300] if example else None)


def _unwritable(run: VerificationRun) -> str | None:
    """Why a run says nothing a record should keep, or None."""
    if run.level == "failed":
        return "the pipeline never writes failed (a person's run does)"
    if is_passed(run.level):
        return None if run.replayed else f"level {run.level}, replayed False"
    if run.unverified_reason in WRITTEN_REASONS:
        return None
    return f"unverified ({run.unverified_reason}) says nothing about the software"


def write_back(run: VerificationRun, slug: str, data_dir: Path = DATA_DIR,
               grants: Sequence[Grant] | None = None) -> tuple[bool, str]:
    """Record a run in data/software/<slug>.json; (written, why). grants: the run's, for the install guide's
    lines; without them they are read from the run's own files (saved_grants)."""
    why = _unwritable(run)
    if why:
        return False, f"not written: {why}"
    path = data_dir / f"{slug}.json"
    if not path.exists():
        return False, f"not written: {_rel(path) or path} does not exist yet"
    record = SoftwareRecord.model_validate_json(path.read_text(encoding="utf-8"))
    if not is_passed(run.level):
        held = next((r for r in record.verification.runs if r.os == run.os and is_passed(r.level)), None)
        if held:
            return False, f"not written: {run.level} would sit beside the passed {run.os} run {held.id}"
        failed = next((r for r in record.verification.runs if (r.os, r.arch, r.method) == (run.os, run.arch, run.method)
                       and r.level == "failed"), None)
        if failed:
            return False, f"not written: {run.level} would replace the failed run {failed.id}; only a pass does"
    same = next((r for r in record.verification.runs if (r.os, r.arch, r.method) == (run.os, run.arch, run.method)
                 and is_passed(r.level)), None)
    if same and is_passed(run.level) and PASSED_LEVELS.index(run.level) > PASSED_LEVELS.index(same.level):
        return False, f"not written: {run.level} would replace the stronger {same.level} run {same.id}"
    runs = [r for r in record.verification.runs if (r.os, r.arch, r.method) != (run.os, run.arch, run.method)]
    runs.append(run)
    level = best_level(runs)
    newest = max((r for r in runs if r.level == "unverified"), key=lambda r: r.checked_at, default=None)
    old = record.verification
    passed = [r.checked_at for r in runs if is_passed(r.level)]
    # last_passed_at only moves forward; a re-verification cycle stays and its due date follows the last pass.
    last_passed = max([*passed, *([old.last_passed_at] if old.last_passed_at else [])]) if passed else None
    if old.last_passed_at is None and not is_passed(run.level):
        last_passed = None  # never recorded before and this run did not pass: leave it for the backfill
    verification = Verification(level=level, unverified_reason=newest.unverified_reason if level == "unverified"
                                and newest else None, checked_at=max(r.checked_at for r in runs), runs=runs,
                                last_passed_at=last_passed, reverify_cycle_days=old.reverify_cycle_days,
                                reverify_due_at=_due(last_passed, old.reverify_cycle_days, old.reverify_due_at))
    data: dict[str, Any] = record.model_dump(mode="json")
    data["verification"] = verification.model_dump(mode="json")
    if is_passed(run.level):
        data["install"] = {**data["install"], run.os: install_guide(run, grants).model_dump(mode="json")}
        _unbreak(data)
    now = taipei_now()
    data["updated_at"] = now.isoformat()
    # The sandbox component and the quality cap follow the runs: recompute them, no model call.
    scores_note = refresh_scores(data, now)
    updated = SoftwareRecord.model_validate(data)
    note = f"written; {scores_note}" if scores_note else "written"
    _save(updated, path)
    return True, note


# ---------------------------------------------------------------- re-verification standing (brief 15.4)

STANDING_NOTE_MAX = 200


def _save(record: SoftwareRecord, path: Path) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def _due(last_passed: datetime | None, cycle_days: int | None, current: datetime | None) -> datetime | None:
    """The next re-verification date: the last pass plus the cycle; without both, whatever was there."""
    if last_passed is not None and cycle_days is not None:
        return last_passed + timedelta(days=cycle_days)
    return current


def _unbreak(data: dict[str, Any]) -> None:
    """A pass ends a broken standing (the record dict, as dumped)."""
    if data.get("standing") == "broken":
        data["standing"] = "active"
        data.pop("standing_note", None)


def note_passed(slug: str, passed_at: datetime, data_dir: Path = DATA_DIR) -> tuple[bool, str]:
    """A re-verification passed with the steps the record already has, so its runs stay as they are: move
    verification.last_passed_at (and reverify_due_at, when a cycle is set) to this pass, and end a broken
    standing. (written, why); nothing is written when the record has no passed run to stand on."""
    path = data_dir / f"{slug}.json"
    if not path.exists():
        return False, f"not written: {_rel(path) or path} does not exist"
    record = SoftwareRecord.model_validate_json(path.read_text(encoding="utf-8"))
    v = record.verification
    passed = [r.checked_at for r in v.runs if is_passed(r.level)]
    if not passed:
        return False, "not written: the record has no passed run for last_passed_at to stand on"
    last = max([passed_at, *passed, *([v.last_passed_at] if v.last_passed_at else [])])
    data: dict[str, Any] = record.model_dump(mode="json")
    data["verification"] = {**data["verification"], "last_passed_at": last.isoformat()}
    due = _due(last, v.reverify_cycle_days, v.reverify_due_at)
    if due is not None:
        data["verification"]["reverify_due_at"] = due.isoformat()
    was_broken = data.get("standing") == "broken"
    _unbreak(data)
    if data == record.model_dump(mode="json"):
        return False, "not written: last_passed_at already at this pass"
    data["updated_at"] = taipei_now().isoformat()
    _save(SoftwareRecord.model_validate(data), path)
    return True, "last_passed_at moved" + ("; standing broken -> active" if was_broken else "")


def mark_broken(slug: str, note: str, data_dir: Path = DATA_DIR) -> tuple[bool, str]:
    """A re-verification did not pass: standing = broken with a short note. verification.level and the runs stay
    as they are (the pipeline never writes failed, schema.Verification); the record stays in the catalog."""
    path = data_dir / f"{slug}.json"
    if not path.exists():
        return False, f"not written: {_rel(path) or path} does not exist"
    record = SoftwareRecord.model_validate_json(path.read_text(encoding="utf-8"))
    note = " ".join(note.split())
    if len(note) > STANDING_NOTE_MAX:
        note = note[:STANDING_NOTE_MAX - 1].rstrip() + "…"
    if record.standing == "broken" and record.standing_note == note:
        return False, "not written: already broken with this note"
    data: dict[str, Any] = record.model_dump(mode="json")
    data.update(standing="broken", standing_note=note, updated_at=taipei_now().isoformat())
    _save(SoftwareRecord.model_validate(data), path)
    return True, "standing broken"
