"""A check too long for the record is folded into a setup step and a short command (result.fold_check)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from pickfit.schema import COMMAND_MAX, SETUP_MAX
from pickfit.verify import mcp_probe
from pickfit.verify.result import _record_check, fold_check
from pickfit.verify.verdict import check_kind

LONG_PY = "python3 -c '" + "; ".join(f"print({i} * {i})" for i in range(80)) + "'"


def test_a_short_check_is_kept_as_it_is() -> None:
    assert _record_check("tool run sample.txt", "example") == ("tool run sample.txt", [])


def test_a_long_check_that_splits_keeps_the_split() -> None:
    first = "printf 'x%.0s' " + " ".join(["1"] * 300) + " > in.txt"
    command, setup = _record_check(f"{first} && tool in.txt", "example")
    assert command == "tool in.txt" and setup[0].command == first


def test_without_its_kind_a_long_check_that_cannot_split_is_still_dropped() -> None:
    assert len(LONG_PY) > COMMAND_MAX
    assert _record_check(LONG_PY) is None


def test_a_long_example_becomes_a_script_that_runs_the_same_command(tmp_path: Path) -> None:
    command, setup = _record_check(LONG_PY, "example")
    assert len(command) <= COMMAND_MAX and command.startswith("bash ~/.pickfit/checks/")
    assert check_kind(command) == "example"
    assert len(setup) == 1 and LONG_PY in setup[0].command and len(setup[0].command) <= SETUP_MAX
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    direct = subprocess.run(["bash", "-c", LONG_PY], capture_output=True, text=True, cwd=tmp_path, env=env)
    subprocess.run(["bash", "-c", setup[0].command], check=True, cwd=tmp_path, env=env)
    folded = subprocess.run(["bash", "-c", command], capture_output=True, text=True, cwd=tmp_path, env=env)
    assert (folded.returncode, folded.stdout) == (direct.returncode, direct.stdout) and "6241" in folded.stdout


def test_the_fold_keeps_the_exit_code_of_a_failing_check(tmp_path: Path) -> None:
    failing = "test -e " + "a" * 520 + " && echo found"
    command, setup = fold_check(failing, "example")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    subprocess.run(["bash", "-c", setup[0].command], check=True, cwd=tmp_path, env=env)
    assert subprocess.run(["bash", "-c", command], cwd=tmp_path, env=env).returncode == 1


@pytest.mark.parametrize("kind", ["version", "generation", "gui", "gui_op", "mic", "mcp"])
def test_kinds_read_from_the_command_text_are_not_folded(kind: str) -> None:
    assert fold_check(LONG_PY, kind) is None


def test_a_body_holding_the_end_marker_or_too_long_for_a_setup_is_not_folded() -> None:
    command, setup = fold_check(LONG_PY, "example")
    end = setup[0].command.rsplit("\n", 1)[1]
    assert fold_check(LONG_PY + f" # {end}", "example") is not None  # another command, another marker
    assert fold_check("echo " + "x" * (SETUP_MAX + 10), "example") is None


def test_a_long_probe_call_moves_its_arguments_into_a_file(tmp_path: Path) -> None:
    args = {"query": "SELECT " + ", ".join(f"col{i}" for i in range(120)), "limit": 5}
    probe = (f"python3 ~/.pickfit/mcp_probe.py --call run_query --args '{json.dumps(args)}' "
             "-- npx -y some-mcp-server")
    assert len(probe) > COMMAND_MAX and check_kind(probe) == "mcp_call"
    command, setup = _record_check(probe, "mcp_call")
    assert check_kind(command) == "mcp_call" and "--args-file ~/.pickfit/checks/" in command
    assert command.endswith("-- npx -y some-mcp-server") and len(command) <= COMMAND_MAX
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    subprocess.run(["bash", "-c", setup[0].command], check=True, cwd=tmp_path, env=env)
    written = next((tmp_path / ".pickfit" / "checks").glob("*.json"))
    assert json.loads(written.read_text()) == args


def test_a_probe_call_with_no_single_args_is_not_folded() -> None:
    assert fold_check("python3 ~/.pickfit/mcp_probe.py --call t -- " + "x " * 300, "mcp_call") is None


def test_the_probe_reads_args_from_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    monkeypatch.setattr(mcp_probe, "run", lambda argv, **kw: seen.update(kw) or 0)
    path = tmp_path / "a.json"
    path.write_text('{"q": "hi"}')
    assert mcp_probe.main(["--call", "t", "--args-file", str(path), "--", "srv"]) == 0
    assert seen["call_args"] == {"q": "hi"}
    assert mcp_probe.main(["--call", "t", "--args-file", str(tmp_path / "missing.json"), "--", "srv"]) == 1
    path.write_text("[1]")
    assert mcp_probe.main(["--call", "t", "--args-file", str(path), "--", "srv"]) == 1
