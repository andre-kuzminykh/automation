"""Hedra API v3 client and render path, against mocked HTTP.

Request and response shapes mirror Hedra's own SDK (hedra-labs/hedra-node,
spec 3.26.9): Bearer auth with a "<key_id>:<secret>" key, multipart upload to
/v3/files, POST /v3/models/hedra-avatar, /v3/jobs/{id}/status, /v3/jobs/{id}.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from l7.service.hedra_client import (
    HedraAssetNotFound,
    HedraError,
    HedraInsufficientBalance,
)
from l7.service.hedra_v3_client import AVATAR_MODEL, HedraV3Client, is_v3_key

V3_KEY = "k_live_TESTKEYID:sk_TESTSECRET-aaaaaaaaaaaaaaaaaaaa"


@pytest.fixture
def v3_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HEDRA_API_KEY", V3_KEY)
    monkeypatch.setattr(HedraV3Client, "_KEY_FILES", (str(tmp_path / "absent"),))


def _session(responses):
    s = MagicMock()
    it = iter(responses)

    def _req(method, url, **kw):
        item = next(it)
        r = MagicMock()
        r.status_code = item["status"]
        r.json.return_value = item.get("json", {})
        r.text = json.dumps(item.get("json", {}))
        return r

    s.request.side_effect = _req
    return s


def test_key_shape_detection():
    assert is_v3_key(V3_KEY)
    assert not is_v3_key("sk_hedra_UKhyYLUHBg1LvhP08cpgH4aYR_TtKR0Vb-Mz0Apm")
    assert not is_v3_key(None)
    assert not is_v3_key("")


def test_auth_is_bearer_with_the_full_pair(v3_env):
    s = _session([{"status": 200, "json": {"balance": 12.5, "currency": "USD"}}])
    c = HedraV3Client(session=s)
    assert c.get_balance()["balance"] == 12.5
    method, url = s.request.call_args[0]
    headers = s.request.call_args.kwargs["headers"]
    assert method == "GET" and url == "https://api.hedra.com/v3/balance"
    assert headers["Authorization"] == f"Bearer {V3_KEY}"
    assert headers["X-Hedra-Spec-Version"]
    assert "X-API-KEY" not in headers          # the legacy header must not leak in


def test_upload_is_multipart_file_field(v3_env, tmp_path):
    f = tmp_path / "a.mp3"; f.write_bytes(b"ID3audio")
    s = _session([{"status": 200, "json": {"url": "https://cdn/x.mp3",
                                           "content_type": "audio/mpeg",
                                           "expires_at": "t"}}])
    url = HedraV3Client(session=s).upload_file(f)
    assert url == "https://cdn/x.mp3"
    kw = s.request.call_args.kwargs
    assert s.request.call_args[0][1].endswith("/v3/files")
    name, _fh, ctype = kw["files"]["file"]
    assert name == "a.mp3" and ctype == "audio/mpeg"


def test_submit_avatar_body(v3_env):
    s = _session([{"status": 202, "json": {"job_id": "job_1", "status": "IN_QUEUE"}}])
    jid = HedraV3Client(session=s).submit_avatar(
        image_url="https://cdn/face.jpg", audio_url="https://cdn/n.mp3",
        prompt="speaking", aspect_ratio="1:1", resolution="540p")
    assert jid == "job_1"
    assert s.request.call_args[0][1].endswith(f"/v3/models/{AVATAR_MODEL}")
    body = s.request.call_args.kwargs["json"]
    inp = body["input"]
    assert inp["aspect_ratio"] == "1:1" and inp["resolution"] == "540p"
    assert inp["start_image"] == {"source": "url", "url": "https://cdn/face.jpg"}
    assert inp["audio"] == {"source": "url", "url": "https://cdn/n.mp3"}
    # Length must come from the audio, as on the legacy path.
    assert "duration_ms" not in inp


def test_wait_returns_result_on_completed(v3_env):
    s = _session([
        {"status": 200, "json": {"status": "IN_QUEUE"}},
        {"status": 200, "json": {"status": "IN_PROGRESS", "progress": 0.5}},
        {"status": 200, "json": {"status": "COMPLETED"}},
        {"status": 200, "json": {"status": "COMPLETED",
                                 "outputs": [{"url": "https://cdn/v.mp4"}],
                                 "cost": 0.9, "currency": "USD"}},
    ])
    c = HedraV3Client(session=s)
    res = c.wait_for_video("job_1", sleeper=lambda _s: None)
    assert c.video_url(res) == "https://cdn/v.mp4"


def test_wait_raises_on_failed(v3_env):
    s = _session([
        {"status": 200, "json": {"status": "FAILED"}},
        {"status": 200, "json": {"status": "FAILED", "error": {"message": "bad audio"}}},
    ])
    with pytest.raises(HedraError, match="bad audio"):
        HedraV3Client(session=s).wait_for_video("job_1", sleeper=lambda _s: None)


def test_wait_times_out(v3_env):
    s = _session([{"status": 200, "json": {"status": "IN_PROGRESS"}}] * 5)
    t = iter([0, 0, 10, 20, 30, 40])
    with pytest.raises(HedraError, match="not done"):
        HedraV3Client(session=s).wait_for_video(
            "job_1", timeout=15, sleeper=lambda _s: None, clock=lambda: next(t))


def test_error_classes_carry_over(v3_env):
    s = _session([{"status": 402, "json": {"error": "insufficient"}}])
    with pytest.raises(HedraInsufficientBalance):
        HedraV3Client(session=s).get_balance()
    s = _session([{"status": 404, "json": {"error": "nope"}}])
    with pytest.raises(HedraAssetNotFound):
        HedraV3Client(session=s).get_result("missing")


def test_output_without_url_is_an_error():
    with pytest.raises(HedraError, match="without an output url"):
        HedraV3Client.video_url({"status": "COMPLETED", "outputs": [{"status": "x"}]})


def test_list_keys_and_transactions_paths(v3_env):
    s = _session([
        {"status": 200, "json": {"data": [{"key_id": "k_live_TESTKEYID",
                                           "workspace_id": "999", "status": "active",
                                           "kind": "secret"}], "next_cursor": None}},
        {"status": 200, "json": {"data": [], "next_cursor": None}},
    ])
    c = HedraV3Client(session=s)
    keys = c.list_keys()
    assert s.request.call_args_list[0][0][1] == "https://api.hedra.com/v3/keys"
    assert keys[0]["workspace_id"] == "999"
    assert c.key_id == "k_live_TESTKEYID"          # the part before ':'
    assert c.list_transactions() == []
    assert s.request.call_args_list[1][0][1] == "https://api.hedra.com/v3/transactions"
