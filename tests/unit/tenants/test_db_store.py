"""4C — ``DbEncryptedStore`` + key management (spec/architecture.md → "Tenant Claude logins": Fernet
ciphertext in ``tenant_settings``; ``CODE0_CREDENTIALS_KEY`` or a generated 0600 ``credentials.key``;
a wrong key fails clearly without leaking ciphertext details)."""

from __future__ import annotations

import logging
import os
import stat

import pytest
from cryptography.fernet import Fernet

from code0.db.engine import session_scope
from code0.db.models import TenantSettings
from code0.tenants import store as store_mod
from code0.tenants.store import CredentialKeyError, DbEncryptedStore, load_key

SENTINEL = "sk-ant-oat01-SENTINEL" + "Zq7" * 12


def _row(tenant: str) -> TenantSettings | None:
    with session_scope() as s:
        row = s.get(TenantSettings, tenant)
        if row is not None:
            s.expunge(row)
        return row


def test_put_get_round_trip_stores_only_fernet_ciphertext(use_store, settings):
    key = Fernet.generate_key()
    use_store("db", CODE0_CREDENTIALS_KEY=key.decode())
    st = DbEncryptedStore()
    assert st.get("acme") is None
    st.put("acme", SENTINEL)
    assert st.get("acme") == SENTINEL
    blob = bytes(_row("acme").claude_token_ciphertext)
    assert SENTINEL.encode() not in blob and SENTINEL not in blob.decode("ascii")
    assert Fernet(key).decrypt(blob).decode() == SENTINEL          # it really is Fernet(key)
    assert SENTINEL not in repr(st) and key.decode() not in repr(st)
    # a fresh store (another process) reads it back with the same key
    assert DbEncryptedStore().get("acme") == SENTINEL
    # nothing written to the data dir when the key comes from the env
    assert not store_mod.key_path().exists()


def test_delete_clears_the_ciphertext(use_store):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    st = DbEncryptedStore()
    st.put("acme", SENTINEL)
    st.delete("acme")
    assert st.get("acme") is None and _row("acme").claude_token_ciphertext is None
    st.delete("nobody")                                             # no row → no error


def test_local_key_is_generated_0600_with_a_warning_and_reused(use_store, caplog, tmp_path):
    settings = use_store("db")
    assert settings.credentials_key is None
    path = store_mod.key_path()
    assert path.parent == settings.data_path and str(path).startswith(str(tmp_path))
    caplog.set_level(logging.WARNING, logger="code0.tenants")
    key = load_key()
    assert path.exists() and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_bytes().strip() == key
    assert any(r.getMessage() == "credentials_key_generated" for r in caplog.records)
    caplog.clear()
    assert load_key() == key                                        # reused, no new warning
    assert not any(r.getMessage() == "credentials_key_generated" for r in caplog.records)
    DbEncryptedStore().put("smalltech", SENTINEL)
    assert DbEncryptedStore().get("smalltech") == SENTINEL


def test_key_file_readable_by_others_is_refused(use_store):
    use_store("db")
    load_key()
    path = store_mod.key_path()
    os.chmod(path, 0o644)
    with pytest.raises(CredentialKeyError) as e:
        load_key()
    assert "chmod 600" in e.value.message


@pytest.mark.parametrize("bad", ["not-a-key", "x" * 44, Fernet.generate_key().decode()[:-4]])
def test_malformed_env_key_fails_clearly(use_store, bad):
    use_store("db", CODE0_CREDENTIALS_KEY=bad)
    with pytest.raises(CredentialKeyError) as e:
        DbEncryptedStore().check_key()
    assert "not a valid Fernet key" in e.value.message and bad not in e.value.message


def test_wrong_key_fails_clearly_without_ciphertext_details(use_store, caplog):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    DbEncryptedStore().put("acme", SENTINEL)
    blob = bytes(_row("acme").claude_token_ciphertext)
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())   # the key "changed"
    caplog.set_level(logging.DEBUG)
    with pytest.raises(CredentialKeyError) as e:
        DbEncryptedStore().get("acme")
    msg = str(e.value)
    assert "credentials key" in msg and "save the login again" in msg
    assert blob.decode() not in msg and SENTINEL not in msg
    assert e.value.__cause__ is None and e.value.__suppress_context__  # no InvalidToken chain
    assert blob.decode() not in caplog.text and SENTINEL not in caplog.text


def test_production_without_key_is_refused(use_store, monkeypatch):
    from code0.config import get_settings, reset_settings, set_process_role

    monkeypatch.setenv("CODE0_ENV", "production")
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")
    reset_settings()
    set_process_role("service")
    with pytest.raises(ValueError, match="needs CODE0_CREDENTIALS_KEY"):
        get_settings()
    # …and the store itself never invents a key outside local (e.g. for a non-service process)
    set_process_role("worker")
    try:
        reset_settings()
        with pytest.raises(CredentialKeyError):
            load_key(get_settings())
    finally:
        set_process_role("service")
        monkeypatch.setenv("CODE0_ENV", "local")
        reset_settings()


def test_get_is_cached_and_put_invalidates(use_store):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    st = DbEncryptedStore()
    st.put("acme", SENTINEL)
    assert st.get("acme") == SENTINEL
    with session_scope() as s:                                       # another process deletes it
        s.get(TenantSettings, "acme").claude_token_ciphertext = None
    assert st.get("acme") == SENTINEL                                # still within the 60 s cache
    st.invalidate("acme")
    assert st.get("acme") is None
    st.put("acme", SENTINEL + "2")
    assert st.get("acme") == SENTINEL + "2"


def test_cache_expires(use_store):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    st = DbEncryptedStore(ttl_s=0)
    st.put("acme", SENTINEL)
    assert st.get("acme") == SENTINEL
    with session_scope() as s:
        s.get(TenantSettings, "acme").claude_token_ciphertext = None
    assert st.get("acme") is None


def test_get_store_follows_the_setting(use_store):
    from code0.tenants.store import SecretManagerStore, get_store

    use_store("env")
    assert get_store() is None
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    st = get_store()
    assert isinstance(st, DbEncryptedStore) and get_store() is st     # one per settings object
    use_store("secretmanager", CODE0_GCP_PROJECT="p1")
    sm = get_store()
    assert isinstance(sm, SecretManagerStore) and sm.project == "p1" and sm._client is None  # lazy
