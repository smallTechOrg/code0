"""R3-B settings: ``CODE0_GITHUB_SOURCE`` (local-only ``pat``) and ``CODE0_REPO_MAX_MB`` (1–5000);
``.env.example`` documents both; the Claude login policy decides kind ``repo`` like ``build``."""

from __future__ import annotations

from pathlib import Path

import pytest

from code0.config import ConfigError, Settings

SECRET = "s" * 40
PUBLIC = "https://code0-123.us-central1.run.app"
DEMOS = "https://code0-demos-123.us-central1.run.app"
ROOT = Path(__file__).resolve().parents[3]


def make(**kw):
    return Settings(_env_file=None, **kw)


def prod(**kw):
    return make(**{"env": "production", "session_secret": SECRET, "public_url": PUBLIC, "demos_url": DEMOS, **kw})


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("CODE0_GITHUB_SOURCE", "CODE0_REPO_MAX_MB", "CODE0_ENV"):
        monkeypatch.delenv(name, raising=False)


def test_defaults():
    s = make()
    assert s.github_source == "zer0" and s.repo_max_mb == 500


def test_pat_is_allowed_locally():
    assert make(github_source="pat").github_source == "pat"


def test_pat_in_production_refuses_to_start_with_the_exact_sentence():
    with pytest.raises((ConfigError, ValueError), match="CODE0_GITHUB_SOURCE=pat is only allowed with CODE0_ENV=local"):
        prod(github_source="pat")
    assert prod().github_source == "zer0"


def test_source_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("CODE0_GITHUB_SOURCE", "pat")
    monkeypatch.setenv("CODE0_REPO_MAX_MB", "250")
    s = make()
    assert (s.github_source, s.repo_max_mb) == ("pat", 250)
    monkeypatch.setenv("CODE0_GITHUB_SOURCE", "oauth")
    with pytest.raises(ValueError):
        make()


@pytest.mark.parametrize("value", [0, -1, 5001])
def test_repo_max_mb_outside_1_to_5000_is_refused(value):
    with pytest.raises(ValueError):
        make(repo_max_mb=value)


@pytest.mark.parametrize("value", [1, 5000])
def test_repo_max_mb_bounds_are_accepted(value):
    assert make(repo_max_mb=value).repo_max_mb == value


def test_env_example_lists_both_variables_and_the_r3_notes():
    text = (ROOT / ".env.example").read_text()
    assert "CODE0_GITHUB_SOURCE=zer0" in text
    assert "CODE0_REPO_MAX_MB=500" in text
    token_line = next(ln for ln in text.splitlines() if ln.startswith("CODE0_GITHUB_TOKEN="))
    org_line = next(ln for ln in text.splitlines() if ln.startswith("CODE0_GITHUB_ORG="))
    assert "pat" in token_line and "pat" in org_line


def test_policy_decides_repo_like_build(make_user):
    from code0.claude.policy import get_policy
    from code0.db.engine import session_scope
    from code0.db.models import TenantSettings

    with session_scope() as s:
        s.merge(TenantSettings(tenant="acme", claude_token_set=True))
    policy = get_policy()
    for tenant in ("smalltech", "other", "acme"):   # owner, fallback, own login (when the store allows)
        assert policy.decide(tenant, "repo") == policy.decide(tenant, "build"), tenant
