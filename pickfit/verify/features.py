"""Feature coverage: which of a tool's advertised features a verification exercised.

The extraction lists the main features the README advertises, each with its quote. The agent
gets the first VERIFY_FEATURES_MAX numbered (F1, F2, ...); any after them are recorded not_checked
with reason beyond_budget (beyond_budget), never asked of the agent. It reports, in finish, for each one: the smoke tests that
exercise it (checked), why this box cannot exercise it (not_checked, with a reason), or the check
that ran after a working install and failed (test_failed, sandbox or tool). As with the level, the
claim is an upper bound and the command log decides (resolve_features):

- checked needs a cited smoke test that passed in the log and is more than --version/--help;
  otherwise the feature is not_checked ("other", saying why);
- test_failed needs a cited command that ran after the install steps and failed (non-zero or
  unexpected exit, a timeout, or a crash in its output). A box limit at the end of its output
  (failure.output_limit) makes the failure the sandbox's, whatever the agent said; otherwise the
  agent's word stands, and without one it is the sandbox's: the tool is never blamed unasked;
- a feature finish does not mention is not_checked, not_attempted.

The fresh-box replay reruns every passing check, so a checked feature stays checked only if one of
its checks passes there too, and reruns each failed feature check once, online, so a failure is
kept only if it repeats (coverage). The record's FeatureCheck cites the run's smoke tests by
index, and the schema holds it to them: checked exactly when a cited smoke test passed.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, get_args

from pydantic import BaseModel, field_validator

from pickfit.schema import (
    COMMAND_MAX,
    SETUP_MAX,
    VERIFY_FEATURES_MAX,
    FeatureCheck,
    FeatureFailure,
    FeatureGap,
    FeatureStatus,
    SetupStep,
    SmokeTest,
)

if TYPE_CHECKING:
    from pickfit.verify.agent import CommandRecord
    from pickfit.verify.replay import CheckResult, FailedRerun
    from pickfit.verify.verdict import LogVerdict

GAPS: tuple[str, ...] = get_args(FeatureGap.__value__)
# The reasons the agent may give: beyond_budget is pickfit's own, for features the task never listed.
AGENT_GAPS: tuple[str, ...] = tuple(g for g in GAPS if g != "beyond_budget")
BEYOND_BUDGET_NOTE = f"pickfit checks the first {VERIFY_FEATURES_MAX} listed features one by one"
# Checks that show the tool starts, not that a feature works: --version/--help, an MCP handshake alone, a GUI
# launch (its window). A GUI feature is checked by an operation (gui_op) that passed pickfit's own check.
NOT_FEATURE_KINDS = frozenset({"version", "mcp", "gui"})
# For an MCP server only a tool call through pickfit's probe exercises a feature (mcp.py).
MCP_FEATURE_KINDS = frozenset({"mcp_call"})
_CRASH = re.compile(r"Traceback \(most recent call last\)|panicked at|Segmentation fault|"
                    r": command not found|No module named |Error: Cannot find module")
NOTE_CHARS = 300

FINISH_FEATURES = {
    "type": "array",
    "description": (
        "One entry for every feature the task lists (F1, F2, ...). checked: command_ids are the smoke "
        "tests that exercise it (never only --version or --help). not_checked: this box cannot exercise "
        "it; set reason. test_failed: its check ran after a working install and failed; command_ids are "
        "those checks (also cited as smoke tests, with their setup_ids), and failure says whether only "
        "this box explains it (sandbox) or the tool's own error would hit a user too (tool)."),
    "items": {"type": "object", "properties": {
        "feature": {"type": "integer", "description": "Its number in the task: 1 for F1."},
        "status": {"type": "string", "enum": list(get_args(FeatureStatus.__value__))},
        "command_ids": {"type": "array", "items": {"type": "integer"}},
        "reason": {"type": ["string", "null"], "enum": [*AGENT_GAPS, None], "description": (
            "not_checked: needs_account (an account or API key), needs_gpu, needs_display (a GUI or "
            "browser), needs_hardware (a microphone, camera, device), needs_service (an outside service "
            "or server pickfit does not run), needs_more_resources (too big or slow for this box, or more "
            "than one machine), needs_container (Docker or Podman), needs_root (sudo, system services), "
            "needs_toolchain (a source build with Rust, Go or a C compiler), other_os, not_attempted (the "
            "commands ran out before it), needs_desktop (the display lacks a piece the app asks for: a "
            "file-chooser portal, a URL handler, Wayland), other (say in note what you saw). A GUI feature "
            "whose operate_gui did not pass is not_checked, citing that operation's command_id: pickfit reads "
            "from its own log why the operation stopped.")},
        "failure": {"type": ["string", "null"], "enum": [*get_args(FeatureFailure.__value__), None]},
        "note": {"type": "string", "description": "A few words: why not, or the error it showed."}},
        "required": ["feature", "status", "command_ids", "reason", "failure", "note"],
        "additionalProperties": False},
}

GUIDE = """\
Feature checks: the task lists the tool's main advertised features (F1, F2, ...). They are what the \
smoke tests are for: after one --version or --help check (not both, and not again), spend the commands \
on one check per feature, its README example as written or the smallest input that uses it; a README \
example that uses no listed feature can wait. Plan these from the README, which is free to read, not from --help runs. Let each \
check print its result to stdout (it is shown to you); do not send it to a file to read back. A judge \
reads only that output, so it must show the feature doing its job: the converted text, the found matches, \
the answer. A --help or config text, a list of tools or settings, a status line, `echo done` or a line \
count after writing a file show nothing and do not check a feature. Give the check input with something to \
find or change (an empty folder or index shows nothing), keep its output short (the judge reads the start \
and the end of a long one), and for a feature that colours its output, force colour (such as \
--color=always). Write an \
input file in a run_command of its own (a heredoc that exits 0) and cite it in setup_ids of every check \
and server that reads it: a fresh box runs only the cited commands. Checks that do not depend on each \
other can go in one turn as several run_command calls. Cite every feature check as a smoke test, also \
one that failed: with expected_exit_code 0 and the expected_signal the feature should have printed, never \
with the error it showed (a failure is not a passing check). In finish, report each \
listed feature: checked, not_checked with the reason when this box cannot exercise it, or test_failed \
when its check failed after a working install. Never invent an account, an API key or an outside \
service's answer to get a feature through; that is not_checked. If commands run short, keep the install \
check and one README example first, then cover as many features as the budget allows; report the rest \
as not_attempted.""" + (
    f" A check longer than {COMMAND_MAX} characters cannot be kept in the record, so it checks nothing: write a "
    f"longer script into a file in a setup command of its own (up to {SETUP_MAX} characters) and let the check "
    "run that file.")

MCP_GUIDE = """\
Feature checks for an MCP server go through pickfit's probe, never through ad-hoc commands: exercise each \
listed feature with one probe tools/call of the tool that does it (--call <tool> --args '<JSON>'), when that \
tool needs no account and changes nothing outside the box, and cite it as a smoke test with expected_signal \
"tools/call: ok". Arguments too long for one command go in a JSON file written by a setup command and passed with \
--args-file <path> in place of --args. The handshake alone checks no feature. A feature whose tools all need an account, a key \
or an outside service is not_checked with that reason."""


def guide(mcp: bool = False) -> str:
    """The task's feature-check guide; an MCP server's adds how its probe exercises a feature."""
    return f"{GUIDE}\n{MCP_GUIDE}" if mcp else GUIDE


def _null_string(value: Any) -> Any:
    return None if isinstance(value, str) and value.strip().lower() in {"", "null", "none", "n/a"} else value


class FinishFeature(BaseModel):
    """One feature as finish reports it; checked against the log before it counts."""

    feature: int
    status: FeatureStatus
    command_ids: list[int] = []
    reason: FeatureGap | None = None
    failure: FeatureFailure | None = None
    note: str | None = None

    @field_validator("reason", "failure", "note", mode="before")
    @classmethod
    def _null_strings(cls, value: Any) -> Any:
        return _null_string(value)

    @field_validator("reason", mode="before")
    @classmethod
    def _known_reason(cls, value: Any) -> Any:
        return "other" if isinstance(value, str) and value not in AGENT_GAPS else value


@dataclass
class ResolvedFeature:
    """What the command log supports for one listed feature, before the replay."""

    number: int
    feature: str
    status: str
    command_ids: list[int] = field(default_factory=list)  # checked: passing checks; test_failed: failed ones
    reason: str | None = None
    failure: str | None = None
    note: str | None = None
    claimed: str | None = None  # the agent's status, when it gave one
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def labels(task_features: list[Any]) -> list[str]:
    """The listed features' labels, in order (Cited values from the extraction)."""
    return [str(f.value) for f in task_features if f.value]


def split_budget(names: list[str]) -> tuple[list[str], list[str]]:
    """The features a run checks one by one (the first VERIFY_FEATURES_MAX) and the ones past them."""
    return names[:VERIFY_FEATURES_MAX], names[VERIFY_FEATURES_MAX:]


def beyond_budget(names: list[str], start: int = VERIFY_FEATURES_MAX) -> list[ResolvedFeature]:
    """Features past the run's budget, numbered after the checked ones: not_checked, beyond_budget."""
    return [ResolvedFeature(start + i, name, "not_checked", reason="beyond_budget", note=BEYOND_BUDGET_NOTE)
            for i, name in enumerate(names, 1)]


# A feature that deletes files (a cleaner, an uninstaller): its result is a file gone, which operate_gui's gone shows.
_DELETES = re.compile(r"\b(clean\w*|delet\w*|remov\w*|uninstall\w*|purg\w*|wip\w*|eras\w*|reclaim\w*)\b", re.I)
_FILES = re.compile(r"\b(files?|folders?|cache[sd]?|duplicates?|junk|leftovers?|apps?|applications?|space|"
                    r"downloads?|logs?)\b", re.I)
DELETES_HINT = ("it removes files: make them with a setup (above any size threshold the app shows), let the app "
                "find and delete one, and check gone "
                "(operate_gui)")


def deletes_files(label: str) -> bool:
    """A feature whose label says it removes files (clean caches, delete large files, uninstall apps)."""
    return bool(_DELETES.search(label) and _FILES.search(label))


def render(task_features: list[Any], gui: bool = False) -> list[str]:
    """Task lines: one per feature, with the README passage that advertises it. In a box with a display, a feature
    that removes files says how its result is checked (gone), since a list showing the file proves only a scan."""
    lines = []
    for i, f in enumerate(task_features, 1):
        if f.value:
            hint = f" [{DELETES_HINT}]" if gui and deletes_files(f.value) else ""
            lines.append(f'F{i}. {f.value} (README: "{_one_line(f.quote or "", 160)}"){hint}')
    return lines


def _clip(text: str | None, limit: int = NOTE_CHARS) -> str | None:
    if not text:
        return None
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _one_line(text: str, limit: int) -> str:
    return _clip(text, limit) or ""


def failed_run(record: CommandRecord | Any, expected_exit_code: int = 0) -> bool:
    """A check that failed: an exit other than expected, a timeout, or a crash in its output."""
    if record.timed_out or record.exit_code is None:
        return bool(record.timed_out)
    return record.exit_code != expected_exit_code or bool(_CRASH.search(f"{record.stdout}\n{record.stderr}"))


def _box_limit(record: CommandRecord | Any) -> str | None:
    from pickfit.verify.failure import output_limit

    return output_limit(record.stdout, record.stderr, record.exit_code, record.timed_out)


def _as_gap(limit: str | None) -> str | None:
    return limit if limit in GAPS else ("other" if limit else None)


def resolve_features(names: list[str], claims: list[FinishFeature], verdict: LogVerdict,
                     commands: list[CommandRecord], *, mcp: bool = False) -> list[ResolvedFeature]:
    """Each listed feature as the command log supports it; the agent's claim is only an upper bound.

    mcp: the software is an MCP server, so only a tool call through pickfit's probe covers a feature.
    """
    by_id = {c.command_id: c for c in commands if c.command_id is not None}
    checks = {c.command_id: c for c in verdict.checks}
    after_install = max(verdict.step_ids, default=0)
    first: dict[int, FinishFeature] = {}
    for claim in claims:
        first.setdefault(claim.feature, claim)
    resolved = []
    for number, name in enumerate(names, 1):
        claim = first.get(number)
        out = ResolvedFeature(number, name, "not_checked", reason="not_attempted",
                              note="the run did not report this feature")
        if claim is None:
            _operation_cause(out, None, by_id, number, commands)
            resolved.append(out)
            continue
        out.claimed, out.note = claim.status, _clip(claim.note)
        if claim.status == "checked":
            passing = [cid for cid in claim.command_ids if cid in checks and checks[cid].passed
                       and checks[cid].kind not in NOT_FEATURE_KINDS
                       and (not mcp or checks[cid].kind in MCP_FEATURE_KINDS)]
            if passing:
                out.status, out.command_ids, out.reason = "checked", passing, None
            else:
                out.reason = "other"
                out.problems.append("no cited smoke test that passed exercises it ("
                                    + ("only a tool call through pickfit's probe does)" if mcp else
                                       "--version/--help, an MCP handshake and a GUI launch do not)"))
                out.note = _clip(f"its check did not pass in the log; {claim.note or ''}")
        elif claim.status == "test_failed":
            failing = [cid for cid in claim.command_ids if cid in by_id and by_id[cid].tool == "run_command"
                       and cid > after_install and not (cid in checks and checks[cid].passed)
                       and failed_run(by_id[cid], checks[cid].expected_exit_code if cid in checks else 0)]
            if failing:
                limit = next((found for cid in failing if (found := _box_limit(by_id[cid]))), None)
                out.status, out.command_ids = "test_failed", failing
                if limit:  # the box's limit shows, whatever the agent said
                    out.failure, out.reason = "sandbox", _as_gap(limit)
                    if claim.failure == "tool":
                        out.problems.append(f"the output shows a limit of the box ({limit}), not the tool's error")
                elif claim.failure == "tool":
                    out.failure, out.reason = "tool", None
                else:  # the tool is never blamed unasked
                    out.failure = "sandbox"
                    out.reason = claim.reason if claim.reason not in (None, "not_attempted") else None
            else:
                out.reason = "other"
                out.problems.append("no cited command ran after the install and failed")
                out.note = _clip(f"no failed check in the log; {claim.note or ''}")
        else:
            out.reason = claim.reason or "other"
        if out.status == "not_checked":
            _operation_cause(out, claim, by_id, number, commands)
        if out.reason == "other" and not out.note:  # whatever the status: the record refuses other without one
            out.note = "the agent named no cause"
            out.problems.append("reason other needs a note saying what was seen")
        resolved.append(out)
    return resolved


# How pickfit's harness saw a GUI operation stop (gui_operate.Operation.stop), as a feature's reason. no_window is
# the app's only when the harness itself had no error and the launch saw no window of the app's (_stop_reason).
STOP_REASONS = {"step_cap": "operator_limit", "give_up": "operator_limit", "done": "check_not_met",
                "no_window": "app_error"}
VAGUE_REASONS = (None, "other", "not_attempted", "needs_display")


def _stop_reason(op: dict[str, Any]) -> str | None:
    """The reason an operation's stop gives, never blaming the app for the harness: before a launch, the harness
    sets the operation's error itself (box-user processes it could not stop, no simulated microphone), and a
    launch whose window showed but whose screenshot pickfit could not read is pickfit's problem too."""
    stop = str(op.get("stop") or "")
    if stop != "no_window":
        return STOP_REASONS.get(stop)
    error = str(op.get("error") or "")
    if error:
        return "needs_hardware" if "microphone" in error else None
    return None if (op.get("launch") or {}).get("tier") == "window" else "app_error"


def _operation_cause(out: ResolvedFeature, claim: FinishFeature | None, by_id: dict[int, CommandRecord],
                     number: int, commands: list[CommandRecord]) -> None:
    """A feature not checked: when every GUI operation for it failed, say why from pickfit's own record of them
    (why the last one stopped, what the check found) rather than keep the agent's vague reason (or none, when the
    agent left the feature out). A box that launched a GUI had a display, so needs_display left after that means
    a missing desktop piece."""
    cited = [by_id[cid].operate for cid in (claim.command_ids if claim else []) if cid in by_id and by_id[cid].operate]
    ops = cited or [c.operate for c in commands if c.operate and (c.operate.get("spec") or {}).get("feature") == number]
    failed = [op for op in ops if not op.get("passed")]
    if failed and len(failed) == len(ops):
        last = failed[-1]
        actions = sum(1 for step in last.get("steps") or [] if step.get("action"))
        result = last.get("result") or {}
        found = result.get("why") or result.get("line") or last.get("error") or ""
        seen = f"operation stopped: {last.get('stop')} after {actions} actions" + (f"; check: {found}" if found else "")
        derived = _stop_reason(last)
        if out.reason in VAGUE_REASONS and derived:
            out.reason = derived
        said = claim.note if claim else None
        out.note = _clip(f"{seen}; {said or ''}".rstrip("; "))
    if out.reason == "needs_display" and any(c.tool in ("launch_gui", "operate_gui") for c in commands):
        out.reason = "needs_desktop"


Fit = Callable[[str], "tuple[str, list[SetupStep]] | None"]


def _failed_smoke(again: FailedRerun, fit: Fit) -> SmokeTest | None:
    """A failed feature check as the record keeps it: the fresh box's run, with its setup."""
    from pickfit.verify.failure import error_tail

    fitted = fit(again.command)
    setup = [SetupStep(command=s.command, background=s.tool == "run_background",
                       port=s.port if s.tool == "run_background" else None)
             for s in again.setup if len(s.command) <= SETUP_MAX]
    if again.run is None or fitted is None or len(setup) < len(again.setup):
        return None
    command, before = fitted
    return SmokeTest(command=command, expected_signal="", exit_code=again.run.exit_code, passed=False,
                     observed_excerpt=_clip(error_tail(again.run.stdout, again.run.stderr, 4)),
                     setup=setup + before, offline=None)


def coverage(resolved: list[dict[str, Any]], smoke_index: dict[int, int], smoke: list[SmokeTest],
             reruns: list[FailedRerun], fit: Fit, verdicts: dict[str, tuple[str, str]] | None = None
             ) -> tuple[list[FeatureCheck], list[str]]:
    """The run's FeatureChecks from the agent's resolved features and what the fresh box showed.

    smoke_index maps a command_id to its index in `smoke` (the replay's checks, as the record keeps
    them). A failed feature check that failed again in the fresh box is appended to `smoke` as a
    failed smoke test; `fit` makes a command fit the record (or None when it cannot).
    verdicts: the feature judge's (label -> (verdict, why)); when given, a feature stays checked only
    when it says shows_it_working, and one it did not judge is not checked (not_shown).
    """
    again = {r.command_id: r for r in reruns}
    checks: list[FeatureCheck] = []
    notes: list[str] = []
    for item in resolved:
        name, status = item["feature"], item["status"]
        if status == "checked":
            held = [smoke_index[cid] for cid in item["command_ids"] if cid in smoke_index
                    and smoke[smoke_index[cid]].passed]
            if held and verdicts is not None and verdicts.get(name, ("", ""))[0] != "shows_it_working":
                why = verdicts.get(name, ("", "the feature judge gave no verdict"))[1]
                notes.append(f"feature {name!r}: the feature judge did not see it working ({why})")
                checks.append(FeatureCheck(feature=name, status="not_checked", reason="not_shown",
                                           note=_clip(f"its check passed, but the output does not show it: {why}")))
                continue
            if held:
                checks.append(FeatureCheck(feature=name, status="checked", smoke_tests=held))
                continue
            kept = [smoke[smoke_index[cid]] for cid in item["command_ids"] if cid in smoke_index]
            why = "did not pass again in a fresh box" if kept else "is too long for the record"
            notes.append(f"feature {name!r}: its check {why}")
            # What the fresh box printed: 40 such features in data/software say only that it failed, so the cause
            # (a file an uncited command wrote, the network being off, a service not started) cannot be read back.
            seen = next((t.observed_excerpt for t in kept if t.observed_excerpt), None)
            checks.append(FeatureCheck(feature=name, status="not_checked", reason="other",
                                       note=_clip(f"its check passed in the agent's box but {why}"
                                                  + (f"; the fresh box showed: {seen}" if seen else ""))))
        elif status == "test_failed":
            held: list[int] = []
            excerpt = None
            for cid in item["command_ids"]:
                rerun = again.get(cid)
                if rerun is None or not rerun.reproduced:
                    continue
                if cid not in smoke_index:
                    test = _failed_smoke(rerun, fit)
                    if test is None:
                        continue
                    smoke_index[cid] = len(smoke)
                    smoke.append(test)
                held.append(smoke_index[cid])
                excerpt = excerpt or smoke[smoke_index[cid]].observed_excerpt
            if held:
                note = _clip(item["note"] or excerpt) or ("no cause recorded" if item["reason"] == "other" else None)
                checks.append(FeatureCheck(feature=name, status="test_failed", smoke_tests=held,
                                           failure=item["failure"], reason=item["reason"], note=note))
                continue
            notes.append(f"feature {name!r}: its failed check did not fail again in the fresh box")
            checks.append(FeatureCheck(feature=name, status="not_checked", reason="other",
                                       note="its check failed in the agent's box but not again in a fresh box"))
        else:
            reason = item["reason"] or "other"
            checks.append(FeatureCheck(feature=name, status="not_checked", reason=reason,
                                       note=_clip(item["note"]) or ("no cause recorded" if reason == "other" else None)))
    return checks, notes


def judge_items(resolved: list[dict[str, Any]], quotes: dict[str, str], checks: list[CheckResult]
                ) -> list[tuple[str, str, list[CheckResult]]]:
    """What the feature judge reads: each checked feature with its README quote and the replay's passing
    checks cited for it. A feature with no such check is not judged (coverage leaves it unchecked)."""
    passing = {c.command_id: c for c in checks if c.passed and c.run is not None}
    items = []
    for item in resolved:
        cited = [passing[cid] for cid in item["command_ids"] if cid in passing]
        if item["status"] == "checked" and cited:
            items.append((item["feature"], quotes.get(item["feature"], ""), cited))
    return items


def failed_ids(resolved: list[dict[str, Any]]) -> list[int]:
    """The commands of failed feature checks, for the replay to rerun once."""
    return sorted({cid for item in resolved if item["status"] == "test_failed" for cid in item["command_ids"]})


# ---------------------------------------------------------------- weak checks, caught before finish is recorded

# The first line of a help or usage text. In data/software (12/13), 86 of the 454 not_shown features had been cited
# only for a --help, usage or capability listing, and 63 for an empty result; the feature judge refuses those after
# the run, when no command is left to do better. Caught at finish, the agent still has its remaining budget.
_USAGE = re.compile(r"^\s*(?:usage|用法)\s*:", re.I)


def weak_check(record: CommandRecord) -> str | None:
    """Why a passing run_command cannot show a feature (a --version or --help run, a usage text, the probe's
    handshake without a tool call, no output at all), or None. Only plain commands and the probe are read: a
    launch, an operation and a listen print pickfit's own lines."""
    from pickfit.verify.verdict import _ANSI, check_kind

    if record.tool != "run_command":
        return None
    kind = check_kind(record.command, record.tool)
    if kind == "version":
        return "it only runs --version or --help"
    if kind == "mcp":
        return "it is the probe's handshake, with no --call of a tool"
    if kind != "example":
        return None
    output = _ANSI.sub("", f"{record.stdout}\n{record.stderr}").strip()
    if not output:
        return "it prints nothing"
    first = next((line for line in output.splitlines() if line.strip()), "")
    if _USAGE.match(first):
        return "it prints only a usage text"
    return None


def weak_features(resolved: list[ResolvedFeature], commands: list[CommandRecord]) -> list[str]:
    """One line per feature reported checked whose every cited check is weak (weak_check)."""
    by_id = {c.command_id: c for c in commands if c.command_id is not None}
    lines = []
    for item in resolved:
        if item.status != "checked" or not item.command_ids:
            continue
        whys = [(cid, weak_check(by_id[cid])) for cid in item.command_ids if cid in by_id]
        if whys and all(why for _, why in whys):
            told = "; ".join(f"command {cid}: {why}" for cid, why in whys)
            lines.append(f"F{item.number} {item.feature} ({told})")
    return lines
