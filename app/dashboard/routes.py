"""
app/dashboard/routes.py
The IssueForge dashboard: server-rendered pages inside the API process.

No JavaScript framework and no build step: Jinja templates, one stylesheet
and one small script that refreshes the live parts of a page by fetching it
again (`?partial=1`) while a run is active. That keeps the memory cost close
to zero on a small VM.

Pages (all behind the login in app/dashboard/auth.py):
    /dashboard                 overview: totals, activity, recent runs
    /dashboard/runs            every run, filterable
    /dashboard/runs/{id}       one run: pipeline, plan, Coder steps, tests, review
    /dashboard/repos           repositories: add, remove, see their runs
    /dashboard/repos/{o}/{n}   one repository: open issues to run, webhook
    /dashboard/new             start a run for an issue
    /dashboard/settings        models per agent, effort, limits per run
    /dashboard/system          health, models per role, limits
"""

from __future__ import annotations

import logging
import math
import os
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from app.dashboard import auth, data
from db import app_settings

log = logging.getLogger("app.dashboard")

HERE = Path(__file__).resolve().parent
NOT_FOUND_TRIES = 20          # x 3 s: how long a missing run's page keeps checking
templates = Jinja2Templates(directory=str(HERE / "templates"))
env = templates.env
env.filters.update({
    "usd": data.fmt_usd,
    "tokens": data.fmt_tokens,
    "ago": data.fmt_ago,
    "duration": data.fmt_duration,
    "status_label": data.status_label,
    "status_tone": data.status_tone,
    "models": data.fmt_models,
    "step_text": data.strip_step_prefix,
})


def _usd_setting(raw: str) -> str:
    """'1.0' -> '$1.00'; anything unparseable is shown as it is."""
    try:
        return f"${float(raw):,.2f}"
    except ValueError:
        return raw


def _asset_version() -> str:
    """Cache-buster for app.css / app.js: changes whenever either file does."""
    try:
        return str(int(max((HERE / "static" / f).stat().st_mtime for f in ("app.css", "app.js"))))
    except OSError:
        return "0"


env.globals.update({"app_name": "IssueForge", "version": "0.1.0", "asset_v": _asset_version})

router = APIRouter(prefix="/dashboard", include_in_schema=False)


# ── helpers ──────────────────────────────────────────────────────────────────

class _LoginRequired(Exception):
    pass


def require_session(request: Request) -> str:
    """Dependency: the valid session cookie, or raise _LoginRequired, which
    install() turns into a redirect to the login page."""
    value = request.cookies.get(auth.COOKIE_NAME)
    if not auth.valid_session(value):
        raise _LoginRequired()
    return value


def _login_redirect(request: Request) -> Response:
    if not auth.dashboard_password():
        return templates.TemplateResponse(request, "disabled.html", {}, status_code=503)
    nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/dashboard/login?{urlencode({'next': nxt})}", status_code=303)


def _render(request: Request, name: str, ctx: dict, session: str,
            status_code: int = 200) -> HTMLResponse:
    ctx = {"csrf": auth.csrf_token(session), "path": request.url.path, **ctx}
    resp = templates.TemplateResponse(request, name, ctx, status_code=status_code)
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def _form(request: Request) -> dict[str, str]:
    """Parse an urlencoded form body (no python-multipart needed)."""
    body = (await request.body())[:16384].decode("utf-8", "replace")
    return {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}


def _secure_cookie(request: Request) -> bool:
    flag = os.getenv("DASHBOARD_COOKIE_SECURE", "auto").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return proto == "https"


def _get_session():
    from db.session import get_session
    return get_session()


# ── login ────────────────────────────────────────────────────────────────────

@router.get("/login")
async def login_page(request: Request, next: str | None = None):
    if not auth.dashboard_password():
        return templates.TemplateResponse(request, "disabled.html", {}, status_code=503)
    if auth.valid_session(request.cookies.get(auth.COOKIE_NAME)):
        return RedirectResponse(auth.safe_next(next), status_code=303)
    return templates.TemplateResponse(request, "login.html",
                                      {"next": auth.safe_next(next), "error": None})


@router.post("/login")
async def login_submit(request: Request):
    if not auth.dashboard_password():
        return templates.TemplateResponse(request, "disabled.html", {}, status_code=503)
    form = await _form(request)
    nxt = auth.safe_next(form.get("next"))
    client = request.client.host if request.client else "unknown"
    if not auth.login_rate_ok(client):
        return templates.TemplateResponse(
            request, "login.html",
            {"next": nxt, "error": "Too many attempts. Wait a few minutes and try again."},
            status_code=429)
    if not auth.check_password(form.get("password", "")):
        log.warning("dashboard: failed login from %s", client)
        return templates.TemplateResponse(
            request, "login.html", {"next": nxt, "error": "That password is not right."},
            status_code=401)
    resp = RedirectResponse(nxt, status_code=303)
    resp.set_cookie(auth.COOKIE_NAME, auth.make_session(),
                    max_age=int(auth.session_hours() * 3600), httponly=True,
                    samesite="lax", secure=_secure_cookie(request), path="/dashboard")
    return resp


@router.post("/logout")
async def logout(request: Request):
    resp = RedirectResponse("/dashboard/login", status_code=303)
    resp.delete_cookie(auth.COOKIE_NAME, path="/dashboard")
    return resp


# ── pages ────────────────────────────────────────────────────────────────────

@router.get("")
async def overview_page(request: Request, session: str = Depends(require_session), partial: int = 0):
    with _get_session() as db:
        ov = data.overview(db)
        recent, _ = data.list_runs(db, per_page=8)
        ctx = {"ov": ov, "recent": recent, "nav": "overview",
               "live": ov.active_runs > 0, "duration_of": data.duration_s}
        name = "_overview_live.html" if partial else "overview.html"
        return _render(request, name, ctx, session)


@router.get("/runs")
async def runs_page(request: Request, session: str = Depends(require_session), status: str | None = None,
                    repo: str | None = None, q: str | None = None, page: int = 1,
                    partial: int = 0):
    per_page = 25
    with _get_session() as db:
        runs, total = data.list_runs(db, status=status or None, repo=repo or None,
                                     q=q or None, page=page, per_page=per_page)
        pages = max(1, math.ceil(total / per_page))
        filters = {k: v for k, v in (("status", status), ("repo", repo), ("q", q)) if v}
        ctx = {
            "runs": runs, "total": total, "page": page, "pages": pages,
            "status": status or "", "repo": repo or "", "q": q or "",
            "repos": data.known_repos(db), "statuses": data.ALL_STATUSES,
            "qs": lambda p: "?" + urlencode({**filters, "page": p}),
            "nav": "runs", "duration_of": data.duration_s,
            "live": any(r.status in data.ACTIVE for r in runs),
        }
        name = "_runs_table.html" if partial else "runs.html"
        return _render(request, name, ctx, session)


@router.get("/runs/{run_id}")
async def run_page(request: Request, run_id: str, session: str = Depends(require_session),
                   partial: int = 0, tries: int = 0):
    from db.models import Run, RunStep
    try:
        rid = uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Run not found")
    with _get_session() as db:
        run = db.get(Run, rid)
        if run is None:
            # A just-started run has no row until the worker picks it up, so
            # the page checks again, but only for about a minute: a run the
            # worker skipped (a duplicate of an active run) never gets one.
            tries = max(0, min(tries, NOT_FOUND_TRIES))
            return _render(request, "not_found.html",
                           {"nav": "runs", "run_id": run_id, "tries": tries,
                            "keep_trying": tries < NOT_FOUND_TRIES},
                           session, status_code=404)
        steps = db.query(RunStep).filter_by(run_id=rid).order_by(RunStep.n.asc()).all()
        views = data.step_views(steps)
        coder = [s for s in views if s.agent == "coder"]
        reviews = [s for s in views if s.agent == "reviewer" and s.data]
        ctx = {
            "run": run, "stages": data.pipeline(run, steps),
            "plan": run.planner_output or next(
                (s.data for s in views if s.agent == "planner" and s.data), None),
            "coder_steps": coder, "reviews": reviews,
            "review": run.reviewer_output or (reviews[-1].data if reviews else None),
            "verify": data.verify_view(run), "tool_counts": data.tool_counts(coder),
            "duration": data.duration_s(run), "nav": "runs",
            "live": run.status in data.ACTIVE,
        }
        name = "_run_live.html" if partial else "run.html"
        return _render(request, name, ctx, session)


@router.get("/new")
async def new_run_page(request: Request, session: str = Depends(require_session), repo: str = "", issue: str = ""):
    return _render(request, "new.html", _new_ctx(repo=repo, issue=issue), session)


def _allowlist() -> list[str]:
    from app import main as m
    return sorted(app_settings.allowed_repos(m.AGENT_REPO_ALLOWLIST), key=str.lower)


def _new_ctx(**extra) -> dict:
    from app import main as m
    return {"nav": "new", "allowlist": _allowlist(),
            "sandbox": m.USE_SANDBOX, "error": None, "repo": "", "issue": "", **extra}


@router.post("/new")
async def new_run_submit(request: Request, session: str = Depends(require_session)):
    from app import main as m
    form = await _form(request)
    if not auth.valid_csrf(session, form.get("csrf")):
        return _render(request, "new.html", _new_ctx(
            error="Your session changed. Reload the page and try again."),
            session, status_code=403)
    repo = (form.get("repo") or "").strip().strip("/")
    issue_raw = (form.get("issue") or "").strip().lstrip("#")
    # Accept a pasted issue URL: https://github.com/owner/name/issues/42
    if "github.com/" in repo and "/issues/" in repo:
        tail = repo.split("github.com/", 1)[1]
        parts = tail.split("/")
        if len(parts) >= 4:
            repo, issue_raw = f"{parts[0]}/{parts[1]}", parts[3]
    ctx = _new_ctx(repo=repo, issue=issue_raw)
    if repo.count("/") != 1 or not all(repo.split("/")):
        return _render(request, "new.html", {**ctx, "error": "Repository must look like owner/name."},
                       session, status_code=400)
    if not issue_raw.isdigit() or int(issue_raw) <= 0:
        return _render(request, "new.html", {**ctx, "error": "Issue number must be a positive number."},
                       session, status_code=400)
    issue_number = int(issue_raw)
    try:
        m._check_repo_allowed(repo)
        m._check_rate_limit("dashboard:" + (request.client.host if request.client else "unknown"))
    except HTTPException as e:
        return _render(request, "new.html", {**ctx, "error": e.detail}, session,
                       status_code=e.status_code)
    try:
        from workers.tasks import run_issue
        result = m._enqueue_run(run_issue, repo, issue_number, m.USE_SANDBOX)
    except Exception as e:
        log.warning("dashboard: could not enqueue %s#%d: %s", repo, issue_number, e)
        return _render(request, "new.html", {**ctx, "error": f"Could not queue the run: {e}"},
                       session, status_code=503)
    try:
        from db.models import WebhookEvent
        with _get_session() as db:
            db.add(WebhookEvent(delivery_id=f"dashboard-{result.id}", event_type="dashboard",
                                repo=repo, issue_number=issue_number, action_taken="enqueued"))
    except Exception as e:
        log.warning("dashboard: could not record the run request: %s", e)
    log.info("dashboard: enqueued run %s for %s#%d", result.id, repo, issue_number)
    return RedirectResponse(f"/dashboard/runs/{result.id}", status_code=303)


@router.get("/system")
async def system_page(request: Request, session: str = Depends(require_session)):
    from app import main as m
    ready = await m.readyz()
    health = ready if isinstance(ready, dict) else {"status": "not ready"}
    if not isinstance(ready, dict):
        import json
        health = json.loads(ready.body)
    overrides = app_settings.load_overrides()
    with app_settings.overrides_applied(overrides):
        roles = _resolved_roles()
        limits = [
            ("Spend per run", _usd_setting(os.getenv("MAX_USD", "5.0"))),
            ("Tokens per run", os.getenv("MAX_TOTAL_TOKENS", "500000")),
            ("Model calls per run", os.getenv("MAX_STEPS", "30")),
            ("Time per run", data.fmt_duration(float(os.getenv("MAX_WALLCLOCK_S", "1800") or 1800))),
            ("Review rounds", os.getenv("MAX_REVIEW_ROUNDS", "2")),
            ("Independent test runs", "on" if m._envflag("VERIFY_TESTS", "true") else "off"),
            ("Sandbox", "on" if m.USE_SANDBOX else "off"),
        ]
    keys = {
        "Anthropic (Claude)": bool(os.getenv("ANTHROPIC_API_KEY")),
        "Google (Gemini)": bool(os.getenv("GEMINI_API_KEY")),
        "GitHub token": bool(os.getenv("GITHUB_TOKEN")),
        "Webhook secret": bool(os.getenv("GITHUB_WEBHOOK_SECRET")),
    }
    ctx = {"nav": "system", "health": health, "roles": roles, "keys": keys,
           "limits": limits, "allowlist": _allowlist(), "overridden": bool(overrides)}
    return _render(request, "system.html", ctx, session)


def _resolved_roles() -> list[dict]:
    """(role, provider, model) as the next run would resolve them, from the
    current environment (call inside overrides_applied)."""
    roles = []
    try:
        from agent.providers import ROLES, resolve_role
        for role in ROLES:
            try:
                provider, model = resolve_role(role)
                roles.append({"role": role, "provider": provider, "model": model, "error": None})
            except Exception as e:
                roles.append({"role": role, "provider": "–", "model": "–", "error": str(e)})
    except Exception as e:
        roles.append({"role": "all", "provider": "–", "model": "–", "error": str(e)})
    return roles


# ── repositories ─────────────────────────────────────────────────────────────

_OK_MESSAGES = {
    "added": "Repository added. Its issues are listed below; run one, or open one on GitHub.",
    "removed": "Repository removed. Its past runs stay in the history.",
    "webhook": "Webhook connected. New and labelled issues now start a run on their own.",
    "saved": "Settings saved. They apply from the next run; no restart needed.",
    "reset": "All settings are back to the values from .env.",
}


def _github():
    from agent.github import GitHubClient
    return GitHubClient()


def _public_url() -> str:
    return (os.getenv("PUBLIC_URL") or "").strip().rstrip("/")


def _repos_ctx(**extra) -> dict:
    from app import main as m
    dash = {r.slug.lower(): r for r in app_settings.dashboard_repos()}
    env = {r.lower(): r for r in m.AGENT_REPO_ALLOWLIST}
    stats = {}
    try:
        with _get_session() as db:
            stats = data.repo_stats(db)
    except Exception as e:
        log.warning("dashboard: repo stats unavailable: %s", e)
    rows = []
    for key in sorted(set(dash) | set(env)):
        row = dash.get(key)
        rows.append({
            "slug": row.slug if row else env[key],
            "source": "dashboard" if row else ".env",
            "in_env": key in env,
            "private": bool(row.private) if row else None,
            "webhook": bool(row and row.webhook_id),
            "stats": stats.get(key, {"runs": 0, "prs": 0, "spend": 0.0, "last": None}),
        })
    return {"nav": "repos", "repos": rows, "error": None, "value": "",
            "token_set": bool(os.getenv("GITHUB_TOKEN")), **extra}


@router.get("/repos")
async def repos_page(request: Request, session: str = Depends(require_session), ok: str = ""):
    return _render(request, "repos.html", _repos_ctx(ok=_OK_MESSAGES.get(ok)), session)


@router.post("/repos")
async def repos_add(request: Request, session: str = Depends(require_session)):
    form = await _form(request)
    raw = (form.get("repo") or "").strip()
    if not auth.valid_csrf(session, form.get("csrf")):
        return _render(request, "repos.html", _repos_ctx(
            value=raw, error="Your session changed. Reload the page and try again."),
            session, status_code=403)
    slug = app_settings.normalize_repo(raw)
    if not slug:
        return _render(request, "repos.html", _repos_ctx(
            value=raw, error="Enter a repository as owner/name, or paste its GitHub link."),
            session, status_code=400)
    from agent.github import GitHubError
    try:
        info = await run_in_threadpool(_github().get_repo, slug)
    except GitHubError as e:
        msg = ("GitHub could not find it, or the token cannot see it. For a private "
               "repository the token needs the repo scope." if e.status == 404
               else f"GitHub did not answer: {e}")
        return _render(request, "repos.html", _repos_ctx(value=raw, error=msg), session,
                       status_code=400)
    perms = info.get("permissions") or {}
    if perms and not perms.get("push"):
        return _render(request, "repos.html", _repos_ctx(value=raw, error=(
            f"The token can read {info.get('full_name', slug)} but cannot push to it, so "
            f"the agent could not open a pull request. Use a repository you own or "
            f"collaborate on, or a fork.")), session, status_code=400)
    from db.models import Repository
    full = info.get("full_name") or slug
    try:
        with _get_session() as db:
            existing = [r for r in db.query(Repository).all() if r.slug.lower() == full.lower()]
            if existing:
                existing[0].default_branch = info.get("default_branch")
            else:
                db.add(Repository(slug=full, default_branch=info.get("default_branch"),
                                  private=1 if info.get("private") else 0))
    except Exception as e:
        log.warning("dashboard: could not add %s: %s", full, e)
        return _render(request, "repos.html", _repos_ctx(
            value=raw, error=f"Could not save it: {e}"), session, status_code=503)
    log.info("dashboard: added repository %s", full)
    owner, name = full.split("/", 1)
    return RedirectResponse(f"/dashboard/repos/{owner}/{name}?ok=added", status_code=303)


@router.post("/repos/remove")
async def repos_remove(request: Request, session: str = Depends(require_session)):
    form = await _form(request)
    if not auth.valid_csrf(session, form.get("csrf")):
        return _render(request, "repos.html", _repos_ctx(
            error="Your session changed. Reload the page and try again."), session, status_code=403)
    slug = (form.get("repo") or "").strip()
    from db.models import Repository
    try:
        with _get_session() as db:
            for r in db.query(Repository).all():
                if r.slug.lower() == slug.lower():
                    db.delete(r)
    except Exception as e:
        return _render(request, "repos.html", _repos_ctx(error=f"Could not remove it: {e}"),
                       session, status_code=503)
    log.info("dashboard: removed repository %s", slug)
    return RedirectResponse("/dashboard/repos?ok=removed", status_code=303)


def _repo_detail_ctx(slug: str, **extra) -> dict | None:
    """None when `slug` is not one of the allowed repositories."""
    allowed = {a.lower(): a for a in _allowlist()}
    if slug.lower() not in allowed:
        return None
    slug = allowed[slug.lower()]
    row = next((r for r in app_settings.dashboard_repos() if r.slug.lower() == slug.lower()), None)
    return {"nav": "repos", "slug": slug, "row": row, "issues": [], "latest": {},
            "issues_error": None, "error": None, "public_url": _public_url(),
            "secret_set": bool(os.getenv("GITHUB_WEBHOOK_SECRET")), **extra}


async def _load_issues(ctx: dict) -> None:
    from agent.github import GitHubError
    try:
        ctx["issues"] = await run_in_threadpool(_github().list_open_issues, ctx["slug"])
    except GitHubError as e:
        ctx["issues_error"] = str(e)
    try:
        with _get_session() as db:
            latest = data.latest_runs_by_issue(db, ctx["slug"])
            db.expunge_all()
            ctx["latest"] = latest
    except Exception as e:
        log.warning("dashboard: runs for %s unavailable: %s", ctx["slug"], e)


@router.get("/repos/{owner}/{name}")
async def repo_page(request: Request, owner: str, name: str,
                    session: str = Depends(require_session), ok: str = ""):
    ctx = _repo_detail_ctx(f"{owner}/{name}", ok=_OK_MESSAGES.get(ok))
    if ctx is None:
        return _render(request, "repos.html", _repos_ctx(
            error=f"{owner}/{name} is not one of your repositories. Add it first."),
            session, status_code=404)
    await _load_issues(ctx)
    return _render(request, "repo.html", ctx, session)


@router.post("/repos/{owner}/{name}/webhook")
async def repo_webhook(request: Request, owner: str, name: str,
                       session: str = Depends(require_session)):
    form = await _form(request)
    ctx = _repo_detail_ctx(f"{owner}/{name}")
    if ctx is None:
        raise HTTPException(status_code=404)
    error = None
    secret = (os.getenv("GITHUB_WEBHOOK_SECRET") or "").strip()
    if not auth.valid_csrf(session, form.get("csrf")):
        error = "Your session changed. Reload the page and try again."
    elif not ctx["public_url"].startswith("https://"):
        error = "Set PUBLIC_URL in .env to this app's public https address first."
    elif not secret:
        error = "Set GITHUB_WEBHOOK_SECRET in .env first."
    else:
        from agent.github import GitHubError
        try:
            hook_id = await run_in_threadpool(
                _github().ensure_issue_webhook, ctx["slug"],
                ctx["public_url"] + "/webhooks/github", secret)
        except GitHubError as e:
            error = (f"GitHub refused: {e}. The token needs admin rights on the repository "
                     f"(the write:repo_hook scope).")
        else:
            from db.models import Repository
            try:
                with _get_session() as db:
                    for r in db.query(Repository).all():
                        if r.slug.lower() == ctx["slug"].lower():
                            r.webhook_id = hook_id
            except Exception as e:
                log.warning("dashboard: could not record webhook for %s: %s", ctx["slug"], e)
            return RedirectResponse(f"/dashboard/repos/{owner}/{name}?ok=webhook", status_code=303)
    ctx["error"] = error
    await _load_issues(ctx)
    return _render(request, "repo.html", ctx, session, status_code=400)


# ── settings ─────────────────────────────────────────────────────────────────

def _settings_ctx(submitted: dict[str, str] | None = None, errors: list[str] | None = None,
                  **extra) -> dict:
    overrides = app_settings.load_overrides()
    with app_settings.overrides_applied(overrides):
        roles = {r["role"]: r for r in _resolved_roles()}
    fields = []
    for f in app_settings.FIELDS:
        value, source = app_settings.effective(f.key, overrides)
        role = f.key.split("_", 1)[0].lower()
        if role in roles and f.key.endswith(("_PROVIDER", "_MODEL")) and source == "default":
            # Roles inherit LLM_PROVIDER and that provider's default model.
            value = roles[role]["provider" if f.key.endswith("_PROVIDER") else "model"]
            source = "inherited"
        fields.append({
            "f": f, "now": value, "source": source,
            "value": (submitted or {}).get(f.key, overrides.get(f.key, "")),
            "overridden": f.key in overrides,
        })
    return {"nav": "settings", "fields": fields, "errors": errors or [],
            "any_override": bool(overrides), **extra}


@router.get("/settings")
async def settings_page(request: Request, session: str = Depends(require_session), ok: str = ""):
    return _render(request, "settings.html", _settings_ctx(ok=_OK_MESSAGES.get(ok)), session)


@router.post("/settings")
async def settings_submit(request: Request, session: str = Depends(require_session)):
    form = await _form(request)
    if not auth.valid_csrf(session, form.get("csrf")):
        return _render(request, "settings.html", _settings_ctx(
            errors=["Your session changed. Reload the page and try again."]),
            session, status_code=403)
    if form.get("action") == "reset":
        values: dict[str, str | None] = {f.key: None for f in app_settings.FIELDS}
        ok = "reset"
    else:
        values, errors = {}, []
        for f in app_settings.FIELDS:
            value, err = app_settings.validate(f, form.get(f.key))
            if err:
                errors.append(err)
            values[f.key] = value
        if errors:
            submitted = {f.key: form.get(f.key, "") for f in app_settings.FIELDS}
            return _render(request, "settings.html", _settings_ctx(submitted, errors),
                           session, status_code=400)
        ok = "saved"
    try:
        app_settings.save_overrides(values)
    except Exception as e:
        log.warning("dashboard: could not save settings: %s", e)
        return _render(request, "settings.html", _settings_ctx(
            errors=[f"Could not save: {e}"]), session, status_code=503)
    log.info("dashboard: settings %s", ok)
    return RedirectResponse(f"/dashboard/settings?ok={ok}", status_code=303)


def install(app: FastAPI) -> None:
    """Mount the dashboard, its static files and the login redirect on `app`."""
    from fastapi.staticfiles import StaticFiles

    app.include_router(router)
    app.mount("/dashboard/static", StaticFiles(directory=str(HERE / "static")),
              name="dashboard-static")

    @app.exception_handler(_LoginRequired)
    async def _to_login(request: Request, exc: _LoginRequired):
        return _login_redirect(request)

    @app.get("/", include_in_schema=False)
    async def _root():
        return RedirectResponse("/dashboard", status_code=307)
