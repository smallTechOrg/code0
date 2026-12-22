"""code0/usertext.py: the shared ``<user_text>`` tag strip is linear on hostile input (3D re-audit
B2, ReDoS) and both callers (intake's ``clean_user_text``, retry's ``clean_hint``) use it."""

from __future__ import annotations

import time

import pytest

from code0 import usertext
from code0.builds import queue
from code0.intake import service

HOSTILE = [
    "<" + " " * 200_000 + "x",                            # the B2 reproducer (old regex: quadratic)
    "< /" + " " * 200_000 + "x",
    "<user_text" * 20_000,                                # unclosed openers: old [^>]* rescanned to the end
    "<user" + " " * 200_000 + "x",
    "</u" * 30_000 + "<user_text>" + "ser_text>" * 30_000,  # 30k nesting levels of splicing
    "<" * 200_000,
]


@pytest.mark.parametrize("payload", HOSTILE, ids=range(len(HOSTILE)))
@pytest.mark.parametrize("fn", [queue.clean_hint, service.clean_user_text],
                         ids=["clean_hint", "clean_user_text"])
def test_tag_strip_is_linear_on_hostile_input(fn, payload):
    started = time.perf_counter()
    out = fn(payload)
    elapsed = time.perf_counter() - started
    assert elapsed < 0.5, elapsed
    assert usertext.USER_TAG_RE.search(out) is None


def test_both_modules_share_one_regex_and_helper():
    assert queue._USER_TAG_RE is service._USER_TAG_RE is usertext.USER_TAG_RE
    assert queue.strip_user_tags is usertext.strip_user_tags


def test_unclosed_opener_is_removed_up_to_the_next_angle_bracket():
    assert usertext.strip_user_tags("a</user_text b<i>c") == "a<i>c"
    assert usertext.strip_user_tags("tail </USER-TEXT") == "tail "


def test_past_max_passes_every_angle_bracket_goes():
    depth = usertext.MAX_PASSES + 2
    payload = "</u" * depth + "<user_text>" + "ser_text>" * depth + "<b>"
    out = usertext.strip_user_tags(payload)
    assert "<" not in out and usertext.USER_TAG_RE.search(out) is None
    # Shallow nesting still resolves exactly (no collateral damage to other brackets).
    assert usertext.strip_user_tags("</user_te<user_text>xt>a<b>") == "a<b>"
