"""Slice 4F — ``X-Zer0-Identity`` on MCP calls, every case of zer0 ``spec/identity.md`` → "Testing without
Zer0" for section A, end to end: a REAL ``mcp`` SDK streamable-HTTP client → the ASGI app → the SDK's
stateless JSON-response server → our tools, with tokens minted by ``fake_zer0_signer.py`` (served JWKS
+ discovery on 127.0.0.1). Refusals must be tool results with ``isError: true`` and a plain sentence,
never JSON-RPC errors (``call_tool`` would raise on one)."""

from __future__ import annotations

import logging
import time

import jwt

from code0.zer0 import identity

from .conftest import auth_lines, load_signer_module, text_of

INVALID = "Your Zer0 identity couldn't be verified. Try again."


async def _list(zer0, token):
    return await zer0.call("list_builds", {}, identity=token)


def _refused(result, sentence: str) -> None:
    assert result.is_error is True, result
    assert text_of(result) == sentence
    assert result.structured_content is None


async def test_valid_token_is_accepted(zer0, signer, all_logs):
    sub = "u_valid0000000000000"
    result = await _list(zer0, signer.mint_identity(sub=sub, role="viewer"))
    assert result.is_error is False
    assert result.structured_content == {"builds": [], "total": 0, "truncated": False}
    (line,) = auth_lines(all_logs)
    assert (line.sub, line.tenant, line.tool, line.decision) == (sub, "smalltech", "list_builds",
                                                                 "allowed")


async def test_wrong_audience_is_refused(zer0, signer, all_logs):
    _refused(await _list(zer0, signer.mint_identity(aud="sales0")), INVALID)
    assert auth_lines(all_logs)[-1].decision == "invalid:wrong_aud"


async def test_audience_list_with_another_agent_only_is_refused(zer0, signer):
    _refused(await _list(zer0, signer.mint_identity(aud=["sales0", "tools0"])), INVALID)


async def test_audience_list_containing_code0_is_refused(zer0, signer, all_logs):
    """zer0 identity.md:55 — ``aud`` must EQUAL the agent's name; a list is never accepted, even one
    that contains it (PyJWT would otherwise accept any list containing ours)."""
    for aud in (["code0", "sales0"], ["code0"]):
        _refused(await _list(zer0, signer.mint_identity(aud=aud)), INVALID)
        assert auth_lines(all_logs)[-1].decision == "invalid:wrong_aud"
    assert (await _list(zer0, signer.mint_identity(aud="code0"))).is_error is False


async def test_malformed_discovery_document_is_a_plain_refusal(zer0, signer, all_logs):
    """A discovery document that is a JSON array (not an object) must give the plain refusal — not a
    generic SDK tool error from an AttributeError deep in the OIDC client."""
    signer.discovery_override = [{"issuer": signer.url}]
    _refused(await _list(zer0, signer.mint_identity()), INVALID)
    assert auth_lines(all_logs)[-1].decision.startswith("invalid:")


async def test_wrong_issuer_is_refused(zer0, signer, all_logs):
    _refused(await _list(zer0, signer.mint_identity(iss="https://evil.example")), INVALID)
    assert auth_lines(all_logs)[-1].decision == "invalid:wrong_iss"


async def test_expired_token_is_refused(zer0, signer, all_logs):
    now = int(time.time())
    _refused(await _list(zer0, signer.mint_identity(iat=now - 400, exp=now - 100)), INVALID)
    assert auth_lines(all_logs)[-1].decision == "invalid:expired"


async def test_expired_within_the_60s_skew_is_still_accepted(zer0, signer):
    now = int(time.time())
    result = await _list(zer0, signer.mint_identity(iat=now - 290, exp=now - 30))
    assert result.is_error is False


async def test_lifetime_over_300s_is_refused(zer0, signer, all_logs):
    now = int(time.time())
    _refused(await _list(zer0, signer.mint_identity(iat=now, exp=now + 301)), INVALID)
    assert auth_lines(all_logs)[-1].decision == "invalid:lifetime"
    # exactly 300 s is fine
    assert (await _list(zer0, signer.mint_identity(iat=now, exp=now + 300))).is_error is False


async def test_missing_exp_iat_or_jti_is_refused(zer0, signer):
    for claim in ("exp", "iat", "jti"):
        _refused(await _list(zer0, signer.mint_identity(**{claim: None})), INVALID)
    no_sub = {k: v for k, v in signer.claims().items() if k != "sub"}
    token = jwt.encode(no_sub, signer.key, algorithm="RS256", headers={"kid": signer.kid})
    _refused(await _list(zer0, token), INVALID)


async def test_issued_in_the_future_is_refused(zer0, signer):
    now = int(time.time())
    _refused(await _list(zer0, signer.mint_identity(iat=now + 200, exp=now + 400)), INVALID)


async def test_bad_signature_is_refused(zer0, signer, all_logs):
    forged = signer.mint_identity(key=load_signer_module().other_key())  # same kid, other key
    _refused(await _list(zer0, forged), INVALID)
    assert auth_lines(all_logs)[-1].decision == "invalid:bad_signature"


async def test_tampered_payload_is_refused(zer0, signer):
    token = signer.mint_identity(role="viewer")
    head, payload, sig = token.split(".")
    other = signer.mint_identity(role="admin").split(".")[1]
    _refused(await _list(zer0, f"{head}.{other}.{sig}"), INVALID)


async def test_hs256_alg_confusion_is_refused(zer0, signer):
    claims = signer.claims()
    token = jwt.encode(claims, "x" * 32, algorithm="HS256", headers={"kid": signer.kid})
    _refused(await _list(zer0, token), INVALID)


async def test_unsigned_token_is_refused(zer0, signer):
    token = jwt.encode(signer.claims(), None, algorithm="none", headers={"kid": signer.kid})
    _refused(await _list(zer0, token), INVALID)


async def test_unknown_kid_refetches_the_jwks_exactly_once(zer0, signer, all_logs):
    assert (await _list(zer0, signer.mint_identity())).is_error is False   # warms the cache
    assert signer.jwks_fetches == 1
    _refused(await _list(zer0, signer.mint_identity(kid="zer0-unknown")), INVALID)
    assert signer.jwks_fetches == 2          # the one refetch
    assert auth_lines(all_logs)[-1].decision == "invalid:unknown_kid"
    # a burst of made-up kids cannot hammer Zer0: the refetch is rate-limited
    for i in range(5):
        _refused(await _list(zer0, signer.mint_identity(kid=f"zer0-made-up-{i}")), INVALID)
    assert signer.jwks_fetches == 2
    assert auth_lines(all_logs)[-1].decision == "invalid:unknown_kid_rate_limited"
    # known keys keep working from the cache
    assert (await _list(zer0, signer.mint_identity())).is_error is False
    assert signer.jwks_fetches == 2


async def test_key_rotation_is_picked_up_with_one_refetch(zer0, signer):
    assert (await _list(zer0, signer.mint_identity())).is_error is False
    assert signer.jwks_fetches == 1
    signer.rotate_key()
    assert (await _list(zer0, signer.mint_identity())).is_error is False
    assert signer.jwks_fetches == 2
    assert (await _list(zer0, signer.mint_identity())).is_error is False
    assert signer.jwks_fetches == 2


async def test_unknown_kid_on_a_cold_cache_fetches_once(zer0, signer):
    _refused(await _list(zer0, signer.mint_identity(kid="zer0-unknown")), INVALID)
    assert signer.jwks_fetches == 1          # the fresh fetch is the refetch


async def test_wrong_typ_is_refused(zer0, signer, all_logs):
    _refused(await _list(zer0, signer.mint_identity(typ="id_token")), INVALID)
    assert auth_lines(all_logs)[-1].decision == "invalid:wrong_typ"
    _refused(await _list(zer0, signer.mint_identity(typ=None)), INVALID)


async def test_other_tenant_is_accepted(zer0, signer, all_logs):
    sub = "u_acme00000000000000"
    result = await _list(zer0, signer.mint_identity(sub=sub, tenant="acme"))
    assert result.is_error is False
    line = auth_lines(all_logs)[-1]
    assert (line.sub, line.tenant, line.decision) == (sub, "acme", "allowed")


async def test_invalid_tenant_is_refused(zer0, signer, all_logs):
    sub = "u_bad000000000000000"
    for claim, logged in (("ACME", "ACME"), ("x" * 40, "x" * 40), (None, None), (7, None)):
        _refused(await _list(zer0, signer.mint_identity(sub=sub, tenant=claim)), INVALID)
        line = auth_lines(all_logs)[-1]
        assert (line.sub, line.tenant, line.decision) == (sub, logged, "invalid:bad_tenant")
    _refused(await _list(zer0, signer.mint_identity(sub=sub, tenant="y" * 65)), INVALID)
    assert auth_lines(all_logs)[-1].tenant is None


def test_wrong_tenant_refusal_is_gone():
    assert not hasattr(identity, "WRONG_TENANT")


async def test_no_role_is_refused(zer0, signer, all_logs):
    no_access = "You don't have access to code0. Ask a Zer0 admin."
    _refused(await _list(zer0, signer.mint_identity(role=None)), no_access)      # roles: []
    assert auth_lines(all_logs)[-1].decision == "no_role"
    _refused(await _list(zer0, signer.mint_identity(roles=None)), no_access)     # claim absent
    _refused(await _list(zer0, signer.mint_identity(roles=["owner"])), no_access)  # unknown role
    _refused(await _list(zer0, signer.mint_identity(roles="editor")), no_access)   # not a list


async def test_role_is_roles_first_element(zer0, signer):
    # Zer0 sends one role; code0 reads roles[0] (spec/architecture.md) — not the highest of a list
    result = await zer0.call("start_build", {"idea": "a shared grocery list for a flat"},
                             identity=signer.mint_identity(roles=["viewer", "admin"]))
    _refused(result, "You need editor access to code0 to start builds. Ask a Zer0 admin.")


async def test_missing_header_is_refused_on_every_tool(zer0, signer, all_logs):
    missing = "code0 needs to know who is asking — ask through Zer0."
    for tool, args in (("list_builds", {}), ("get_build", {"build_id": "b_x"}),
                       ("start_build", {"idea": "a shared grocery list for a flat"})):
        _refused(await zer0.call(tool, args, identity=None), missing)
        line = auth_lines(all_logs)[-1]
        assert (line.tool, line.decision, line.sub) == (tool, "missing", None)


async def test_garbage_and_oversized_headers_are_refused(zer0, signer):
    _refused(await _list(zer0, "not-a-jwt"), INVALID)
    _refused(await _list(zer0, "a.b.c"), INVALID)
    _refused(await _list(zer0, "x" * 9000), INVALID)


async def test_jwks_unreachable_is_refused_plainly(zer0, signer):
    signer.stop()
    _refused(await _list(zer0, signer.mint_identity()), INVALID)


async def test_no_issuer_configured_refuses_every_call(signer, monkeypatch, all_logs):
    """No CODE0_ZER0_ISSUER: the header cannot be verified, so every tool call is refused (and logged)."""
    from code0.config import reset_settings
    from code0.main import create_app
    from code0.zer0 import server

    from .conftest import MCP_TOKEN, Zer0

    monkeypatch.setenv("CODE0_MCP_TOKEN", MCP_TOKEN)
    monkeypatch.delenv("CODE0_ZER0_ISSUER", raising=False)
    reset_settings()
    app = create_app()
    logging.getLogger().addHandler(all_logs.handler)   # create_app() resets the root handlers
    try:
        z = Zer0(app)
        for token in (signer.mint_identity(), None):
            result = await z.call("list_builds", {}, identity=token)
            _refused(result, "code0's Zer0 link isn't configured.")
        assert {line.decision for line in auth_lines(all_logs)} == {"no_issuer"}
        assert signer.jwks_fetches == 0
    finally:
        await server.stop(app)


async def test_identity_is_verified_per_call_not_per_session(zer0, signer):
    """One MCP session, three calls: each is judged by its own header."""
    async with zer0.session(signer.mint_identity(role="viewer")) as client:
        assert (await client.call_tool("list_builds", {})).is_error is False
        zer0.use_identity(client, signer.mint_identity(tenant="ACME"))
        assert (await client.call_tool("list_builds", {})).is_error is True
        zer0.use_identity(client, None)
        assert (await client.call_tool("list_builds", {})).is_error is True


def test_jwks_cache_is_the_shared_oidc_client(mcp_app, signer):
    """The MCP surface reuses ``app.state.oidc_clients`` (the web sign-in's discovery/JWKS cache)."""
    runtime = mcp_app.state.zer0_mcp
    from code0.config import get_settings

    client = runtime.env.oidc(get_settings())
    assert mcp_app.state.oidc_clients[(signer.url, "code0")] is client


def test_refetch_limit_resets(signer):
    identity.reset_refetch_limit()
    assert identity._last_refetch == {}
