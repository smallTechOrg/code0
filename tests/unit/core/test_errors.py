"""errors.py: framework HTTP errors map to the right envelope code (spec/architecture.md → Conventions)."""

from code0.errors import STATUS_CODES


async def test_wrong_method_is_405_method_not_allowed(client):
    r = await client.post("/healthz")
    assert r.status_code == 405
    body = r.json()["error"]
    assert body["code"] == "method_not_allowed" and body["message"]
    assert "GET" in {m.strip() for m in r.headers["allow"].split(",")}


async def test_unknown_path_is_still_404_not_found(client):
    r = await client.get("/api/nothing-here")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")


def test_every_code_has_its_status():
    assert STATUS_CODES["method_not_allowed"] == 405
    assert STATUS_CODES["not_found"] == 404
