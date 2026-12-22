"""The repo-change data shapes (spec/agent.md §4.11; spec/architecture.md → Interfaces "Round 2 R3").

Pure pydantic, DB-free: the worker (which holds no database) imports it, and the service validates the
same shapes again. ``RepoPlan`` is the plan session's output (what an editor approves); ``TestRun`` /
``ShotPair`` / ``RepoResult`` are the change session's. ``extract_plan`` / ``extract_summary`` pull them
out of the CLI's final text.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator, model_validator

PLAN_BEGIN, PLAN_END = "CODE0_PLAN_BEGIN", "CODE0_PLAN_END"
SUMMARY_BEGIN, SUMMARY_END = "CODE0_SUMMARY_BEGIN", "CODE0_SUMMARY_END"
SUMMARY_MAX = 1500
MAX_ERRORS, ERROR_MAX = 10, 200
MOCK_HTML_MAX = 60_000

_FENCE_RE = re.compile(r"```json[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)
_FORBIDDEN_PREFIXES = (".github/workflows", ".code0")


def _one_line(value: str | None, what: str) -> str | None:
    if value is None:
        return None
    if "\n" in value or "\r" in value:
        raise ValueError(f"{what} must be a single line")
    if not value.strip():
        raise ValueError(f"{what} must not be blank (use null)")
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


_CHANGE_ALIASES = {
    "add": "add", "added": "add", "create": "add", "created": "add", "new": "add",
    "modify": "modify", "modified": "modify", "update": "modify", "updated": "modify", "edit": "modify",
    "edited": "modify", "change": "modify", "changed": "modify",
    "delete": "delete", "deleted": "delete", "remove": "delete", "removed": "delete",
}


def _clip_text(v: object, n: int) -> object:
    """Prose fields are clipped, not refused: a real plan failed only because its summary ran long."""
    return v if not isinstance(v, str) or len(v) <= n else v[: n - 1].rstrip() + "…"


class PlanFile(_Strict):
    path: str = Field(min_length=1, max_length=300)
    change: Literal["add", "modify", "delete"]
    why: str = Field(max_length=300)

    @model_validator(mode="before")
    @classmethod
    def _lenient(cls, v: object) -> object:
        # Real models write "create"/"update"/"remove"; map the obvious synonyms instead of failing the plan.
        if isinstance(v, dict):
            v = dict(v)
            c = v.get("change")
            if isinstance(c, str):
                v["change"] = _CHANGE_ALIASES.get(c.strip().lower(), c)
            v["why"] = _clip_text(v.get("why", ""), 300)
        return v

    @field_validator("path")
    @classmethod
    def _safe_path(cls, v: str) -> str:
        if "\x00" in v:
            raise ValueError("path must not contain NUL")
        if "\\" in v:
            raise ValueError("path must not contain a backslash")
        if v.startswith("/"):
            raise ValueError("path must be relative to the repository root")
        parts = v.split("/")
        if ".." in parts:
            raise ValueError("path must not contain '..'")
        norm = "/".join(p for p in parts if p not in ("", "."))
        if not norm:
            raise ValueError("path must name a file")
        for forbidden in _FORBIDDEN_PREFIXES:
            if norm == forbidden or norm.startswith(forbidden + "/"):
                raise ValueError(f"path must not be under {forbidden}/ (code0 never changes it)")
        return v


class PlanPage(_Strict):
    path: str = Field(min_length=1, max_length=200)
    label: str = Field(default="", max_length=80)

    @model_validator(mode="before")
    @classmethod
    def _accept_bare_path(cls, v: object) -> object:
        # Real models sometimes write a page as a bare "/path" string; accept it (label defaults to the path).
        return {"path": v} if isinstance(v, str) else v

    @model_validator(mode="after")
    def _default_label(self) -> "PlanPage":
        if not self.label.strip():
            self.label = self.path[:80]
        return self

    @field_validator("path")
    @classmethod
    def _url_path(cls, v: str) -> str:
        if not v.startswith("/"):
            raise ValueError("page path must start with '/'")
        if re.search(r"\s", v):
            raise ValueError("page path must not contain whitespace")
        return v


class RepoPlan(_Strict):
    summary: str = Field(min_length=10, max_length=300)
    approach: str = Field(min_length=20, max_length=4000)
    files: list[PlanFile] = Field(min_length=1, max_length=50)
    risks: list[str] = Field(default_factory=list, max_length=10)
    questions: list[str] = Field(default_factory=list, max_length=5)
    test_command: str | None = Field(default=None, max_length=300)
    test_reason: str = Field(default="", max_length=300)
    ui_change: StrictBool = False
    pages: list[PlanPage] = Field(default_factory=list, max_length=5)
    app_command: str | None = Field(default=None, max_length=300)
    mock_html: str | None = Field(default=None, max_length=MOCK_HTML_MAX)

    @model_validator(mode="before")
    @classmethod
    def _lenient(cls, v: object) -> object:
        # Format slips in prose (a long or wrapped summary, a long risk) are fixed here, not bounced back to
        # the model: a live build (b_ehdkvhjd7y) failed plan_invalid on exactly these.
        if not isinstance(v, dict):
            return v
        v = dict(v)
        if isinstance(v.get("summary"), str):
            v["summary"] = _clip_text(" ".join(v["summary"].split()), 300)
        v["approach"] = _clip_text(v.get("approach"), 4000)
        v["test_reason"] = _clip_text(v.get("test_reason", ""), 300)
        for key, most in (("risks", 10), ("questions", 5)):
            items = v.get(key)
            if isinstance(items, list):
                v[key] = [_clip_text(x, 300) for x in items[:most]]
        return v

    @field_validator("summary")
    @classmethod
    def _summary_line(cls, v: str) -> str:
        return _one_line(v, "summary")  # type: ignore[return-value]

    @field_validator("risks", "questions")
    @classmethod
    def _short_items(cls, v: list[str]) -> list[str]:
        for item in v:
            if len(item) > 300:
                raise ValueError("each item must be at most 300 characters")
        return v

    @field_validator("test_command")
    @classmethod
    def _test_command_line(cls, v: str | None) -> str | None:
        return _one_line(v, "test_command")

    @field_validator("app_command")
    @classmethod
    def _app_command_line(cls, v: str | None) -> str | None:
        return _one_line(v, "app_command")

    @model_validator(mode="after")
    def _check(self) -> RepoPlan:
        if self.ui_change and self.mock_html is None:
            raise ValueError("mock_html is required when ui_change is true")
        return self


class TestRun(BaseModel):
    __test__ = False   # not a pytest class
    command: str | None = None
    status: Literal["passed", "failed", "not_run", "none"]
    exit_code: int | None = None
    passed: int | None = None
    failed: int | None = None
    errors: int | None = None
    duration_s: float = 0.0
    tail: str = ""
    note: str | None = None
    # ids of the failing tests the worker could read from the output (pytest / unittest); empty = unknown.
    # Worker-only working data: the service does not store it.
    failed_ids: list[str] = Field(default_factory=list)
    # failures that were already there before the change (baseline run on base_sha); None = not checked
    pre_existing: int | None = None
    pre_existing_ids: list[str] = Field(default_factory=list)      # at most PRE_EXISTING_IDS_MAX of them


PRE_EXISTING_IDS_MAX = 20


class ShotPair(BaseModel):
    label: str
    path: str
    before_key: str
    after_key: str


class RepoResult(BaseModel):
    head_sha: str
    summary: str
    risks: list[str] = Field(default_factory=list)
    tests: TestRun
    shots: list[ShotPair] = Field(default_factory=list)
    shots_note: str | None = None


# ---- extraction ------------------------------------------------------------------------------------


def _between_last_markers(text: str, begin: str, end: str) -> str | None:
    """The text between the last ``begin`` that has an ``end`` after it, and that ``end``."""
    pos = len(text)
    while True:
        b = text.rfind(begin, 0, pos)
        if b < 0:
            return None
        start = b + len(begin)
        e = text.find(end, start)
        if e >= 0:
            return text[start:e]
        pos = b


def _clip(msg: str) -> str:
    msg = " ".join(msg.split())
    return msg if len(msg) <= ERROR_MAX else msg[: ERROR_MAX - 1] + "…"


def _validation_errors(e: ValidationError) -> list[str]:
    out = []
    for err in e.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        msg = str(err.get("msg", "invalid")).removeprefix("Value error, ")
        out.append(_clip(f"{loc}: {msg}" if loc else msg))
        if len(out) >= MAX_ERRORS:
            break
    return out


def extract_plan(text: str) -> tuple[RepoPlan | None, list[str]]:
    """``(plan, [])`` or ``(None, errors)`` (≤ 10 errors of ≤ 200 chars). The JSON is taken from the last
    ``CODE0_PLAN_BEGIN … CODE0_PLAN_END`` pair, else the last ```` ```json ```` fence, else the whole text."""
    text = text or ""
    raw = _between_last_markers(text, PLAN_BEGIN, PLAN_END)
    if raw is None:
        fences = _FENCE_RE.findall(text)
        raw = fences[-1] if fences else text
    raw = raw.strip()
    if not raw:
        return None, ["no plan found: expected JSON between CODE0_PLAN_BEGIN and CODE0_PLAN_END"]
    try:
        data: Any = json.loads(raw)
    except ValueError as e:
        return None, [_clip(f"the plan is not valid JSON: {e}")]
    if not isinstance(data, dict):
        return None, ["the plan must be a JSON object"]
    try:
        return RepoPlan.model_validate(data), []
    except ValidationError as e:
        return None, _validation_errors(e) or ["the plan is invalid"]


def extract_summary(text: str) -> str | None:
    """The text between the last ``CODE0_SUMMARY_BEGIN … CODE0_SUMMARY_END`` pair (≤ 1500 chars), or None."""
    body = _between_last_markers(text or "", SUMMARY_BEGIN, SUMMARY_END)
    if body is None:
        return None
    body = body.strip()
    if not body:
        return None
    return body if len(body) <= SUMMARY_MAX else body[:SUMMARY_MAX].rstrip()
