"""
app/dashboard/data.py
Read-side helpers for the dashboard: queries plus small view models.

Everything here is a plain function over a SQLAlchemy session, so the pages
stay thin and the logic is testable against SQLite.
"""

from __future__ import annotations

import re

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func

from db.models import Run, RunStep

# ── statuses ─────────────────────────────────────────────────────────────────

ACTIVE = {"queued", "running"}
SUCCESS = {"completed"}
NEUTRAL = {"no_changes", "stale", "skipped_duplicate", "repo_not_allowed",
           "sandbox_required"}
# Everything else (error, provider_error, github_error, budgets, ...) is a failure.

STATUS_LABELS = {
    "queued": "Queued",
    "running": "Running",
    "completed": "PR opened",
    "no_changes": "No changes",
    "refused": "Refused",
    "max_steps": "Step limit",
    "token_budget": "Token limit",
    "usd_budget": "Spend limit",
    "max_tokens": "Output limit",
    "error": "Error",
    "provider_error": "AI provider error",
    "github_error": "GitHub error",
    "sandbox_error": "Sandbox error",
    "sandbox_required": "Sandbox required",
    "repo_not_allowed": "Repo not allowed",
    "stale": "Stale",
    "index_error": "Index error",
}

ALL_STATUSES = list(STATUS_LABELS)


def status_tone(status: str | None) -> str:
    s = (status or "").lower()
    if s in ACTIVE:
        return "active"
    if s in SUCCESS:
        return "success"
    if s in NEUTRAL:
        return "neutral"
    return "danger"


def status_label(status: str | None) -> str:
    s = (status or "").lower()
    return STATUS_LABELS.get(s, s.replace("_", " ").capitalize() or "Unknown")


# ── formatting ───────────────────────────────────────────────────────────────

def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def duration_s(run: Run, now: datetime | None = None) -> float | None:
    start = _aware(run.started_at)
    if start is None:
        return None
    end = _aware(run.finished_at) or (now or datetime.now(timezone.utc))
    return max(0.0, (end - start).total_seconds())


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "–"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def fmt_ago(dt: datetime | None, now: datetime | None = None) -> str:
    dt = _aware(dt)
    if dt is None:
        return "–"
    secs = ((now or datetime.now(timezone.utc)) - dt).total_seconds()
    if secs < 45:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60) or 1}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    days = int(secs // 86400)
    return f"{days}d ago" if days < 30 else dt.strftime("%d %b %Y")


def fmt_models(model: str | None) -> str:
    """'planner=claude-sonnet-5-5,coder=claude-haiku-5-5' -> 'Planner claude-sonnet-5-5 · Coder ...'.

    A run started with one model for every role stores just that id.
    """
    if not model:
        return ""
    parts = [p.strip() for p in model.split(",") if p.strip()]
    if not all("=" in p for p in parts):
        return model
    return " · ".join(f"{k.strip().capitalize()} {v.strip()}" for k, v in (p.split("=", 1) for p in parts))


_STEP_PREFIX = re.compile(r"^\s*step\s*\d+\s*[:.)-]\s*", re.I)


def strip_step_prefix(text: str) -> str:
    """'Step 2: Do X' -> 'Do X' (the list numbers the steps itself)."""
    return _STEP_PREFIX.sub("", text or "", count=1)


def fmt_usd(v: float | None) -> str:
    v = v or 0.0
    if v == 0:
        return "$0.00"
    if v < 0.01:
        return f"${v:.4f}"
    return f"${v:,.2f}"


def fmt_tokens(n: int | None) -> str:
    n = n or 0
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


# ── overview ─────────────────────────────────────────────────────────────────

@dataclass
class DayBar:
    day: str          # "Mon 14"
    iso: str          # "2026-12-14"
    runs: int = 0
    prs: int = 0
    cost: float = 0.0


@dataclass
class Overview:
    total_runs: int = 0
    active_runs: int = 0
    prs_opened: int = 0
    finished_runs: int = 0
    success_rate: float | None = None
    total_cost: float = 0.0
    cost_per_pr: float | None = None
    total_tokens: int = 0
    median_duration_s: float | None = None
    status_counts: list[tuple[str, int]] = field(default_factory=list)
    days: list[DayBar] = field(default_factory=list)
    max_day_runs: int = 0
    repos: list[tuple[str, int]] = field(default_factory=list)


def overview(session, days: int = 14, now: datetime | None = None) -> Overview:
    now = now or datetime.now(timezone.utc)
    o = Overview()

    o.total_runs = session.query(func.count(Run.id)).scalar() or 0
    o.active_runs = (session.query(func.count(Run.id))
                     .filter(Run.status.in_(ACTIVE)).scalar() or 0)
    o.prs_opened = (session.query(func.count(Run.id))
                    .filter(Run.pr_url.isnot(None)).scalar() or 0)
    o.total_cost = float(session.query(func.coalesce(func.sum(Run.cost_usd), 0.0)).scalar() or 0)
    o.total_tokens = int(session.query(
        func.coalesce(func.sum(Run.input_tokens + Run.output_tokens), 0)).scalar() or 0)

    counts = (session.query(Run.status, func.count(Run.id))
              .group_by(Run.status).all())
    o.status_counts = sorted(((s or "unknown", c) for s, c in counts),
                             key=lambda x: -x[1])
    finished = sum(c for s, c in o.status_counts if s not in ACTIVE)
    o.finished_runs = finished
    succeeded = sum(c for s, c in o.status_counts if s in SUCCESS)
    if finished:
        o.success_rate = succeeded / finished
    if o.prs_opened:
        o.cost_per_pr = o.total_cost / o.prs_opened

    # Median duration over the most recent finished runs.
    recent = (session.query(Run.started_at, Run.finished_at)
              .filter(Run.finished_at.isnot(None))
              .order_by(Run.started_at.desc()).limit(200).all())
    durs = sorted(((_aware(f) - _aware(s)).total_seconds() for s, f in recent if s and f))
    if durs:
        mid = len(durs) // 2
        o.median_duration_s = durs[mid] if len(durs) % 2 else (durs[mid - 1] + durs[mid]) / 2

    # Daily activity for the last `days` days (UTC).
    start_day = (now - timedelta(days=days - 1)).date()
    bars = {}
    for i in range(days):
        d = start_day + timedelta(days=i)
        bars[d] = DayBar(day=d.strftime("%a %d"), iso=d.isoformat())
    since = datetime.combine(start_day, datetime.min.time(), tzinfo=timezone.utc)
    rows = (session.query(Run.started_at, Run.pr_url, Run.cost_usd)
            .filter(Run.started_at >= since).all())
    for started, pr_url, cost in rows:
        d = _aware(started).date()
        if d in bars:
            bars[d].runs += 1
            bars[d].prs += 1 if pr_url else 0
            bars[d].cost += cost or 0.0
    o.days = list(bars.values())
    o.max_day_runs = max((b.runs for b in o.days), default=0)

    o.repos = [(r, c) for r, c in (session.query(Run.repo, func.count(Run.id))
                                   .group_by(Run.repo)
                                   .order_by(func.count(Run.id).desc())
                                   .limit(6).all())]
    return o


# ── run list ─────────────────────────────────────────────────────────────────

def list_runs(session, status: str | None = None, repo: str | None = None,
              q: str | None = None, page: int = 1, per_page: int = 25):
    """(runs, total) for one page, newest first."""
    query = session.query(Run)
    if status == "active":
        query = query.filter(Run.status.in_(ACTIVE))
    elif status == "failed":
        query = query.filter(~Run.status.in_(ACTIVE | SUCCESS | NEUTRAL))
    elif status:
        query = query.filter(Run.status == status)
    if repo:
        query = query.filter(Run.repo == repo)
    if q:
        like = f"%{q.strip()}%"
        filters = [Run.repo.ilike(like), Run.issue_title.ilike(like)]
        if q.strip().lstrip("#").isdigit():
            filters.append(Run.issue_number == int(q.strip().lstrip("#")))
        from sqlalchemy import or_
        query = query.filter(or_(*filters))
    total = query.count()
    page = max(1, page)
    runs = (query.order_by(Run.started_at.desc(), Run.id.desc())
            .offset((page - 1) * per_page).limit(per_page).all())
    return runs, total


def known_repos(session) -> list[str]:
    return [r for (r,) in session.query(Run.repo).distinct().order_by(Run.repo).all()]


def repo_stats(session) -> dict[str, dict]:
    """Per repository (lower-cased slug): run count, PRs opened, spend, and
    the newest run."""
    from sqlalchemy import func
    out: dict[str, dict] = {}
    rows = (session.query(Run.repo, func.count(Run.id), func.coalesce(func.sum(Run.cost_usd), 0.0),
                          func.max(Run.started_at))
            .group_by(Run.repo).all())
    for repo, n, spend, last in rows:
        d = out.setdefault(repo.lower(), {"runs": 0, "prs": 0, "spend": 0.0, "last": None})
        d["runs"] += n
        d["spend"] += float(spend or 0)
        if last and (d["last"] is None or _aware(last) > _aware(d["last"])):
            d["last"] = last
    for (repo,) in session.query(Run.repo).filter(Run.pr_url.isnot(None)).all():
        out.setdefault(repo.lower(), {"runs": 0, "prs": 0, "spend": 0.0, "last": None})["prs"] += 1
    return out


def latest_runs_by_issue(session, repo: str) -> dict[int, Run]:
    """The newest run for each issue of `repo` (any spelling of its case)."""
    from sqlalchemy import func
    latest: dict[int, Run] = {}
    for run in (session.query(Run).filter(func.lower(Run.repo) == repo.lower())
                .order_by(Run.started_at.asc()).all()):
        latest[run.issue_number] = run
    return latest


# ── run detail ───────────────────────────────────────────────────────────────

STAGES = [
    ("queued", "Queued"),
    ("plan", "Plan"),
    ("code", "Code"),
    ("verify", "Verify"),
    ("review", "Review"),
    ("ship", "Pull request"),
]


@dataclass
class Stage:
    key: str
    label: str
    state: str   # done | current | failed | skipped | pending


def pipeline(run: Run, steps: list[RunStep]) -> list[Stage]:
    """Where the run is in Queued → Plan → Code → Verify → Review → PR."""
    agents = {s.agent_name for s in steps}
    evidence = run.test_evidence or {}
    done = {
        "queued": run.status != "queued",
        "plan": bool(run.planner_output) or "planner" in agents,
        # While the run is active, Coder steps alone do not mean it finished:
        # its test evidence is written when it does.
        "code": bool(evidence) or ("coder" in agents and run.status not in ACTIVE),
        "verify": bool(evidence.get("verification")),
        "review": bool(run.reviewer_output) or "reviewer" in agents,
        "ship": bool(run.pr_url),
    }
    active = run.status in ACTIVE
    failed = status_tone(run.status) == "danger"
    keys = [k for k, _ in STAGES]
    last_done = max((i for i, k in enumerate(keys) if done[k]), default=-1)
    out: list[Stage] = []
    for i, (key, label) in enumerate(STAGES):
        if done[key]:
            state = "done"
        elif i < last_done:
            state = "skipped"          # e.g. VERIFY_TESTS off, yet it shipped
        elif i == last_done + 1:
            state = "current" if active else ("failed" if failed else "skipped")
        else:
            state = "pending" if active else "skipped"
        out.append(Stage(key, label, state))
    return out


@dataclass
class StepView:
    n: int
    agent: str
    stop_reason: str | None
    text: str
    data: dict | None
    tools: list[dict]
    input_tokens: int
    output_tokens: int
    created_at: datetime | None


def step_views(steps: list[RunStep]) -> list[StepView]:
    out = []
    for s in steps:
        data = None
        text = s.text or ""
        if s.agent_name in ("planner", "reviewer") and text.startswith("{"):
            try:
                data = json.loads(text)
            except ValueError:
                data = None
        out.append(StepView(
            n=s.n, agent=s.agent_name or "coder", stop_reason=s.stop_reason,
            text=text, data=data, tools=list(s.tools or []),
            input_tokens=s.input_tokens or 0, output_tokens=s.output_tokens or 0,
            created_at=s.created_at,
        ))
    return out


VERIFY_LABELS = {
    "passed": ("Tests pass", "success"),
    "no_tests": ("No tests collected", "neutral"),
    "failed_regression": ("Regression: tests were green before", "danger"),
    "failed_preexisting": ("Failing, but already failing before", "warn"),
    "failed": ("Tests failing", "danger"),
    "error": ("Test run could not execute", "danger"),
}

AUDIT_LABELS = {
    "not_applicable": ("No testable concerns raised", "neutral"),
    "unknown": ("Test counts unavailable", "neutral"),
    "tests_added": ("New tests were added for the concerns", "success"),
    "no_tests_added": ("Testable concerns raised, but no tests added", "warn"),
}


def verify_view(run: Run) -> dict | None:
    ev = run.test_evidence or {}
    v = ev.get("verification")
    if not v:
        return None
    label, tone = VERIFY_LABELS.get(v.get("verdict"), (v.get("verdict") or "Unknown", "neutral"))
    audit = ev.get("concern_audit")
    audit_view = None
    if audit:
        alabel, atone = AUDIT_LABELS.get(audit.get("verdict"), (audit.get("verdict"), "neutral"))
        audit_view = {**audit, "label": alabel, "tone": atone}
    return {**v, "label": label, "tone": tone, "audit": audit_view,
            "red": ev.get("red") or "", "green": ev.get("green") or ""}


def tool_counts(steps: list[StepView]) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for s in steps:
        for t in s.tools:
            name = t.get("name") or "?"
            counts[name] = counts.get(name, 0) + 1
    return sorted(counts.items(), key=lambda x: -x[1])
