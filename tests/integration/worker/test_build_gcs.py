"""The real worker on GcsBucket (fake GCS server): stream log chunks, bundle + state checkpoints, and the
demo verify that reads the bundle back from GCS — the same happy stream as test_build_happy."""

from __future__ import annotations

import json

from code0.storage import bundle_key, state_key

BUCKET = "code0-test-bucket"


def test_happy_build_on_gcs(fake_claude, running_build, live_server, h, gcs_bucket_factory, fake_gcs,
                            tmp_path):
    live_server()
    fake_claude.use(h.STREAMS / "build_happy.jsonl")
    b, token = running_build()
    storage = gcs_bucket_factory(chunk_bytes=4096, flush_s=60, background_flush=False)

    status = h.run_worker(b.id, token, storage=storage)

    assert status == "succeeded"
    assert h.build_row(b.id).demo_status == "ready"
    chunks = sorted(n for (bk, n) in fake_gcs.objects if bk == BUCKET and "/stream/" in n)
    assert len(chunks) > 1                                   # several numbered chunks, nothing buffered
    assert not storage._bufs[b.id].lines                     # the worker flushed the tail on exit
    raw = storage.read_log(b.id).decode().splitlines()
    expected = [line for line in (h.STREAMS / "build_happy.jsonl").read_text().splitlines() if line.strip()]
    assert raw[0].startswith('{"type": "system", "subtype": "init"')
    assert sum(1 for line in raw if '"type": "result"' in line) == 1
    assert any("SECRET-THINKING" in line for line in raw)
    # chunking loses / duplicates / reorders nothing: every scripted event (by uuid) arrives once, in order
    def uuids(lines):
        return [json.loads(x).get("uuid") for x in lines if json.loads(x).get("uuid")]
    assert uuids(raw) == uuids(expected) and len(set(uuids(raw))) == len(uuids(raw)) > 20
    assert storage.exists(bundle_key(b.id))
    state = json.loads(storage.get_bytes(state_key(b.id)))
    assert state["claude_session_id"] == "fake-session-0001"
    out = tmp_path / "restored.bundle"
    assert storage.get_file(bundle_key(b.id), out) and out.stat().st_size > 0
