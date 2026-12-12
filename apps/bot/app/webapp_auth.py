"""Validate Telegram Mini App `initData` (https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app)
and the Telegram Login Widget (https://core.telegram.org/widgets/login#checking-authorization), plus
the short-lived bearer token dlbot-web-service trades a verified login for.

The Mini App sends `Authorization: tma <initData>`. initData is a query string signed by Telegram
with a key derived from the bot token, so a valid hash proves the user id came from Telegram.

The web service has no initData (it is not a Telegram WebView): a visitor instead signs in with the
Telegram Login Widget, which hands back a payload signed the same way but with a different key
(sha256 of the bot token, not HMAC-"WebAppData"). dlbot's `/api/web/auth/telegram` verifies that
payload and mints an HS256 JWT the web service stores in an HttpOnly cookie and replays as
`Authorization: Bearer <token>` on every call. The JWT secret (`WEB_SERVICE_JWT_SECRET`) never
leaves this process; the web service only ever sees the opaque token.
"""

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl


class InitDataError(Exception):
    pass


def _secret_key(bot_token: str) -> bytes:
    return hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()


def sign(fields: dict[str, str], bot_token: str) -> str:
    """Compute the hash Telegram would put in initData. Used by validate() and by tests."""
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    return hmac.new(_secret_key(bot_token), check_string.encode(), hashlib.sha256).hexdigest()


def validate(init_data: str, bot_token: str, max_age: int, now: int | None = None) -> dict:
    """Return the Telegram user dict, or raise InitDataError."""
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        raise InitDataError("malformed")

    received = fields.pop("hash", "")
    if not received or not hmac.compare_digest(sign(fields, bot_token), received):
        raise InitDataError("bad hash")

    try:
        auth_date = int(fields.get("auth_date", ""))
    except ValueError:
        raise InitDataError("no auth_date")
    if (now if now is not None else int(time.time())) - auth_date > max_age:
        raise InitDataError("expired")

    try:
        user = json.loads(fields.get("user", ""))
    except ValueError:
        raise InitDataError("no user")
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        raise InitDataError("no user")
    return user


def validate_login_widget(
    fields: dict[str, str], received_hash: str, bot_token: str, max_age: int, now: int | None = None,
) -> dict:
    """Verify a Telegram Login Widget payload and return `{"id", "first_name", "username"}`.

    `fields` excludes `hash` (callers build it from the widget's own data object, which already
    omits None/absent optional fields -- Telegram's check string only ever covers fields the widget
    actually sent).
    """
    if not received_hash:
        raise InitDataError("no hash")
    check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret_key = hashlib.sha256(bot_token.encode()).digest()
    expected = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        raise InitDataError("bad hash")
    try:
        auth_date = int(fields.get("auth_date", ""))
    except ValueError:
        raise InitDataError("no auth_date")
    if (now if now is not None else int(time.time())) - auth_date > max_age:
        raise InitDataError("expired")
    try:
        user_id = int(fields["id"])
    except (KeyError, ValueError):
        raise InitDataError("no id")
    return {"id": user_id, "first_name": fields.get("first_name", ""), "username": fields.get("username") or None}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def mint_web_token(user: dict, secret: str, ttl_sec: int, now: int | None = None) -> str:
    """A compact HS256 JWT identifying `user`, for dlbot-web-service's session cookie."""
    issued = now if now is not None else int(time.time())
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(json.dumps({
        "sub": user["id"], "first_name": user.get("first_name", ""), "username": user.get("username"),
        "iat": issued, "exp": issued + ttl_sec,
    }, separators=(",", ":")).encode())
    signature = _b64url(hmac.new(secret.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def verify_web_token(token: str, secret: str, now: int | None = None) -> dict:
    """Return `{"id", "first_name", "username"}` from a token minted by `mint_web_token`, or raise."""
    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
    except ValueError:
        raise InitDataError("malformed token")
    expected = _b64url(hmac.new(secret.encode(), f"{header_b64}.{payload_b64}".encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, signature_b64):
        raise InitDataError("bad token signature")
    try:
        payload = json.loads(_b64url_decode(payload_b64))
    except (ValueError, UnicodeDecodeError):
        raise InitDataError("bad token payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("sub"), int):
        raise InitDataError("no sub")
    if (now if now is not None else int(time.time())) >= int(payload.get("exp", 0)):
        raise InitDataError("token expired")
    return {"id": payload["sub"], "first_name": payload.get("first_name", ""), "username": payload.get("username")}
