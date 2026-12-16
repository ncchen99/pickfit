"""Pick a re-run sample from data/software and estimate what it costs, with no model and no box ($0).

Usage:
    uv run python scripts/rerun_sample.py [--size 50] [--out runs/rerun/sample.txt] [--data data/software]
        [--groups judged_out,never_tried] [--display-out runs/rerun/display.txt] [--skip runs/rerun/sample.txt]

--size 0 takes every candidate of the chosen groups. --groups picks which groups to take (default: the first
three below). --display-out puts the desktop apps (kind desktop_app) in a list of their own, for a run with
--display: the 50-record sample (12/16) checked 1 feature of 10 desktop apps on a box without a screen.
--skip leaves out the repo ids an earlier list holds (repeatable), so a later round does not redo them.

Each record's latest run is sorted into the groups this branch's fixes aim at:
  install_only  the run reached install and checked no feature
  never_tried   features left not_attempted or beyond_budget (the finish send-back now catches these)
  judged_out    features the judge did not see (not_shown, test_failed, check_not_met: the long-check fold,
                the usage and empty-output send-back and the kept fresh-box output aim here)
  no_features   the run lists no feature while the record has some: its extraction had none (E3 and E6 runs of
                12/16); a batch now takes the record's features (batch.record_features). Not taken by default.
Only records whose latest run was a plain Linux box (modal-gvisor) are taken, since the re-run uses one; a
feature that needed an account, a service, hardware or another OS does not count toward a record's yield.

The sample takes each group's records with the most such features first, in proportion to the groups'
sizes, one record once. The estimate is the mean cost of Claude Opus runs on modal-gvisor since 11/16
(model and judges, as the records store it) plus BOX_USD for the agent's box and the fresh replay box.

The output file lists one repo id per line with a comment, for `pickfit verify --batch N --runner modal
--force --prior --repos-from FILE`. Nothing under data/ is written.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any

GROUPS = ("judged_out", "never_tried", "install_only", "no_features")
DEFAULT_GROUPS = ("judged_out", "never_tried", "install_only")
DESKTOP = "desktop_app"  # a record kind that needs a screen: --display-out sends it to a list of its own
JUDGED = {"not_shown", "check_not_met", None}  # None: a test_failed feature carries no reason
UNTRIED = {"not_attempted", "beyond_budget"}
RUNNER = "modal-gvisor"
SINCE = "2026-11-16"  # the run guide this estimate's costs come from
ESTIMATE_MODEL = "claude-opus-5-5"
BOX_USD = 0.11  # Modal sandbox time for the agent's box and the fresh box, per record (verify-environment.md §6)


def latest_run(record: dict[str, Any]) -> dict[str, Any] | None:
    runs = (record.get("verification") or {}).get("runs") or []
    return runs[-1] if runs else None


def classify(run: dict[str, Any], record_features: int = 0) -> tuple[str | None, int]:
    """(group, features this branch may now check) for one latest run; group None when nothing is in reach.
    record_features: how many features the record itself lists."""
    features = [f for f in run.get("features") or [] if isinstance(f, dict)]
    if not features and record_features:
        return "no_features", record_features
    open_ = [f for f in features if f.get("status") != "checked"]
    judged = sum(1 for f in open_ if (f.get("status") == "test_failed") or f.get("reason") in JUDGED - {None})
    untried = sum(1 for f in open_ if f.get("reason") in UNTRIED)
    if run.get("level") == "install" and features and len(open_) == len(features):
        reach = judged + untried + sum(1 for f in open_ if f.get("reason") == "other")
        return ("install_only", reach) if reach else (None, 0)
    if judged >= untried and judged:
        return "judged_out", judged + untried
    if untried:
        return "never_tried", judged + untried
    return None, 0


def run_cost(data_dir: Path) -> tuple[float, int]:
    """Mean stored cost of recent Opus runs on a plain Linux box, and how many runs it rests on."""
    costs = []
    for path in data_dir.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for run in (record.get("verification") or {}).get("runs") or []:
            if (run.get("actor_model") == ESTIMATE_MODEL and run.get("runner") == RUNNER
                    and str(run.get("checked_at") or "") >= SINCE and run.get("cost_usd") is not None):
                costs.append(float(run["cost_usd"]))
    return (statistics.mean(costs) if costs else 0.24), len(costs)


def candidates(data_dir: Path) -> list[dict[str, Any]]:
    rows = []
    for path in sorted(data_dir.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        run = latest_run(record)
        if not run or run.get("runner") != RUNNER or not record.get("repo_id"):
            continue
        group, reach = classify(run, len(record.get("features") or []))
        if group:
            rows.append({"repo_id": record["repo_id"], "slug": record.get("slug") or path.stem, "group": group,
                         "reach": reach, "level": run.get("level"), "checked_at": str(run.get("checked_at"))[:10],
                         "desktop": record.get("kind") == DESKTOP})
    return rows


def sample(rows: list[dict[str, Any]], size: int, groups: tuple[str, ...] = DEFAULT_GROUPS) -> list[dict[str, Any]]:
    """Each group's share of `size` in proportion to its count (at least one each), most reach first. Size 0:
    every row of the groups."""
    GROUPS = groups  # noqa: N806 - the groups taken, in their order
    by = {g: sorted((r for r in rows if r["group"] == g), key=lambda r: (-r["reach"], r["slug"])) for g in GROUPS}
    if size <= 0:
        return [r for g in GROUPS for r in by[g]]
    total = sum(len(v) for v in by.values()) or 1
    quota = {g: min(len(by[g]), max(1, round(size * len(by[g]) / total))) if by[g] else 0 for g in GROUPS}
    while sum(quota.values()) > size:  # rounding up: take back from the largest share
        g = max(quota, key=quota.get)
        quota[g] -= 1
    spare = [g for g in GROUPS if len(by[g]) > quota[g]]
    while sum(quota.values()) < size and spare:  # rounding down, or a small group: fill from the others
        g = max(spare, key=lambda k: len(by[k]) - quota[k])
        quota[g] += 1
        spare = [k for k in GROUPS if len(by[k]) > quota[k]]
    return [r for g in GROUPS for r in by[g][:quota[g]]]


def listed_ids(path: Path) -> set[str]:
    """The repo ids a list holds (this script's output or any --repos-from file): one per line, # comments."""
    lines = (line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line}


def write_list(rows: list[dict[str, Any]], per: float, what: str, out: str | None) -> None:
    lines = [f"# {what} · {len(rows)} records · estimate US${per * len(rows):.2f}",
             *(f"{r['repo_id']}  # {r['slug']} · {r['group']} · {r['reach']} in reach · was {r['level']} "
               f"{r['checked_at']}" for r in rows)]
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"wrote {path}")
    else:
        print("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", default="data/software")
    ap.add_argument("--size", type=int, default=50, help="records to take; 0: every candidate of the groups")
    ap.add_argument("--out", default=None, help="write the repo list here (default: print only)")
    ap.add_argument("--groups", default=",".join(DEFAULT_GROUPS),
                    help=f"comma-separated, of {', '.join(GROUPS)} (default: {','.join(DEFAULT_GROUPS)})")
    ap.add_argument("--display-out", default=None,
                    help="put desktop apps here instead, for a run with --display (default: keep them in --out)")
    ap.add_argument("--skip", action="append", default=[], metavar="FILE",
                    help="leave out the repo ids this earlier list holds (repeatable)")
    args = ap.parse_args(argv)
    groups = tuple(g.strip() for g in args.groups.split(",") if g.strip())
    unknown = [g for g in groups if g not in GROUPS]
    if unknown or not groups:
        print(f"unknown group(s) {unknown}; choose from {', '.join(GROUPS)}", file=sys.stderr)
        return 2
    data_dir = Path(args.data)
    skip: set[str] = set()
    for name in args.skip:
        try:
            skip |= listed_ids(Path(name))
        except OSError as err:
            print(f"cannot read --skip {name}: {err}", file=sys.stderr)
            return 2
    rows = [r for r in candidates(data_dir) if r["group"] in groups and r["repo_id"] not in skip]
    if not rows:
        print(f"no candidates in {data_dir}", file=sys.stderr)
        return 1
    mean, basis = run_cost(data_dir)
    per = mean + BOX_USD
    counts = Counter(r["group"] for r in rows)
    print(f"candidates: {len(rows)} ({', '.join(f'{g} {counts[g]}' for g in groups)})"
          + (f", {len(skip)} ids skipped" if skip else ""))
    print(f"estimate: US${per:.2f} a record (Opus on {RUNNER} since {SINCE}: mean US${mean:.3f} over {basis} runs, "
          f"plus US${BOX_USD:.2f} of boxes)")
    lanes = [("rerun sample", [r for r in rows if not (args.display_out and r["desktop"])], args.out)]
    if args.display_out:
        lanes.append(("rerun sample, desktop apps for --display", [r for r in rows if r["desktop"]],
                      args.display_out))
    for what, lane_rows, out in lanes:
        picked = sample(lane_rows, args.size, groups)
        taken = Counter(r["group"] for r in picked)
        reach = sum(r["reach"] for r in picked)
        print(f"{what}: {len(picked)} ({', '.join(f'{g} {taken[g]}' for g in groups)}), {reach} features in reach, "
              f"US${per * len(picked):.2f}; US${per * len(picked) / max(reach, 1):.3f} a feature in reach"
              + (" (display boxes cost more than this estimate's)" if "display" in what else ""))
        write_list(picked, per, what, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
