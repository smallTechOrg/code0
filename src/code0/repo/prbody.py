"""The pull request body (R3-G; spec/architecture.md → "The PR body"): deterministic, no LLM.

Sections in order: Summary, Changes, Tests, Risks, Screenshots, Preview, CI, then the footer and the
``<!-- code0:change:<build id> -->`` marker. Everything a person or the repository typed (the request, the
plan, the summary, risks, notes, page labels and paths, file paths, the test output) is **text**, never
markup: ``<`` / ``>`` become ``&lt;`` / ``&gt;``, ``@name`` becomes ``@<zero-width space>name`` (no mentions),
a path or command goes in a code span longer than any backtick run inside it, and the test tail in a fence
longer than any backtick run inside it. A screenshot's *path* is only ever such text — the only links are
code0's own ``CODE0_PUBLIC_URL/shots/<id>/<key>/<name>`` pictures and an ``https://`` preview URL.

The whole body is at most ``BODY_MAX`` (60 000) characters (GitHub's limit is 65 536): the test tail is cut
first, then the changes list, then the rest of the lists.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import TYPE_CHECKING, Any

from code0.db.models import utcnow

if TYPE_CHECKING:  # pragma: no cover
    from code0.db.models import Build, RepoChange

BODY_MAX = 60_000
CHANGES_MAX = 100
TAIL_MAX = 8000
ZWSP = "​"
FOOTER = "Opened by code0 for {team}. code0 never merges — review and merge it yourself."
MARKER = "<!-- code0:change:{id} -->"
NO_PREVIEW_YET = ("No preview deploy reported yet — code0 checks the repo's deployments and statuses for "
                  "30 minutes.")
NO_PREVIEW = "This repo's CI didn't report a preview deploy."
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_MENTION = re.compile(r"@(?=[A-Za-z0-9_])")
_BACKTICKS = re.compile(r"`+")
_SHOT_RE = re.compile(r"^builds/(?P<id>[^/]+)/shots/(?P<name>(?:before|after)-[1-5]\.png)$")
_NAME_STATUS = {"A": "added", "M": "modified", "D": "deleted", "T": "type changed", "R": "renamed",
                "C": "copied"}


_MD_PUNCT = re.compile(r"([\\\[\]()#*_|`])")
_LEADING = re.compile(r"(?m)^([ \t]*)([-+>])")
_HASH_REF = re.compile(r"\\#(?=\d)")


def escape(text: Any) -> str:
    """Untrusted text as plain text in Markdown (never markup): control characters dropped; ``&`` first, then
    ``<`` / ``>`` → entities; Markdown punctuation ``\\ [ ] ( ) # * _ |`` and backticks backslash-escaped; a line's
    leading ``-`` / ``+`` / ``>`` escaped; ``#123`` / ``owner/repo#123`` cross-references broken with a
    zero-width space; ``@name`` gets one after the ``@`` (no mention)."""
    text = _CONTROL.sub("", str(text or "")).replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = _MD_PUNCT.sub(r"\\\1", text)
    text = _HASH_REF.sub("\\#" + ZWSP, text)
    text = _LEADING.sub(r"\1\\\2", text)
    return _MENTION.sub("@" + ZWSP, text)


def _line(text: Any, limit: int = 300) -> str:
    flat = " ".join(escape(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def code_span(text: Any, limit: int = 300) -> str:
    """``text`` as one inline code span whose delimiter is longer than any backtick run inside it."""
    flat = " ".join(_CONTROL.sub("", str(text or "")).split())
    flat = flat if len(flat) <= limit else flat[: limit - 1] + "…"
    longest = max((len(m.group()) for m in _BACKTICKS.finditer(flat)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if flat.startswith("`") or flat.endswith("`") else ""
    return f"{fence}{pad}{flat}{pad}{fence}"


def fence_for(text: str) -> str:
    longest = max((len(m.group()) for m in _BACKTICKS.finditer(text)), default=0)
    return "`" * max(3, longest + 1)


def quote(text: Any, limit: int = 1500) -> str:
    body = escape(text).strip()
    body = body if len(body) <= limit else body[: limit - 1].rstrip() + "…"
    return "\n".join(f"> {ln}" if ln.strip() else ">" for ln in body.splitlines()) or ">"


def _date(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d") if value is not None else "an earlier date"


def _clock(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%H:%M UTC")
    except ValueError:
        return None


def public_https_url(url: Any) -> str | None:
    """An ``https://`` URL with nothing in it that could break out of a Markdown link or HTML."""
    if not isinstance(url, str) or not url.startswith("https://") or len(url) > 500:
        return None
    if re.search(r"[\s<>\"'`()\[\]\\]", url) or "@" in url.split("/", 3)[2]:
        return None
    return url


def plan_page_paths(plan: Any) -> dict[str, str]:
    """``{path: label}`` of the approved plan's pages."""
    pages = plan.get("pages") if isinstance(plan, dict) else None
    out: dict[str, str] = {}
    for p in pages if isinstance(pages, list) else []:
        if isinstance(p, dict) and isinstance(p.get("path"), str):
            out.setdefault(p["path"], str(p.get("label") or p["path"]))
    return out


def screenshot_rows(change: RepoChange) -> list[dict[str, str]]:
    """The result's shot pairs that belong to this build **and** to a page of the approved plan (a path is
    never trusted: the worker chose it), as ``{path, label, before, after}`` (the two picture names)."""
    result = change.result if isinstance(change.result, dict) else {}
    pages = plan_page_paths(change.plan)
    rows: list[dict[str, str]] = []
    for pair in result.get("shots") or []:
        if not isinstance(pair, dict) or pair.get("path") not in pages:
            continue
        b, a = (_SHOT_RE.match(str(pair.get(k) or "")) for k in ("before_key", "after_key"))
        if not (b and a and b["id"] == change.build_id == a["id"]
                and b["name"].startswith("before-") and a["name"].startswith("after-")):
            continue
        rows.append({"path": pair["path"], "label": pages[pair["path"]], "before": b["name"],
                     "after": a["name"]})
    return rows


def _shot_url(public_url: str, change: RepoChange, name: str) -> str:
    return f"{public_url.rstrip('/')}/shots/{change.build_id}/{change.shots_key}/{name}"


def _changes_lines(change: RepoChange, changes: list[tuple[str, str]] | None, limit: int) -> list[str]:
    plan = change.plan if isinstance(change.plan, dict) else {}
    why = {f.get("path"): f.get("why") for f in plan.get("files") or [] if isinstance(f, dict)}
    if changes is None:
        letter = {"add": "A", "modify": "M", "delete": "D"}
        changes = [(letter.get(str(f.get("change")), "M"), str(f.get("path"))) for f in plan.get("files") or []
                   if isinstance(f, dict)]
    lines = []
    for status, path in changes[:limit]:
        reason = why.get(path)
        what = _NAME_STATUS.get(status[:1], "changed")
        lines.append(f"- {code_span(path, 200)} — {what}" + (f": {_line(reason, 200)}" if reason else ""))
    if len(changes) > limit:
        lines.append(f"- … and {len(changes) - limit} more files")
    return lines or ["- No file changes were recorded."]


def _tests_lines(change: RepoChange, tail_limit: int) -> list[str]:
    result = change.result if isinstance(change.result, dict) else {}
    t = result.get("tests") if isinstance(result.get("tests"), dict) else {}
    status = t.get("status")
    note = _line(t.get("note"), 300) if t.get("note") else None
    pre = t.get("pre_existing") if isinstance(t.get("pre_existing"), int) and not isinstance(t.get("pre_existing"), bool) else 0
    if status == "passed" and pre:
        passed = t.get("passed")
        head = (f"**Passed** — {passed} passed; " if isinstance(passed, int) else "**Passed** — ") + \
            f"{pre} {'were' if pre != 1 else 'was'} already failing before this change (not touched)"
    elif status == "passed":
        head = "**Passed**"
    elif status == "failed":
        head = "**Failed** — this pull request is a draft until the tests pass."
    elif status == "not_run":
        head = "**Not run**" + (f" — {note}" if note else "")
    else:
        rule = ((change.detected_test or {}).get("rule") if isinstance(change.detected_test, dict) else None)
        head = "**No tests found**" + (f" — {_line(rule, 300)}" if rule else "")
    lines = [head]
    if t.get("command"):
        lines += ["", f"Command: {code_span(t['command'])}"]
    counts = [f"{t[k]} {label}" for k, label in (("passed", "passed"), ("failed", "failed"), ("errors", "errors"))
              if isinstance(t.get(k), int) and not isinstance(t.get(k), bool)]
    dur = t.get("duration_s")
    if counts or (isinstance(dur, (int, float)) and dur):
        extra = f" · {float(dur):.1f} s" if isinstance(dur, (int, float)) and dur else ""
        lines += ["", ", ".join(counts) + extra if counts else extra.lstrip(" ·")]
    ids = [i for i in (t.get("pre_existing_ids") or []) if isinstance(i, str)][:20]
    if pre and ids:
        lines += ["", "Already failing before this change:", ""]
        lines += [f"- {code_span(i, 200)}" for i in ids]
        if pre > len(ids):
            lines.append(f"- … and {pre - len(ids)} more")
    tail = str(t.get("tail") or "")
    tail = _CONTROL.sub("", tail).strip("\n")
    if tail and tail_limit > 0:
        tail = tail[-tail_limit:]
        fence = fence_for(tail)
        lines += ["", "<details><summary>Test output</summary>", "", f"{fence}text", tail, fence, "", "</details>"]
    return lines


def _ci_line(ci: Any) -> str:
    if not isinstance(ci, dict) or not isinstance(ci.get("total"), int):
        return "No checks reported yet."
    total, ok, pending = ci["total"], int(ci.get("success") or 0), int(ci.get("pending") or 0)
    failed = int(ci.get("failed") or 0)
    parts = [f"{ok} passed"]
    if pending:
        parts.append(f"{pending} pending")
    if failed:
        parts.append(f"{failed} failed")
    when = _clock(ci.get("updated_at"))
    return f"{total} check{'' if total == 1 else 's'}: {', '.join(parts)}" + (f" · updated {when}" if when else "")


def _build(change: RepoChange, build: Build, *, requester: str, approver: str | None, team: str,
           public_url: str, changes: list[tuple[str, str]] | None, tail_limit: int, changes_limit: int,
           now: datetime) -> str:
    plan = change.plan if isinstance(change.plan, dict) else {}
    result = change.result if isinstance(change.result, dict) else {}
    summary = result.get("summary") or plan.get("summary") or build.title or ""
    out = ["## Summary", "", quote(summary), "",
           f"Requested by {_line(requester, 100)} in code0 ({_line(team, 60)}):", "", quote(change.request), ""]
    if approver:
        out.append(f"Plan approved by {_line(approver, 100)} on {_date(change.approved_at)}.")
    else:
        out.append("Plan approved in code0.")
    out += ["", f"[Open this change in code0]({public_url.rstrip('/')}/b/{build.id})", "",
            "## Changes", "", *_changes_lines(change, changes, changes_limit), "",
            "## Tests", "", *_tests_lines(change, tail_limit), ""]
    risks = [r for r in result.get("risks") or [] if isinstance(r, str) and r.strip()] \
        or [r for r in plan.get("risks") or [] if isinstance(r, str) and r.strip()]
    out += ["## Risks", ""]
    out += [f"- {_line(r)}" for r in risks[:10]] or ["- None reported."]
    out += ["", "## Screenshots", ""]
    rows = screenshot_rows(change)
    if rows:
        out += ["| Page | Before | After |", "| --- | --- | --- |"]
        for row in rows:
            out.append(f"| {_line(row['label'], 80)} {code_span(row['path'], 120)} | "
                       f"![before]({_shot_url(public_url, change, row['before'])}) | "
                       f"![after]({_shot_url(public_url, change, row['after'])}) |")
    else:
        reason = result.get("shots_note") or ("this change doesn't change a page." if not plan_page_paths(plan)
                                              else "no reason was recorded.")
        out.append(f"Screenshots weren't taken: {_line(reason, 300).rstrip('.')}.")
    out += ["", "## Preview", ""]
    preview = public_https_url(change.preview_url)
    if preview:
        out.append(f"<{preview}>")
    elif change.watch_note:
        out.append(_line(change.watch_note, 300))
    elif change.watch_until is not None and change.next_watch_at is None:
        out.append(NO_PREVIEW)
    else:
        out.append(NO_PREVIEW_YET)
    out += ["", "## CI", "", _ci_line(change.ci), "", "---", FOOTER.format(team=_line(team, 60)),
            MARKER.format(id=build.id)]
    return "\n".join(out) + "\n"


def render(change: RepoChange, build: Build, *, requester: str, approver: str | None, team: str,
           public_url: str, changes: list[tuple[str, str]] | None = None, now: datetime | None = None) -> str:
    """The body for ``change`` (``change.result`` holds the session's summary / tests / shots, ``change.plan``
    the approved plan). ``changes`` = ``(git name-status letter, path)`` pairs (default: the plan's files).
    ≤ ``BODY_MAX`` characters: the test tail is cut first, then the changes list."""
    now = now or utcnow()
    kw: dict[str, Any] = dict(requester=requester, approver=approver, team=team, public_url=public_url,
                              changes=changes, now=now)
    tail_limit, changes_limit = TAIL_MAX, CHANGES_MAX
    body = _build(change, build, tail_limit=tail_limit, changes_limit=changes_limit, **kw)
    while len(body) > BODY_MAX and tail_limit > 0:
        tail_limit = max(0, tail_limit - max(500, len(body) - BODY_MAX))
        body = _build(change, build, tail_limit=tail_limit, changes_limit=changes_limit, **kw)
    while len(body) > BODY_MAX and changes_limit > 0:
        changes_limit //= 2
        body = _build(change, build, tail_limit=0, changes_limit=changes_limit, **kw)
    if len(body) > BODY_MAX:     # pathological text elsewhere: keep the footer, cut the middle
        keep = MARKER.format(id=build.id)
        body = body[: BODY_MAX - len(keep) - 2].rstrip() + "\n" + keep + "\n"
    return body
