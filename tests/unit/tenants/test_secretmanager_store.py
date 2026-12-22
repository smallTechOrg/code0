"""4C — ``SecretManagerStore`` with the real ``google-cloud-secret-manager`` REST client against
``tests/fixtures/fake_secretmanager.py``: add a version, read latest, disable older versions, delete
disables all, a refused creation → ``missing_secret`` (the API's 409), outages → ``unavailable``."""

from __future__ import annotations

import pytest

from code0.tenants.store import CredentialStoreError, secret_id

SENTINEL = "sk-ant-oat01-SENTINEL" + "Zq7" * 12
PROJECT = "test-project"
SECRET = "code0-claude-token-acme"


def test_secret_id_is_prefixed_and_sanitised():
    assert secret_id("acme") == SECRET
    assert secret_id("small.tech/x y") == "code0-claude-token-small_tech_x_y"


def test_put_adds_a_version_and_disables_older_ones(fake_sm, sm_store):
    fake_sm.create_secret(PROJECT, SECRET)
    st = sm_store()
    st.put("acme", "first-token-" + "a" * 20)
    st.put("acme", SENTINEL)
    assert fake_sm.versions(PROJECT, SECRET) == [
        (1, "DISABLED", ("first-token-" + "a" * 20).encode()),
        (2, "ENABLED", SENTINEL.encode()),
    ]
    assert st.get("acme") == SENTINEL                                  # latest
    st.put("acme", SENTINEL + "3")
    states = [s for _, s, _ in fake_sm.versions(PROJECT, SECRET)]
    assert states == ["DISABLED", "DISABLED", "ENABLED"]
    assert st.get("acme") == SENTINEL + "3"                            # put invalidated the cache
    # the store never sends the value anywhere but the addVersion body
    assert all(SENTINEL not in path for _, path in fake_sm.requests)


def test_get_reads_latest_and_is_cached(fake_sm, sm_store):
    fake_sm.create_secret(PROJECT, SECRET)
    st = sm_store()
    st.put("acme", SENTINEL)
    assert st.get("acme") == SENTINEL
    n = len(fake_sm.requests)
    assert st.get("acme") == SENTINEL and len(fake_sm.requests) == n  # cached: no request
    assert sm_store(ttl_s=0).get("acme") == SENTINEL                   # a fresh reader


def test_delete_disables_every_version_and_get_returns_none(fake_sm, sm_store):
    fake_sm.create_secret(PROJECT, SECRET)
    st = sm_store()
    st.put("acme", SENTINEL)
    st.put("acme", SENTINEL + "2")
    st.delete("acme")
    assert {s for _, s, _ in fake_sm.versions(PROJECT, SECRET)} == {"DISABLED"}
    assert st.get("acme") is None
    assert sm_store(ttl_s=0).get("acme") is None


def test_latest_disabled_falls_back_to_the_newest_enabled_version(fake_sm, sm_store):
    """An operator disabled the newest version by hand: ``latest`` is refused (FAILED_PRECONDITION),
    the newest still-enabled version is used."""
    fake_sm.create_secret(PROJECT, SECRET)
    client = sm_store().client
    for value in (b"v1-" + b"x" * 20, b"v2-" + b"y" * 20):
        client.add_secret_version(request={"parent": f"projects/{PROJECT}/secrets/{SECRET}",
                                           "payload": {"data": value}})
    client.disable_secret_version(name=f"projects/{PROJECT}/secrets/{SECRET}/versions/2")
    assert sm_store(ttl_s=0).get("acme") == "v1-" + "x" * 20


def test_first_save_creates_the_secret_then_adds_one_version(fake_sm, sm_store):
    st = sm_store(env="local")
    assert st.get("acme") is None                                      # no secret, no versions
    st.put("acme", SENTINEL)
    [c] = fake_sm.create_requests
    assert c["project"] == PROJECT and c["secret_id"] == SECRET
    assert c["labels"] == {"product": "code0", "env": "local", "code0_tenant": "acme"}
    assert c["replication"] == {"automatic": {}}
    assert fake_sm.versions(PROJECT, SECRET) == [(1, "ENABLED", SENTINEL.encode())]
    assert st.get("acme") == SENTINEL
    st.put("acme", SENTINEL + "2")                                     # second save: no create
    assert len(fake_sm.create_requests) == 1
    assert [s for _, s, _ in fake_sm.versions(PROJECT, SECRET)] == ["DISABLED", "ENABLED"]
    assert st.get("acme") == SENTINEL + "2"
    assert all(SENTINEL not in path for _, path in fake_sm.requests)


def test_existing_secret_gets_no_create_request(fake_sm, sm_store):
    fake_sm.create_secret(PROJECT, "code0-claude-token-smalltech")
    sm_store().put("smalltech", SENTINEL)
    assert fake_sm.create_requests == []


def test_create_already_exists_still_adds_the_version(fake_sm, sm_store):
    """A concurrent save created the secret between our NotFound and our create: carry on."""
    st = sm_store()
    real = st.client.add_secret_version
    calls = {"n": 0}

    def racing_add(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            fake_sm.create_secret(PROJECT, SECRET)       # the other save wins
            from google.api_core import exceptions as gexc
            raise gexc.NotFound("not found")
        return real(*a, **kw)

    st.client.add_secret_version = racing_add
    st.put("acme", SENTINEL)
    assert len(fake_sm.create_requests) == 1                           # ours was refused: ALREADY_EXISTS
    assert fake_sm.versions(PROJECT, SECRET) == [(1, "ENABLED", SENTINEL.encode())]


def test_refused_creation_is_missing_secret_with_the_operator_sentence(fake_sm, sm_store):
    fake_sm.deny_create = True
    st = sm_store()
    with pytest.raises(CredentialStoreError) as e:
        st.put("acme", SENTINEL)
    assert e.value.code == "missing_secret"
    assert e.value.message == ("code0 can't create this team's secret yet — ask the code0 operator "
                               "to allow it.")
    assert SENTINEL not in str(e.value)
    assert fake_sm.secrets == {} and st.get("acme") is None
    st.delete("acme")                                                  # nothing to disable → fine


def test_add_version_403_on_missing_secret_is_missing_secret(fake_sm, sm_store):
    fake_sm.deny_all_for_unknown = True
    st = sm_store()
    with pytest.raises(CredentialStoreError) as e:
        st.put("acme", SENTINEL)
    assert e.value.code == "missing_secret"
    assert e.value.message == ("code0 can't create this team's secret yet — ask the code0 operator "
                               "to allow it.")
    assert SENTINEL not in str(e.value)
    assert fake_sm.secrets == {}


def test_create_aborted_is_not_swallowed_as_already_exists(fake_sm, sm_store):
    from google.api_core import exceptions as gexc

    st = sm_store()

    def aborted(*a, **kw):
        raise gexc.Aborted("contention")

    st.client.create_secret = aborted
    with pytest.raises(CredentialStoreError) as e:
        st.put("acme", SENTINEL)
    assert e.value.code == "unavailable"


def test_secret_with_no_versions_reads_none(fake_sm, sm_store):
    fake_sm.create_secret(PROJECT, SECRET)
    assert sm_store().get("acme") is None


def test_outage_is_unavailable_and_transient_errors_are_retried(fake_sm, sm_store):
    fake_sm.create_secret(PROJECT, SECRET)
    st = sm_store(ttl_s=0)
    st.put("acme", SENTINEL)
    fake_sm.fail_next(1, 503)
    assert st.get("acme") == SENTINEL                                  # one 503 → retried
    fake_sm.fail_next(500, 503)
    with pytest.raises(CredentialStoreError) as e:
        st.get("acme")
    assert e.value.code == "unavailable" and "Secret Manager" in e.value.message
    with pytest.raises(CredentialStoreError) as e:
        st.put("acme", SENTINEL)
    assert e.value.code == "unavailable" and SENTINEL not in str(e.value)


def test_store_needs_a_project():
    from code0.tenants.store import SecretManagerStore

    with pytest.raises(CredentialStoreError):
        SecretManagerStore("")


def test_repr_has_no_secret(fake_sm, sm_store):
    fake_sm.create_secret(PROJECT, SECRET)
    st = sm_store()
    st.put("acme", SENTINEL)
    st.get("acme")
    assert SENTINEL not in repr(st)
