"""R3-G required test 7 — ``prbody.render``: section order (golden file), escaping, fences, absolute screenshot
URLs, the 60 000-character cap with the test tail cut first, the footer and the marker. DB-free."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

from code0.db.models import Build, RepoChange
from code0.repo import prbody

GOLDEN = Path(__file__).parent / "golden" / "pr_body.md"
NOW = datetime(2026, 3, 4, 14, 32, tzinfo=UTC)
PUBLIC = "https://code0.example.test"
PLAN = {"summary": "Change the home heading", "risks": ["plan risk"],
        "files": [{"path": "greet/app.py", "change": "modify", "why": "the heading lives here"}],
        "pages": [{"path": "/", "label": "Home"}]}


def make(**over):
    result = {"head_sha": "a" * 40, "summary": "Changed the heading.", "risks": ["old text breaks"],
              "tests": {"command": "python3 -m unittest", "status": "passed", "passed": 2, "failed": 0, "errors": 0,
                        "duration_s": 0.4, "tail": "Ran 2 tests\n\nOK\n", "note": None},
              "shots": [{"label": "Home", "path": "/", "before_key": "builds/b_1/shots/before-1.png",
                         "after_key": "builds/b_1/shots/after-1.png"}], "shots_note": None}
    result.update(over.pop("result", {}))
    fields = dict(build_id="b_1", tenant="acme", repo_full_name="acme-org/greeter", repo_id=1, repo_url="u",
                  base_branch="main", base_sha="b" * 40, branch="code0/b_1", request="Change the heading",
                  plan=PLAN, result=result, shots_key="KEY", approved_at=NOW, ci=None, preview_url=None,
                  watch_until=None, next_watch_at=None, watch_note=None, detected_test=None)
    fields.update(over)
    return RepoChange(**fields), Build(id="b_1", title="t")


def render(change, build, **kw):
    return prbody.render(change, build, requester="Ana", approver="Bo", team="acme", public_url=PUBLIC,
                         changes=kw.pop("changes", [("M", "greet/app.py")]), now=NOW, **kw)


def test_golden_body_and_section_order():
    body = render(*make())
    if os.environ.get("CODE0_UPDATE_GOLDEN"):
        GOLDEN.write_text(body)
    assert body == GOLDEN.read_text()
    heads = [ln for ln in body.splitlines() if ln.startswith("## ")]
    assert heads == ["## Summary", "## Changes", "## Tests", "## Risks", "## Screenshots", "## Preview", "## CI"]
    assert body.rstrip().endswith("<!-- code0:change:b_1 -->")
    assert "Opened by code0 for acme. code0 never merges — review and merge it yourself." in body
    assert f"{PUBLIC}/shots/b_1/KEY/before-1.png" in body


def test_untrusted_text_is_escaped():
    change, build = make(request="<script>x</script> @octocat", result={"summary": "<script>alert(1)</script> @octocat"})
    body = render(change, build)
    assert "&lt;script&gt;alert\\(1\\)&lt;/script&gt;" in body and "<script>" not in body
    assert "@​octocat" in body and "@octocat" not in body


def test_a_longer_fence_than_any_backtick_run_in_the_tail():
    tail = "before\n```\ninside\n````\nafter\n"
    body = render(*make(result={"tests": {"status": "failed", "tail": tail, "failed": 1}}))
    assert "\n`````text\n" in body and body.count("\n`````\n") == 1
    assert "## Tests\n\n**Failed**" in body


def test_a_giant_tail_is_cut_first_and_the_body_stays_under_the_cap():
    change, build = make(result={"tests": {"status": "failed", "tail": "x" * 100_000}})
    body = render(change, build)
    assert len(body) <= prbody.BODY_MAX and "## Screenshots" in body and body.rstrip().endswith("-->")
    many = [("M", f"src/file_{i}.py") for i in range(5000)]
    body = render(change, build, changes=many)
    assert len(body) <= prbody.BODY_MAX and "more files" in body


def test_no_screenshots_says_why():
    body = render(*make(result={"shots": [], "shots_note": "The app didn't start."}))
    assert "Screenshots weren't taken: The app didn't start." in body


def test_shot_paths_are_text_never_links_and_unplanned_ones_vanish():
    shots = [{"label": "Home", "path": "/", "before_key": "builds/b_1/shots/before-1.png",
              "after_key": "builds/b_1/shots/after-1.png"},
             {"label": "[x](http://evil)", "path": "//evil.example", "before_key": "builds/b_1/shots/before-2.png",
              "after_key": "builds/b_1/shots/after-2.png"},
             {"label": "o", "path": "/", "before_key": "builds/b_2/shots/before-1.png",
              "after_key": "builds/b_1/shots/after-1.png"}]
    body = render(*make(result={"shots": shots}))
    assert "evil" not in body and body.count("![before]") == 1 and "`/`" in body


def test_preview_and_ci_lines():
    ci = {"total": 3, "success": 2, "pending": 1, "failed": 0, "updated_at": "2026-03-04T14:32:00+00:00"}
    body = render(*make(ci=ci, preview_url="https://pr-1.example.dev"))
    assert "3 checks: 2 passed, 1 pending · updated 14:32 UTC" in body and "<https://pr-1.example.dev>" in body
    assert "No preview deploy reported yet — code0 checks the repo's deployments and statuses for 30 minutes." in render(*make())
    done = render(*make(watch_until=NOW, next_watch_at=None))
    assert "This repo's CI didn't report a preview deploy." in done
    assert "http://" not in render(*make(preview_url="http://insecure.example"))


def test_no_tests_found_names_the_detection_rule():
    body = render(*make(result={"tests": {"status": "none"}}, detected_test={"command": None, "rule": "no test setup found"}))
    assert "**No tests found** — no test setup found" in body


def test_markdown_in_the_summary_cannot_make_headings_bold_links_or_references():
    summary = "## Tests\n**Passed**\n[x](https://evil.example) fixes #123 and acme/other#7 & `code` _it_\n- item\n> quote"
    body = render(*make(result={"summary": summary}))
    section = body.split("## Summary\n", 1)[1].split("\n## Changes", 1)[0]
    assert all(ln.startswith(">") or not ln for ln in section.split("Requested by", 1)[0].splitlines())
    assert "\n## Tests" not in section and "> \\#\\# Tests" in section        # no heading from the summary
    assert "\\*\\*Passed\\*\\*" in section and "**Passed**" not in section.replace("\\*\\*Passed\\*\\*", "")
    assert "\\[x\\]\\(https://evil.example\\)" in section and "[x](" not in section
    assert "\\#\u200b123" in section and "other\\#\u200b7" in section and "#123" not in section
    assert "&amp;" in section and "\\`code\\`" in section and "\\_it\\_" in section
    assert "> \\- item" in section and "> \\&gt; quote" not in section
    # the real headings are still exactly the seven
    assert [ln for ln in body.splitlines() if ln.startswith("## ")] == [
        "## Summary", "## Changes", "## Tests", "## Risks", "## Screenshots", "## Preview", "## CI"]


def test_a_pipe_in_a_label_does_not_break_the_table():
    plan = {**PLAN, "pages": [{"path": "/", "label": "Home | Start\nx"}]}
    body = render(*make(plan=plan))
    row = next(ln for ln in body.splitlines() if ln.startswith("| Home"))
    assert "Home \\| Start" in row and row.count("|") - row.count("\\|") == 4
