"""R4-B required test 6: the two R4 notification texts (spec/agent.md §11 → "Round 2 R4 texts")."""

from __future__ import annotations

import pytest

from code0.notify import messages

BID = "b_abcdefghij"


def test_plan_ready_names_the_version_the_files_and_the_zer0_phrase():
    title, text = messages.plan_ready("acme-org/greeter: heading", "Change the home heading to Hello",
                                      version=1, files=2, build_id=BID)
    assert title == "code0 needs your approval: acme-org/greeter: heading"
    assert text == ('Change the home heading to Hello (plan version 1, 2 files). Approve it in code0 or tell '
                    f'Zer0 "approve code0 plan {BID}" — code0 never approves a plan by itself.')
    assert len(text) <= 1000


def test_plan_ready_clips_and_stays_plain():
    title, text = messages.plan_ready("t" * 400, "one\n\x00two " + "w" * 900, version=12, files=40, build_id=BID)
    assert len(title) <= messages.TITLE_MAX and len(text) <= 1000
    assert "\n" not in text and "\x00" not in text
    assert "plan version 12, 40 files" in text and f'"approve code0 plan {BID}"' in text
    one = messages.plan_ready("t", "s", version=1, files=1, build_id=BID)[1]
    assert "1 file)" in one


@pytest.mark.parametrize("status,word", [("passed", "passed"), ("failed", "failed"), ("not_run", "not run"),
                                         ("none", "none found"), (None, "none found"), ("weird", "none found")])
def test_publish_needed_text(status, word):
    title, text = messages.publish_needed("acme-org/greeter: heading", status, BID)
    assert title == "code0 needs you to open the pull request: acme-org/greeter: heading"
    assert text == (f"The change is done (tests {word}), but code0 can no longer use GitHub for the person who "
                    'approved it. Open code0 and press Try again, or tell Zer0 '
                    f'"publish code0 change {BID}".')
    assert len(text) <= 1000
