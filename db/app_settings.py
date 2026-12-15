"""
db/app_settings.py
What the dashboard can change without editing .env: repositories, the models
each agent uses, effort and the per-run limits.

How a setting is resolved, highest first:
    1. a row in app_settings (saved from the dashboard's Settings page)
    2. the environment (.env, passed in by docker-compose)
    3. the built-in default in the code that reads it

The agent code keeps reading os.environ, as it always has. The worker applies
the saved settings to its environment at the start of each run
(`apply_overrides`), so a change takes effect on the next run, with no
restart. Only the keys in FIELDS are ever applied: a row with any other key is
ignored, so the table cannot be used to set arbitrary environment variables.

Repositories: the agent may work on a repository listed in
AGENT_REPO_ALLOWLIST or added from the dashboard (the repositories table).
With neither, any repository is allowed, as before this module existed.
"""

from __future__ import annotations

import logging
import math
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterable, Iterator

log = logging.getLogger("db.app_settings")

PROVIDERS = ("anthropic", "gemini")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str                      # choice | model | float | int | flag
    group: str                     # models | limits
    help: str = ""
    choices: tuple = ()
    lo: float | None = None
    hi: float | None = None
    default: str = ""              # what applies when neither .env nor the dashboard set it
    suggestions: tuple = field(default_factory=tuple)


_CLAUDE = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-sonnet-5")
_GEMINI = ("gemini-3.5-flash", "gemini-2.5-flash")

FIELDS: tuple[Field, ...] = (
    Field("LLM_PROVIDER", "Default provider", "choice", "models",
          "Used by any agent that does not name its own.", PROVIDERS, default="anthropic"),
    Field("PLANNER_PROVIDER", "Planner provider", "choice", "models", choices=PROVIDERS),
    Field("PLANNER_MODEL", "Planner model", "model", "models",
          "Reads the issue and the code, writes the plan.", suggestions=_CLAUDE + _GEMINI),
    Field("CODER_PROVIDER", "Coder provider", "choice", "models", choices=PROVIDERS),
    Field("CODER_MODEL", "Coder model", "model", "models",
          "Makes the change and runs the tests. Uses the most tokens.",
          suggestions=_CLAUDE + _GEMINI),
    Field("REVIEWER_PROVIDER", "Reviewer provider", "choice", "models", choices=PROVIDERS),
    Field("REVIEWER_MODEL", "Reviewer model", "model", "models",
          "Checks the change in a fresh context.", suggestions=_CLAUDE + _GEMINI),
    Field("LLM_FALLBACK_MODEL", "Fallback model", "model", "models",
          "Tried once when the chosen model is overloaded.", suggestions=_CLAUDE + _GEMINI),
    Field("LLM_EFFORT", "Effort (Claude)", "choice", "models",
          "How much Claude thinks before answering. Higher is slower and costs more.",
          EFFORTS, default="high"),
    Field("MAX_USD", "Spend per run (USD)", "float", "limits",
          "The run stops when it has spent this much.", lo=0.01, hi=100, default="5.0"),
    Field("MAX_TOTAL_TOKENS", "Tokens per run", "int", "limits",
          lo=1_000, hi=20_000_000, default="500000"),
    Field("MAX_STEPS", "Model calls per run", "int", "limits", lo=1, hi=500, default="30"),
    Field("MAX_REVIEW_ROUNDS", "Review rounds", "int", "limits",
          "How many times the Reviewer may send the change back.", lo=1, hi=5, default="2"),
    Field("VERIFY_TESTS", "Independent test runs", "flag", "limits",
          "IssueForge reruns the tests itself instead of trusting the Coder's report.",
          default="true"),
)
FIELDS_BY_KEY = {f.key: f for f in FIELDS}


# ── validation ───────────────────────────────────────────────────────────────

def validate(f: Field, raw: str | None) -> tuple[str | None, str | None]:
    """(value, error). A blank value is (None, None): clear the override."""
    raw = (raw or "").strip()
    if not raw:
        return None, None
    if f.kind == "choice":
        return (raw, None) if raw in f.choices else (None, f"{f.label}: pick one of the options.")
    if f.kind == "model":
        return (raw, None) if _MODEL_RE.match(raw) else (None, f"{f.label}: that is not a model id.")
    if f.kind == "flag":
        low = raw.lower()
        if low in ("true", "on", "1", "yes"):
            return "true", None
        if low in ("false", "off", "0", "no"):
            return "false", None
        return None, f"{f.label}: choose on or off."
    try:
        num = float(raw) if f.kind == "float" else int(raw)
    except ValueError:
        return None, f"{f.label}: enter a number."
    if isinstance(num, float) and not math.isfinite(num):
        return None, f"{f.label}: enter a number."
    if (f.lo is not None and num < f.lo) or (f.hi is not None and num > f.hi):
        return None, f"{f.label}: must be between {_num(f.lo)} and {_num(f.hi)}."
    return (f"{num:g}" if f.kind == "float" else str(num)), None


def _num(x: float | None) -> str:
    return "" if x is None else f"{x:,.2f}".rstrip("0").rstrip(".")


def normalize_repo(raw: str) -> str | None:
    """'owner/name', 'https://github.com/owner/name(.git)(/...)' -> 'owner/name'."""
    s = (raw or "").strip()
    if "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    s = s.strip("/")
    parts = s.split("/")
    if len(parts) < 2:
        return None
    slug = f"{parts[0]}/{parts[1].removesuffix('.git')}"
    return slug if _REPO_RE.match(slug) else None


# ── reading and writing ──────────────────────────────────────────────────────

def _current(key: str) -> str | None:
    """The environment's value for one of FIELDS' keys. Every one of them is
    also read, by its literal name, by the code that uses it, and docker-compose
    passes each to the containers (tests/test_compose_env.py checks those reads;
    tests/test_dashboard_manage.py checks that FIELDS stays inside them)."""
    return os.environ[key] if key in os.environ else None


def _session():
    from db.session import get_session
    return get_session()


def load_overrides() -> dict[str, str]:
    """The dashboard's saved settings, known keys only. {} if the database is
    unreachable or not migrated yet: .env then applies, as it always did."""
    try:
        from db.models import AppSetting
        with _session() as db:
            rows = db.query(AppSetting).all()
            out = {}
            for r in rows:
                f = FIELDS_BY_KEY.get(r.key)
                if f is None:
                    continue
                value, err = validate(f, r.value)
                if value is not None and err is None:
                    out[r.key] = value
            return out
    except Exception as e:
        log.debug("settings unavailable, using .env: %s", e)
        return {}


def save_overrides(values: dict[str, str | None]) -> None:
    """Write validated values: a str sets the override, None removes it."""
    from db.models import AppSetting
    with _session() as db:
        for key, value in values.items():
            if key not in FIELDS_BY_KEY:
                raise KeyError(key)
            row = db.get(AppSetting, key)
            if value is None:
                if row is not None:
                    db.delete(row)
            elif row is None:
                db.add(AppSetting(key=key, value=value))
            elif row.value != value:
                row.value = value


def effective(key: str, overrides: dict[str, str]) -> tuple[str, str]:
    """(value, source) where source is 'dashboard', '.env' or 'default'."""
    if key in overrides:
        return overrides[key], "dashboard"
    env = (_current(key) or "").strip()
    if env:
        return env, ".env"
    return FIELDS_BY_KEY[key].default, "default"


# ── applying to the environment ──────────────────────────────────────────────

# key -> the value the environment had before apply_overrides changed it
# (None: it was unset). Undone at the start of every apply, so an override
# removed in the dashboard does not linger in a long-lived worker process.
_applied: dict[str, str | None] = {}


def apply_overrides(overrides: dict[str, str]) -> None:
    """Make the saved settings the environment for this process until the
    next call. The worker calls it at the start of each run."""
    undo_overrides()
    for key, value in overrides.items():
        if key not in FIELDS_BY_KEY:
            continue
        _applied[key] = _current(key)
        os.environ[key] = value


def undo_overrides() -> None:
    while _applied:
        key, before = _applied.popitem()
        if before is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = before


@contextmanager
def overrides_applied(overrides: dict[str, str]) -> Iterator[None]:
    """apply_overrides for the length of a `with` block, then put the
    environment back (the API uses this to show effective values)."""
    saved = {k: _current(k) for k in overrides if k in FIELDS_BY_KEY}
    try:
        for key, value in overrides.items():
            if key in FIELDS_BY_KEY:
                os.environ[key] = value
        yield
    finally:
        for key, before in saved.items():
            if before is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = before


# ── repositories ─────────────────────────────────────────────────────────────

def dashboard_repos() -> list:
    """Repository rows added from the dashboard, oldest first. [] on DB error."""
    try:
        from db.models import Repository
        with _session() as db:
            rows = db.query(Repository).order_by(Repository.added_at).all()
            db.expunge_all()
            return rows
    except Exception as e:
        log.debug("repositories unavailable: %s", e)
        return []


def allowed_repos(env_allowlist: Iterable[str]) -> set[str]:
    """Every repository the agent may work on: AGENT_REPO_ALLOWLIST plus the
    dashboard's. Empty means no list is configured, so any is allowed."""
    return set(env_allowlist) | {r.slug for r in dashboard_repos()}


def repo_allowed(repo: str, env_allowlist: Iterable[str]) -> bool:
    """GitHub treats owner/name case-insensitively, so this does too."""
    allowed = {a.lower() for a in allowed_repos(env_allowlist)}
    return not allowed or repo.lower() in allowed
