"""The quality gate: runs the experiment and stops a version whose quality dropped.

In CI (GitHub Actions, langfuse/experiment-action), the action calls experiment(context). On your computer:

    python gate.py                       # checks prompts.ACTIVE (or PROMPT_VERSION=v3 python gate.py)
    python gate.py --prompt v3           # checks a given version
    python gate.py --prompt v3 --approve # if it passes: saves which tasks passed to baseline.json

Three rules (as in the lecture):
1. absolute: every metric in thresholds.json is present and within its limit;
2. no regression: a task that passed in the approved version (baseline.json) must still pass;
3. fail closed: a missing metric, a missing task, or an evaluator that crashed is a failure, never a pass.

A failure raises RegressionError: in CI the job fails and the action writes the scores in a PR comment.
On your computer the script prints why and exits with code 1. The summary is also written to runs/gate-summary.md.
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))   # the action runs this file directly: find our packages

from langfuse import RegressionError, RunnerContext  # noqa: E402

from evals.experiment import local_items, run  # noqa: E402
from research.config import ROOT, RUNS  # noqa: E402
from research.prompts import ACTIVE  # noqa: E402
from research.tracing import get_langfuse  # noqa: E402

THRESHOLDS = ROOT / "thresholds.json"
BASELINE = ROOT / "baseline.json"
TRIALS = int(os.environ.get("GATE_TRIALS", "3"))


def check(summary: dict) -> list[tuple[str, float | None, float | None, str]]:
    """Returns the failures as (metric, value, limit, explanation). Empty = the gate passes."""
    failures = []
    limits = {k: v for k, v in json.loads(THRESHOLDS.read_text(encoding="utf-8")).items() if not k.startswith("_")}
    metrics = summary.get("metrics")
    for metric, rule in limits.items():
        metric_result = metrics.get(metric) if isinstance(metrics, dict) else None
        value = metric_result.get("mean") if isinstance(metric_result, dict) else None
        if value is None:
            failures.append((metric, None, rule.get("min", rule.get("max")), "missing: no evaluator produced it"))
        elif "min" in rule and value < rule["min"]:
            failures.append((metric, value, rule["min"], f"{value:.3f} < {rule['min']}"))
        elif "max" in rule and value > rule["max"]:
            failures.append((metric, value, rule["max"], f"{value:.3f} > {rule['max']}"))

    # Challenge: the "no regression" rule. If baseline.json exists: every task marked true there must still pass
    # (summary["items"], each with "id" and "passed"), and a task in the baseline that did not run is a failure
    # too. Append ("baseline", <how many>, 0, "<which tasks>") to failures.
    if BASELINE.exists():
        try:
            baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            failures.append(("baseline", None, 0.0, f"could not read baseline.json: {exc}"))
        else:
            baseline_tasks = baseline.get("tasks") if isinstance(baseline, dict) else None
            if not isinstance(baseline_tasks, dict) or any(
                    not isinstance(task_id, str) or type(passed) is not bool
                    for task_id, passed in baseline_tasks.items()):
                failures.append(("baseline", None, 0.0, "baseline.json must contain a tasks object of boolean results"))
            else:
                current_items = summary.get("items")
                current = {}
                malformed = []
                if not isinstance(current_items, list):
                    malformed.append("run has no valid items list")
                else:
                    for item in current_items:
                        if not isinstance(item, dict) or not isinstance(item.get("id"), str) \
                                or type(item.get("passed")) is not bool:
                            malformed.append("run contains an item without a valid id and passed result")
                            continue
                        task_id = item["id"]
                        if task_id in current:
                            malformed.append(f"duplicate result for {task_id}")
                        current[task_id] = item["passed"]

                regressions = [task_id for task_id, passed in baseline_tasks.items() if passed and
                               (task_id not in current or not current[task_id])]
                details = [f"{task_id} ({'missing' if task_id not in current else 'failed'})"
                           for task_id in regressions]
                details.extend(malformed)
                if details:
                    failures.append(("baseline", float(len(details)), 0.0,
                                     "baseline pass regressed or result missing: " + ", ".join(details)))
    return failures


def write_summary(summary: dict, failures: list) -> Path:
    lines = [f"## Research eval gate: prompt {summary['prompt_version']}",
             f"{len(summary['items'])} tasks × {summary['trials']} trials, model {summary['backend']}. "
             + ("**Passed.**" if not failures else f"**Failed: {len(failures)} rule(s).**"), "",
             "| metric | value | limit |", "|---|---|---|"]
    limits = {k: v for k, v in json.loads(THRESHOLDS.read_text(encoding="utf-8")).items() if not k.startswith("_")}
    for m, rule in limits.items():
        v = (summary["metrics"].get(m) or {}).get("mean")
        bad = any(f[0] == m for f in failures)
        lim = f"≥ {rule['min']}" if "min" in rule else f"≤ {rule['max']}"
        lines.append(f"| {m} | {'—' if v is None else f'{v:.3f}'}{' ❌' if bad else ''} | {lim} |")
    for f in failures:
        if f[0] == "baseline":
            lines.append(f"\n❌ {f[3]}")
    failed = [i for i in summary["items"] if not i["passed"]]
    if failed:
        lines.append("\nTasks that did not pass: " + ", ".join(
            f"{i['id']} ({'; '.join(v for k, v in i['comments'].items() if k in ('vital_covered', 'must_not_say', 'no_fabrication', 'citations_fetched') and not v.startswith('all cited'))})"
            for i in failed))
    RUNS.mkdir(exist_ok=True)
    path = RUNS / "gate-summary.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return path


def experiment(context: RunnerContext, prompt_version: str | None = None):
    """The entry point that langfuse/experiment-action calls."""
    version = prompt_version or os.environ.get("PROMPT_VERSION") or ACTIVE
    data = None if context.data is not None else local_items()   # no dataset_name in CI: the local task files
    result, summary, _ = run(f"gate-{version}", version, TRIALS, data=data, runner=context)
    failures = check(summary)
    path = write_summary(summary, failures)
    print(path.read_text(encoding="utf-8"))
    if failures:
        metric, value, limit, why = failures[0]
        raise RegressionError(result=result, metric=metric, value=value, threshold=limit,
                              message="; ".join(f"{m}: {w}" for m, _, _, w in failures))
    return result


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", help="the version to check (default: PROMPT_VERSION, or ACTIVE in research/prompts.py)")
    ap.add_argument("--approve", action="store_true", help="if the gate passes, save the passing tasks as the baseline")
    a = ap.parse_args()
    version = a.prompt or os.environ.get("PROMPT_VERSION") or ACTIVE
    context = RunnerContext(client=get_langfuse(), data=local_items())
    try:
        experiment(context, version)
    except RegressionError as e:
        print(f"\nGATE FAILED: {e}")
        sys.exit(1)
    print("\nGATE PASSED.")
    if a.approve:
        s = json.loads((RUNS / f"gate-{version}.json").read_text(encoding="utf-8"))
        BASELINE.write_text(json.dumps({"prompt_version": version, "approved_run": s["created"],
                                        "tasks": {i["id"]: i["passed"] for i in s["items"]}},
                                       ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"Saved baseline.json: {sum(i['passed'] for i in s['items'])} of {len(s['items'])} tasks passed in "
              f"{version}. Commit it: it is what the next PRs are compared to.")


if __name__ == "__main__":
    main()
