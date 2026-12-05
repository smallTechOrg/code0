"""Where a tenant's Claude login (a ``claude setup-token`` value) is kept (spec/architecture.md →
"Tenant Claude logins"; spec/data.md → tenant_settings, "Secrets outside the database").

- ``DbEncryptedStore`` (``CODE0_CREDENTIALS_STORE=db``): Fernet ciphertext in
  ``tenant_settings.claude_token_ciphertext``. The key is ``CODE0_CREDENTIALS_KEY``; locally, when unset,
  one is generated into ``{CODE0_DATA_DIR}/credentials.key`` (mode 0600) with a WARNING. A key that
  can't decrypt the stored value raises ``CredentialKeyError`` with a plain sentence — never the
  ciphertext or the cryptography library's detail.
- ``SecretManagerStore`` (``CODE0_CREDENTIALS_STORE=secretmanager``): secret
  ``code0-claude-token-<tenant>`` (provisioned by ``deploy.sh``; this code never creates secrets).
  ``put`` = add a version, then disable the older enabled ones; ``get`` = access ``latest`` (not found /
  no enabled version → None); ``delete`` = disable every enabled version.

Both cache ``get`` for 60 s per tenant (``put``/``delete`` invalidate). Values are never logged; the
stores' reprs carry no secret material.
"""

from __future__ import annotations

import os
import re
import stat
import threading
import time
from pathlib import Path
from typing import Any, Protocol

from code0.config import Settings, get_settings
from code0.logging import get_logger

log = get_logger("code0.tenants")

CACHE_TTL_S = 60.0
SECRET_PREFIX = "code0-claude-token-"
KEY_FILE = "credentials.key"


class CredentialStoreError(Exception):
    """A store operation failed. ``code``: ``missing_secret`` (the tenant's Secret Manager secret isn't
    provisioned) | ``unavailable`` (the backend failed) | ``key`` (the credentials key is wrong)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class CredentialKeyError(CredentialStoreError):
    def __init__(self, message: str):
        super().__init__("key", message)


class TenantCredentialStore(Protocol):
    name: str                                            # "db" | "secretmanager"

    def get(self, tenant: str) -> str | None: ...        # cached 60 s

    def put(self, tenant: str, token: str) -> None: ...

    def delete(self, tenant: str) -> None: ...


class _TtlCache:
    """tenant → (value, expires). Thread-safe; ``None`` (no token) is cached too."""

    def __init__(self, ttl_s: float):
        self.ttl_s = ttl_s
        self._items: dict[str, tuple[str | None, float]] = {}
        self._lock = threading.Lock()

    def get(self, tenant: str) -> tuple[bool, str | None]:
        with self._lock:
            hit = self._items.get(tenant)
            if hit is None or hit[1] <= time.monotonic():
                self._items.pop(tenant, None)
                return False, None
            return True, hit[0]

    def set(self, tenant: str, value: str | None) -> None:
        if self.ttl_s <= 0:
            return
        with self._lock:
            self._items[tenant] = (value, time.monotonic() + self.ttl_s)

    def invalidate(self, tenant: str | None = None) -> None:
        with self._lock:
            if tenant is None:
                self._items.clear()
            else:
                self._items.pop(tenant, None)


# ---- key management (db store) ------------------------------------------------------------------------


def _fernet(key: bytes):
    from cryptography.fernet import Fernet

    try:
        return Fernet(key)
    except (ValueError, TypeError):
        raise CredentialKeyError("The credentials key is not a valid Fernet key (32 url-safe "
                                 "base64-encoded bytes; generate one with "
                                 "`uv run python -c \"from cryptography.fernet import Fernet; "
                                 "print(Fernet.generate_key().decode())\"`).") from None


def key_path(settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    return settings.data_path / KEY_FILE


def load_key(settings: Settings | None = None) -> bytes:
    """``CODE0_CREDENTIALS_KEY``; else (local only) ``{CODE0_DATA_DIR}/credentials.key``, generated
    with mode 0600 and a WARNING when missing. Raises ``CredentialKeyError`` on a malformed key, a key
    file readable by others, or no key outside ``CODE0_ENV=local``."""
    settings = settings or get_settings()
    if settings.credentials_key is not None:
        key = settings.credentials_key.get_secret_value().strip().encode()
        _fernet(key)
        return key
    if not settings.is_local:
        raise CredentialKeyError("CODE0_CREDENTIALS_STORE=db needs CODE0_CREDENTIALS_KEY outside "
                                 "CODE0_ENV=local.")
    path = key_path(settings)
    if not path.exists():
        from cryptography.fernet import Fernet

        path.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass  # another process won the race — read theirs below
        else:
            with os.fdopen(fd, "wb") as f:
                f.write(key + b"\n")
            log.warning("credentials_key_generated",
                        extra={"path": str(path),
                               "hint": "set CODE0_CREDENTIALS_KEY to keep tenant Claude logins "
                                       "readable if this data dir is lost"})
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise CredentialKeyError(f"{path} must be readable by its owner only (chmod 600); "
                                 f"it is {oct(mode)}.")
    key = path.read_bytes().strip()
    _fernet(key)
    return key


# ---- DbEncryptedStore --------------------------------------------------------------------------------


class DbEncryptedStore:
    name = "db"

    def __init__(self, key: bytes | None = None, *, settings: Settings | None = None,
                 ttl_s: float = CACHE_TTL_S):
        self._settings = settings
        self._key = key
        self._cache = _TtlCache(ttl_s)
        self._lock = threading.Lock()
        self._f = None

    def __repr__(self) -> str:  # never the key
        return "DbEncryptedStore()"

    def _cipher(self):
        with self._lock:
            if self._f is None:
                self._f = _fernet(self._key if self._key is not None else load_key(self._settings))
            return self._f

    def check_key(self) -> None:
        """Load (locally: create) the key now — the service calls this at startup."""
        self._cipher()

    def get(self, tenant: str) -> str | None:
        hit, value = self._cache.get(tenant)
        if hit:
            return value
        from cryptography.fernet import InvalidToken

        from code0.db.engine import session_scope
        from code0.db.models import TenantSettings

        with session_scope() as s:
            row = s.get(TenantSettings, tenant)
            blob = bytes(row.claude_token_ciphertext) if row and row.claude_token_ciphertext else None
        value = None
        if blob is not None:
            try:
                value = self._cipher().decrypt(blob).decode("utf-8")
            except InvalidToken:
                log.error("credentials_decrypt_failed", extra={"tenant": tenant})
                raise CredentialKeyError("code0 can't read this team's saved Claude login: the "
                                         "credentials key (CODE0_CREDENTIALS_KEY) is not the one it "
                                         "was saved with. Restore that key, or save the login "
                                         "again.") from None
        self._cache.set(tenant, value)
        return value

    def put(self, tenant: str, token: str) -> None:
        from code0.db.engine import session_scope
        from code0.db.models import TenantSettings

        blob = self._cipher().encrypt(token.encode("utf-8"))
        with session_scope() as s:
            row = s.get(TenantSettings, tenant, with_for_update=True)
            if row is None:
                row = TenantSettings(tenant=tenant)
                s.add(row)
            row.claude_token_ciphertext = blob
        self._cache.invalidate(tenant)

    def delete(self, tenant: str) -> None:
        from code0.db.engine import session_scope
        from code0.db.models import TenantSettings

        with session_scope() as s:
            row = s.get(TenantSettings, tenant, with_for_update=True)
            if row is not None:
                row.claude_token_ciphertext = None
        self._cache.invalidate(tenant)

    def invalidate(self, tenant: str | None = None) -> None:
        self._cache.invalidate(tenant)


# ---- SecretManagerStore --------------------------------------------------------------------------------


def secret_id(tenant: str) -> str:
    """``code0-claude-token-<tenant>``; characters a secret id can't hold become ``_``."""
    return SECRET_PREFIX + re.sub(r"[^A-Za-z0-9_-]", "_", tenant)


def _default_retry():
    from google.api_core import retry as gretry

    return gretry.Retry(predicate=gretry.if_transient_error, initial=0.2, maximum=2.0,
                        multiplier=2.0, timeout=10.0)


class SecretManagerStore:
    name = "secretmanager"

    def __init__(self, project: str, *, client: Any = None, ttl_s: float = CACHE_TTL_S,
                 retry: Any = None, timeout: float = 10.0):
        if not project:
            raise CredentialStoreError("unavailable", "CODE0_CREDENTIALS_STORE=secretmanager needs "
                                                      "CODE0_GCP_PROJECT.")
        self.project = project
        self._client = client
        self._cache = _TtlCache(ttl_s)
        self._retry = retry if retry is not None else _default_retry()
        self._timeout = timeout
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"SecretManagerStore(project={self.project!r})"

    @property
    def client(self):
        with self._lock:
            if self._client is None:  # lazily: no network or ADC lookup on construction
                from google.cloud import secretmanager

                self._client = secretmanager.SecretManagerServiceClient(transport="rest")
            return self._client

    def _secret(self, tenant: str) -> str:
        return f"projects/{self.project}/secrets/{secret_id(tenant)}"

    def _kw(self) -> dict[str, Any]:
        return {"retry": self._retry, "timeout": self._timeout}

    def _unavailable(self, op: str, tenant: str, e: Exception) -> CredentialStoreError:
        log.error("secretmanager_failed", extra={"op": op, "tenant": tenant,
                                                  "error": type(e).__name__})
        return CredentialStoreError("unavailable", "Secret Manager isn't answering right now — "
                                                   "try again in a minute.")

    def _enabled_versions(self, tenant: str) -> list[str]:
        pager = self.client.list_secret_versions(
            request={"parent": self._secret(tenant), "filter": "state:ENABLED"}, **self._kw())
        return [v.name for v in pager]

    def get(self, tenant: str) -> str | None:
        hit, value = self._cache.get(tenant)
        if hit:
            return value
        from google.api_core import exceptions as gexc

        value = None
        try:
            try:
                resp = self.client.access_secret_version(
                    name=f"{self._secret(tenant)}/versions/latest", **self._kw())
            except (gexc.FailedPrecondition, gexc.BadRequest):
                # ``latest`` is disabled: use the newest enabled version, if there is one.
                names = self._enabled_versions(tenant)
                resp = self.client.access_secret_version(name=names[0], **self._kw()) if names else None
            if resp is not None:
                import google_crc32c

                data = bytes(resp.payload.data)
                if resp.payload.data_crc32c and google_crc32c.value(data) != resp.payload.data_crc32c:
                    raise CredentialStoreError("unavailable", "Secret Manager returned a damaged "
                                                              "value — try again.")
                value = data.decode("utf-8") or None
        except gexc.NotFound:
            value = None
        except CredentialStoreError:
            raise
        except gexc.GoogleAPIError as e:
            raise self._unavailable("get", tenant, e) from None
        self._cache.set(tenant, value)
        return value

    def put(self, tenant: str, token: str) -> None:
        from google.api_core import exceptions as gexc
        import google_crc32c

        data = token.encode("utf-8")
        try:
            new = self.client.add_secret_version(
                request={"parent": self._secret(tenant),
                         "payload": {"data": data, "data_crc32c": google_crc32c.value(data)}},
                **self._kw())
            for name in self._enabled_versions(tenant):
                if name != new.name:
                    self.client.disable_secret_version(name=name, **self._kw())
        except gexc.NotFound:
            raise CredentialStoreError("missing_secret", "Ask the operator to provision the tenant's "
                                                         "secret.") from None
        except gexc.GoogleAPIError as e:
            raise self._unavailable("put", tenant, e) from None
        finally:
            self._cache.invalidate(tenant)

    def delete(self, tenant: str) -> None:
        from google.api_core import exceptions as gexc

        try:
            for name in self._enabled_versions(tenant):
                self.client.disable_secret_version(name=name, **self._kw())
        except gexc.NotFound:
            pass  # nothing provisioned → nothing stored
        except gexc.GoogleAPIError as e:
            raise self._unavailable("delete", tenant, e) from None
        finally:
            self._cache.invalidate(tenant)

    def invalidate(self, tenant: str | None = None) -> None:
        self._cache.invalidate(tenant)


# ---- process-wide store ------------------------------------------------------------------------------

_store: TenantCredentialStore | None = None
_store_settings: Settings | None = None
_override: TenantCredentialStore | None = None
_store_lock = threading.Lock()


def get_store(settings: Settings | None = None) -> TenantCredentialStore | None:
    """The configured store (``None`` for ``CODE0_CREDENTIALS_STORE=env``). One per settings object,
    so its 60 s cache is shared by the provider, the intake calls, the claim and the admin API."""
    global _store, _store_settings
    if _override is not None:
        return _override
    settings = settings or get_settings()
    with _store_lock:
        if _store is not None and _store_settings is settings:
            return _store
        if settings.credentials_store == "db":
            store: TenantCredentialStore | None = DbEncryptedStore(settings=settings)
        elif settings.credentials_store == "secretmanager":
            store = SecretManagerStore(settings.gcp_project or "")
        else:
            store = None
        _store, _store_settings = store, settings
        return store


def set_store(store: TenantCredentialStore | None) -> None:
    """Tests: force a store (e.g. ``SecretManagerStore`` on ``fake_secretmanager``); ``None`` clears."""
    global _override
    _override = store


def reset_store() -> None:
    global _store, _store_settings, _override
    with _store_lock:
        _store = _store_settings = _override = None
