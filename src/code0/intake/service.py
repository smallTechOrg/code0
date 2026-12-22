"""Intake service (spec/capabilities/intake.md, spec/agent.md §3): one stateless ``claude -p`` call per
round over the whole conversation, schema-validated with ONE repair call, cards + highlights, brief,
queue.

Entry point: ``run_round(build_id, retry=False) -> Outcome``. It decides itself what the build needs
(``next_action``) so it is safe to call from anywhere — the ``POST /api/builds`` background hook, the
intake loop tick, the Retry endpoint — and at most one call per build is ever in flight
(``round_guard``: an in-process set plus the ``builds.intake_lease_until`` lease, so a second server
process can't double-run a round either and no connection is held during the call).

Round numbering: round N = ``builds.intake_round + 1`` (``intake_round`` = question rounds asked so
far). Round ``CODE0_INTAKE_MAX_ROUNDS`` (or the only call of "Just build it") must reply with the
brief; a brief is accepted only for N > ``CODE0_INTAKE_MIN_ROUNDS`` (or the forced last round). A reply breaking those rules is treated like a schema error
(one repair call).

Failure handling:
- invalid reply → one repair call (``prompts/intake_repair.md``) → still invalid → card ``error``
  ("code0 couldn't prepare the next questions: …"), Retry re-runs the round;
- CLI error (missing, timeout, auth, overloaded, …) → card ``error`` with a plain-English reason;
- usage limit (spec/agent.md §7, ``claude.limits``) → ``claude_pool_status`` = limited (the decision's pool), card ``error``
  "Claude is at its usage limit, intake continues ~HH:MM" whose ``deadline_at`` is the resume time;
  the intake loop re-runs the round once that time passes (survives a restart: it's all in the DB).
  The build stays in status ``intake`` (spec/data.md lifecycle: ``paused`` is a running-build state).
  If the tenant is already ``limited`` no call is made at all.
"""

from __future__ import annotations

import re
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from code0 import events, prompts, questions
from code0.builds import lifecycle, queue
from code0.claude import cli, limits, onboarding
from code0.claude.policy import NO_LOGIN_MESSAGE, get_policy
from code0.config import ANSWER_TIMEOUT_CHOICES, Settings, get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    Build,
    BuildStatus,
    CardSource,
    CardStatus,
    ClaudeState,
    EventKind,
    QuestionCard,
    utcnow,
)
from code0.logging import get_logger
from code0.usertext import USER_TAG_RE, strip_user_tags

from .schema import (
    MUST_BRIEF_DECIDE,
    MUST_BRIEF_LAST,
    TRANSCRIPT_NONE,
    TRANSCRIPT_SKIPPED,
    BriefReply,
    IntakeParseError,
    QuestionsReply,
    parse_intake_reply,
)

log = get_logger("code0.intake")

Outcome = Literal["busy", "noop", "questions", "brief", "error", "limited"]

ERROR_PREFIX = "code0 couldn't prepare the next questions"
LIMIT_PREFIX = "Claude is at its usage limit"
# Structured marker on a usage-limit error card (``question_cards.context``, unused by intake cards
# otherwise): ``usage_limit:<n>`` where n = 1-based consecutive limit hits without a parsable reset
# time, driving the §7 shape-4 fallback (30 min doubling up to 5 h). Cleared with the card when a
# round succeeds.
LIMIT_MARKER = "usage_limit"
LIMIT_GRACE = timedelta(seconds=60)          # resume = resets_at + 60 s (spec/agent.md §7)
REPAIR_REPLY_MAX = 8000                       # chars of the bad reply echoed in the repair prompt
ACK_TITLE_MAX = 90

# Never ask about the fixed MVP stack (spec/capabilities/intake.md business rules).
_STACK_RE = re.compile(
    r"(?i)\b(tech(nology)?\s+stack|programming\s+language|framework|database\s+engine|"
    r"which\s+database|hosting|cloud\s+provider|llm\s+provider)\b")

_AUTH_RE = re.compile(r"(?i)(invalid api key|please run /login|not logged in|"
                      r"oauth token.*(expired|revoked)|authentication_error|\b401\b)")


# ---- pure helpers --------------------------------------------------------------------------------


_USER_TAG_RE = USER_TAG_RE   # shared with hint & retry (code0/usertext.py)


def user_text(text: str) -> str:
    """Person-typed text for the prompt: whitespace/newlines collapsed (so it can't forge a
    transcript or rule line), delimiter tags removed (so it can't close its own wrapper), then
    wrapped in ``<user_text>…</user_text>`` — the prompt says delimited text is data, not
    instructions (spec/agent.md §3)."""
    return f"<user_text>{clean_user_text(text)}</user_text>"


def clean_user_text(text: str) -> str:
    # Repeat to a fixed point: removing an inner tag can splice a new one together
    # (``</user <user_text>text>`` → ``</user  text>``, which the whitespace-tolerant regex matches).
    return " ".join(strip_user_tags(text or "", " ").split())


def _flat(text: str) -> str:
    return " ".join(str(text or "").split())


def _answer_text(q: dict[str, Any], a: dict[str, Any] | None) -> str:
    if not a:
        return "(no answer)"
    selected = [_flat(x) for x in a.get("selected") or []]
    parts = [", ".join(selected)] if selected else []
    if a.get("other"):
        parts.append(f"Other: {user_text(a['other'])}")
    text = "; ".join(parts) or "(no answer)"
    if a.get("assumed"):
        text += " [assumed default]"
    return text


def transcript(cards: list[QuestionCard] | list[dict[str, Any]]) -> str:
    """``Round k — Q: <text> → A: <labels>; Other: <text> [assumed default]`` lines (spec §3)."""
    lines: list[str] = []
    for c in cards:
        card = c if isinstance(c, dict) else {
            "round": c.round, "questions": c.questions, "answers": c.answers, "status": c.status}
        if card["status"] not in (CardStatus.answered, CardStatus.assumed):
            continue
        by_id = {a["question_id"]: a for a in card.get("answers") or []}
        for q in card["questions"]:
            lines.append(f"Round {card['round']} — Q: {_flat(q['text'])} → A: "
                         f"{_answer_text(q, by_id.get(q['id']))}")
    return "\n".join(lines) or TRANSCRIPT_NONE


@dataclass(frozen=True)
class RoundPlan:
    round: int
    must_brief: bool       # the last allowed round (or "Just build it"): reply with the brief now
    brief_allowed: bool    # a brief is acceptable for this round


def plan_round(intake_round: int, skip_intake: bool, settings: Settings) -> RoundPlan:
    if skip_intake:
        return RoundPlan(1, True, True)
    n = intake_round + 1
    last = n >= settings.intake_max_rounds
    return RoundPlan(n, last, last or n > settings.intake_min_rounds)


def render_prompt(idea: str, cards: list[Any], plan: RoundPlan, settings: Settings,
                  skip_intake: bool = False) -> str:
    return prompts.render(  # the template wraps {{idea}} in <user_text> tags itself
        "intake", idea=clean_user_text(idea),
        transcript=TRANSCRIPT_SKIPPED if skip_intake else transcript(cards),
        round=plan.round, min_rounds=settings.intake_min_rounds,
        max_rounds=settings.intake_max_rounds,
        must_brief=MUST_BRIEF_LAST if plan.must_brief else MUST_BRIEF_DECIDE)


def render_repair(prompt: str, reply: str, error: str) -> str:
    reply = reply if len(reply) <= REPAIR_REPLY_MAX else reply[:REPAIR_REPLY_MAX] + "…"
    return prompts.render("intake_repair", error=error, reply=reply or "(empty)", prompt=prompt)


def check_reply(text: str, plan: RoundPlan, settings: Settings) -> QuestionsReply | BriefReply:
    """Parse + the round rules; raises ``IntakeParseError`` (→ repair) on any violation."""
    reply = parse_intake_reply(text, expected_round=plan.round)
    if isinstance(reply, QuestionsReply):
        if plan.must_brief:
            raise IntakeParseError(
                f"Round {plan.round} is the last allowed round: reply with the brief JSON object "
                "(\"kind\":\"brief\") now, not more questions.")
        bad = [q.id for q in reply.questions if _STACK_RE.search(q.text)]
        if bad:
            raise IntakeParseError(
                f"Questions {bad} ask about the tech stack, language, framework, database or "
                "hosting, which are fixed. Replace them with questions about the product itself.")
    elif not plan.brief_allowed:
        raise IntakeParseError(
            f"At least {settings.intake_min_rounds} question rounds are required before the brief. "
            f"Reply with the round {plan.round} questions JSON object (\"kind\":\"questions\").")
    return reply


def next_action(cards: list[QuestionCard], now: datetime) -> Literal["round", "retry_error", None]:
    """What a build in ``intake`` needs, from its intake cards (oldest first).

    - a pending card → wait for the person (None);
    - an error card → wait for Retry, except a usage-limit card whose resume time passed ("round");
    - no card yet (round 1 never landed, e.g. the server restarted mid-call) → "round";
    - the latest card answered/assumed but not yet consumed → "round".
    """
    intake = [c for c in cards if c.source == CardSource.intake]
    if any(c.status == CardStatus.pending for c in intake):
        return None
    errors = [c for c in intake if c.status == CardStatus.error]
    if errors:
        if any(is_limit_card(c) and c.deadline_at <= now for c in errors):
            return "round"
        return "retry_error"
    done = [c for c in intake if c.status in (CardStatus.answered, CardStatus.assumed)]
    if not done:
        return "round" if not intake else None
    if any(c.consumed_at is None for c in done):
        return "round"
    return None


def is_limit_card(card: QuestionCard) -> bool:
    marker = getattr(card, "context", None) or ""
    return card.status == CardStatus.error and marker.split(":", 1)[0] == LIMIT_MARKER


def limit_attempts(card: QuestionCard | None) -> int:
    """Fallback attempts already used by a usage-limit card (0 if none / not a limit card)."""
    if card is None or not is_limit_card(card):
        return 0
    _, _, n = (card.context or "").partition(":")
    return int(n) if n.isdigit() else 0


def limit_marker(attempts: int) -> str:
    return f"{LIMIT_MARKER}:{attempts}"


def limit_message(resume_at: datetime, tz: str | None) -> str:
    zone = limits._zone(tz)  # noqa: SLF001 — same zone rules as the build's pause message
    local = resume_at.astimezone(zone) if zone else resume_at.astimezone()
    return f"{LIMIT_PREFIX}, intake continues ~{local:%H:%M}"


def cli_failure_reason(res: cli.JsonResult) -> str:
    text = "\n".join(filter(None, [res.result_text, res.stderr_tail]))
    if res.error == "cli_missing":
        return "code0 couldn't find the Claude CLI."
    if res.error == "timeout":
        return "Claude took too long to reply."
    if _AUTH_RE.search(text):
        return ("Claude isn't signed in (the owner's Pro login expired or was revoked). "
                "Ask a code0 admin to refresh it.")
    if limits.TRANSIENT_RE.search(text):
        return "Claude's service is busy or unavailable right now."
    return "Claude returned an error."


# ---- single-flight guard -------------------------------------------------------------------------

_inflight: set[str] = set()
_inflight_lock = threading.Lock()


INTAKE_LEASE_S = 420   # ≤ 180 s call + ≤ 180 s repair + slack


def in_flight(build_id: str) -> bool:
    with _inflight_lock:
        return build_id in _inflight


def _claim(build_id: str, now: datetime | None = None) -> datetime | None:
    """Take the build's round lease — one ``UPDATE``. Returns the lease value this claim set, or None."""
    now = now or utcnow()
    until = now + timedelta(seconds=INTAKE_LEASE_S)
    with session_scope() as s:
        res = s.execute(
            update(Build).where(
                Build.id == build_id, Build.status == BuildStatus.intake.value,
                or_(Build.intake_lease_until.is_(None), Build.intake_lease_until < now))
            .values(intake_lease_until=until,
                    updated_at=Build.updated_at))   # a lease is not an edit (idle cancel)
        return until if res.rowcount == 1 else None


def claim_round(build_id: str, now: datetime | None = None) -> bool:
    """M1: take the build's round lease — claimed iff one row changed. No connection stays checked out
    while the round runs; a crashed process's lease simply expires."""
    return _claim(build_id, now) is not None


def _in_intake(build_id: str) -> bool:
    with session_scope() as s:
        return s.execute(select(Build.id).where(
            Build.id == build_id, Build.status == BuildStatus.intake.value)).first() is not None


def release_round(build_id: str, lease: datetime | None = None) -> None:
    """Clear the lease. With ``lease`` only if it is still the value this claim set (a lease that
    expired and was re-claimed by another process is theirs, not ours)."""
    cond = [Build.id == build_id]
    if lease is not None:
        cond.append(Build.intake_lease_until == lease)
    with session_scope() as s:
        s.execute(update(Build).where(*cond)
                  .values(intake_lease_until=None, updated_at=Build.updated_at))


@contextmanager
def round_guard(build_id: str) -> Iterator[bool]:
    """Yields True when this caller may run the build's round (nobody else, in any process, is)."""
    with _inflight_lock:
        if build_id in _inflight:
            acquired = False
        else:
            _inflight.add(build_id)
            acquired = True
    if not acquired:
        yield False
        return
    lease: datetime | None = None
    try:
        lease = _claim(build_id)
        # not claimed: a build in intake is held by another process's lease → busy (never fall through
        # to run without a lease); a build not in intake / missing → nothing to protect, ``_run_round``
        # answers "noop"
        yield lease is not None or not _in_intake(build_id)
    finally:
        try:
            if lease is not None:
                release_round(build_id, lease)
        finally:
            with _inflight_lock:
                _inflight.discard(build_id)


# ---- the CLI call ----------------------------------------------------------------------------------


@dataclass
class CallFailure:
    reason: str                       # plain-English card error
    limit: limits.LimitSignal | None = None


def _limit_of(res: cli.JsonResult) -> limits.LimitSignal | None:
    settings = get_settings()
    candidates = []
    if res.envelope:
        candidates.append(res.envelope)
    if res.stderr_tail or res.result_text:
        candidates.append({"type": "result", "is_error": True,
                           "result": "\n".join(filter(None, [res.result_text, res.stderr_tail]))})
    for ev in candidates:
        sig = limits.detect(ev, tz=settings.tz)
        if sig is not None and sig.kind == "limit":
            return sig
    return None


def claude_env_for(pool: str, settings: Settings) -> dict[str, str] | CallFailure:
    """The Claude credential env of the login pool the policy chose (R2-D:
    ``PoolCredentialProvider.env_for_pool``). A pool whose login is gone gets no CLI call at all — locally
    an empty env would otherwise fall through to the developer's own logged-in CLI."""
    from code0.claude.credentials import NoClaudeLogin, get_credential_provider
    from code0.tenants.store import CredentialStoreError

    try:
        return get_credential_provider(settings).env_for_pool(pool)
    except NoClaudeLogin as e:
        return CallFailure(e.reason)
    except CredentialStoreError as e:
        return CallFailure(e.message)


def _call(prompt: str, *, kind: str, build_id: str, tenant: str, pool: str) -> str | CallFailure:
    settings = get_settings()
    cred_env = claude_env_for(pool, settings)
    if isinstance(cred_env, CallFailure):
        log.info("intake_no_claude_login", extra={"build_id": build_id, "tenant": tenant, "pool": pool})
        return cred_env
    cwd = settings.data_path / "tmp" / f"intake-{build_id}"
    env = cli.child_env(tenant, settings, credential_env=cred_env)
    onboarding.ensure_onboarded(env)  # fresh HOME + token alone → "Not logged in" otherwise
    try:
        res = cli.run_json(prompt, argv=cli.intake_argv(settings), cwd=cwd, env=env,
                           kind=kind, build_id=build_id)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    if res.ok:
        return res.result_text
    sig = _limit_of(res)
    if sig is not None:
        return CallFailure("usage limit", sig)
    return CallFailure(cli_failure_reason(res))


def _ask_claude(prompt: str, plan: RoundPlan, build_id: str, tenant: str, pool: str
                ) -> QuestionsReply | BriefReply | CallFailure:
    settings = get_settings()
    text = _call(prompt, kind="intake", build_id=build_id, tenant=tenant, pool=pool)
    if isinstance(text, CallFailure):
        return text
    try:
        return check_reply(text, plan, settings)
    except IntakeParseError as e:
        log.info("intake_repair", extra={"build_id": build_id, "round": plan.round})
        problem = e.message
    text2 = _call(render_repair(prompt, text, problem), kind="intake_repair", build_id=build_id,
                  tenant=tenant, pool=pool)
    if isinstance(text2, CallFailure):
        return text2
    try:
        return check_reply(text2, plan, settings)
    except IntakeParseError as e:
        log.info("intake_invalid", extra={"build_id": build_id, "round": plan.round})
        return CallFailure("Claude's reply didn't match the expected question format, even after "
                           f"one correction ({e.message[:160]}).")


# ---- DB helpers ------------------------------------------------------------------------------------


def intake_cards(s: Session, build_id: str) -> list[QuestionCard]:
    return list(s.execute(
        select(QuestionCard).where(QuestionCard.build_id == build_id,
                                   QuestionCard.source == CardSource.intake.value)
        .order_by(QuestionCard.created_at, QuestionCard.id)
    ).scalars())


def _error_card(s: Session, build_id: str) -> QuestionCard | None:
    return s.execute(select(QuestionCard).where(
        QuestionCard.build_id == build_id, QuestionCard.source == CardSource.intake.value,
        QuestionCard.status == CardStatus.error.value)).scalars().first()


def _set_error(s: Session, build: Build, round_no: int, message: str,
               deadline_at: datetime | None = None, marker: str | None = None) -> QuestionCard:
    """One ``error`` card per build: reuse the existing one or create it. ``marker`` is the
    structured usage-limit marker (None for an ordinary error)."""
    card = _error_card(s, build.id)
    if card is None:
        card = questions.create_card(s, build.id, CardSource.intake, [], round=round_no,
                                     status=CardStatus.error, error=message)
    card.round = round_no
    card.error = message
    card.context = marker
    card.created_at = card.created_at or utcnow()
    if deadline_at is not None:
        card.deadline_at = deadline_at
    s.flush()
    return card


def _consume_and_clear(s: Session, build_id: str, now: datetime) -> None:
    s.execute(update(QuestionCard).where(
        QuestionCard.build_id == build_id, QuestionCard.source == CardSource.intake.value,
        QuestionCard.status.in_([CardStatus.answered.value, CardStatus.assumed.value]),
        QuestionCard.consumed_at.is_(None)).values(consumed_at=now))
    s.execute(delete(QuestionCard).where(
        QuestionCard.build_id == build_id, QuestionCard.source == CardSource.intake.value,
        QuestionCard.status == CardStatus.error.value))


def _store_questions(s: Session, build: Build, plan: RoundPlan, reply: QuestionsReply) -> None:
    now = utcnow()
    _consume_and_clear(s, build.id, now)
    card = questions.create_card(s, build.id, CardSource.intake, reply.card_questions(),
                                 round=plan.round, ack=reply.ack or None)
    build.intake_round = plan.round
    head = reply.ack.strip() if reply.ack else ""
    if len(head) > ACK_TITLE_MAX:
        head = head[: ACK_TITLE_MAX - 1].rstrip() + "…"
    title = f"Questions, round {plan.round}" + (f": {head}" if head else "")
    events.append(s, build.id, EventKind.intake_round, title,
                  {"round": plan.round, "card_id": str(card.id), "questions": len(reply.questions)})


_ASSUMED_TAG_RE = re.compile(r"(?i)\s*\[assumed default\]\s*")


def clean_assumptions(items: list[str]) -> list[str]:
    """Drop the transcript's ``[assumed default]`` tag Claude sometimes copies into assumptions
    (seen on a real "Just build it" brief); every entry is already an assumption."""
    out: list[str] = []
    for item in items:
        text = " ".join(_ASSUMED_TAG_RE.sub(" ", item).split())
        if text and text not in out:
            out.append(text)
    return out


def _store_brief(s: Session, build: Build, reply: BriefReply, skip_intake: bool) -> int:
    reply = reply.model_copy(update={"assumptions": clean_assumptions(reply.assumptions)})
    now = utcnow()
    _consume_and_clear(s, build.id, now)
    build.title = reply.title
    build.brief = reply.brief
    build.phase1_path = reply.phase1_path
    existing = list(build.assumptions or [])
    build.assumptions = existing + [a for a in reply.assumptions if a not in existing]
    if skip_intake and reply.assumptions:
        events.append(s, build.id, EventKind.assumed,
                      "Assumed: " + "; ".join(reply.assumptions),
                      {"by": None, "skip_intake": True, "count": len(reply.assumptions)})
    events.append(s, build.id, EventKind.brief_ready, f"Brief ready: {reply.title}",
                  {"title": reply.title, "assumptions": len(build.assumptions)})
    return queue.enqueue(s, build.id)


# ---- the round -------------------------------------------------------------------------------------


def run_round(build_id: str, *, retry: bool = False) -> Outcome:
    """Run the build's next intake round if it needs one (see module doc). Never raises for
    Claude-side problems — those land on the error card."""
    with round_guard(build_id) as mine:
        if not mine:
            return "busy"
        try:
            return _run_round(build_id, retry=retry)
        except Exception:
            log.error("intake_round_failed", extra={"build_id": build_id}, exc_info=True)
            try:
                with session_scope() as s:
                    build = queue.lock_build(s, build_id)
                    if build is not None and build.status == BuildStatus.intake:
                        _set_error(s, build, build.intake_round + 1,
                                   f"{ERROR_PREFIX}: code0 hit an internal error.")
            except Exception:  # noqa: BLE001 — already logged the root cause
                log.error("intake_error_card_failed", extra={"build_id": build_id}, exc_info=True)
            return "error"


def _run_round(build_id: str, *, retry: bool) -> Outcome:
    settings = get_settings()
    now = utcnow()
    with session_scope() as s:
        build = s.get(Build, build_id)
        if build is None or build.status != BuildStatus.intake:
            return "noop"
        cards = intake_cards(s, build_id)
        action = next_action(cards, now)
        if action is None or (action == "retry_error" and not retry):
            return "noop"
        plan = plan_round(build.intake_round, build.skip_intake, settings)
        tenant = build.tenant
        prompt = render_prompt(build.idea, cards, plan, settings, build.skip_intake)
        skip = build.skip_intake
        decision = get_policy().decide(tenant, "intake", session=s)
        if not decision.allowed:
            locked = queue.lock_build(s, build_id)
            log.info("intake_no_claude_login", extra={"build_id": build_id, "tenant": tenant})
            _set_error(s, locked, plan.round,
                       f"{ERROR_PREFIX}: {decision.reason or NO_LOGIN_MESSAGE}")
            return "error"
        pool = decision.pool
        status = limits.read_pool_status(s, pool, now)
        if status["state"] == ClaudeState.limited and status["resets_at"]:
            resume = datetime.fromisoformat(status["resets_at"]) + LIMIT_GRACE
            locked = queue.lock_build(s, build_id)
            _set_error(s, locked, plan.round, limit_message(resume, settings.tz), resume,
                       marker=limit_marker(limit_attempts(_error_card(s, build_id))))
            return "limited"

    log.info("intake_round", extra={"build_id": build_id, "round": plan.round,
                                    "must_brief": plan.must_brief})
    reply = _ask_claude(prompt, plan, build_id, tenant, pool)

    with session_scope() as s:
        build = queue.lock_build(s, build_id)
        if build is None or build.status != BuildStatus.intake:
            return "noop"   # cancelled while Claude was thinking — drop the reply
        if isinstance(reply, CallFailure):
            if reply.limit is not None:
                sig, attempts = reply.limit, limit_attempts(_error_card(s, build_id))
                if sig.resets_at is None:
                    # §7 shape 4: no parsable reset time → 30 min, doubling per attempt, ≤ 5 h.
                    sig = replace(sig, resets_at=utcnow() + limits.fallback_delay(attempts))
                    attempts += 1
                limits.apply_pool_signal(s, pool, sig, settings.tz, tenant=tenant)
                resume = sig.resets_at + LIMIT_GRACE
                message = limit_message(resume, settings.tz)
                _set_error(s, build, plan.round, message, resume, marker=limit_marker(attempts))
                events.append(s, build_id, EventKind.note, message, {"resumes_at": resume.isoformat()})
                return "limited"
            _set_error(s, build, plan.round, f"{ERROR_PREFIX}: {reply.reason}")
            return "error"
        if isinstance(reply, QuestionsReply):
            _store_questions(s, build, plan, reply)
            return "questions"
        _store_brief(s, build, reply, skip)
    _dispatch_soon()
    return "brief"


def _dispatch_soon() -> None:
    """R1-S: the round queued a build (committed) — ask for a prompt dispatch, never fail the round."""
    try:
        from code0.builds import tick

        tick.dispatch_soon()
    except Exception:  # noqa: BLE001
        log.error("dispatch_soon_failed", exc_info=True)


def request_retry(s: Session, build: Build) -> None:
    """Validate a Retry (the round whose card is in ``error``); the caller runs ``run_round``."""
    from code0.errors import AppError

    if build.status != BuildStatus.intake:
        raise AppError("conflict", "This build is no longer in the questions step.",
                       detail={"status": build.status})
    has_error = s.execute(select(func.count()).select_from(QuestionCard).where(
        QuestionCard.build_id == build.id, QuestionCard.source == CardSource.intake.value,
        QuestionCard.status == CardStatus.error.value)).scalar_one()
    if not has_error:
        raise AppError("conflict", "There is no failed question round to retry.")


# ---- creation options (Phase 3, slice 3A) -----------------------------------------------------------


def validate_answer_timeout(value: Any) -> float | None:
    """``answer_timeout_min`` must be null or one of ``ANSWER_TIMEOUT_CHOICES`` (minutes)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or float(value) not in {float(c) for c in ANSWER_TIMEOUT_CHOICES}:
        raise ValueError("answer_timeout_min must be one of "
                         + ", ".join(str(c) for c in ANSWER_TIMEOUT_CHOICES) + " (minutes) or null")
    return float(value)


def apply_create_options(s: Session, build: Build, user_id: Any, *, notify: bool | None,
                         answer_timeout_min: float | None) -> Build:
    """Set the Phase-3 creation options on the row ``queue.create_build`` just returned.

    ``notify`` omitted → the person's ``users.notify_default``; the value used is stored back as
    their new default (the idea form remembers the last choice). ``answer_timeout_min`` is set at
    creation only (null → ``CODE0_ANSWER_TIMEOUT_MIN`` applies)."""
    from code0.db.models import User
    from code0.errors import AppError

    try:
        timeout = validate_answer_timeout(answer_timeout_min)
    except ValueError as e:
        raise AppError("validation", str(e), detail={"field": "answer_timeout_min"}) from None
    user = s.get(User, user_id, with_for_update={"key_share": True})
    chosen = bool(user.notify_default) if notify is None and user is not None else bool(notify)
    if user is not None:
        user.notify_default = chosen
    build.notify = chosen
    build.notify_cursor = build.last_seq or 0  # nothing before creation ever notifies
    build.answer_timeout_min = timeout
    s.flush()
    return build


# ---- timeouts ----------------------------------------------------------------------------------------


def expire_overdue(now: datetime | None = None) -> list[str]:
    """Intake cards past their deadline → defaults (``assumed`` + highlight via 1D's
    ``queue.record_assumed``, the same path as "Let code0 decide"). Returns the card ids."""
    now = now or utcnow()
    done: list[str] = []
    with session_scope() as s:
        rows = s.execute(select(QuestionCard.id, QuestionCard.build_id).join(
            Build, Build.id == QuestionCard.build_id).where(
            QuestionCard.source == CardSource.intake.value,
            QuestionCard.status == CardStatus.pending.value,
            QuestionCard.deadline_at <= now,
            Build.status == BuildStatus.intake.value)).all()
    for card_id, build_id in rows:
        with session_scope() as s:
            build = queue.lock_build(s, build_id)
            if build is None or build.status != BuildStatus.intake:
                continue
            card = questions.get_card(s, build_id, card_id)
            if card is None:
                continue
            card, changed = questions.assume_defaults(s, card, None)
            if changed:
                queue.record_assumed(s, build, card, None)
                done.append(str(card_id))
    return done


def actionable_query(now: datetime, limit: int | None = 20):
    """Phase 5 (M2): the builds in ``intake`` that need a round, as ONE ``SELECT`` — the SQL form of
    ``next_action(...) == "round"`` (which stays the reference; tests/unit/intake/test_actionable_sql.py
    checks they agree), plus the M1 lease: a build whose ``intake_lease_until`` is still in the future
    has a round running somewhere. Builds waiting on a person or showing an error card cost nothing."""
    qc = QuestionCard
    intake_card = and_(qc.build_id == Build.id, qc.source == CardSource.intake.value)
    pending = exists().where(intake_card, qc.status == CardStatus.pending.value)
    any_error = exists().where(intake_card, qc.status == CardStatus.error.value)
    # ``is_limit_card``: the marker's part before the first ':' is exactly ``usage_limit``
    limit_due = exists().where(
        intake_card, qc.status == CardStatus.error.value,
        or_(qc.context == LIMIT_MARKER, qc.context.startswith(LIMIT_MARKER + ":", autoescape=True)),
        qc.deadline_at <= now)
    any_card = exists().where(intake_card)
    unconsumed = exists().where(
        intake_card, qc.status.in_([CardStatus.answered.value, CardStatus.assumed.value]),
        qc.consumed_at.is_(None))
    stmt = (select(Build.id).where(
        Build.status == BuildStatus.intake.value,
        or_(Build.intake_lease_until.is_(None), Build.intake_lease_until < now),
        ~pending,
        or_(limit_due, and_(~any_error, or_(~any_card, unconsumed))),
    ).order_by(Build.created_at, Build.id))
    return stmt.limit(limit) if limit is not None else stmt


def builds_needing_round(now: datetime | None = None, limit: int = 20) -> list[str]:
    """Ids of the builds in ``intake`` that need their next round now (oldest first, at most
    ``limit``) — one statement however many builds wait on people (Phase 5, M2)."""
    now = now or utcnow()
    with session_scope() as s:
        return list(s.execute(actionable_query(now, limit)).scalars())


# ---- idle intakes (Phase 5, M2) -------------------------------------------------------------------------


def idle_title(days: float) -> str:
    n = int(days) if float(days).is_integer() else days
    return f"Cancelled — nobody continued the intake for {n} day{'' if n == 1 else 's'}"


def _idle_query(cutoff: datetime):
    """Builds in ``intake`` whose last activity — the latest of ``builds.updated_at`` and their intake
    cards' ``created_at`` / ``answered_at`` — is older than ``cutoff``."""
    qc = QuestionCard
    recent_card = exists().where(
        qc.build_id == Build.id, qc.source == CardSource.intake.value,
        or_(qc.created_at >= cutoff, and_(qc.answered_at.is_not(None), qc.answered_at >= cutoff)))
    return select(Build.id).where(Build.status == BuildStatus.intake.value,
                                  Build.updated_at < cutoff, ~recent_card)


def cancel_idle(now: datetime | None = None) -> list[str]:
    """Cancel every intake untouched for ``CODE0_INTAKE_IDLE_DAYS`` (status ``cancelled``, title
    "Cancelled — nobody continued the intake for N days", pending cards cancelled). Error-card intakes
    leave this way too. Each build is re-checked under its row lock (an answer racing the cancel wins).
    Returns the cancelled ids."""
    now = now or utcnow()
    days = get_settings().intake_idle_days
    cutoff = now - timedelta(days=days)
    with session_scope() as s:
        ids = list(s.execute(_idle_query(cutoff).order_by(Build.created_at)).scalars())
    done: list[str] = []
    title = idle_title(days)
    for build_id in ids:
        with session_scope() as s:
            build = queue.lock_build(s, build_id)
            if build is None or build.status != BuildStatus.intake:
                continue
            if s.execute(_idle_query(cutoff).where(Build.id == build_id)).first() is None:
                continue   # touched since the first read
            build.finished_at = now
            queue.retire_token(build)
            questions.cancel_pending(s, build_id)
            lifecycle.transition(s, build, BuildStatus.cancelled, title=title, reason="idle",
                                 idle_days=days)
            events.append(s, build_id, EventKind.cancelled, title, {"by": None, "reason": "idle"})
            done.append(build_id)
    if done:
        log.info("intake_idle_cancelled", extra={"count": len(done), "idle_days": days})
    done += _cancel_idle_plans(now, cutoff, days)
    return done


def idle_plan_title(days: float) -> str:
    n = int(days) if float(days).is_integer() else days
    return f"Cancelled — nobody approved the plan for {n} day{'' if n == 1 else 's'}"


def _cancel_idle_plans(now: datetime, cutoff: datetime, days: float) -> list[str]:
    """Round 2 R3: a repo change's plan nobody approved (or revised) for ``CODE0_INTAKE_IDLE_DAYS`` is
    cancelled — a plan is never approved by a timeout, only a person's approval moves it on. Each build is
    re-checked under its row lock (an approval racing the sweep wins)."""
    def idle():
        return select(Build.id).where(Build.status == BuildStatus.awaiting_approval.value,
                                      Build.updated_at < cutoff)

    with session_scope() as s:
        ids = list(s.execute(idle().order_by(Build.updated_at)).scalars())
    done: list[str] = []
    title = idle_plan_title(days)
    for build_id in ids:
        with session_scope() as s:
            build = queue.lock_build(s, build_id)
            if build is None or build.status != BuildStatus.awaiting_approval:
                continue
            if s.execute(idle().where(Build.id == build_id)).first() is None:
                continue
            build.finished_at = now
            queue.retire_token(build)
            questions.cancel_pending(s, build_id)
            lifecycle.transition(s, build, BuildStatus.cancelled, title=title, reason="idle",
                                 idle_days=days)
            events.append(s, build_id, EventKind.cancelled, title, {"by": None, "reason": "idle"})
            done.append(build_id)
    if done:
        log.info("plan_idle_cancelled", extra={"count": len(done), "idle_days": days})
    return done
