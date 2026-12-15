"""
tests/test_dashboard.py
The web dashboard (app/dashboard): login, every page, starting a run, and the
view logic behind the run page.

Drives the real app with FastAPI's TestClient over in-memory SQLite.
run_issue.apply_async is replaced by a recorder, so nothing reaches Redis.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

PASSWORD = "dashboard-test-password"


@pytest.fixture
def dash(monkeypatch):
    from starlette.testclient import TestClient

    import app.main as am
    import workers.tasks as wt
    from app.dashboard import auth
    from db.session import (_get_engine, _get_session_factory, init_db,
                            reset_singletons)

    reset_singletons()
    _get_engine("sqlite:///:memory:")
    _get_session_factory("sqlite:///:memory:")
    init_db()

    monkeypatch.setenv("DASHBOARD_PASSWORD", PASSWORD)
    monkeypatch.delenv("AGENT_API_TOKEN", raising=False)
    monkeypatch.setattr(am, "AGENT_REPO_ALLOWLIST", set())
    monkeypatch.setattr(am, "RUNS_RATE_LIMIT", 1000)
    monkeypatch.setattr(am, "_rate_buckets", {})
    monkeypatch.setattr(am, "USE_SANDBOX", False)
    monkeypatch.setattr(auth, "_login_hits", {})

    enqueued: list[dict] = []

    class FakeAsyncResult:
        def __init__(self, task_id):
            self.id = task_id

    def fake_apply_async(args=None, kwargs=None, task_id=None, **rest):
        enqueued.append({"args": args, "kwargs": kwargs, "task_id": task_id})
        return FakeAsyncResult(task_id)

    monkeypatch.setattr(wt.run_issue, "apply_async", fake_apply_async)
    client = TestClient(am.app, follow_redirects=False)
    client.enqueued = enqueued
    yield client
    reset_singletons()


def _login(client) -> None:
    r = client.post("/dashboard/login", data={"password": PASSWORD, "next": "/dashboard"})
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/dashboard"


def _add_run(**over):
    from db.models import Run, RunStep
    from db.session import get_session
    now = datetime.now(timezone.utc)
    fields = dict(
        id=uuid.uuid4(), repo="octo/demo", issue_number=7, issue_title="Division truncates",
        provider="gemini", model="gemini-3.5-flash", status="completed",
        branch="issueforge/issue-7", pr_number=8, pr_url="https://github.com/octo/demo/pull/8",
        steps_used=6, input_tokens=12000, output_tokens=800, cost_usd=0.042,
        started_at=now - timedelta(minutes=3), finished_at=now - timedelta(minutes=2),
        planner_output={"understanding": "Integer division", "root_cause_hypothesis": "// used",
                        "files_to_touch": ["calc.py"], "plan_steps": ["Use /"],
                        "test_strategy": "Add a test", "risk_notes": ""},
        reviewer_output={"verdict": "approve", "concerns": ["Empty input <b>"],
                         "testable_concerns": ["Empty input <b>"], "confidence": "high",
                         "summary": "Looks right.", "review_status": "reviewed"},
        test_evidence={"red": "1 failed", "green": "2 passed",
                       "verification": {"verdict": "passed", "exit_code": 0,
                                        "baseline_exit": 1, "test_count": 2},
                       "concern_audit": {"verdict": "tests_added", "tests_delta": 1,
                                         "testable_concerns": ["x"]}},
    )
    fields.update(over)
    steps = fields.pop("steps", None)
    with get_session() as s:
        run = Run(**fields)
        s.add(run)
        s.flush()
        for i, st in enumerate(steps or []):
            s.add(RunStep(run_id=run.id, n=i, **st))
    return fields["id"]


# ── login ────────────────────────────────────────────────────────────────────

def test_pages_redirect_to_login_without_a_session(dash):
    for path in ("/dashboard", "/dashboard/runs", "/dashboard/new", "/dashboard/system",
                 f"/dashboard/runs/{uuid.uuid4()}"):
        r = dash.get(path)
        assert r.status_code == 303, path
        assert r.headers["location"].startswith("/dashboard/login?next=")


def test_root_redirects_to_dashboard(dash):
    r = dash.get("/")
    assert r.status_code == 307 and r.headers["location"] == "/dashboard"


def test_wrong_password_is_refused(dash):
    r = dash.post("/dashboard/login", data={"password": "nope"})
    assert r.status_code == 401
    assert "issueforge_session" not in r.cookies
    assert dash.get("/dashboard").status_code == 303


def test_login_sets_an_httponly_cookie_and_logout_clears_it(dash):
    r = dash.post("/dashboard/login", data={"password": PASSWORD})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert dash.get("/dashboard").status_code == 200
    dash.post("/dashboard/logout")
    dash.cookies.clear()
    assert dash.get("/dashboard").status_code == 303


def test_login_does_not_redirect_off_site(dash):
    r = dash.post("/dashboard/login", data={"password": PASSWORD, "next": "https://evil.example"})
    assert r.headers["location"] == "/dashboard"
    r = dash.post("/dashboard/login", data={"password": PASSWORD, "next": "//evil.example"})
    assert r.headers["location"] == "/dashboard"


def test_login_is_rate_limited(dash):
    from app.dashboard import auth
    for _ in range(auth.LOGIN_ATTEMPTS):
        dash.post("/dashboard/login", data={"password": "nope"})
    r = dash.post("/dashboard/login", data={"password": PASSWORD})
    assert r.status_code == 429


def test_dashboard_is_disabled_without_any_password(dash, monkeypatch):
    monkeypatch.delenv("DASHBOARD_PASSWORD")
    r = dash.get("/dashboard/login")
    assert r.status_code == 503 and "turned off" in r.text
    assert dash.post("/dashboard/login", data={"password": ""}).status_code == 503


def test_agent_api_token_is_the_fallback_password(dash, monkeypatch):
    monkeypatch.delenv("DASHBOARD_PASSWORD")
    monkeypatch.setenv("AGENT_API_TOKEN", "tok-123")
    assert dash.post("/dashboard/login", data={"password": "tok-123"}).status_code == 303


def test_changing_the_password_ends_sessions(dash, monkeypatch):
    _login(dash)
    assert dash.get("/dashboard").status_code == 200
    monkeypatch.setenv("DASHBOARD_PASSWORD", "a-new-password")
    assert dash.get("/dashboard").status_code == 303


def test_session_expires():
    from app.dashboard import auth
    import os
    os.environ["DASHBOARD_PASSWORD"] = "x"
    try:
        v = auth.make_session(now=1000.0)
        assert auth.valid_session(v, now=1001.0)
        assert not auth.valid_session(v, now=1000.0 + 13 * 3600)
        tampered = v.split(".")
        tampered[0] = str(int(tampered[0]) + 99999)
        assert not auth.valid_session(".".join(tampered), now=1001.0)
    finally:
        del os.environ["DASHBOARD_PASSWORD"]


# ── pages ────────────────────────────────────────────────────────────────────

def test_empty_overview_and_runs(dash):
    _login(dash)
    r = dash.get("/dashboard")
    assert r.status_code == 200 and "No runs yet" in r.text
    r = dash.get("/dashboard/runs")
    assert r.status_code == 200 and "Nothing has run yet" in r.text


def test_overview_shows_totals_and_recent_runs(dash):
    _add_run()
    _add_run(issue_number=9, issue_title="Crash on empty list", status="provider_error",
             pr_url=None, pr_number=None, cost_usd=0.01)
    _login(dash)
    r = dash.get("/dashboard")
    assert r.status_code == 200
    assert "Division truncates" in r.text and "Crash on empty list" in r.text
    assert "$0.05" in r.text            # total spend
    assert "50% of finished runs" in r.text
    assert "AI provider error" in r.text
    assert 'data-live="false"' in r.text


def test_runs_filters(dash):
    _add_run()
    _add_run(repo="octo/other", issue_number=3, issue_title="Other repo bug", status="running",
             finished_at=None, pr_url=None, pr_number=None)
    _login(dash)
    assert "Other repo bug" not in dash.get("/dashboard/runs?repo=octo/demo").text
    r = dash.get("/dashboard/runs?status=active")
    assert "Other repo bug" in r.text and "Division truncates" not in r.text
    assert 'data-live="true"' in r.text
    assert "Division truncates" in dash.get("/dashboard/runs?q=division").text
    assert "Division truncates" in dash.get("/dashboard/runs?q=%237").text
    assert "No runs match" in dash.get("/dashboard/runs?status=failed").text


def test_run_page_shows_every_section_and_escapes_html(dash):
    rid = _add_run(steps=[
        {"agent_name": "planner", "text": '{"understanding": "x"}', "stop_reason": "end_turn"},
        {"agent_name": "coder", "text": "Reading <script>alert(1)</script>",
         "stop_reason": "tool_use", "input_tokens": 100, "output_tokens": 10,
         "tools": [{"name": "read_file", "args": {"path": "calc.py"}, "result": "def f(): ...",
                    "is_error": False},
                   {"name": "run_tests", "args": {}, "result": "boom", "is_error": True}]},
        {"agent_name": "coder", "text": "Done", "stop_reason": "end_turn"},
    ])
    _login(dash)
    r = dash.get(f"/dashboard/runs/{rid}")
    assert r.status_code == 200
    t = r.text
    assert "Integer division" in t and "calc.py" in t           # plan
    assert "read_file" in t and "run_tests" in t                 # coder timeline
    assert "Tests pass" in t and "New tests were added" in t     # verification
    assert "Approved" in t and "NEEDS TEST" in t                 # review
    assert "https://github.com/octo/demo/pull/8" in t
    assert "<script>alert(1)</script>" not in t                   # escaped
    assert "&lt;script&gt;" in t
    assert "Empty input &lt;b&gt;" in t


def test_run_partial_is_just_the_live_region(dash):
    rid = _add_run(status="running", finished_at=None, pr_url=None, pr_number=None,
                   reviewer_output=None, test_evidence=None)
    _login(dash)
    r = dash.get(f"/dashboard/runs/{rid}?partial=1")
    assert r.status_code == 200
    assert "<html" not in r.text
    assert 'data-live-region data-live="true"' in r.text
    assert r.headers["cache-control"] == "no-store"


def test_unknown_run_is_404(dash):
    _login(dash)
    assert dash.get(f"/dashboard/runs/{uuid.uuid4()}").status_code == 404
    assert dash.get("/dashboard/runs/not-a-uuid").status_code == 404


def test_system_page_never_shows_secrets(dash, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secretvalue123")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-secret-456")
    _login(dash)
    r = dash.get("/dashboard/system")
    assert r.status_code == 200
    assert "ghp_secretvalue123" not in r.text and "gem-secret-456" not in r.text
    assert PASSWORD not in r.text
    assert "Planner" in r.text or "planner" in r.text


# ── starting a run ───────────────────────────────────────────────────────────

def _csrf(client) -> str:
    import re
    page = client.get("/dashboard/new").text
    return re.search(r'name="csrf" value="([0-9a-f]+)"', page).group(1)


def test_start_a_run(dash):
    _login(dash)
    r = dash.post("/dashboard/new", data={"csrf": _csrf(dash), "repo": "octo/demo", "issue": "12"})
    assert r.status_code == 303
    assert len(dash.enqueued) == 1
    job = dash.enqueued[0]
    assert job["args"] == ["octo/demo", 12, False]
    assert r.headers["location"] == f"/dashboard/runs/{job['task_id']}"


def test_start_a_run_from_an_issue_url(dash):
    _login(dash)
    r = dash.post("/dashboard/new", data={
        "csrf": _csrf(dash), "repo": "https://github.com/octo/demo/issues/42", "issue": ""})
    assert r.status_code == 303
    assert dash.enqueued[0]["args"][:2] == ["octo/demo", 42]


def test_start_a_run_needs_the_csrf_token(dash):
    _login(dash)
    r = dash.post("/dashboard/new", data={"csrf": "bad", "repo": "octo/demo", "issue": "1"})
    assert r.status_code == 403 and not dash.enqueued


def test_start_a_run_validates_input_and_allowlist(dash, monkeypatch):
    import app.main as am
    _login(dash)
    token = _csrf(dash)
    assert dash.post("/dashboard/new", data={"csrf": token, "repo": "nope", "issue": "1"}).status_code == 400
    assert dash.post("/dashboard/new", data={"csrf": token, "repo": "a/b", "issue": "x"}).status_code == 400
    monkeypatch.setattr(am, "AGENT_REPO_ALLOWLIST", {"octo/allowed"})
    r = dash.post("/dashboard/new", data={"csrf": token, "repo": "octo/demo", "issue": "1"})
    assert r.status_code == 403 and "not in AGENT_REPO_ALLOWLIST" in r.text
    assert not dash.enqueued


def test_start_a_run_requires_login(dash):
    r = dash.post("/dashboard/new", data={"repo": "octo/demo", "issue": "1"})
    assert r.status_code == 303 and not dash.enqueued


# ── view logic ───────────────────────────────────────────────────────────────

def _stages(run, steps=()):
    from app.dashboard.data import pipeline
    return {s.key: s.state for s in pipeline(run, list(steps))}


def test_pipeline_states():
    from types import SimpleNamespace as NS
    base = dict(planner_output=None, test_evidence=None, reviewer_output=None, pr_url=None)
    st = _stages(NS(status="running", **base))
    assert st["queued"] == "done" and st["plan"] == "current" and st["ship"] == "pending"

    coding = NS(status="running", **{**base, "planner_output": {"x": 1}})
    st = _stages(coding, [NS(agent_name="coder")])
    assert st["plan"] == "done" and st["code"] == "current"

    st = _stages(NS(status="github_error", **{**base, "planner_output": {"x": 1}}))
    assert st["plan"] == "done" and st["code"] == "failed" and st["ship"] == "skipped"

    shipped = {**base, "planner_output": {"x": 1}, "test_evidence": {"red": ""},
               "reviewer_output": {"verdict": "approve"}, "pr_url": "https://x"}
    st = _stages(NS(status="completed", **shipped))
    assert st["verify"] == "skipped"          # VERIFY_TESTS off, yet it shipped
    assert st["ship"] == "done" and st["review"] == "done"

    st = _stages(NS(status="no_changes", **{**base, "planner_output": {"x": 1},
                                             "test_evidence": {"red": ""}}))
    assert st["verify"] == "skipped" and st["ship"] == "skipped"


def test_formatting_helpers():
    from app.dashboard import data
    assert data.fmt_usd(0) == "$0.00"
    assert data.fmt_usd(0.0042) == "$0.0042"
    assert data.fmt_usd(1234.5) == "$1,234.50"
    assert data.fmt_tokens(111_000) == "111.0k"
    assert data.fmt_duration(42) == "42s"
    assert data.fmt_duration(83) == "1m 23s"
    assert data.fmt_duration(3725) == "1h 02m"
    assert data.status_tone("completed") == "success"
    assert data.status_tone("running") == "active"
    assert data.status_tone("usd_budget") == "danger"
    assert data.status_tone("no_changes") == "neutral"
    assert data.status_label("provider_error") == "AI provider error"
    assert data.status_label("brand_new_status") == "Brand new status"


# ── review fixes ─────────────────────────────────────────────────────────────

def test_missing_run_page_stops_refreshing(dash):
    _login(dash)
    rid = uuid.uuid4()
    r = dash.get(f"/dashboard/runs/{rid}")
    assert r.status_code == 404
    assert 'http-equiv="refresh"' in r.text and f"tries=1" in r.text
    r = dash.get(f"/dashboard/runs/{rid}?tries=20")
    assert r.status_code == 404
    assert 'http-equiv="refresh"' not in r.text
    assert "skipped" in r.text


def test_read_api_requires_the_token(dash, monkeypatch):
    import app.main as am
    rid = _add_run()
    monkeypatch.setattr(am, "AGENT_API_TOKEN", "")
    assert dash.get("/runs").status_code == 503            # unset: closed, not open
    monkeypatch.setattr(am, "AGENT_API_TOKEN", "read-token-123")
    for path in ("/runs", f"/runs/{rid}", f"/runs/{rid}/steps"):
        assert dash.get(path).status_code == 401, path
        assert dash.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401, path
        assert dash.get(path, headers={"Authorization": "Bearer read-token-123"}).status_code == 200, path
        assert dash.get(path, headers={"X-Agent-Token": "read-token-123"}).status_code == 200, path


def test_run_page_formats_models_and_plan_steps():
    from app.dashboard import data
    assert data.fmt_models("planner=claude-sonnet-5-5,coder=claude-haiku-5-5,reviewer=claude-sonnet-5-5") == \
        "Planner claude-sonnet-5-5 · Coder claude-haiku-5-5 · Reviewer claude-sonnet-5-5"
    assert data.fmt_models("gemini-3.5-flash") == "gemini-3.5-flash"
    assert data.fmt_models(None) == ""
    assert data.strip_step_prefix("Step 1: In orders.py, fix it") == "In orders.py, fix it"
    assert data.strip_step_prefix("step 12) run tests") == "run tests"
    assert data.strip_step_prefix("Add a test") == "Add a test"
