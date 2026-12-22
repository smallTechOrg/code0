"""R4-B required test 6: the two R4 notification texts (spec/agent.md §11 → "Round 2 R4 texts")."""

from __future__ import annotations

import pytest

from code0.notify import messages

BID = "b_abcdefghij"


def test_plan_ready_names_the_version_the_files_and_the_zer0_phrase():
    title, text = messages.plan_ready("acme-org/greeter: heading", "Change the home heading to Hello",
                                      version=1, files=2, build_id=BID)
    assert title == "code0 needs your approval: acme-org/greeter: heading"
    assert text == ('Change the home heading to Hello (plan version 1, 2 files).\n'
                    'Approve it here (the Approve button, or reply "approve"), or in code0 '
                    f'(plan {BID}). code0 never approves a plan by itself.')
    assert len(text) <= 1000


def test_plan_ready_carries_the_plan_itself():
    paths = [(f"src/f{i}.py", "modify") for i in range(11)]
    _, text = messages.plan_ready("t", "Fix the badge", version=2, files=11, build_id=BID, paths=paths,
                                  test_command="uv run pytest -q", risks=["r1", "r2", "r3"])
    assert "Files: src/f0.py (modify)" in text and "src/f7.py (modify), +3 more" in text and "src/f8.py" not in text
    assert "Tests: uv run pytest -q" in text and "Risk: r1" in text and "Risk: r2" in text and "r3" not in text
    assert len(text) <= 1000


def test_plan_ready_clips_and_stays_plain():
    title, text = messages.plan_ready("t" * 400, "one\n\x00two " + "w" * 900, version=12, files=40, build_id=BID)
    assert len(title) <= messages.TITLE_MAX and len(text) <= 1000
    assert "\x00" not in text and "\n" not in text.split("\n")[0][:300]
    assert "plan version 12, 40 files" in text and f"(plan {BID})" in text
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
