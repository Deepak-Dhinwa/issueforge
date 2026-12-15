"""
tests/test_dashboard_manage.py
What the dashboard can change: repositories (add, remove, their issues, the
webhook) and settings (models, effort, limits), and that the API and the
worker honour both.

Reuses test_dashboard's app fixture (in-memory SQLite, no Redis). GitHub is a
fake client, so nothing leaves the machine.
"""

from __future__ import annotations

import os

import pytest

from agent.github import GitHubError, Issue
from tests.test_dashboard import _add_run, _csrf, _login, dash  # noqa: F401  (fixture)


class FakeGitHub:
    def __init__(self, repos=None, issues=None, hook_error=None):
        self.repos = repos or {}
        self.issues = issues or {}
        self.hook_error = hook_error
        self.hooks: list[tuple] = []

    def get_repo(self, slug):
        for full, info in self.repos.items():
            if full.lower() == slug.lower():
                return {"full_name": full, **info}
        raise GitHubError("Not Found", status=404)

    def list_open_issues(self, slug, limit=50):
        return self.issues.get(slug, [])

    def ensure_issue_webhook(self, slug, url, secret):
        if self.hook_error:
            raise GitHubError(self.hook_error, status=403)
        self.hooks.append((slug, url, secret))
        return 4242


@pytest.fixture
def gh(monkeypatch):
    from app.dashboard import routes
    fake = FakeGitHub(
        repos={"Octo/Demo": {"private": False, "default_branch": "main",
                             "permissions": {"push": True, "admin": True}},
               "someone/readonly": {"private": False, "default_branch": "main",
                                    "permissions": {"push": False}}},
        issues={"Octo/Demo": [Issue(repo="Octo/Demo", number=5, title="Search crashes",
                                    body="", labels=["bug"], author="kim",
                                    html_url="https://github.com/Octo/Demo/issues/5"),
                              Issue(repo="Octo/Demo", number=7, title="Totals wrong",
                                    body="", html_url="https://github.com/Octo/Demo/issues/7")]},
    )
    monkeypatch.setattr(routes, "_github", lambda: fake)
    return fake


def _repos():
    from db.models import Repository
    from db.session import get_session
    with get_session() as db:
        return [r.slug for r in db.query(Repository).all()]


# ── repositories ─────────────────────────────────────────────────────────────

def test_add_a_repository_takes_githubs_spelling(dash, gh):
    _login(dash)
    r = dash.post("/dashboard/repos", data={"csrf": _csrf(dash),
                                           "repo": "https://github.com/octo/demo.git"})
    assert r.status_code == 303
    assert r.headers["location"] == "/dashboard/repos/Octo/Demo?ok=added"
    assert _repos() == ["Octo/Demo"]
    page = dash.get("/dashboard/repos").text
    assert "Octo/Demo" in page and "added here" in page


def test_adding_twice_keeps_one_row(dash, gh):
    _login(dash)
    for raw in ("Octo/Demo", "octo/demo"):
        dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": raw})
    assert _repos() == ["Octo/Demo"]


@pytest.mark.parametrize("raw, message", [
    ("not a repo", "owner/name"),
    ("ghost/missing", "could not find it"),
    ("someone/readonly", "cannot push"),
])
def test_bad_repositories_are_refused_with_a_reason(dash, gh, raw, message):
    _login(dash)
    r = dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": raw})
    assert r.status_code == 400 and message in r.text
    assert _repos() == []


def test_add_and_remove_need_the_csrf_token(dash, gh):
    _login(dash)
    assert dash.post("/dashboard/repos", data={"csrf": "nope", "repo": "Octo/Demo"}).status_code == 403
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    assert dash.post("/dashboard/repos/remove", data={"csrf": "nope", "repo": "Octo/Demo"}).status_code == 403
    assert _repos() == ["Octo/Demo"]


def test_remove_a_repository(dash, gh):
    _login(dash)
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    r = dash.post("/dashboard/repos/remove", data={"csrf": _csrf(dash), "repo": "octo/demo"})
    assert r.status_code == 303 and _repos() == []


def test_repository_page_lists_open_issues_with_their_last_run(dash, gh):
    _login(dash)
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    _add_run(repo="Octo/Demo", issue_number=5, status="completed")
    page = dash.get("/dashboard/repos/Octo/Demo").text
    assert "Search crashes" in page and "Totals wrong" in page
    assert "Run again" in page                       # #5 has a run
    assert page.count('name="issue" value=') == 2   # one Run button per issue


def test_run_button_starts_a_run(dash, gh):
    _login(dash)
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    r = dash.post("/dashboard/new", data={"csrf": _csrf(dash), "repo": "Octo/Demo", "issue": "5"})
    assert r.status_code == 303 and dash.enqueued[-1]["args"][:2] == ["Octo/Demo", 5]


def test_unknown_repository_page_is_a_404(dash, gh):
    _login(dash)
    r = dash.get("/dashboard/repos/nobody/nothing")
    assert r.status_code == 404 and "Add it first" in r.text


def test_webhook_needs_a_public_https_address(dash, gh, monkeypatch):
    _login(dash)
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    page = dash.get("/dashboard/repos/Octo/Demo").text
    assert "Connect webhook" not in page and "PUBLIC_URL" in page
    r = dash.post("/dashboard/repos/Octo/Demo/webhook", data={"csrf": _csrf(dash)})
    assert r.status_code == 400 and gh.hooks == []


def test_connect_webhook(dash, gh, monkeypatch):
    _login(dash)
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    monkeypatch.setenv("PUBLIC_URL", "https://forge.example.com/")
    assert "Connect webhook" in dash.get("/dashboard/repos/Octo/Demo").text
    r = dash.post("/dashboard/repos/Octo/Demo/webhook", data={"csrf": _csrf(dash)})
    assert r.status_code == 303
    assert gh.hooks == [("Octo/Demo", "https://forge.example.com/webhooks/github", "s3cret")]
    assert "webhook on" in dash.get("/dashboard/repos/Octo/Demo").text


def test_webhook_refusal_is_explained(dash, gh, monkeypatch):
    _login(dash)
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    monkeypatch.setenv("PUBLIC_URL", "https://forge.example.com")
    gh.hook_error = "Resource not accessible"
    r = dash.post("/dashboard/repos/Octo/Demo/webhook", data={"csrf": _csrf(dash)})
    assert r.status_code == 400 and "write:repo_hook" in r.text


# ── the allowlist: .env plus the dashboard ───────────────────────────────────

def test_dashboard_repositories_become_the_allowlist(dash, gh):
    _login(dash)
    # Nothing listed anywhere: any repository is allowed, as before.
    assert dash.post("/dashboard/new", data={"csrf": _csrf(dash), "repo": "x/y", "issue": "1"}).status_code == 303
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    r = dash.post("/dashboard/new", data={"csrf": _csrf(dash), "repo": "x/y", "issue": "1"})
    assert r.status_code == 403 and "dashboard" in r.text
    assert dash.post("/dashboard/new", data={"csrf": _csrf(dash), "repo": "octo/demo", "issue": "1"}).status_code == 303


def test_env_and_dashboard_lists_add_up(dash, gh, monkeypatch):
    import app.main as am
    from db import app_settings
    monkeypatch.setattr(am, "AGENT_REPO_ALLOWLIST", {"env/only"})
    _login(dash)
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    assert app_settings.allowed_repos(am.AGENT_REPO_ALLOWLIST) == {"env/only", "Octo/Demo"}
    page = dash.get("/dashboard/repos").text
    assert "from .env" in page and "env/only" in page


def test_worker_refuses_a_repository_outside_both_lists(dash, gh, monkeypatch):
    import workers.tasks as wt
    from db import app_settings
    _login(dash)
    dash.post("/dashboard/repos", data={"csrf": _csrf(dash), "repo": "Octo/Demo"})
    monkeypatch.setattr(wt, "AGENT_REPO_ALLOWLIST", set())
    assert app_settings.repo_allowed("Octo/Demo", wt.AGENT_REPO_ALLOWLIST)
    assert not app_settings.repo_allowed("evil/repo", wt.AGENT_REPO_ALLOWLIST)
    result = wt.run_issue.run("evil/repo", 1)
    assert result["status"] == "repo_not_allowed"


# ── settings ─────────────────────────────────────────────────────────────────

def _overrides():
    from db import app_settings
    return app_settings.load_overrides()


def test_settings_page_shows_where_each_value_comes_from(dash, monkeypatch):
    monkeypatch.setenv("MAX_USD", "1.0")
    monkeypatch.delenv("MAX_STEPS", raising=False)
    _login(dash)
    page = dash.get("/dashboard/settings").text
    assert "Spend per run" in page and "from .env" in page and "built-in" in page


def test_save_settings_and_clear_one(dash):
    _login(dash)
    r = dash.post("/dashboard/settings", data={
        "csrf": _csrf(dash), "CODER_MODEL": "claude-haiku-5-5", "LLM_EFFORT": "low",
        "MAX_USD": "0.50", "VERIFY_TESTS": "false"})
    assert r.status_code == 303 and r.headers["location"] == "/dashboard/settings?ok=saved"
    assert _overrides() == {"CODER_MODEL": "claude-haiku-5-5", "LLM_EFFORT": "low",
                            "MAX_USD": "0.5", "VERIFY_TESTS": "false"}
    assert "set here" in dash.get("/dashboard/settings").text
    # Submitting the form again with MAX_USD empty clears just that one.
    dash.post("/dashboard/settings", data={
        "csrf": _csrf(dash), "CODER_MODEL": "claude-haiku-5-5", "LLM_EFFORT": "low",
        "VERIFY_TESTS": "false"})
    assert "MAX_USD" not in _overrides()


@pytest.mark.parametrize("field, value", [
    ("MAX_USD", "lots"), ("MAX_USD", "0"), ("MAX_USD", "nan"), ("MAX_STEPS", "2.5"),
    ("LLM_EFFORT", "turbo"), ("CODER_PROVIDER", "openai"), ("CODER_MODEL", "bad model id!"),
    ("MAX_REVIEW_ROUNDS", "9"),
])
def test_invalid_settings_are_refused_and_nothing_is_saved(dash, field, value):
    _login(dash)
    r = dash.post("/dashboard/settings", data={"csrf": _csrf(dash), "MAX_STEPS": "10", field: value})
    assert r.status_code == 400
    assert _overrides() == {}


def test_settings_need_the_csrf_token(dash):
    _login(dash)
    assert dash.post("/dashboard/settings", data={"csrf": "x", "MAX_USD": "1"}).status_code == 403
    assert _overrides() == {}


def test_reset_clears_every_setting(dash):
    _login(dash)
    dash.post("/dashboard/settings", data={"csrf": _csrf(dash), "MAX_USD": "2", "LLM_EFFORT": "high"})
    r = dash.post("/dashboard/settings", data={"csrf": _csrf(dash), "action": "reset"})
    assert r.status_code == 303 and _overrides() == {}


def test_system_page_shows_the_saved_settings(dash, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.delenv("PLANNER_MODEL", raising=False)
    _login(dash)
    dash.post("/dashboard/settings", data={"csrf": _csrf(dash), "PLANNER_MODEL": "claude-sonnet-5-5",
                                           "MAX_USD": "0.75"})
    page = dash.get("/dashboard/system").text
    assert "claude-sonnet-5-5" in page and "$0.75" in page
    assert os.getenv("PLANNER_MODEL") is None      # the API's own environment is untouched


def test_unknown_keys_in_the_table_are_ignored():
    from db import app_settings
    from db.models import AppSetting
    from db.session import _get_engine, _get_session_factory, get_session, init_db, reset_singletons
    reset_singletons()
    _get_engine("sqlite:///:memory:")
    _get_session_factory("sqlite:///:memory:")
    init_db()
    try:
        with get_session() as db:
            db.add(AppSetting(key="GITHUB_TOKEN", value="stolen"))
            db.add(AppSetting(key="MAX_USD", value="not a number"))
            db.add(AppSetting(key="MAX_STEPS", value="12"))
        assert app_settings.load_overrides() == {"MAX_STEPS": "12"}
    finally:
        reset_singletons()


def test_apply_and_undo_overrides(monkeypatch):
    from db import app_settings
    monkeypatch.setenv("MAX_USD", "1.0")
    monkeypatch.delenv("CODER_MODEL", raising=False)
    app_settings.apply_overrides({"MAX_USD": "0.25", "CODER_MODEL": "claude-haiku-5-5",
                                  "PATH": "/evil"})
    try:
        assert os.environ["MAX_USD"] == "0.25" and os.environ["CODER_MODEL"] == "claude-haiku-5-5"
        assert os.environ.get("PATH") != "/evil"
        # A later run without the CODER_MODEL override must not keep it.
        app_settings.apply_overrides({"MAX_USD": "0.5"})
        assert os.environ["MAX_USD"] == "0.5" and "CODER_MODEL" not in os.environ
    finally:
        app_settings.undo_overrides()
    assert os.environ["MAX_USD"] == "1.0"


def test_budget_and_models_follow_applied_settings(monkeypatch):
    from agent.loop import Budget
    from agent.providers import resolve_role
    from db import app_settings
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.delenv("CODER_MODEL", raising=False)
    monkeypatch.delenv("CODER_PROVIDER", raising=False)
    with app_settings.overrides_applied({"MAX_USD": "0.33", "CODER_MODEL": "claude-haiku-5-5"}):
        assert Budget().max_usd == pytest.approx(0.33)
        assert resolve_role("coder") == ("anthropic", "claude-haiku-5-5")
    assert resolve_role("coder")[1] != "claude-haiku-5-5"


@pytest.mark.parametrize("raw, slug", [
    ("octo/demo", "octo/demo"),
    ("https://github.com/octo/demo", "octo/demo"),
    ("https://github.com/octo/demo.git", "octo/demo"),
    ("github.com/octo/demo/issues/3", "octo/demo"),
    (" octo/demo/ ", "octo/demo"),
    ("octo", None), ("", None), ("octo/de mo", None), ("../x/y", None),
])
def test_normalize_repo(raw, slug):
    from db import app_settings
    assert app_settings.normalize_repo(raw) == slug


def test_every_dashboard_setting_reaches_the_containers():
    """A setting the dashboard offers must also be passed by docker-compose,
    so that the value shown as 'from .env' is the one the containers have."""
    import pathlib
    import yaml
    from db import app_settings
    compose = yaml.safe_load((pathlib.Path(__file__).resolve().parent.parent
                              / "docker-compose.yml").read_text(encoding="utf-8"))
    env = compose["x-agent-env"]
    missing = [f.key for f in app_settings.FIELDS if f.key not in env]
    assert not missing, f"not passed by docker-compose: {missing}"
    assert "PUBLIC_URL" in env
