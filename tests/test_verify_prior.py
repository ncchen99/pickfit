"""A re-run's head start (batch --prior): the record's latest install and its unchecked features, structured only."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from verify_fakes import FakeBox

from pickfit.discover.store import PipelineDB
from pickfit.verify.agent import AgentLimits, render_prior, render_task
from pickfit.verify.batch import fit_prior, load_candidates, prior_runs
from pickfit.verify.plan import plan_for
from pickfit.verify.task import PriorRun

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rerun_sample

FIXTURES = Path(__file__).parent / "fixtures" / "verify"


def extraction(features: list[str]) -> dict[str, Any]:
    data = json.loads((FIXTURES / "graphtty.json").read_text(encoding="utf-8"))["extraction"]
    data["features"] = [{"value": f, "quote": f} for f in features]
    return data


def record(slug: str, repo_id: str, run: dict[str, Any] | None) -> dict[str, Any]:
    return {"slug": slug, "repo_id": repo_id, "category": "dev_cli",
            "verification": {"level": (run or {}).get("level"), "runs": [run] if run else []}}


def run(level: str, features: list[tuple[str, str, str | None]], steps: list[str] | None = None,
        runner: str = "modal-gvisor", **extra: Any) -> dict[str, Any]:
    return {"level": level, "runner": runner, "checked_at": "2026-11-20T10:00:00+08:00",
            "steps": [{"command": c, "purpose": "install"} for c in steps or []],
            "features": [{"feature": f, "status": s, "reason": r, "note": "free text the model wrote"}
                         for f, s, r in features], **extra}


def write(data_dir: Path, *records: dict[str, Any]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    for r in records:
        (data_dir / f"{r['slug']}.json").write_text(json.dumps(r), encoding="utf-8")


def test_prior_runs_keeps_only_structured_parts(tmp_path: Path) -> None:
    write(tmp_path, record("graphtty", "gh:1", run("install", [("render a graph", "not_checked", "not_shown"),
                                                                ("export svg", "checked", None)],
                                                      steps=["pipx install graphtty"])),
          record("bare", "gh:2", run("function", [("a", "checked", None)])),
          record("never", "gh:3", None))
    priors = prior_runs(tmp_path)
    assert set(priors) == {"graphtty"}  # nothing to carry from a run with no steps and nothing left
    p = priors["graphtty"]
    assert p.steps == ("pipx install graphtty",)
    assert p.left == (("render a graph", "not_shown"),)
    assert p.level == "install" and p.checked_at == "2026-11-20"


def test_fit_prior_numbers_listed_features_and_drops_others() -> None:
    from pickfit.schema import ExtractionResult

    ex = ExtractionResult.model_validate(extraction(["Export SVG", "Render a graph"]))
    prior = PriorRun(level="install", checked_at="2026-11-20", runner="modal-gvisor", steps=(),
                     left=(("render a graph", "not_shown"), ("gone feature", "not_attempted")))
    assert fit_prior(prior, ex).left == (("F2 (render a graph)", "not_shown"),)


def test_render_prior_says_what_to_try_and_check() -> None:
    long = "x" * 400
    text = "\n".join(render_prior(PriorRun(level="install", checked_at="2026-11-20", runner="modal-gvisor",
                                           steps=("pipx install graphtty", long),
                                           left=(("F1 (render)", "not_shown"), ("F2 (db)", "needs_service"),
                                                 ("F3 (x)", "beyond_budget")))))
    assert "reached level install" in text and "pipx install graphtty" in text
    assert "x" * 300 + " …" in text and "x" * 301 not in text
    assert "F1 (render): its check did not show the feature" in text
    assert "F2 (db): it needed service" in text and "F3 (x): ran out of commands" in text
    assert "free text" not in text


def test_load_candidates_carries_prior_into_the_task(tmp_path: Path) -> None:
    db = PipelineDB(tmp_path / "pipeline.db")
    db.upsert_repo({"id": 1, "full_name": "acme/graphtty", "html_url": "https://github.com/acme/graphtty"},
                   category="dev_cli", query_id="q1", seen_at="2026-10-29T00:00:00+08:00")
    with db._write() as conn:
        conn.execute("UPDATE candidates SET readme = ?, rule_passed = 1 WHERE repo_id = 'gh:1'", ("# r\n",))
    db.save_extraction(repo_id="gh:1", run_id="x", model="muse-spark-1.3", reasoning_effort="minimal",
                       status="ok", sources_sha="s", result=extraction(["Render a graph"]), quote_failures=[],
                       quotes_checked=0, error=None, usage=None, cost_usd=0.0, cache_hit=False,
                       response_id=None, latency_s=None)
    prior = PriorRun(level="install", checked_at="2026-11-20", runner=None, steps=("pipx install graphtty",),
                     left=(("render a graph", "not_attempted"),))
    items, _ = load_candidates(tmp_path / "pipeline.db", limit=5, known_slugs={"gh:1": "graphtty"},
                               priors={"graphtty": prior})
    task = items[0].task
    assert task.prior is not None and task.prior.left == (("F1 (render a graph)", "not_attempted"),)
    text = render_task(task, plan_for(task.extraction), FakeBox(), AgentLimits())
    assert "pickfit verified this tool before" in text and "F1 (render a graph): not tried" in text
    plain, _ = load_candidates(tmp_path / "pipeline.db", limit=5, known_slugs={"gh:1": "graphtty"})
    assert plain[0].task.prior is None
    assert "pickfit verified this tool before" not in render_task(plain[0].task, plan_for(task.extraction),
                                                                  FakeBox(), AgentLimits())


def test_rerun_sample_groups_and_quota(tmp_path: Path, capsys: Any) -> None:
    judged = [record(f"j{i}", f"gh:1{i}", run("function", [("a", "not_checked", "not_shown"),
                                                           ("b", "checked", None)])) for i in range(6)]
    untried = [record(f"u{i}", f"gh:2{i}", run("function", [("a", "not_checked", "not_attempted")]))
               for i in range(3)]
    install = [record("i0", "gh:30", run("install", [("a", "not_checked", "other")])),
               record("acct", "gh:31", run("install", [("a", "not_checked", "needs_account")])),
               record("mac", "gh:32", run("install", [("a", "not_checked", "not_shown")], runner="tart-vz"))]
    cost = record("c", "gh:40", run("function", [("a", "checked", None)], actor_model="claude-opus-5-5",
                                    cost_usd=0.3))
    write(tmp_path, *judged, *untried, *install, cost)
    rows = rerun_sample.candidates(tmp_path)
    groups = {r["slug"]: r["group"] for r in rows}
    assert groups["j0"] == "judged_out" and groups["u0"] == "never_tried" and groups["i0"] == "install_only"
    assert "acct" not in groups and "mac" not in groups  # nothing in reach; not a plain Linux run
    picked = rerun_sample.sample(rows, 5)
    assert len(picked) == 5 and len({r["slug"] for r in picked}) == 5
    assert {r["group"] for r in picked} == {"judged_out", "never_tried", "install_only"}
    assert rerun_sample.run_cost(tmp_path) == (0.3, 1)
    out = tmp_path / "out" / "sample.txt"
    assert rerun_sample.main(["--data", str(tmp_path), "--size", "4", "--out", str(out)]) == 0
    lines = [line for line in out.read_text().splitlines() if not line.startswith("#")]
    assert len(lines) == 4 and all(line.startswith("gh:") for line in lines)


def test_rerun_sample_takes_chosen_groups_splits_desktop_apps_and_skips_listed_ids(tmp_path: Path) -> None:
    judged = [record(f"j{i}", f"gh:1{i}", run("function", [("a", "not_checked", "not_shown")])) for i in range(3)]
    desk = record("desk", "gh:19", run("function", [("a", "not_checked", "not_shown")]))
    desk["kind"] = "desktop_app"
    empty = record("empty", "gh:50", run("install", []))  # the E3/E6 runs whose extraction had no features
    empty["features"] = ["render a graph", "export svg"]
    bare = record("bare", "gh:51", run("install", []))  # nothing to check either way
    write(tmp_path, *judged, desk, empty, bare)
    groups = {r["slug"]: (r["group"], r["reach"]) for r in rerun_sample.candidates(tmp_path)}
    assert groups["empty"] == ("no_features", 2) and "bare" not in groups

    out, display, data = tmp_path / "o" / "main.txt", tmp_path / "o" / "display.txt", tmp_path
    ids = lambda path: [line.split()[0] for line in path.read_text().splitlines() if not line.startswith("#")]  # noqa: E731
    assert rerun_sample.main(["--data", str(data), "--size", "0", "--out", str(out)]) == 0
    assert sorted(ids(out)) == ["gh:10", "gh:11", "gh:12", "gh:19"]  # no_features is not taken by default
    assert rerun_sample.main(["--data", str(data), "--size", "0", "--groups", "judged_out,no_features",
                              "--out", str(out), "--display-out", str(display)]) == 0
    assert sorted(ids(out)) == ["gh:10", "gh:11", "gh:12", "gh:50"] and ids(display) == ["gh:19"]

    earlier = tmp_path / "earlier.txt"
    earlier.write_text("# an earlier round\ngh:10  # j0\n\ngh:50\n", encoding="utf-8")
    assert rerun_sample.main(["--data", str(data), "--size", "0", "--groups", "judged_out,no_features",
                              "--skip", str(earlier), "--out", str(out)]) == 0
    assert sorted(ids(out)) == ["gh:11", "gh:12", "gh:19"]
    assert rerun_sample.main(["--data", str(data), "--groups", "nope"]) == 2


def test_cli_dry_run_takes_repos_from_a_file(tmp_path: Path, capsys: Any) -> None:
    from pickfit.cli import main

    db = PipelineDB(tmp_path / "pipeline.db")
    for n, name in ((1, "acme/graphtty"), (2, "acme/other")):
        db.upsert_repo({"id": n, "full_name": name, "html_url": f"https://github.com/{name}"},
                       category="dev_cli", query_id="q1", seen_at="2026-10-29T00:00:00+08:00")
        with db._write() as conn:
            conn.execute("UPDATE candidates SET readme = ?, rule_passed = 1 WHERE repo_id = ?", ("# r\n", f"gh:{n}"))
        db.save_extraction(repo_id=f"gh:{n}", run_id="x", model="muse-spark-1.3", reasoning_effort="minimal",
                           status="ok", sources_sha="s", result=extraction(["Render a graph"]), quote_failures=[],
                           quotes_checked=0, error=None, usage=None, cost_usd=0.0, cache_hit=False,
                           response_id=None, latency_s=None)
    data = tmp_path / "data"
    write(data, record("graphtty", "gh:1", run("install", [("render a graph", "not_checked", "not_shown")],
                                                 steps=["pipx install graphtty"])))
    listed = tmp_path / "sample.txt"
    listed.write_text("# sample\ngh:1  # graphtty\n\n", encoding="utf-8")
    code = main(["verify", "--batch", "5", "--db", str(tmp_path / "pipeline.db"), "--data-dir", str(data),
                 "--repos-from", str(listed), "--prior", "--force", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0 and "1 to verify" in out and "from the latest run" in out
    assert "graphtty" in out and "acme/other" not in out
