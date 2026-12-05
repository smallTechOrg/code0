"""Tiny, deterministic shell-command scanner for the highlight rules (spec/agent.md §6).

Not a shell parser — just enough structure to answer three questions about a Bash tool call without
being fooled by file contents written through heredocs or by words inside quoted strings:

* does any simple command actually *run* a check runner (pytest, alembic upgrade, ruff, …)?  → gate
* does any simple command run ``git commit`` — and with which subject line?                    → commit
* which files does it create via redirects / ``tee`` (relative to in-command ``cd``)?           → spec activity

Heredoc bodies are removed from the scanned text (and kept aside for ``git commit -F -`` /
``-m "$(cat <<'EOF' … EOF)"``); backslash-newline continuations are joined.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from dataclasses import dataclass, field

HEREDOC_RE = re.compile(r"""(?<!<)<<(?!<)-?\s*(?:'([^']+)'|"([^"]+)"|\\?([A-Za-z_][A-Za-z0-9_]*))""")
ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
REDIRECT_RE = re.compile(r"""(?<![<>&\d])>>?\|?\s*("[^"]*"|'[^']*'|[^\s;&|<>()]+)""")
MSG_OPT_RE = re.compile(r"""(?<![^\s])(?:--message(?:=|\s+)|-[a-zA-Z]*m(?:\s+|(?=["'$])|=))""")
FILE_STDIN_RE = re.compile(r"""(?<![^\s])(?:--file(?:=|\s+)|-[a-zA-Z]*F\s*)-(?=\s|$)""")

LEADING_WORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!", "{", "builtin"})


@dataclass(frozen=True)
class Wrapper:
    """A command that runs another command after its own options: ``env -u X cmd``, ``nice -n 5 cmd``.

    ``short``/``long`` are the options that take a value (``-u NAME``, ``-uNAME``, ``--unset NAME``,
    ``--unset=NAME``); every other ``-x``/``--xyz`` word is a flag. ``operands`` = positional words
    before the command (``timeout``'s duration). ``lookup`` = short flags that make it *not* run the
    command (``command -v pytest``, ``sudo -l pytest``) — anywhere in a cluster (``command -pv``) before a
    value-taking option; ``lookup_long`` = their long forms (``sudo --list``)."""
    short: str = ""
    long: frozenset[str] = frozenset()
    operands: int = 0
    lookup: str = ""
    lookup_long: frozenset[str] = frozenset()


WRAPPERS: dict[str, Wrapper] = {
    "env": Wrapper("uCS", frozenset({"--unset", "--chdir", "--split-string", "--block-signal",
                                     "--default-signal", "--ignore-signal"})),
    "timeout": Wrapper("sk", frozenset({"--signal", "--kill-after"}), operands=1),
    "nice": Wrapper("n", frozenset({"--adjustment"})),
    "time": Wrapper("of", frozenset({"--output", "--format"})),
    "sudo": Wrapper("ugCDhprtTU", frozenset({"--user", "--group", "--close-from", "--chdir", "--host",
                                              "--prompt", "--role", "--type", "--command-timeout",
                                              "--other-user"}),
                 # -l list, -v validate, -K remove timestamp, -V version: none runs the command. (-k with
                 # a command still runs it — it only ignores cached credentials — so it is not a lookup.)
                 lookup="lvKV", lookup_long=frozenset({"--list", "--validate", "--remove-timestamp",
                                                       "--version"})),
    "nohup": Wrapper(),
    "command": Wrapper(lookup="vV"),
    "exec": Wrapper("a"),
    "stdbuf": Wrapper("ioe", frozenset({"--input", "--output", "--error"})),
    "xargs": Wrapper("nLPsIEdaR", frozenset({"--max-args", "--max-lines", "--max-procs", "--max-chars",
                                             "--replace", "--eof", "--delimiter", "--arg-file",
                                             "--process-slot-var"})),
}
RUN_PREFIXES = {("uv", "run"), ("poetry", "run"), ("pipenv", "run"), ("pdm", "run"),
                ("hatch", "run"), ("rye", "run"), ("pnpm", "exec"), ("npm", "exec")}
ONE_WORD_PREFIXES = frozenset({"uvx", "npx", "bunx", "pnpx"})
PREFIX_OPTS_WITH_VALUE = frozenset({"--with", "--extra", "--group", "--python", "-p", "--directory",
                                    "--project", "--env-file", "--package", "-e", "--env"})
CHECK_RUNNERS = frozenset({"pytest", "py.test", "ruff", "mypy", "pyright", "tox", "nox"})
ALEMBIC_CHECKS = frozenset({"upgrade", "check", "current"})
JS_RUNNERS = frozenset({"npm", "pnpm", "yarn", "bun"})
TASK_RUNNERS = frozenset({"make", "just"})
TASK_TARGETS = frozenset({"test", "tests", "check", "gate", "lint", "e2e", "verify"})


@dataclass
class ShellView:
    text: str                                   # heredoc bodies removed, continuations joined
    heredocs: list[tuple[int, str]] = field(default_factory=list)  # (marker offset in text, body)


@dataclass(frozen=True)
class Segment:
    start: int
    text: str
    words: list[str]


def view(command: str) -> ShellView:
    """Strip heredoc bodies (kept aside, in marker order) and join backslash-newline continuations."""
    lines = (command or "").split("\n")
    out: list[str] = []
    bodies: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        out.append(line)
        for m in HEREDOC_RE.finditer(line):
            term = m.group(1) or m.group(2) or m.group(3)
            body: list[str] = []
            while i < len(lines):
                cur = lines[i]
                i += 1
                if cur.strip() == term:
                    break
                body.append(cur)
            bodies.append("\n".join(body))
    text = "\n".join(out).replace("\\\n", " ")
    markers = [m.start() for m in HEREDOC_RE.finditer(text)]
    return ShellView(text, list(zip(markers, bodies, strict=False)))


def _split(text: str) -> list[tuple[int, str]]:
    """Quote-aware split into simple commands at unquoted ; & | newline ( ) and backticks."""
    parts: list[tuple[int, str]] = []
    start = 0
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
        elif quote == '"':
            if ch == "\\":
                i += 1
            elif ch == '"':
                quote = None
        elif ch == "\\":
            i += 1
        elif ch in "'\"":
            quote = ch
        elif ch in ";&|\n()`":
            if ch == "&" and i > 0 and text[i - 1] in "<>":
                i += 1  # 2>&1, >&2 — part of a redirect, not a separator
                continue
            parts.append((start, text[start:i]))
            start = i + 1
        i += 1
    parts.append((start, text[start:]))
    return [(s, t) for s, t in parts if t.strip()]


def _words(seg: str) -> list[str]:
    try:
        return shlex.split(seg, comments=False, posix=True)
    except ValueError:
        return seg.split()


def segments(text: str) -> list[Segment]:
    return [Segment(s, t, _words(t)) for s, t in _split(text)]


def _strip_wrapper(w: list[str]) -> list[str] | None:
    """``w`` minus its leading wrapper (``env``, ``timeout``, ``sudo``, …), that wrapper's options and
    their values, and its operands; ``None`` when the options make it a lookup (``command -v``,
    ``command -pv``, ``sudo -l``)."""
    spec = WRAPPERS[posixpath.basename(w[0])]
    name = posixpath.basename(w[0])
    w = w[1:]
    while w:
        word = w[0]
        if word == "--":
            w.pop(0)
            break
        if name == "env" and word == "-":           # ``env -`` == ``env -i``
            w.pop(0)
            continue
        if not word.startswith("-") or word == "-":
            break
        w.pop(0)
        if word.startswith("--"):
            opt, eq, value = word.partition("=")
            if opt in spec.lookup_long:
                return None
            if opt in spec.long and not eq and w:
                value = w.pop(0)
            if name == "env" and opt == "--split-string":
                w = _words(value) + w
            continue
        for k, ch in enumerate(word[1:], start=1):  # a cluster: ``-Eu ci``, ``-uNAME``, ``-oL``, ``-pv``
            if ch in spec.lookup:
                return None
            if ch in spec.short:
                value = word[k + 1:] or (w.pop(0) if w else "")
                if name == "env" and ch == "S":
                    w = _words(value) + w
                break
    for _ in range(spec.operands):
        if w and not ASSIGN_RE.match(w[0]):
            w.pop(0)
    return w


def command_words(words: list[str]) -> list[str]:
    """Drop shell keywords, env assignments, wrappers with their options (``env -u X``,
    ``timeout -s KILL 60``, ``nice -n 5``, ``sudo -u ci``, ``xargs -n 1``, …) and runner prefixes (``uv run``, ``npx``,
    ``python -m``); the first remaining word is reduced to its basename (``.venv/bin/pytest``)."""
    w = list(words)
    changed = True
    while w and changed:
        changed = False
        while w and (w[0] in LEADING_WORDS or ASSIGN_RE.match(w[0])):
            w.pop(0)
            changed = True
        if w and posixpath.basename(w[0]) in WRAPPERS:
            rest = _strip_wrapper(w)
            if rest is None:
                break  # ``command -v pytest`` — a lookup, not a run; the wrapper stays the head
            w = rest
            changed = True
        if len(w) >= 2 and (posixpath.basename(w[0]), w[1]) in RUN_PREFIXES:
            del w[:2]
            while w and w[0].startswith("-"):
                opt = w.pop(0)
                if opt in PREFIX_OPTS_WITH_VALUE and w:
                    w.pop(0)
            changed = True
        if w and posixpath.basename(w[0]) in ONE_WORD_PREFIXES:
            w.pop(0)
            while w and w[0].startswith("-"):
                w.pop(0)
            changed = True
        if w and re.fullmatch(r"python(\d+(\.\d+)?)?", posixpath.basename(w[0])):
            j = 1
            while j < len(w) and w[j].startswith("-") and w[j] != "-m":
                j += 1
            if j + 1 < len(w) and w[j] == "-m":
                w = w[j + 1:]
                changed = True
    if w:
        w[0] = posixpath.basename(w[0])
    return w


def is_check(words: list[str]) -> bool:
    w = command_words(words)
    if not w:
        return False
    head, rest = w[0], w[1:]
    if head in CHECK_RUNNERS:
        return True
    if head == "alembic":
        return any(a in ALEMBIC_CHECKS for a in rest)
    if head == "playwright":
        return "test" in rest[:2]
    if head in JS_RUNNERS and rest:
        if rest[0] == "test" or rest[0].startswith("test:"):
            return True
        return rest[0] == "run" and len(rest) > 1 and (rest[1] == "test" or rest[1].startswith("test:"))
    if head in TASK_RUNNERS:
        return bool(rest) and rest[0] in TASK_TARGETS
    return False


def _git_subcommand(words: list[str]) -> str | None:
    w = command_words(words)
    if not w or w[0] != "git":
        return None
    i = 1
    while i < len(w) and w[i].startswith("-"):
        i += 2 if w[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    return w[i] if i < len(w) else None


@dataclass(frozen=True)
class ShellInfo:
    is_gate: bool
    is_commit: bool
    written: tuple[str, ...]
    gate_command: str = ""   # the simple command that runs the check (for the highlight title)


def analyze(command: str) -> ShellInfo:
    v = view(command)
    segs = segments(v.text)
    is_commit = any(_git_subcommand(s.words) == "commit" for s in segs)
    gate = None if is_commit else next((s for s in segs if is_check(s.words)), None)
    return ShellInfo(gate is not None, is_commit, tuple(_written(segs)),
                     " ".join(gate.text.split()) if gate else "")


def _unquote(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "'\"":
        return token[1:-1]
    return token


def _written(segs: list[Segment]) -> list[str]:
    """Files created via ``>``/``>>``/``tee`` — joined with the in-command ``cd`` directory."""
    cwd = ""
    paths: list[str] = []
    for s in segs:
        w = command_words(s.words)
        if w and w[0] == "cd":
            target = w[1] if len(w) > 1 else "~"
            cwd = target if target.startswith(("/", "~")) else posixpath.normpath(
                posixpath.join(cwd or ".", target))
            continue
        targets = [_unquote(m.group(1)) for m in REDIRECT_RE.finditer(s.text)]
        if w and w[0] == "tee":
            targets += [a for a in w[1:] if not a.startswith("-")]
        for t in targets:
            if t.startswith("/dev/") or not t or t.startswith("$"):
                continue
            full = t if t.startswith(("/", "~")) or not cwd else posixpath.join(cwd, t)
            paths.append(posixpath.normpath(full))
    return paths


def _read_word(text: str) -> str:
    """Decode one shell word at the start of ``text`` (quotes, escapes, concatenation)."""
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch.isspace() or ch in ";&|<>()":
            if ch == "(" and out and out[-1] == "$":  # bare $( … ) — keep the marker
                out.append(ch)
                i += 1
                continue
            break
        if ch == "'":
            j = text.find("'", i + 1)
            j = len(text) if j < 0 else j
            out.append(text[i + 1:j])
            i = j + 1
        elif ch == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                if text[i] == "\\" and i + 1 < len(text) and text[i + 1] in '"\\$`\n':
                    i += 1
                out.append(text[i])
                i += 1
            i += 1
        elif ch == "\\" and i + 1 < len(text):
            out.append(text[i + 1])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _first_line(text: str) -> str | None:
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line
    return None


def commit_subject(command: str) -> str | None:
    """Subject line of the ``git commit`` in ``command``: ``-m``/``-qm``/``--message`` (any quoting,
    continuations), ``-m "$(cat <<'EOF' … EOF)"`` and ``-F -``/``--file=-`` fed by a heredoc."""
    v = view(command)
    for s in segments(v.text):
        if _git_subcommand(s.words) != "commit":
            continue
        idx = s.text.find("commit")
        tail = s.text[idx:]
        end = s.start + len(s.text)
        m = MSG_OPT_RE.search(tail)
        if m:
            raw = _read_word(tail[m.end():])
            if raw.startswith("$("):
                pos = s.start + idx + m.end()
                body = next((b for off, b in v.heredocs if pos <= off < end), None)
                line = _first_line(body or "")
            else:
                line = _first_line(raw)
            if line and not line.startswith("$"):
                return line
        if FILE_STDIN_RE.search(tail):
            body = next((b for off, b in v.heredocs if s.start <= off < end), None)
            line = _first_line(body or "")
            if line:
                return line
    return None
