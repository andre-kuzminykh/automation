"""Hedra API v3 client — the audio-driven avatar path.

Hedra moved its public API to https://api.hedra.com/v3. Keys there are a
`<key_id>:<secret>` pair sent as `Authorization: Bearer <key>`, and the key
itself fixes the workspace that is billed: there is no workspace_id to route,
so the 58237/340608 mix-up that broke the old API cannot happen here.

Talking heads are one job against the `hedra-avatar` model: upload the avatar
image and the narration audio, submit, poll, download the first output.

Endpoints and shapes are taken from Hedra's own SDK (hedra-labs/hedra-node):
  GET  /v3/balance                  -> {balance, spent, currency}
  POST /v3/files        (multipart "file") -> {url, content_type, expires_at}
  POST /v3/models/hedra-avatar  {input: {...}} -> {job_id, status, ...}
  GET  /v3/jobs/{id}/status         -> {status, progress, ...}
  GET  /v3/jobs/{id}                -> {status, outputs: [{url, ...}], error}
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

import requests

from .hedra_client import (
    HedraAssetNotFound,
    HedraError,
    HedraInsufficientBalance,
    _mask_key,
)
from .retry import with_retry

LOGGER = logging.getLogger("l7.hedra.v3")

BASE_URL = "https://api.hedra.com/v3"
DEFAULT_TIMEOUT = (10.0, 300.0)
# The SDK pins the spec it was generated against; send the same so the server
# answers in the shape these parsers expect.
SPEC_VERSION = "3.26.9"
AVATAR_MODEL = "hedra-avatar"

_CONTENT_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
}


def is_v3_key(key: str | None) -> bool:
    """v3 keys are `<key_id>:<secret>`; the legacy ones were `sk_hedra_…`."""
    return bool(key) and ":" in key and not key.startswith("sk_hedra_")


class HedraV3Client:
    _KEY_FILES = ("~/.hedra_key", ".hedra_key")

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = BASE_URL,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.api_key = (api_key or os.environ.get("HEDRA_API_KEY")
                        or self._key_from_file())
        if not self.api_key:
            raise HedraError(
                "HEDRA_API_KEY not found. Store it once with:\n"
                "  read -rsp 'Hedra key: ' K && printf '%s' \"$K\" > ~/.hedra_key "
                "&& chmod 600 ~/.hedra_key")
        LOGGER.info("api_key_source",
                    extra={"api": "v3", "key": _mask_key(self.api_key)})
        self.session = session or requests.Session()

    @classmethod
    def _key_from_file(cls) -> str | None:
        for candidate in cls._KEY_FILES:
            try:
                key = Path(candidate).expanduser().read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if key:
                return key
        return None

    # ------------------------------------------------------------------ http
    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "X-Hedra-Spec-Version": SPEC_VERSION,
        }
        LOGGER.info("hedra_v3_request", extra={"method": method, "path": path})

        def _do() -> requests.Response:
            return self.session.request(method, url, headers=headers,
                                        timeout=self.timeout, **kwargs)

        resp = with_retry(_do)
        LOGGER.info("hedra_v3_response",
                    extra={"method": method, "path": path,
                           "status": resp.status_code})
        if not (200 <= resp.status_code < 300):
            body = resp.text[:500] if resp.text else ""
            msg = f"{method} /v3{path} → {resp.status_code}: {body}"
            if resp.status_code == 402:
                raise HedraInsufficientBalance(msg)
            if resp.status_code == 404:
                raise HedraAssetNotFound(msg)
            raise HedraError(msg)
        return resp

    # --------------------------------------------------------------- account
    def get_balance(self) -> dict[str, Any]:
        """GET /v3/balance — also the cheapest way to prove the key works."""
        return self._request("GET", "/balance").json()

    def list_keys(self) -> list[dict[str, Any]]:
        """GET /v3/keys — each key carries the workspace_id it bills."""
        return self._request("GET", "/keys").json().get("data") or []

    def list_transactions(self) -> list[dict[str, Any]]:
        """GET /v3/transactions — every movement of this workspace's API wallet:
        funds added, jobs charged, refunds. Empty means it was never funded."""
        return self._request("GET", "/transactions").json().get("data") or []

    @property
    def key_id(self) -> str:
        return self.api_key.split(":", 1)[0]

    # ----------------------------------------------------------------- files
    def upload_file(self, path: Path) -> str:
        """POST /v3/files — returns a presigned URL usable as a job input.

        The URL expires (about an hour), so upload per run rather than caching
        it in the manifest the way the old API's asset ids were.
        """
        path = Path(path)
        ctype = _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
        with path.open("rb") as fh:
            resp = self._request("POST", "/files",
                                 files={"file": (path.name, fh, ctype)})
        data = resp.json()
        url = data.get("url")
        if not url:
            raise HedraError(f"files upload returned no url: {data}")
        return str(url)

    # ------------------------------------------------------------------ jobs
    def submit_avatar(
        self,
        *,
        image_url: str,
        audio_url: str,
        prompt: str,
        aspect_ratio: str = "1:1",
        resolution: str = "540p",
    ) -> str:
        """POST /v3/models/hedra-avatar. Length comes from the audio; no
        duration_ms is sent, for the same reason the old client never sent it."""
        body = {
            "input": {
                "prompt": prompt,
                "aspect_ratio": aspect_ratio,
                "resolution": resolution,
                "start_image": {"source": "url", "url": image_url},
                "audio": {"source": "url", "url": audio_url},
            }
        }
        data = self._request("POST", f"/models/{AVATAR_MODEL}", json=body).json()
        job_id = data.get("job_id")
        if not job_id:
            raise HedraError(f"submit returned no job_id: {data}")
        return str(job_id)

    def get_status(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/jobs/{job_id}/status").json()

    def get_result(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/jobs/{job_id}").json()

    def wait_for_video(
        self,
        job_id: str,
        *,
        timeout: float = 1800.0,
        interval: float = 5.0,
        sleeper=time.sleep,
        clock=time.monotonic,
    ) -> dict[str, Any]:
        """Poll until COMPLETED or FAILED, then return the result envelope."""
        deadline = clock() + timeout
        while True:
            st = self.get_status(job_id)
            status = (st.get("status") or "").upper()
            if status == "COMPLETED":
                return self.get_result(job_id)
            if status == "FAILED":
                res = self.get_result(job_id)
                raise HedraError(f"job {job_id} failed: {res.get('error') or st}")
            if clock() >= deadline:
                raise HedraError(f"job {job_id} not done after {timeout:.0f}s "
                                 f"(last status {status or '?'})")
            sleeper(interval)

    @staticmethod
    def video_url(result: dict[str, Any]) -> str:
        for out in result.get("outputs") or []:
            if out.get("url"):
                return str(out["url"])
        raise HedraError(f"job finished without an output url: {result}")

    def download(self, url: str, dest: Path) -> None:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        # Presigned URL: no auth header, it would only confuse the storage host.
        with requests.get(url, stream=True, timeout=self.timeout) as r:
            r.raise_for_status()
            with tmp.open("wb") as fh:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    if chunk:
                        fh.write(chunk)
        tmp.replace(dest)
