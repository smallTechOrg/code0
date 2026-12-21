from datetime import UTC, datetime, timedelta

from code0.claude import limits
from code0.db.engine import session_scope

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


def test_shape1_rejected_is_limit():
    ev = {"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "resetsAt": 1796336400, "rateLimitType": "five_hour"}}
    sig = limits.detect(ev)
    assert sig.kind == "limit" and sig.shape == 1 and sig.rate_limit_type == "five_hour"
    assert sig.resets_at == datetime.fromtimestamp(1796336400, UTC)


def test_shape1_warning_is_near_limit_and_allowed_is_none():
    base = {"type": "rate_limit_event", "rate_limit_info": {"resetsAt": 1796336400,
                                                             "overageStatus": "rejected"}}
    base["rate_limit_info"]["status"] = "allowed_warning"
    assert limits.detect(base).kind == "near_limit"
    base["rate_limit_info"]["status"] = "allowed"   # real spike shape: overageStatus is ignored
    assert limits.detect(base) is None


def test_shape2_legacy_epoch():
    ev = {"type": "result", "is_error": True, "result": "Claude AI usage limit reached|1796336400"}
    sig = limits.detect(ev)
    assert (sig.kind, sig.shape, sig.resets_at) == (
        "limit", 2, datetime.fromtimestamp(1796336400, UTC))


def test_shape3_human_text_with_zone():
    ev = {"type": "result", "is_error": True,
          "result": "You've hit your limit · resets 3pm (Europe/London)"}
    sig = limits.detect(ev, now=NOW)
    assert sig.shape == 3 and sig.resets_at == datetime(2026, 12, 3, 15, 0, tzinfo=UTC)


def test_shape3_current_cli_wording_with_window_qualifier():
    # Seen live on Cloud Run (2026-12-06): the CLI now says "hit your 5-hour limit"; the old pattern
    # only matched "hit your limit", so intake logged a generic error instead of a timed pause.
    ev = {"type": "result", "is_error": True,
          "result": "You've hit your 5-hour limit · resets 6:10pm (Asia/Calcutta)"}
    sig = limits.detect(ev, now=NOW)  # 10:00 UTC = 15:30 IST → 18:10 IST today = 12:40 UTC
    assert (sig.kind, sig.shape) == ("limit", 3)
    assert sig.resets_at == datetime(2026, 12, 3, 12, 40, tzinfo=UTC)
    for text in ("You've hit your weekly limit · resets 9am (Asia/Kolkata)",
                 "You've hit your Opus weekly limit · resets 9am (Asia/Kolkata)"):
        assert limits.detect({"type": "result", "is_error": True, "result": text}, now=NOW).kind == "limit"
    no_time = limits.detect({"type": "result", "is_error": True, "result": "You've hit your 5-hour limit"},
                            now=NOW)
    assert no_time.kind == "limit" and no_time.shape == 4


def test_shape3_synthetic_assistant_message():
    ev = {"type": "assistant", "message": {"model": "<synthetic>", "content": [
        {"type": "text", "text": "Claude usage limit reached. Your limit will reset at 9am (Asia/Kolkata)"}]}}
    sig = limits.detect(ev, now=NOW)  # 10:00 UTC = 15:30 IST → next 9am IST is tomorrow 03:30 UTC
    assert sig.shape == 3 and sig.resets_at == datetime(2026, 12, 4, 3, 30, tzinfo=UTC)


def test_model_prose_is_ignored():
    ev = {"type": "assistant", "message": {"model": "claude-opus", "content": [
        {"type": "text", "text": "I'll add a usage limit that resets at 5pm."}]}}
    assert limits.detect(ev) is None
    ok = {"type": "result", "is_error": False, "result": "Built a usage limit page; resets 5pm"}
    assert limits.detect(ok) is None


def test_shape4_no_time_and_backoff():
    ev = {"type": "result", "is_error": True, "result": "You've hit your usage limit."}
    sig = limits.detect(ev)
    assert (sig.kind, sig.shape, sig.resets_at) == ("limit", 4, None)
    assert [limits.fallback_delay(i) for i in range(6)] == [
        timedelta(minutes=30), timedelta(hours=1), timedelta(hours=2), timedelta(hours=4),
        timedelta(hours=5), timedelta(hours=5)]


def test_shape5_transient():
    ev = {"type": "result", "is_error": True, "result": "API Error: 529 Overloaded"}
    assert limits.detect(ev).kind == "transient"


def test_non_events_are_none():
    assert limits.detect({"type": "system", "subtype": "init"}) is None
    assert limits.detect("not a dict") is None  # type: ignore[arg-type]


def test_parse_reset_variants():
    assert limits.parse_reset("limit reached · resets 14:30", NOW, "UTC") == datetime(
        2026, 12, 3, 14, 30, tzinfo=UTC)
    assert limits.parse_reset("limit reached · resets 9am", NOW, "UTC") == datetime(
        2026, 12, 4, 9, 0, tzinfo=UTC)  # 9am already passed today → tomorrow
    assert limits.parse_reset("limit reached · resets 12am", NOW, "UTC") == datetime(
        2026, 12, 4, 0, 0, tzinfo=UTC)
    assert limits.parse_reset("limit reached · resets 13pm", NOW, "UTC") is None
    assert limits.parse_reset("nothing here", NOW) is None


def test_status_row_lifecycle():
    sig = limits.LimitSignal("limit", 1, NOW + timedelta(hours=2))
    with session_scope() as s:
        assert limits.read_pool_status(s, "owner")["state"] == "ok"
        limits.apply_pool_signal(s, "owner", sig, tz="UTC")
    with session_scope() as s:
        st = limits.read_pool_status(s, "owner", now=NOW)
        assert st["state"] == "limited" and st["message"] == "Usage limit hit, resumes ~12:00"
        # past reset reads as ok
        assert limits.read_pool_status(s, "owner", now=NOW + timedelta(hours=3))["state"] == "ok"
        assert limits.apply_pool_signal(s, "owner", limits.LimitSignal("transient", 5)) is None
        limits.set_pool_ok(s, "owner")
        assert limits.read_pool_status(s, "owner", now=NOW)["state"] == "ok"
