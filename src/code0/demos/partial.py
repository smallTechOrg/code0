"""Partial demos (Phase 3, slice 3C; spec/architecture.md → "Partial demos", spec/data.md → "Partial
demo").

A failed build — or one being retried and not yet terminal — still serves the last commit that was
made while the checks were passing ("gated commit") at ``/apps/<id>/``.

- ``last_gated_commit(events)`` is the pure rule: walk the events in ``seq`` order; ``gate_pass`` → ok,
  ``gate_fail`` → not ok; a ``commit`` with ``detail.sha`` while ok is gated and resets ok. A ``commit``
  without a (hex) ``detail.sha`` is ignored. The last gated commit wins.
- ``gated_commit(session, build_id)`` is the same rule as ONE indexed query (``events`` primary key
  ``(build_id, seq)``): a commit is gated iff the previous relevant event (``gate_pass``/``gate_fail``/
  ``commit`` with a sha) is a ``gate_pass``. ``tests/integration/demos/test_partial_demo.py`` checks the
  query against the pure walk on the whole rule table.
- ``gated_commits(session, build_ids)`` (Phase 5, M7) reads the relevant events of all the given
  builds in ONE query (``build_id IN (…)``, ordered by ``build_id, seq``) and runs the pure walk per
  build. ``GET /api/builds`` calls it once for the page's partial-eligible builds and serialises each
  row with ``describe_from``.
- ``describe()`` is called inside the notify outbox's transaction and by BuildDetail, so it runs no
  query at all unless the build is in a partial-demo status, and then exactly one (a one-build
  ``gated_commits``). No bundle reads, no git: whether the commit really is in the bundle and boots is proven
  on demand by ``launcher.prepare(ref=…)`` (spec: "No eager verification").
- ``demo_ref()`` is asked by the demo manager before (re)starting a demo and to notice a ref change.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from code0.db.models import TERMINAL_STATUSES, Build, BuildStatus, DemoStatus, Event, EventKind

SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
SHA_PG_RE = "^[0-9a-fA-F]{4,40}$"
COMMIT_PREFIXES = ("Saved progress: ", "Committed: ")  # today's title, then the pre-polish one


@dataclass(frozen=True)
class GatedCommit:
    sha: str
    subject: str
    seq: int


def _sha(detail: Any) -> str | None:
    sha = detail.get("sha") if isinstance(detail, dict) else None
    return sha if isinstance(sha, str) and SHA_RE.fullmatch(sha) else None


def subject_of(title: str | None, subject: Any = None) -> str:
    """The commit's full subject: ``detail.subject`` (written since UI polish round 1, whose titles drop
    a ``feat:`` prefix), else the title without its prefix — ``"Committed: phase-1: grocery MVP"`` →
    ``"phase-1: grocery MVP"`` for events written before."""
    if isinstance(subject, str) and subject.strip():
        return subject.strip()
    text = title or ""
    for prefix in COMMIT_PREFIXES:
        if text.startswith(prefix):
            return text.removeprefix(prefix).strip()
    return text.strip()


def last_gated_commit(events: Sequence[Any]) -> GatedCommit | None:
    """The last commit made while the checks were passing (pure walk over events, any order in)."""
    ok = False
    last: GatedCommit | None = None
    for ev in sorted(events, key=lambda e: e.seq):
        if ev.kind == EventKind.gate_pass:
            ok = True
        elif ev.kind == EventKind.gate_fail:
            ok = False
        elif ev.kind == EventKind.commit:
            sha = _sha(ev.detail)
            if sha is None:
                continue
            if ok:
                subject = ev.detail.get("subject") if isinstance(ev.detail, dict) else None
                last = GatedCommit(sha=sha, subject=subject_of(ev.title, subject), seq=ev.seq)
            ok = False
    return last


def gated_commit(session: Session, build_id: str) -> GatedCommit | None:
    """``last_gated_commit`` of the build's events as one indexed query."""
    sha = Event.detail["sha"]
    relevant = or_(
        Event.kind.in_([EventKind.gate_pass.value, EventKind.gate_fail.value]),
        and_(Event.kind == EventKind.commit.value,
             func.jsonb_typeof(sha) == "string",
             Event.detail["sha"].astext.regexp_match(SHA_PG_RE)),
    )
    walk = (
        select(Event.seq, Event.kind, Event.title, Event.detail["sha"].astext.label("sha"),
               Event.detail["subject"].astext.label("subject"),
               func.lag(Event.kind).over(order_by=Event.seq).label("prev"))
        .where(Event.build_id == build_id, relevant)
        .subquery()
    )
    row = session.execute(
        select(walk.c.seq, walk.c.title, walk.c.sha, walk.c.subject)
        .where(walk.c.kind == EventKind.commit.value, walk.c.prev == EventKind.gate_pass.value)
        .order_by(walk.c.seq.desc()).limit(1)
    ).one_or_none()
    if row is None:
        return None
    return GatedCommit(sha=row.sha, subject=subject_of(row.title, row.subject), seq=row.seq)


def gated_commits(session: Session, build_ids: Sequence[str]) -> dict[str, GatedCommit | None]:
    """``last_gated_commit`` of each build in ``build_ids`` — one query for all of them."""
    ids = list(dict.fromkeys(build_ids))
    out: dict[str, GatedCommit | None] = dict.fromkeys(ids)
    if not ids:
        return out
    if len(ids) == 1:   # one build (``describe``): the same rule as its indexed single-build query
        return {ids[0]: gated_commit(session, ids[0])}
    rows = session.execute(
        select(Event.build_id, Event.seq, Event.kind, Event.title,
               Event.detail["sha"].label("sha"), Event.detail["subject"].label("subject"))
        .where(Event.build_id.in_(ids),
               Event.kind.in_([EventKind.gate_pass.value, EventKind.gate_fail.value,
                               EventKind.commit.value]))
        .order_by(Event.build_id, Event.seq)).all()
    per_build: dict[str, list[_Ev]] = {}
    for r in rows:
        per_build.setdefault(r.build_id, []).append(
            _Ev(seq=r.seq, kind=r.kind, title=r.title, detail={"sha": r.sha, "subject": r.subject}))
    for bid, evs in per_build.items():
        out[bid] = last_gated_commit(evs)
    return out


@dataclass(frozen=True)
class _Ev:
    seq: int
    kind: str
    title: str | None
    detail: dict


def partial_eligible(build: Build) -> bool:
    """A partial demo may be served: ``failed``, or retrying (``retry_count`` > 0, not terminal),
    and ``demo_status`` ≠ ``ready``."""
    if getattr(build, "kind", None) == "repo_change" or build.demo_status == DemoStatus.ready:
        return False   # R3: a repo change never has a demo
    if build.status == BuildStatus.failed:
        return True
    return (build.retry_count or 0) > 0 and build.status not in TERMINAL_STATUSES


def demo_url(build_id: str) -> str:
    """The partial demo's URL — absolute on the demos origin (Phase 5, ``demos.urls``)."""
    from code0.demos import urls

    return urls.demo_url(build_id)


def describe(session: Session, build: Build) -> dict | None:
    """``{url, sha, subject}`` when a partial demo is served for ``build``, else None. Cheap: no query
    unless ``partial_eligible``, then one indexed query."""
    if not partial_eligible(build):
        return None
    return describe_from(build, gated_commits(session, [build.id]).get(build.id))


def describe_from(build: Build, gated: GatedCommit | None) -> dict | None:
    """``describe`` given the build's gated commit (from a batched ``gated_commits``)."""
    if gated is None or not partial_eligible(build):
        return None
    return {"url": demo_url(build.id), "sha": gated.sha, "subject": gated.subject}


def demo_ref(session: Session, build: Build) -> str | None | Literal[False]:
    """None = serve ``main``; a sha = serve that partial commit; False = no demo."""
    if getattr(build, "kind", None) == "repo_change":
        return False   # R3: a repo change has no demo
    if build.status == BuildStatus.succeeded and build.demo_status == DemoStatus.ready:
        return None
    if partial_eligible(build):
        gated = gated_commit(session, build.id)
        return gated.sha if gated is not None else False
    return False
