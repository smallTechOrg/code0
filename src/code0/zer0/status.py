"""``get_status`` results (Round 2 R4, slice R4-C; spec/api.md → "``get_status`` results").

- ``build_status`` — an ``mvp`` build: R3's ``get_build`` fields + ``kind`` + ``next_step``.
- ``change_status`` — a repo change, from ``repo.service.describe`` (never ``mock_html``, never a test tail).
  ``can_approve`` / ``can_publish`` use the identity's role.
- ``next_step`` — ``answer_questions`` / ``approve_plan`` / ``publish`` / ``wait`` / ``none``.
- ``build_sentence`` / ``change_sentence`` — the one human sentence in front of the JSON block.

Every link is absolute (``tools.build_url`` / ``tools.absolute``). Callers hold the session and have already
loaded ``build`` through ``auth.scope.tenant_build_or_none``.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from code0.builds import queue
from code0.config import Settings
from code0.db.models import (
    ROLE_ORDER,
    TERMINAL_STATUSES,
    Build,
    BuildKind,
    BuildStatus,
    CardStatus,
    Event,
    EventKind,
    QuestionCard,
    utcnow,
)

from . import identity as ident

APPROACH_MAX = 1500


class _Viewer:
    """What ``repo.service.describe`` reads from its ``user``: the identity's role."""

    def __init__(self, who: ident.Zer0Identity) -> None:
        self._who = who

    def has_role(self, role: str) -> bool:
        from code0.db.models import Role

        mine = self._who.role
        return mine is not None and ROLE_ORDER[mine] >= ROLE_ORDER[Role(role)]


def _urls():
    from . import tools

    return tools


def build_status(session: Session, settings: Settings, who: ident.Zer0Identity, build: Build) -> dict[str, Any]:
    from code0.builds import timers
    from code0.demos import partial

    T = _urls()
    needs_you = session.execute(select(QuestionCard.id).where(
        QuestionCard.build_id == build.id,
        QuestionCard.status == CardStatus.pending.value).limit(1)).first() is not None
    evs = list(session.execute(select(Event).where(
        Event.build_id == build.id,
        Event.kind.in_([EventKind.stage.value, EventKind.status.value, EventKind.paused.value,
                        EventKind.resumed.value])).order_by(Event.seq)).scalars())
    t = timers.compute(build, evs, utcnow())
    partial_demo = partial.describe(session, build)
    if needs_you:
        step = "answer_questions"
    else:
        step = "none" if BuildStatus(build.status) in TERMINAL_STATUSES else "wait"
    return {
        "id": build.id, "title": build.title, "status": build.status, "stage": build.stage,
        "needs_you": needs_you, "queue_position": queue.queue_position(session, build),
        "timers": {"total_s": t["total_s"], "active_s": t["active_s"]},
        "failure_reason": build.failure_reason if build.status == BuildStatus.failed else None,
        "url": T.build_url(settings, build.id), "demo_url": T._demo_url(settings, build),
        "partial_demo_url": T.absolute(settings, (partial_demo or {}).get("url")),
        "kind": BuildKind.mvp.value, "next_step": step,
    }


def build_sentence(data: dict[str, Any]) -> str:
    title = data["title"] or data["id"]
    out = f"{title} is {data['status']}."
    if data["needs_you"]:
        out += " It needs someone to answer questions in code0."
    return out


def next_step(state: str, publish_error: str | None) -> str:
    if state == "awaiting_approval":
        return "approve_plan"
    if state == "publishing" and publish_error:
        return "publish"
    if state in ("pr_open", "failed", "cancelled"):
        return "none"
    return "wait"


def _plan(plan: Any, version: int) -> dict[str, Any] | None:
    if not isinstance(plan, dict):
        return None
    approach = str(plan.get("approach") or "")
    return {
        "version": version, "summary": plan.get("summary"),
        "approach": approach if len(approach) <= APPROACH_MAX else approach[:APPROACH_MAX],
        "files": [{"path": f.get("path"), "change": f.get("change"), "why": f.get("why")}
                  for f in plan.get("files") or [] if isinstance(f, dict)],
        "risks": list(plan.get("risks") or []), "questions": list(plan.get("questions") or []),
        "test_command": plan.get("test_command"), "ui_change": bool(plan.get("ui_change")),
        "pages": [{"path": p.get("path"), "label": p.get("label")}
                  for p in plan.get("pages") or [] if isinstance(p, dict)],
    }


def _tests(tests: Any) -> dict[str, Any] | None:
    if not isinstance(tests, dict):
        return None
    return {k: tests.get(k) for k in ("status", "command", "passed", "failed")}


def change_status(session: Session, settings: Settings, who: ident.Zer0Identity,
                  build: Build) -> dict[str, Any] | None:
    from code0.repo import service

    T = _urls()
    d = service.describe(session, build, _Viewer(who))
    if d is None:
        return None
    pr = d["pr"]
    return {
        "id": build.id, "kind": BuildKind.repo_change.value, "title": build.title,
        "repo": d["repo_full_name"], "base_branch": d["base_branch"], "status": build.status,
        "state": d["state"], "next_step": next_step(d["state"], d["publish_error"]),
        "request": d["request"], "plan": _plan(d["plan"], d["plan_version"]),
        "plan_mock_url": T.absolute(settings, d["plan_mock_url"]), "revisions_left": d["revisions_left"],
        "can_approve": d["can_approve"], "approved_by": d["approved_by"],
        "approved_plan_version": d["approved_plan_version"], "tests": _tests(d["tests"]),
        "summary": d["summary"],
        "pr": {"number": pr["number"], "url": pr["url"], "draft": bool(pr["draft"])} if pr else None,
        "ci": d["ci"], "preview_url": T.absolute(settings, d["preview_url"]),
        "publish_error": d["publish_error"], "can_publish": d["can_publish"],
        "failure_reason": build.failure_reason if build.status == BuildStatus.failed else None,
        "url": T.build_url(settings, build.id),
    }


def change_sentence(data: dict[str, Any]) -> str:
    title = data["title"] or data["id"]
    state = data["state"]
    if state == "planning":
        return f"{title}: code0 is reading the repo and writing a plan."
    if state == "awaiting_approval":
        version = (data["plan"] or {}).get("version")
        summary = ((data["plan"] or {}).get("summary") or "").rstrip(".")
        return f"{title}: plan version {version} is waiting for approval — {summary}."
    if state == "working":
        return f"{title}: code0 is making the change."
    if state == "testing":
        return f"{title}: code0 is running the repo's tests."
    if state == "publishing":
        out = f"{title}: code0 is opening the pull request."
        if data["publish_error"]:
            out += f" It needs someone: {data['publish_error']}"
        return out
    if state == "pr_open":
        pr = data["pr"] or {}
        how = "a draft — the tests didn't pass" if pr.get("draft") else "ready for review"
        return f"{title}: pull request #{pr.get('number')} is open ({how})."
    if state == "failed":
        return f"{title}: failed — {data['failure_reason'] or 'code0 could not finish it'}"
    return f"{title}: was cancelled."


__all__ = ["build_status", "change_status", "build_sentence", "change_sentence", "next_step"]
