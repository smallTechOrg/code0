"""R2-B static check: no tenant gate on sign-in (any valid-slug tenant may sign in)."""

from __future__ import annotations

from pathlib import Path

SRC = Path(__file__).resolve().parents[3] / "src" / "code0"


def test_oidc_and_identity_do_not_gate_on_a_setting():
    for rel in ("auth/oidc.py", "zer0/identity.py"):
        text = (SRC / rel).read_text()
        assert "zer0_tenant" not in text, rel
        assert "serves" not in text, rel


def test_no_serves_sentence_anywhere():
    for path in SRC.rglob("*.py"):
        assert "code0 here serves" not in path.read_text(), path


def test_landing_has_dev_tenant_field():
    html = (SRC / "web" / "static" / "landing.html").read_text()
    assert 'data-testid="dev-tenant"' in html and 'name="tenant"' in html
