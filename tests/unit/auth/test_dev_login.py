"""Unit tests for code0.auth.dev_login helpers."""

from __future__ import annotations

import pytest

from code0.auth import dev_login
from code0.db.models import Role
from code0.errors import AppError


@pytest.mark.parametrize("raw,expected", [
    ("editor", Role.editor), ("ADMIN", Role.admin), (" viewer ", Role.viewer),
    ("superuser", Role.viewer), ("", Role.viewer), (None, Role.viewer),
])
def test_parse_role_unknown_falls_back_to_viewer(raw, expected):
    assert dev_login.parse_role(raw) is expected


def test_normalize_email():
    assert dev_login.normalize_email("  Gate@SmallTech.in ") == "gate@smalltech.in"
    for bad in ("", "   ", "no-at-sign", "@smalltech.in", "a@", "a b@x.in", None):
        with pytest.raises(AppError) as exc:
            dev_login.normalize_email(bad)
        assert exc.value.code == "validation"


def test_page_is_labelled_and_escapes_next():
    html = dev_login.page('/b/1"><script>')
    assert "DEV SIGN-IN — local only" in html
    assert 'data-testid="dev-login-form"' in html
    assert "<script>" not in html
    assert dev_login.page("https://evil.example").count('value="/"') == 1


def test_page_uses_the_dark_tokens_not_inline_colours():
    html = dev_login.page()
    assert 'href="/static/app.css"' in html and "color-scheme" in html
    assert "#b45309" not in html and "</main></body>" in html
