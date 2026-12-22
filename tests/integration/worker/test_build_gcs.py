"""The real worker (a DB-less subprocess with ``ServiceBucket``) while the **service** stores on
``GcsBucket`` (fake GCS server): every object the worker reads or writes goes through V4 signed URLs
the service issues — stream log chunks (create-only), bundle + state checkpoints, the session snapshot,
and the demo verify that reads the bundle back — the same happy stream as test_build_happy."""

from __future__ import annotations

import json

from code0.storage import bundle_key, set_storage, state_key

BUCKET = "code0-test-bucket"


def test_happy_build_on_gcs(fake_claude, running_build, live_server, h, gcs_bucket_factory, fake_gcs,
                            tmp_path):
    storage = gcs_bucket_factory(background_flush=False,
                                 signing_credentials=fake_gcs.signing_credentials(),
                                 signed_url_endpoint=fake_gcs.url)
    set_storage(storage)                                         # the service's storage
    live_server()
    fake_claude.use(h.STREAMS / "build_happy.jsonl")
    b, claim = running_build()

    status = h.run_worker(b.id, claim, chunk_bytes=4096)

    assert status == "succeeded", h.last.output[-3000:]
    assert h.build_row(b.id).demo_status == "ready"
    chunks = sorted(n for (bk, n) in fake_gcs.objects if bk == BUCKET and "/stream/" in n)
    assert len(chunks) > 1                                   # several numbered chunks, nothing buffered
    # the worker used only signed XML-API URLs, every one inside its own prefix, all valid
    xml = fake_gcs.xml_requests
    assert xml and all(name.startswith(f"builds/{b.id}/") for _, name, _ in xml)
    assert {st for _, _, st in xml} <= {200, 404}
    assert ("PUT", bundle_key(b.id), 200) in xml and ("GET", bundle_key(b.id), 200) in xml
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
    # no signed URL (a short-lived capability) reaches the worker's log
    assert "X-Goog-Signature" not in h.last.output
