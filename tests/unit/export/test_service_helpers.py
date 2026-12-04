"""Slice 4E — export naming, the scrubbed git env, redaction, and the download path filters."""

from __future__ import annotations

from pathlib import Path

import pytest

from code0.export import download, service
from code0.export.github import git_config_env, git_config_pairs


@pytest.mark.parametrize("title,slug", [
    ("Item list", "item-list"),
    ("Lunch Orders!! for the *team*", "lunch-orders-for-the-team"),
    ("  --Ünïcode café--  ", "n-code-caf"),
    ("", "app"),
    (None, "app"),
    ("!!!", "app"),
])
def test_slugify(title, slug):
    assert service.slugify(title) == slug


def test_repo_base_name_cuts_to_40_and_drops_b_prefix():
    assert service.repo_base_name("Item list", "b_abc123defg") == "item-list-abc123defg"
    long = service.repo_base_name("word " * 30, "b_xyz")
    slug, _, root = long.rpartition("-")
    assert root == "xyz" and len(slug) <= 40 and not slug.endswith("-")
    assert service.repo_base_name(None, "b_q") == "app-q"
    assert service.repo_base_name("x", "legacy") == "x-legacy"
    assert service.tag_name(3) == "code0-rev-3"


def test_git_env_is_scrubbed_and_never_prompts(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_TRACE", "1")
    monkeypatch.setenv("GIT_CURL_VERBOSE", "1")
    monkeypatch.setenv("GIT_ASKPASS", "/usr/bin/evil")
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "should-not-pass")
    env = service.git_env(Path(tmp_path), git_config_env([("http.x.extraHeader", "H")]))
    assert "GIT_TRACE" not in env and "GIT_CURL_VERBOSE" not in env
    assert env["GIT_ASKPASS"] == "" and env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"]
    assert not any("should-not-pass" in v for v in env.values())
    assert not any(k.startswith("CODE0_") for k in env)
    pairs = git_config_pairs(env)
    assert ("credential.helper", "") in pairs and ("http.followRedirects", "false") in pairs
    assert ("core.hooksPath", __import__("os").devnull) in pairs
    assert pairs[-1] == ("http.x.extraHeader", "H")     # the client's entries are appended last
    assert env["HOME"] == str(tmp_path)


def test_redact(settings, monkeypatch):
    from code0.config import get_settings, reset_settings

    text = "error: Authorization: Basic eC1hY2Nlc3M= failed\nfatal: tok_SECRET seen"
    assert "eC1hY2Nlc3M=" not in service.redact(text)
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "tok_SECRET")
    reset_settings()
    out = service.redact(text, get_settings())
    assert "tok_SECRET" not in out and "[redacted]" in out
    assert len(service.redact("x" * 5000)) == 600


def test_make_client_without_token_fails_plainly(settings):
    with pytest.raises(service.ExportFailed) as ei:
        service.make_client(settings)
    assert ei.value.message == "GitHub export isn't set up yet."


@pytest.mark.parametrize("path,ok", [
    ("code0.json", True),
    ("app/main.py", True),
    (".github/workflows/ci.yml", True),
    ("../evil", False),
    ("a/../../evil", False),
    ("/etc/passwd", False),
    ("a//b", False),
    ("./a", False),
    ("a\\b", False),
    ("C:/x", False),
    ("a/.git/config", False),
    (".GIT/hooks/x", False),
    ("a\x00b", False),
    ("a\nb", False),
    ("", False),
])
def test_safe_path(path, ok):
    assert download.safe_path(path) is ok


def test_parse_ls_tree_keeps_only_safe_regular_files():
    sha = "a" * 40
    rows = [
        f"100644 blob {sha}      12\tcode0.json",
        f"100755 blob {sha}       5\trun.sh",
        f"120000 blob {sha}      11\tlink",
        f"160000 commit {sha}       -\tsub",
        f"100644 blob {sha}       3\t../evil",
        f"100644 blob {sha}       3\t.code0/state.json",
        f"100644 blob {sha}       3\t.code0",
        f"100644 blob {sha}       3\tsrc/.code0/kept.txt",
        "garbage line",
    ]
    raw = ("\0".join(rows) + "\0").encode()
    entries, skipped = download.parse_ls_tree(raw)
    assert [(e.path, e.mode, e.size) for e in entries] == [
        ("code0.json", "100644", 12), ("run.sh", "100755", 5), ("src/.code0/kept.txt", "100644", 3)]
    assert skipped == 6


# ---- 4F follow-ups from the 4E audit ------------------------------------------------------------


class _Out:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 1):
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


class _Client:
    def push_env(self) -> dict[str, str]:
        return {}


def _push_with(monkeypatch, tmp_path, settings, stderr: str) -> str:
    monkeypatch.setattr(service, "run_git", lambda *a, **k: _Out(stderr=stderr))
    with pytest.raises(service.ExportFailed) as exc:
        service._push(_Client(), tmp_path, "https://x/r.git", "a" * 40, 1, tmp_path, settings, 5)
    return exc.value.message


@pytest.mark.parametrize("stderr,expected", [
    # a 5xx HTTP status from the remote → "unavailable"
    ("error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502\n"
     "fatal: the remote end hung up unexpectedly", service.PUSH_UNAVAILABLE),
    ("fatal: unable to access 'https://x/r.git/': The requested URL returned error: 503",
     service.PUSH_UNAVAILABLE),
    ("fatal: unable to access 'https://x/': Could not resolve host: x", service.PUSH_UNAVAILABLE),
    ("fatal: unable to access 'https://x/': Failed to connect to x port 443", service.PUSH_UNAVAILABLE),
    # progress counters that merely contain " 50" are NOT an outage (the old substring check said so)
    ("Enumerating objects: 50, done.\nWriting objects:  50% (25/50)\nerror: some odd failure",
     service.PUSH_FAILED),
    ("error: pack-objects died of signal 9 after 50 objects", service.PUSH_FAILED),
    ("fatal: unable to access 'https://x/': The requested URL returned error: 404", service.PUSH_FAILED),
    # the other classes are unchanged
    ("fatal: Authentication failed for 'https://x/'", service.PUSH_REFUSED_TOKEN),
    (" ! [rejected]        main -> main (fetch first)", service.PUSH_REJECTED),
])
def test_push_failure_classification_is_precise(monkeypatch, tmp_path, settings, stderr, expected):
    assert _push_with(monkeypatch, tmp_path, settings, stderr) == expected


def test_close_client_closes_and_never_raises():
    calls = []

    class Closable:
        def close(self):
            calls.append("closed")
            raise RuntimeError("pool already gone")

    service._close_client(Closable())       # must not raise
    service._close_client(object())         # no close() → ignored
    service._close_client(None)
    assert calls == ["closed"]
