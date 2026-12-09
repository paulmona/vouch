"""What the owner reads on the phone before an API call is made.

The broker writes it from the call itself, so an agent cannot word its own
approval card: the title comes from the method and a few plain words of the path,
and the body is shown as rows with secret-looking values hidden. Everything here
is text the agent chose, so every string is cleaned to what Vouch will accept
(api/broker.yaml, ApiCall) before it is sent. Nothing here is logged.
"""
from __future__ import annotations

import json
import re
import unicodedata
from urllib.parse import parse_qsl

from .approval import _BLANK, _HIDDEN

MAX_ROWS = 50
MAX_LABEL = 100
MAX_VALUE = 300
MAX_RAW = 8192  # bytes of the body shown as it was sent
MAX_PARSED = 256 * 1024  # a longer body is not taken apart into rows; the phone still gets its first 8 KB
MAX_DEPTH = 4
HIDDEN_VALUE = "(hidden)"

# The verb is the method's and nothing else's. A DELETE always reads "Delete".
_VERB = {"GET": "Read", "HEAD": "Check", "POST": "Send to", "PUT": "Replace", "PATCH": "Change", "DELETE": "Delete",
         "OPTIONS": "Ask what is allowed on"}
_GENERAL = {"GET": "Read from {api}", "HEAD": "Check {api}", "POST": "Send to {api}", "PUT": "Replace something on {api}",
            "PATCH": "Change something on {api}", "DELETE": "Delete something on {api}",
            "OPTIONS": "Ask what is allowed on {api}"}
# A path segment is used as the thing's name only when it is a plain lower-case word or a few joined
# by - or _. Anything else (capitals, percent-escapes, dots, a sentence) could be the agent writing
# its own card, and the title stays general.
_WORD = re.compile(r"[a-z][a-z0-9]{0,29}(?:[_-][a-z0-9]{1,30}){0,3}")
_ID = re.compile(r"[0-9]{1,20}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|(?=[0-9a-f]*[0-9])[0-9a-f]{8,64}", re.I)
_PREFIX = re.compile(r"api|rest|v[0-9]{1,3}(?:\.[0-9]{1,3})?")
# Over-matching only hides a value that was harmless. Under-matching would show a password on a lock screen.
_SECRET_NAME = re.compile(r"pass|pwd|secret|token|key|auth|credential|private|signature|cookie|session|bearer|otp|pin$")
_ENCODED = re.compile(r"[A-Za-z0-9+/_-]{64,}={0,2}")


class Unshowable(ValueError):
    """A call the phone cannot be shown, so nobody can be asked about it."""


def title(method: str, path: str, api: str) -> str:
    """In plain words, and general whenever the path does not say plainly what the call is on."""
    parts = [p for p in path.split("/") if p]
    while parts and _PREFIX.fullmatch(parts[0]):
        parts = parts[1:]
    ident = parts.pop() if len(parts) > 1 and _ID.fullmatch(parts[-1]) else None
    if not parts or not _WORD.fullmatch(parts[-1]):
        return _GENERAL[method].format(api=api)
    noun = re.sub(r"[_-]", " ", parts[-1])
    return f"{_VERB[method]} {noun}" + (f" {ident}" if ident else "")


def _clean(text: str, keep: str = "") -> str:
    """Nothing that hides or reorders what the owner reads. `keep` is the line break, where one is allowed."""
    text = text.replace("\r\n", "\n").replace("\t", " ")
    return "".join("?" if c not in keep and (unicodedata.category(c) in _HIDDEN or c in _BLANK) else c for c in text)


def _visible(text: str) -> bool:
    """False for text that would be drawn as nothing: spaces, or marks with no letter under them."""
    return any(unicodedata.category(c)[0] not in "MZ" and unicodedata.category(c) != "Co" and not c.isspace() for c in text)


def _one_line(text, most: int) -> str | None:
    if not isinstance(text, str):
        return None
    text = " ".join(_clean(text).split())
    if len(text) > most:
        text = text[:most - 1] + "…"
    return text if _visible(text) else None


def _value(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        text = repr(v)
        return text if len(text) <= 40 else f"(a number {len(text)} digits long)"
    if _ENCODED.fullmatch(v):
        return f"(encoded data, {len(v)} characters)"
    text = _clean(v, keep="\n")
    if len(text) > MAX_VALUE:
        text = text[:200] + f"… ({len(v)} characters)"
    if text and not _visible(text):
        return "(nothing visible)"
    return text


def _label(path: list[str]) -> str:
    text = _one_line(".".join(path).replace(".[", "["), MAX_LABEL)
    return text or "(no name)"


def _walk(value, path: list[str], secret: bool, out: list[dict]) -> bool:
    """Adds rows for `value`. False when there was no room for all of it."""
    if len(out) >= MAX_ROWS:
        return False
    here = [*path] or ["(body)"]
    if secret:
        out.append({"label": _label(here), "value": HIDDEN_VALUE})
        return True
    if isinstance(value, dict | list):
        if not value:
            out.append({"label": _label(here), "value": "(empty)"})
            return True
        if len(path) >= MAX_DEPTH:
            what = f"{len(value)} fields" if isinstance(value, dict) else f"a list of {len(value)}"
            out.append({"label": _label(here), "value": f"({what}, not shown)"})
            return False
        items = value.items() if isinstance(value, dict) else ((f"[{i}]", v) for i, v in enumerate(value))
        whole = True
        for key, v in items:
            key = str(key)
            if not _walk(v, [*path, key], bool(_SECRET_NAME.search(key.lower())), out):
                whole = False
                if len(out) >= MAX_ROWS:
                    break
        return whole
    out.append({"label": _label(here), "value": _value(value)})
    return True


def rows(content_type: str | None, body: bytes) -> tuple[list[dict], bool]:
    """The body as labelled rows, and whether it holds more than the rows say. A body that is not
    JSON or a form has no rows: the phone shows it as it was sent."""
    if not body:
        return [], False
    kind = (content_type or "").split(";")[0].strip().lower()
    is_form = kind == "application/x-www-form-urlencoded"
    is_json = kind.endswith(("/json", "+json")) or (not kind and body.lstrip()[:1] in (b"{", b"["))
    if not (is_form or is_json):
        return [], False
    if len(body) > MAX_PARSED:
        return [], True
    out: list[dict] = []
    try:
        if is_json:
            return out, not _walk(json.loads(body.decode("utf-8")), [], False, out)
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True, max_num_fields=1000)
    except (ValueError, RecursionError):  # not what it says it is: no rows, and the raw view is all there is
        return [], False
    for key, v in pairs[:MAX_ROWS]:
        out.append({"label": _label([key]), "value": HIDDEN_VALUE if _SECRET_NAME.search(key.lower()) else _value(v)})
    return out, len(pairs) > MAX_ROWS


def raw(content_type: str | None, body: bytes) -> dict | None:
    """The body as the agent sent it: its first 8 KB if it is text, its type and size if it is not."""
    if not body:
        return None
    piece, text = body[:MAX_RAW], None
    for cut in range(4):  # the cut may fall inside a character
        try:
            text = piece[:len(piece) - cut].decode("utf-8") if cut < len(piece) else None
            break
        except UnicodeDecodeError:
            if len(body) <= MAX_RAW:
                break
    if text is not None:
        shown = text.replace("\t", " ")
        plain = not any(c != "\n" and (unicodedata.category(c) in _HIDDEN or c in _BLANK) for c in shown)
        if not (plain and _visible(shown)) and text.strip("\n\t "):
            text = None
    out = {"content_type": _one_line(content_type, 100), "size_bytes": len(body)}
    if text is None:
        return {**out, "truncated": False, "binary": True, "text": None}
    return {**out, "truncated": len(text.encode()) < len(body), "binary": False, "text": text}


def api_call(call) -> dict:
    """The `api_call` object of a Vouch request, for one proxy.Call. Raises Unshowable."""
    if len(call.path) > 2048 or not re.fullmatch(r"/[\x21-\x3e\x40-\x7e]*", call.path):
        raise Unshowable("the path is too long, or has a character that cannot be shown")
    if call.query is not None and (len(call.query) > 2048 or not re.fullmatch(r"[\x21-\x7e]*", call.query)):
        raise Unshowable("the query is too long, or has a character that cannot be shown")
    body_rows, more = rows(call.content_type, call.body)
    return {"title": title(call.method, call.path, call.grant.name), "api_name": call.grant.name,
            "api_description": _one_line(call.grant.description, 120), "rule_name": call.rule.name,
            "rule_matches": list(call.rule.match), "method": call.method, "path": call.path, "query": call.query or None,
            "reason": _one_line(call.reason, 500), "body_rows": body_rows, "body_rows_truncated": more,
            "raw": raw(call.content_type, call.body)}
