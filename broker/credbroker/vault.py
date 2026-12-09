"""Optional: HashiCorp Vault, read with the broker's AppRole. Its own secrets at startup, and API keys (stores.py)."""
from __future__ import annotations

import http.client
import json
import logging
import re
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import net

log = logging.getLogger("credbroker")


class VaultError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status  # the HTTP status, or None when Vault did not answer


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error. Followed, it would take the Vault token to whatever address it named."""

    def redirect_request(self, *args, **kwargs):
        return None


# No proxy from the environment, and no redirects. Only ever given an http or https address.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
_warned: set[str] = set()


def check_addr(addr: str, resolve=net.lookup) -> str:
    """VAULT_ADDR is https://. Plain http:// is taken only for an address on this machine or the
    private network, where the AppRole and every secret then cross that network unencrypted."""
    try:
        u = urlsplit(addr)
        host, _ = u.hostname, u.port
    except (ValueError, AttributeError):
        raise VaultError("VAULT_ADDR is not an address") from None
    if u.scheme not in ("http", "https") or not host or u.username is not None or u.query or u.fragment:
        raise VaultError("VAULT_ADDR must be an https:// address, with no user name, query or fragment")
    if u.scheme == "http":
        if not net.private(host, resolve):
            raise VaultError("VAULT_ADDR must be https://. Plain http:// is only taken for a private or loopback address")
        if addr not in _warned:
            _warned.add(addr)
            log.warning("Vault is reached over plain http: the AppRole and every secret cross the network unencrypted")
    return addr.rstrip("/")


def _call(addr: str, method: str, path: str, token: str | None = None, body: dict | None = None) -> dict:
    req = urllib.request.Request(f"{check_addr(addr)}/v1/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    if token:
        req.add_header("X-Vault-Token", token)
    try:
        with _opener.open(req, timeout=15) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise VaultError(f"{method} {path}: HTTP {e.code}", e.code) from None
    except (OSError, http.client.HTTPException) as e:
        raise VaultError(f"{method} {path}: {type(e).__name__}") from None
    return json.loads(raw) if raw else {}


def _once(addr: str, path: str, creds: Path) -> dict:
    """One login, one GET, and the token is revoked. `creds` holds role_id and secret_id."""
    login = _call(addr, "POST", "auth/approle/login", body={
        "role_id": (creds / "role_id").read_text().strip(),
        "secret_id": (creds / "secret_id").read_text().strip(),
    })
    token = login["auth"]["client_token"]
    try:
        return _call(addr, "GET", path, token)
    finally:
        try:
            _call(addr, "POST", "auth/token/revoke-self", token)
        except VaultError:
            pass  # it expires on its own within the hour


def read_kv(addr: str, path: str, creds: Path) -> dict:
    return _once(addr, path, creds)["data"]["data"]


def list_kv(addr: str, path: str, creds: Path) -> list[str]:
    """The names under a KV v2 metadata path, e.g. secret/metadata/apis. A folder's name ends with /."""
    return [k for k in _once(addr, path.rstrip("/") + "?list=true", creds)["data"]["keys"] if isinstance(k, str)]


def read(addr: str, path: str, creds: Path) -> dict[str, str]:
    """`path` is the secret's KV v2 API path, e.g. secret/data/credbroker."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_.-]+)+", path):
        raise VaultError("CREDBROKER_VAULT_PATH must be the secret's KV v2 API path, like secret/data/credbroker")
    return read_kv(addr, path, creds)
