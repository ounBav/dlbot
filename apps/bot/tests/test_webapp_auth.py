import hashlib
import hmac
import json
from urllib.parse import urlencode

import pytest

from app.webapp_auth import (
    InitDataError,
    mint_web_token,
    sign,
    validate,
    validate_login_widget,
    verify_web_token,
)

TOKEN = "123456:test-token"
NOW = 1_800_000_000


def make_init_data(token: str = TOKEN, auth_date: int = NOW, user: dict | None = None, **extra) -> str:
    fields = {"auth_date": str(auth_date), "query_id": "AAH", **extra}
    fields["user"] = json.dumps(user if user is not None else {"id": 42, "first_name": "Ann"})
    fields["hash"] = sign(fields, token)
    return urlencode(fields)


def test_valid_init_data_returns_user():
    user = validate(make_init_data(), TOKEN, max_age=3600, now=NOW + 10)
    assert user["id"] == 42


def test_signature_field_is_part_of_the_checked_data():
    data = make_init_data(signature="abc")
    assert validate(data, TOKEN, max_age=3600, now=NOW)["id"] == 42
    with pytest.raises(InitDataError):
        validate(data.replace("signature=abc", "signature=xyz"), TOKEN, max_age=3600, now=NOW)


@pytest.mark.parametrize("data", [
    make_init_data(token="999:other-bot"),                              # signed for another bot
    make_init_data().replace("Ann", "Bob"),                             # tampered user
    make_init_data().rsplit("&hash=", 1)[0],                            # hash missing
    "not a query string",
    "",
])
def test_invalid_init_data_is_rejected(data):
    with pytest.raises(InitDataError):
        validate(data, TOKEN, max_age=3600, now=NOW)


def test_expired_init_data_is_rejected():
    with pytest.raises(InitDataError, match="expired"):
        validate(make_init_data(), TOKEN, max_age=3600, now=NOW + 3601)


def test_user_without_numeric_id_is_rejected():
    with pytest.raises(InitDataError):
        validate(make_init_data(user={"id": "42"}), TOKEN, max_age=3600, now=NOW)


# --- Telegram Login Widget (dlbot-web-service) -----------------------------------------------

def sign_login_widget(fields: dict, token: str = TOKEN) -> str:
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret_key = hashlib.sha256(token.encode()).digest()
    return hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()


def test_valid_login_widget_returns_user():
    fields = {"id": "42", "first_name": "Ann", "username": "ann", "auth_date": str(NOW)}
    user = validate_login_widget(fields, sign_login_widget(fields), TOKEN, max_age=3600, now=NOW + 10)
    assert user == {"id": 42, "first_name": "Ann", "username": "ann"}


def test_login_widget_uses_a_different_secret_than_init_data():
    # Signed as initData (HMAC-"WebAppData"), not as a login widget (sha256 of the token): rejected.
    fields = {"id": "42", "first_name": "Ann", "auth_date": str(NOW)}
    bad_hash = sign(fields, TOKEN)
    with pytest.raises(InitDataError, match="bad hash"):
        validate_login_widget(fields, bad_hash, TOKEN, max_age=3600, now=NOW)


def test_tampered_login_widget_is_rejected():
    fields = {"id": "42", "first_name": "Ann", "auth_date": str(NOW)}
    good_hash = sign_login_widget(fields)
    with pytest.raises(InitDataError, match="bad hash"):
        validate_login_widget({**fields, "first_name": "Bob"}, good_hash, TOKEN, max_age=3600, now=NOW)


def test_expired_login_widget_is_rejected():
    fields = {"id": "42", "first_name": "Ann", "auth_date": str(NOW)}
    with pytest.raises(InitDataError, match="expired"):
        validate_login_widget(fields, sign_login_widget(fields), TOKEN, max_age=3600, now=NOW + 3601)


# --- Web session token -------------------------------------------------------------------------

SECRET = "web-shared-secret"


def test_mint_and_verify_web_token_round_trip():
    token = mint_web_token({"id": 42, "first_name": "Ann", "username": "ann"}, SECRET, ttl_sec=3600, now=NOW)
    assert verify_web_token(token, SECRET, now=NOW + 10) == {"id": 42, "first_name": "Ann", "username": "ann"}


def test_web_token_signed_with_another_secret_is_rejected():
    token = mint_web_token({"id": 42, "first_name": "Ann", "username": None}, SECRET, ttl_sec=3600, now=NOW)
    with pytest.raises(InitDataError, match="signature"):
        verify_web_token(token, "a different secret", now=NOW)


def test_expired_web_token_is_rejected():
    token = mint_web_token({"id": 42, "first_name": "Ann", "username": None}, SECRET, ttl_sec=10, now=NOW)
    with pytest.raises(InitDataError, match="expired"):
        verify_web_token(token, SECRET, now=NOW + 11)


def test_malformed_web_token_is_rejected():
    with pytest.raises(InitDataError, match="malformed"):
        verify_web_token("not-a-jwt", SECRET, now=NOW)
