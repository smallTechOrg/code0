import threading

import pytest
from sqlalchemy import select

from code0 import events
from code0.db.engine import session_factory, session_scope
from code0.db.models import Build, Event


def test_append_assigns_gapless_seq_and_bumps_last_seq(make_build):
    b = make_build()
    with session_scope() as s:
        e1 = events.append(s, b.id, "status", "Intake started", {"status": "intake"})
        e2 = events.append(s, b.id, "intake_round", "Round 1 questions")
    assert (e1.seq, e2.seq) == (1, 2)
    with session_scope() as s:
        assert s.get(Build, b.id).last_seq == 2
        got = events.since(s, b.id, 0)
        assert [(e.seq, e.kind, e.title) for e in got] == [
            (1, "status", "Intake started"), (2, "intake_round", "Round 1 questions")]
        assert got[0].detail == {"status": "intake"}
        assert [e.seq for e in events.since(s, b.id, 1)] == [2]
        assert events.since(s, b.id, 2) == []


def test_concurrent_appends_from_threads_never_collide(make_build):
    b = make_build()
    errors = []

    def worker(n):
        try:
            for i in range(10):
                with session_scope() as s:
                    events.append(s, b.id, "note", f"w{n}-{i}")
        except Exception as e:  # pragma: no cover - surfaced below
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    with session_scope() as s:
        seqs = list(s.execute(select(Event.seq).where(Event.build_id == b.id).order_by(Event.seq))
                    .scalars())
        assert seqs == list(range(1, 51))
        assert s.get(Build, b.id).last_seq == 50


def test_rolled_back_append_leaves_no_gap(make_build):
    b = make_build()
    with pytest.raises(RuntimeError):
        with session_scope() as s:
            events.append(s, b.id, "note", "will roll back")
            raise RuntimeError("boom")
    with session_scope() as s:
        e = events.append(s, b.id, "note", "kept")
    assert e.seq == 1


def test_title_is_clipped_to_120(make_build):
    b = make_build()
    with session_scope() as s:
        e = events.append(s, b.id, "note", "x" * 500)
    assert len(e.title) == 120 and e.title.endswith("…")


def test_unknown_kind_rejected(make_build):
    b = make_build()
    with session_scope() as s, pytest.raises(ValueError):
        events.append(s, b.id, "chatter", "nope")


def test_unknown_build_rejected():
    with session_scope() as s, pytest.raises(events.UnknownBuild):
        events.append(s, "b_missing000", "note", "x")


def test_since_limit_and_to_dict(make_build):
    b = make_build()
    with session_scope() as s:
        for i in range(5):
            events.append(s, b.id, "note", f"n{i}")
    with session_scope() as s:
        page = events.since(s, b.id, 0, limit=2)
        assert [e.seq for e in page] == [1, 2]
        d = events.to_dict(page[0])
        assert set(d) == {"seq", "kind", "title", "detail", "created_at"}


def test_highlight_log_line(make_build, capsys):
    from code0.logging import setup_logging

    setup_logging("INFO")
    b = make_build()
    with session_scope() as s:
        events.append(s, b.id, "commit", "Committed: scaffold")
    out = capsys.readouterr().out
    assert '"event": "highlight"' in out and f'"build_id": "{b.id}"' in out


@pytest.mark.parametrize("commit_first", [False, True], ids=["same-transaction", "long-lived-session"])
def test_append_refreshes_a_build_the_session_already_holds(make_build, commit_first):
    """Regression (QA B1): the caller's session holds the Build (identity map; the factory uses
    expire_on_commit=False) while another writer appends — the locked read must see that writer's
    last_seq instead of the stale cached one (which used to raise UniqueViolation on seq 1)."""
    b = make_build()
    caller = session_factory()()
    try:
        held = caller.get(Build, b.id)
        assert held.last_seq == 0
        if commit_first:
            caller.commit()
        with session_scope() as other:
            events.append(other, b.id, "note", "from another writer")

        e = events.append(caller, b.id, "status", "from the caller")
        caller.commit()
    finally:
        caller.close()

    assert e.seq == 2
    with session_scope() as s:
        assert [x.seq for x in events.since(s, b.id)] == [1, 2]
        assert s.get(Build, b.id).last_seq == 2


def _highlight_titles(out: str) -> list[str]:
    import json

    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return [line["title"] for line in lines if line.get("event") == "highlight"]


def test_highlight_is_logged_only_once_committed(make_build, capsys):
    from code0.logging import setup_logging

    setup_logging("INFO")
    b = make_build()
    with pytest.raises(RuntimeError):
        with session_scope() as s:
            events.append(s, b.id, "note", "rolled back")
            assert _highlight_titles(capsys.readouterr().out) == []  # flushed, not committed yet
            raise RuntimeError("boom")
    assert _highlight_titles(capsys.readouterr().out) == []

    with session_scope() as s:
        events.append(s, b.id, "note", "kept")
    assert _highlight_titles(capsys.readouterr().out) == ["kept"]


def test_highlight_in_a_rolled_back_savepoint_is_not_logged(make_build, capsys):
    from code0.logging import setup_logging

    setup_logging("INFO")
    b = make_build()
    with session_scope() as s:
        events.append(s, b.id, "note", "before savepoint")
        savepoint = s.begin_nested()
        events.append(s, b.id, "note", "inside rolled-back savepoint")
        savepoint.rollback()
        with s.begin_nested():  # released savepoint: durable once the outer transaction commits
            events.append(s, b.id, "note", "inside released savepoint")
        assert _highlight_titles(capsys.readouterr().out) == []
    assert _highlight_titles(capsys.readouterr().out) == ["before savepoint",
                                                           "inside released savepoint"]
    with session_scope() as s:
        assert [(e.seq, e.title) for e in events.since(s, b.id)] == [
            (1, "before savepoint"), (2, "inside released savepoint")]
