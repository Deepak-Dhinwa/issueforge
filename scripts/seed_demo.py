"""
scripts/seed_demo.py
Fill the database with made-up runs, to look at the dashboard before any real
run exists. Every demo run belongs to a repository under "demo/", so they are
easy to tell apart and to remove.

Under docker compose (the api image has no scripts/ folder, so pipe it in):
    docker exec -i issueforge-api python - < scripts/seed_demo.py
    docker exec -i issueforge-api python - --clear < scripts/seed_demo.py

Locally, with DATABASE_URL set:
    python scripts/seed_demo.py [--clear]

One demo run is left "running" on purpose, to show the live view. It never
finishes, so the overview keeps refreshing until you --clear the demo runs.
"""

from __future__ import annotations

import json
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, "/app")
sys.path.insert(0, ".")

from db.models import Run, RunStep  # noqa: E402
from db.session import get_session  # noqa: E402

REPOS = ["demo/expression-parser", "demo/invoice-service", "demo/cli-toolkit"]
ISSUES = [
    ("2^3^2 returns 64 instead of 512", "parser.py", "The power operator is parsed left-associative."),
    ("Pagination skips the last item", "pagination.py", "Off-by-one in the page slice end index."),
    ("Crash on empty CSV upload", "importer.py", "max() is called on an empty sequence."),
    ("Stale cache after settings change", "cache.py", "Cache key ignores the settings version."),
    ("Wrong exception type for bad dates", "dates.py", "ValueError is raised where the API promises InvalidDate."),
    ("Add --json output flag", "cli.py", "Feature request: no machine-readable output mode exists."),
    ("Tax rounded per line instead of per invoice", "invoice.py", "Rounding happens before summing."),
    ("Labels with spaces are split in two", "labels.py", "Naive str.split() on the label list."),
]
FAILS = ["provider_error", "usd_budget", "github_error", "max_steps"]


def clear() -> int:
    with get_session() as s:
        runs = s.query(Run).filter(Run.repo.like("demo/%")).all()
        for r in runs:
            s.delete(r)
        return len(runs)


def seed(n: int = 26) -> int:
    rnd = random.Random(7)
    now = datetime.now(timezone.utc)
    made = 0
    with get_session() as s:
        for i in range(n):
            repo = rnd.choice(REPOS)
            title, file, cause = rnd.choice(ISSUES)
            num = rnd.randint(3, 120)
            started = now - timedelta(days=rnd.randint(0, 13), hours=rnd.randint(0, 20),
                                      minutes=rnd.randint(0, 59))
            roll = rnd.random()
            status = ("running" if i == 0 else "completed" if roll < 0.68 else
                      "no_changes" if roll < 0.76 else rnd.choice(FAILS))
            if status == "running":
                started = now - timedelta(seconds=40)
            dur = rnd.randint(24, 110)
            calls = rnd.randint(8, 26)
            tin, tout = calls * rnd.randint(4000, 9000), calls * rnd.randint(200, 600)
            cost = round(tin * 0.3e-6 + tout * 2.5e-6, 4)
            pr = rnd.randint(10, 200) if status == "completed" else None
            two_rounds = status == "completed" and rnd.random() < 0.2
            run = Run(
                id=uuid.uuid4(), repo=repo, issue_number=num, issue_title=title,
                provider="gemini", model="gemini-3.5-flash", status=status,
                branch=f"issueforge/issue-{num}", pr_number=pr,
                pr_url=f"https://github.com/{repo}/pull/{pr}" if pr else None,
                steps_used=calls, input_tokens=tin, output_tokens=tout, cost_usd=cost,
                started_at=started,
                finished_at=None if status == "running" else started + timedelta(seconds=dur),
                error_detail={"provider_error": "Gemini returned 503 twice; the fallback model failed too.",
                              "usd_budget": "Run stopped at the $5.00 spend cap.",
                              "github_error": "Push rejected: the token lacks contents:write.",
                              "max_steps": "Used all 30 model calls before finishing.",
                              "no_changes": "The Coder finished without changing any file."}.get(status),
                planner_output={
                    "understanding": f"The reporter says: {title.lower()}.",
                    "root_cause_hypothesis": cause,
                    "files_to_touch": [file, f"tests/test_{file}"],
                    "plan_steps": [f"Reproduce the bug with a failing test in tests/test_{file}",
                                   f"Fix the logic in {file}", "Run the whole suite"],
                    "test_strategy": "A regression test that fails before the fix and passes after.",
                    "risk_notes": "Other callers may rely on the old behaviour.",
                },
            )
            if status in ("completed", "no_changes", "max_steps"):
                run.test_evidence = {
                    "red": "FAILED tests/test_x.py::test_regression - AssertionError\n1 failed, 11 passed",
                    "green": "12 passed in 0.41s",
                    "verification": {"verdict": "passed" if status == "completed" else "failed_preexisting",
                                     "exit_code": 0 if status == "completed" else 1,
                                     "baseline_exit": 1, "test_count": 12},
                    "concern_audit": {"verdict": "tests_added" if two_rounds else "not_applicable",
                                      "tests_before": 12, "tests_after": 13 if two_rounds else 12,
                                      "tests_delta": 1 if two_rounds else 0,
                                      "testable_concerns": ["Empty input is not handled"] if two_rounds else []},
                }
            if status == "completed":
                run.reviewer_output = {
                    "verdict": "approve", "confidence": rnd.choice(["high", "medium"]),
                    "concerns": ["Empty input is not handled"] if two_rounds else [],
                    "testable_concerns": ["Empty input is not handled"] if two_rounds else [],
                    "summary": "The fix addresses the root cause and the new test covers it.",
                    "review_status": "reviewed",
                }
            s.add(run)
            s.flush()
            s.add(RunStep(run_id=run.id, n=0, agent_name="planner", stop_reason="end_turn",
                          text=json.dumps(run.planner_output), input_tokens=3000, output_tokens=400))
            n = 1
            coder_steps = [
                ("I'll search for where the behaviour lives.", [("search_code", {"query": title}, f"{file}:42  def evaluate(...)")]),
                ("Reading the file.", [("read_file", {"path": file}, f"# {file}\n...\ndef evaluate(tokens):\n    ...")]),
                ("Writing a failing test first.", [("edit_file", {"path": f"tests/test_{file}", "old": "", "new": "def test_regression(): ..."}, "ok")]),
                ("Running the tests to see it fail.", [("run_tests", {}, "1 failed, 11 passed")]),
                ("Applying the fix.", [("edit_file", {"path": file, "old": "...", "new": "..."}, "ok")]),
                ("Running the tests again.", [("run_tests", {}, "12 passed in 0.41s")]),
                ("The fix is done: the regression test passes and nothing else broke.", []),
            ]
            if status == "running":
                coder_steps = coder_steps[:3]
            for text, tools in coder_steps:
                s.add(RunStep(run_id=run.id, n=n, agent_name="coder",
                              stop_reason="tool_use" if tools else "end_turn", text=text,
                              input_tokens=rnd.randint(4000, 9000), output_tokens=rnd.randint(100, 500),
                              tools=[{"name": t, "args": a, "result": r, "is_error": False}
                                     for t, a, r in tools]))
                n += 1
            if run.reviewer_output:
                s.add(RunStep(run_id=run.id, n=n, agent_name="reviewer", stop_reason="end_turn",
                              text=json.dumps(run.reviewer_output),
                              input_tokens=5000, output_tokens=300))
            made += 1
    return made


if __name__ == "__main__":
    if "--clear" in sys.argv:
        print(f"removed {clear()} demo runs")
    else:
        clear()
        print(f"added {seed()} demo runs")
