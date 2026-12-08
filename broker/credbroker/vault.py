"""Optional: HashiCorp Vault, read with the broker's AppRole. Its own secrets at startup, and API keys (stores.py)."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from pathlib import Path


class VaultError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status  # the HTTP status, or None when Vault did not answer


def _call(addr: str, method: str, path: str, token: str | None = None, body: dict | None = None) -> dict:
    req = urllib.request.Request(f"{addr.rstrip('/')}/v1/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    if token:
        req.add_header("X-Vault-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise VaultError(f"{method} {path}: HTTP {e.code}", e.code) from None
    except OSError as e:
        raise VaultError(f"{method} {path}: {type(e).__name__}") from None
    return json.loads(raw) if raw else {}


def read_kv(addr: str, path: str, creds: Path) -> dict:
    """One login, one read, and the token is revoked. `creds` holds role_id and secret_id."""
    login = _call(addr, "POST", "auth/approle/login", body={
        "role_id": (creds / "role_id").read_text().strip(),
        "secret_id": (creds / "secret_id").read_text().strip(),
    })
    token = login["auth"]["client_token"]
    try:
        return _call(addr, "GET", path, token)["data"]["data"]
    finally:
        try:
            _call(addr, "POST", "auth/token/revoke-self", token)
        except VaultError:
            pass  # it expires on its own within the hour


def read(addr: str, path: str, creds: Path) -> dict[str, str]:
    """`path` is the secret's KV v2 API path, e.g. secret/data/credbroker."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_.-]+)+", path):
        raise VaultError("CREDBROKER_VAULT_PATH must be the secret's KV v2 API path, like secret/data/credbroker")
    return read_kv(addr, path, creds)
