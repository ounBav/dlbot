"""TelegramClient send throttle and 429 retry_after handling."""

import json

import httpx
import pytest

from app.tg import TelegramClient, TelegramError


def client(handler, **kw):
    sleeps = []
    tg = TelegramClient("1:x", sleep=sleeps.append, **kw)
    tg.http = httpx.Client(transport=httpx.MockTransport(handler))
    return tg, sleeps


def ok(request):
    return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})


def test_sends_to_one_chat_are_spaced_but_other_chats_are_not():
    tg, sleeps = client(ok, min_interval=1.0)
    tg.send_message(1, "a")
    tg.send_message(2, "b")          # another chat: no wait
    assert sleeps == []
    tg.send_message(1, "c")          # same chat: waits for its next slot
    assert len(sleeps) == 1 and 0.9 < sleeps[0] <= 1.0


def test_no_throttle_by_default_and_for_non_send_methods():
    tg, sleeps = client(ok)
    for _ in range(3):
        tg.send_message(1, "a")
    tg2, sleeps2 = client(ok, min_interval=1.0)
    tg2.answer_callback("q")
    tg2.answer_callback("q")
    assert sleeps == [] and sleeps2 == []


def test_429_waits_retry_after_and_tries_again():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(429, json={"ok": False, "error_code": 429, "description": "Too Many Requests",
                                             "parameters": {"retry_after": 2}})
        return ok(request)

    tg, sleeps = client(handler)
    assert tg.send_message(5, "hi") == {"message_id": 1}
    assert len(calls) == 2 and sleeps == [2.5]


def test_429_longer_than_the_cap_is_raised():
    def handler(request):
        return httpx.Response(429, json={"ok": False, "error_code": 429, "description": "Too Many Requests",
                                         "parameters": {"retry_after": 600}})

    tg, sleeps = client(handler, max_retry_after=60)
    with pytest.raises(TelegramError) as info:
        tg.send_message(5, "hi")
    assert info.value.retry_after == 600 and sleeps == []


def test_file_upload_is_retried_from_the_start(tmp_path):
    path = tmp_path / "media.mp4"
    path.write_bytes(b"video-bytes")
    bodies = []

    def handler(request):
        bodies.append(request.read())
        if len(bodies) == 1:
            return httpx.Response(429, json={"ok": False, "error_code": 429, "description": "Too Many Requests",
                                             "parameters": {"retry_after": 1}})
        return httpx.Response(200, json={"ok": True, "result": {"video": {"file_id": "FID"}}})

    tg, _ = client(handler)
    assert tg.send_file(5, "video", str(path), "cap") == "FID"
    assert all(b"video-bytes" in b for b in bodies) and len(bodies) == 2


def test_edit_message_can_set_or_drop_the_keyboard():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return ok(request)

    tg, _ = client(handler)
    kb = {"inline_keyboard": [[{"text": "x", "callback_data": "y"}]]}
    tg.edit_message(1, 2, "t", reply_markup=kb)
    tg.edit_message(1, 2, "t")
    assert seen[0]["reply_markup"] == kb and "reply_markup" not in seen[1]
