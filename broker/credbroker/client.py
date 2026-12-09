"""Talk to the broker from an agent's own unix user."""
from __future__ import annotations

import base64
import http.client
import json
import re
import socket
import sys

from .config import API_SOCKET_PATH, SOCKET_PATH

# sign_in waits up to 5 minutes for the owner's tap.
TIMEOUT = 330


def call(op: str, path: str = SOCKET_PATH, **args) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(TIMEOUT)
        s.connect(path)
        s.sendall(json.dumps({"op": op, **args}).encode() + b"\n")
        line = s.makefile("rb").readline()
    return json.loads(line)


# The most of an answer's body that `api_call` hands back. A tool's result is read whole by the
# agent; a script that wants more calls the socket itself.
MAX_SHOWN = 100_000
# Set here from the call's own fields, so not taken from `headers` as well.
OURS = {"host", "content-length", "vouch-reason"}


class _Unix(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def api_call(api: str, method: str, path: str, query: str = "", headers: dict | None = None, body: str = "", reason: str = "",
             socket_path: str = API_SOCKET_PATH) -> dict:
    """One API call through the broker, on the same socket a script would use: the broker checks the
    grant, asks the owner, adds the key, and takes the key out of the answer. Nothing is decided here."""
    headers = headers or {}
    if (not all(isinstance(v, str) for v in (api, method, path, query, body, reason)) or not isinstance(headers, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items())):
        return {"ok": False, "error": "bad_request", "message": "every field is text, and headers is an object of names to text"}
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", api) or not re.fullmatch(r"[A-Z]{1,10}", method) or not path.startswith("/"):
        return {"ok": False, "error": "bad_request",
                "message": "api is a name from `apis`, method is in capitals like GET, and path starts with /"}
    if odd := sorted(k for k in headers if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", k)):
        return {"ok": False, "error": "bad_request", "message": f"not a header name: {odd[0][:40]!r}"}
    if taken := sorted(k for k in headers if k.lower() in OURS):
        return {"ok": False, "error": "bad_request", "message": f"do not set {', '.join(taken)}: use the tool's own fields"}
    data = body.encode()
    conn = _Unix(socket_path, TIMEOUT)
    try:
        conn.putrequest(method, path + ("?" + query if query else ""), skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", api)
        if reason:
            conn.putheader("Vouch-Reason", reason.encode())
        for name, value in headers.items():
            conn.putheader(name, value.encode())
        if data or method in ("POST", "PUT", "PATCH"):
            conn.putheader("Content-Length", str(len(data)))
        conn.endheaders(data)
        r = conn.getresponse()
        got = r.read()
    except (ValueError, http.client.InvalidURL) as e:  # a line break in a header, a space in the path
        return {"ok": False, "error": "bad_request", "message": str(e)[:200]}
    except (FileNotFoundError, ConnectionRefusedError):
        return {"ok": False, "error": "broker_unavailable", "message": "the credential broker is not running; tell whoever runs this machine"}
    except PermissionError:
        return {"ok": False, "error": "broker_unavailable", "message": "no access to the broker's API socket; tell whoever runs this machine"}
    except (OSError, http.client.HTTPException) as e:
        return {"ok": False, "error": "no_answer", "message": f"the broker did not answer: {type(e).__name__}"}
    finally:
        conn.close()
    out = {"ok": True, "status": r.status, "headers": {k.lower(): v for k, v in r.getheaders()}}
    shown = got[:MAX_SHOWN]
    try:
        # Cut on a byte, so the last character may be half of one.
        out["body"] = shown.decode() if len(got) <= MAX_SHOWN else shown.decode(errors="ignore")
    except UnicodeDecodeError:
        out["body_base64"] = base64.b64encode(shown).decode()
    if len(got) > MAX_SHOWN:
        out["truncated"] = f"the first {MAX_SHOWN} of {len(got)} bytes. For all of it, make the call from a script"
    return out


USAGE = """usage: credbroker whoami
       credbroker logins
       credbroker apis
       credbroker approvals [--all]
       credbroker revoke --mine <login title>
       credbroker revoke <agent> <login title>     (admins)
       credbroker revoke --mine --api <api> <rule name>
       credbroker revoke <agent> --api <api> <rule name>   (admins)
       credbroker grant ...                        (root: API grants; see credbroker grant)
       credbroker admin set-password [user name]   (root: the admin page's account)"""


def parse(argv: list[str]) -> tuple[str, dict]:
    match argv:
        case ["whoami"] | ["logins"] | ["apis"]:
            return argv[0], {}
        case ["approvals"]:
            return "approvals", {}
        case ["approvals", "--all"]:
            return "approvals", {"all": True}
        case ["revoke", "--mine", "--api", api, *rule] if rule:
            return "revoke", {"api": api, "rule": " ".join(rule)}
        case ["revoke", agent, "--api", api, *rule] if rule:
            return "revoke", {"agent": agent, "api": api, "rule": " ".join(rule)}
        case ["revoke", *rest] if "--api" in rest:  # an API and no rule: not a login called "--api"
            sys.exit(USAGE)
        case ["revoke", "--mine", *title] if title:
            return "revoke", {"login": " ".join(title)}
        case ["revoke", agent, *title] if title:
            return "revoke", {"agent": agent, "login": " ".join(title)}
    sys.exit(USAGE)


def main() -> None:
    if sys.argv[1:2] == ["grant"]:
        from .grantcli import main as grant
        return grant(sys.argv[2:])
    if sys.argv[1:2] == ["admin"]:
        from .admin import cli
        try:
            return print(cli(sys.argv[2:]))
        except ValueError as e:
            sys.exit(str(e) if str(e).startswith("usage:") else f"credbroker admin: {e}")
    op, args = parse(sys.argv[1:])
    try:
        resp = call(op, **args)
    except (FileNotFoundError, ConnectionRefusedError):
        sys.exit(f"credbroker: broker not running ({SOCKET_PATH})")
    except PermissionError:
        sys.exit(f"credbroker: no access to {SOCKET_PATH} (not in group credbroker-clients?)")
    print(json.dumps(resp))
    sys.exit(0 if resp.get("ok") else 1)
