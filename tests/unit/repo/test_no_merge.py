"""R3-G required test 10 — code0 never merges, never deletes a repo or a branch, never edits a repo's settings
or branch protection, never force-pushes: a static scan of ``src/code0/`` plus the shape of ``GitHubClient``."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from code0.export.github import GitHubClient, HttpGitHubClient

SRC = Path(__file__).resolve().parents[3] / "src" / "code0"

# (name, pattern) — checked line by line over every ``*.py`` under src/code0 (comments and docstrings included:
# a path like "/merge" must not appear anywhere, not even as an example)
FORBIDDEN = [
    ("a /merge endpoint", re.compile(r"/merge\b")),
    ("DELETE to /repos/", re.compile(r"""DELETE["'\s,)(]+[^\n]*?/repos/""")),
    ("a repo-settings PATCH", re.compile(r"""PATCH["'\s,)(]+f?["'][^"'\n]*?/repos/(?![^"'\n]*?/pulls/)""")),
    ("branch protection", re.compile(r"branches/[^\s\"']*/protection")),
    ("--force", re.compile(r"--force\b")),
    ("--force-with-lease", re.compile(r"force-with-lease")),
]
# The words in a client method name that would give code0 a destructive power
BAD_METHOD_WORDS = ("merge", "delete", "protect", "force", "remove")


def _sources():
    for path in sorted(SRC.rglob("*.py")):
        yield path, path.read_text(encoding="utf-8")


def test_the_scan_sees_the_whole_source_tree():
    files = [p for p, _ in _sources()]
    assert len(files) > 100 and any(p.name == "publish.py" for p in files)


def test_no_source_line_merges_deletes_protects_or_forces():
    hits = []
    for path, text in _sources():
        for n, line in enumerate(text.splitlines(), start=1):
            for what, pattern in FORBIDDEN:
                if pattern.search(line):
                    hits.append(f"{path.relative_to(SRC)}:{n} {what}: {line.strip()[:100]}")
    assert not hits, "\n".join(hits)


def test_the_patterns_do_catch_what_they_forbid():
    samples = {
        "a /merge endpoint": 'client.put(f"/repos/o/r/pulls/1/merge")',
        "DELETE to /repos/": 'self._request("DELETE", f"/repos/{o}/{r}")',
        "a repo-settings PATCH": 'self._request("PATCH", f"/repos/{o}/{r}", json={})',
        "branch protection": 'f"/repos/o/r/branches/main/protection"',
        "--force": '["git", "push", "--force", url]',
    }
    for what, line in samples.items():
        assert any(p.search(line) for name, p in FORBIDDEN if name == what), what
    ok = 'self._request("PATCH", f"{self._repo_path(full_name)}/pulls/{int(number)}", json={"body": body})'
    assert not any(p.search(ok) for _, p in FORBIDDEN), "a PR body PATCH is the one allowed PATCH"


def test_the_github_client_has_no_merge_delete_or_protect_method():
    names = {n for n, _ in inspect.getmembers(HttpGitHubClient, inspect.isfunction)}
    names |= {n for n in dir(GitHubClient) if not n.startswith("_")}
    bad = sorted(n for n in names if any(w in n.lower() for w in BAD_METHOD_WORDS))
    assert not bad, bad
    # the only write methods are the ones the feature needs
    writers = {"create_repo", "create_pull_request", "update_pull_request"}
    assert writers <= names


def test_update_pull_request_sends_only_the_body():
    source = inspect.getsource(HttpGitHubClient.update_pull_request)
    assert 'json={"body": body}' in source and "state" not in source.split('json=')[1].split(")")[0]
