"""CLI orchestrator for video generation pipeline.

Covers F1, F2 end-to-end:
  generate.py  --lecture l7
              [--regenerate 1,7,12]
              [--from N --to M]
              [--limit N]
              [--dry-run]
              [--no-git]
              [--config l7/data/config.json]

Exit codes:
  0  — all OK
  1  — some slides failed
  2  — network/Hedra fatal
  3  — slides.json schema error
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
import requests

from pathlib import Path
from typing import Sequence

from .git_publisher import GitError, GitPublisher
from .elevenlabs_client import (
    ElevenLabsClient,
    ElevenLabsError,
    resolve_stability,
    speed_for_duration,
)
from .hedra_client import HedraClient, HedraError
from .hedra_v3_client import HedraV3Client, is_v3_key
from .logging_setup import setup_logging
from .manifest_store import ManifestStore
from .slide_repository import SlideRepository, SlidesSchemaError

LOGGER = logging.getLogger("l7.generate")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="generate.py")
    p.add_argument("--lecture", default="l7", help="lecture id (used to find paths)")
    p.add_argument(
        "--config",
        type=Path,
        default=None,
        help="path to config.json; default l7/data/config.json",
    )
    p.add_argument(
        "--regenerate",
        type=str,
        default="",
        help="comma-separated slide ids to force re-generate",
    )
    p.add_argument("--from", dest="from_id", type=int, default=None)
    p.add_argument("--to", dest="to_id", type=int, default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-git", action="store_true", help="skip git commit/push")
    p.add_argument(
        "--compress",
        action="store_true",
        default=True,
        help="ffmpeg re-encode each video before commit (libx264 crf 28). "
             "Hedra returns 50+ MB mp4s; default ON to fit GitHub limits.",
    )
    p.add_argument(
        "--no-compress",
        dest="compress",
        action="store_false",
        help="skip ffmpeg re-encoding (raw Hedra output)",
    )
    p.add_argument(
        "--speed", type=float, default=None,
        help="TTS speech speed sent to Hedra at generation time; "
             "0.75 = 25%% slower, 1.0 = unchanged (range ~0.7-1.2). "
             "Overrides config.hedra.speed.",
    )
    p.add_argument(
        "--stability", type=float, default=None,
        help="TTS voice stability 0-1 (higher = steadier/less expressive). "
             "Overrides config.hedra.stability.",
    )
    p.add_argument(
        "--workspace-id", default=None,
        help="Hedra workspace_id to bill credits against (routes to the "
             "funded workspace). Overrides config.hedra.workspace_id.",
    )
    p.add_argument(
        "--tts-model-slug", default=None,
        help="TTS model slug, e.g. 'elevenlabs/elevenlabs-v3'. Tried before "
             "model_id; use it to avoid pinned variants (…-331) that may be "
             "priced/entitled differently. Overrides config.hedra.tts_model_slug.",
    )
    p.add_argument(
        "--poll-interval", type=float, default=5.0, help="seconds between polls"
    )
    p.add_argument(
        "--poll-timeout", type=float, default=600.0,
        help="seconds before giving up on one slide",
    )
    p.add_argument(
        "--max-consecutive-failures", type=int, default=3,
        help="abort the run after N consecutive submit failures",
    )
    p.add_argument(
        "--model-name",
        default="Hedra Avatar 540p",
        help="model name hint for resolve_video_model_id",
    )
    p.add_argument(
        "--ai-model-id",
        default=None,
        help="explicit Hedra ai_model_id; if set, skips /models lookup",
    )
    p.add_argument(
        "--list-models",
        action="store_true",
        help="print all Hedra models (id + name) and exit",
    )
    p.add_argument(
        "--list-voices",
        action="store_true",
        help="print all Hedra voices (id + name) and exit",
    )
    p.add_argument(
        "--voice-id",
        default=None,
        help="explicit Hedra voice_id UUID; if set, skips /voices lookup",
    )
    p.add_argument(
        "--check-credits",
        action="store_true",
        help="print the Hedra balance the API actually debits "
             "(GET /billing/credits) and exit — use this when generations "
             "fail with 402 while the web UI shows credits",
    )
    p.add_argument(
        "--tts-provider", choices=("hedra", "elevenlabs"), default=None,
        help="who synthesises the narration. 'elevenlabs' generates the audio "
             "externally and gives Hedra a finished asset to lip-sync, which "
             "avoids Hedra's text_to_speech charge. Overrides "
             "config.elevenlabs.provider.",
    )
    p.add_argument(
        "--audio-only",
        action="store_true",
        help="synthesise the narration mp3s with ElevenLabs into <lecture>/audio/ "
             "and stop — no Hedra call at all. For rendering the video by hand "
             "in Hedra's web studio, which bills plan credits rather than the "
             "v3 API wallet.",
    )
    p.add_argument(
        "--check-keys",
        action="store_true",
        help="verify the Hedra key (and the ElevenLabs key when this lecture "
             "uses it) against read-only endpoints, then exit 0 or 2",
    )
    p.add_argument(
        "--credits-available",
        action="store_true",
        help="print just the available credit count for this lecture's "
             "workspace and exit, for shell preflight checks",
    )
    return p.parse_args(argv)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(64 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()



def _ensure_avatar_file(path: Path, source_url: str, log) -> bool:
    """Make sure the avatar image exists locally, fetching it if it does not.

    Most datasets never kept a local copy: they relied on avatar_asset_id
    already being in the manifest. That id is per-account, so switching Hedra
    accounts invalidates it and the re-upload has nothing to upload.
    """
    if path.exists() and path.stat().st_size > 0:
        return True
    if not source_url:
        log.error("avatar_missing_no_source", extra={"path": str(path)})
        return False
    log.info("avatar_download",
             extra={"url": source_url, "dest": str(path)})
    try:
        resp = requests.get(source_url, timeout=60)
        resp.raise_for_status()
    except requests.RequestException as exc:
        log.error("avatar_download_failed",
                  extra={"url": source_url, "err": str(exc)})
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(resp.content)
    log.info("avatar_downloaded",
             extra={"path": str(path), "bytes": len(resp.content)})
    return True


def _resolve_paths(lecture_root: Path, config: dict) -> dict[str, Path]:
    return {
        "slides": lecture_root / config["input"]["slides_file"],
        "schema": lecture_root / "data/slides.schema.json",
        "avatar": lecture_root / config["avatar_image"]["local_path"],
        "videos_dir": lecture_root / config["output"]["videos_dir"],
        "manifest": lecture_root / config["output"]["manifest_file"],
    }


def _load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_id_set(raw: str) -> set[int]:
    if not raw:
        return set()
    return {int(x.strip()) for x in raw.split(",") if x.strip()}




def _probe_elevenlabs(el_cfg: dict) -> tuple[bool, str]:
    """Check the ElevenLabs key the way the render will use it.

    Listing voices needs the voices_read permission, which a scoped key may
    lack while still being perfectly able to synthesise. So probe with a
    three-character synthesis on the configured voice: it proves the key,
    the text_to_speech permission and that the voice exists in this account,
    for a negligible slice of quota.
    """
    import re as _re
    try:
        stability = resolve_stability(el_cfg.get("stability"))
        ElevenLabsClient().synthesize(
            text="OK.", voice_id=el_cfg["voice_id"],
            model_id=el_cfg.get("model_id", "eleven_multilingual_v2"),
            stability=stability,
            output_format=el_cfg.get("output_format", "mp3_44100_128"))
        return True, f"elevenlabs: OK  (voice {el_cfg['voice_id']} speaks)"
    except ElevenLabsError as exc:
        msg = str(exc)
        perm = _re.search(r"missing the permission (\w+)", msg)
        if perm:
            return False, (f"elevenlabs: KEY LACKS PERMISSION {perm.group(1)}  "
                           "(re-create the key with Text to Speech allowed)")
        if "invalid_api_key" in msg or "Invalid API key" in msg:
            return False, "elevenlabs: INVALID KEY"
        if "voice_not_found" in msg or "404" in msg:
            return False, (f"elevenlabs: VOICE {el_cfg['voice_id']} NOT IN THIS "
                           "ACCOUNT  (the key belongs to a different account)")
        return False, f"elevenlabs: FAILED  {msg[:160]}"


def _compress_in_place(src: Path, log) -> None:
    """Same ffmpeg recipe as the legacy path: Hedra's raw output is 30+ MB."""
    import subprocess
    size_before = src.stat().st_size
    if size_before < 5 * 1024 * 1024:
        return
    tmp = src.with_suffix(".compressed.mp4")
    log.info("compress_start", extra={"file": src.name, "size_before": size_before})
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(src),
             "-vcodec", "libx264", "-crf", "28", "-preset", "fast",
             "-acodec", "aac", "-b:a", "96k", "-movflags", "+faststart",
             str(tmp)],
            check=True, capture_output=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        log.warning("compress_skipped", extra={"file": src.name, "err": str(exc)[:200]})
        tmp.unlink(missing_ok=True)
        return
    size_after = tmp.stat().st_size
    if 0 < size_after < size_before:
        tmp.replace(src)
        log.info("compress_ok", extra={"file": src.name, "size_before": size_before,
                                       "size_after": size_after})
    else:
        tmp.unlink(missing_ok=True)


def _main_v3(*, args, config, paths, repo, manifest, all_slides, slides,
             regen, filename_pattern, log) -> int:
    """Render through Hedra API v3: ElevenLabs narration + hedra-avatar model."""
    try:
        client = HedraV3Client()
    except HedraError as exc:
        log.error("hedra_init_failed", extra={"err": str(exc)})
        return 2

    el_cfg = config.get("elevenlabs") or {}

    if args.check_keys:
        ok = True
        try:
            bal = client.get_balance()
            amount = float(bal.get("balance") or 0)
            cur = bal.get("currency", "")
            if amount <= 0:
                ok = False
                print(f"hedra:      KEY OK, API WALLET EMPTY  ({amount} {cur}) — "
                      "v3 bills a separate API wallet, not plan credits; "
                      "add funds to it in the Hedra console")
            else:
                print(f"hedra:      OK  (v3, API wallet {amount} {cur})")
        except HedraError as exc:
            ok = False
            print(f"hedra:      INVALID  {str(exc)[:160]}")
        if el_cfg.get("voice_id"):
            el_ok, line = _probe_elevenlabs(el_cfg)
            ok &= el_ok
            print(line)
        return 0 if ok else 2

    if args.check_credits:
        try:
            bal = client.get_balance()
        except HedraError as exc:
            log.error("check_credits_failed", extra={"err": str(exc)})
            return 2
        amount = float(bal.get("balance") or 0)
        cur = bal.get("currency", "")
        print(f"API wallet balance: {amount} {cur}   spent: {bal.get('spent')}")

        # Which workspace does this key bill? In v3 the key *is* the workspace:
        # there is no per-request selector, so a key made in the wrong
        # workspace reads that workspace's (possibly empty) wallet.
        key_ws = None
        try:
            for k in client.list_keys():
                if k.get("key_id") == client.key_id:
                    key_ws = k.get("workspace_id")
                    print(f"this key:  {k.get('key_id')}  name={k.get('name')!r}  "
                          f"workspace_id={key_ws}  scopes={k.get('scopes')}")
        except HedraError as exc:
            print(f"keys:      could not list ({str(exc)[:120]})")

        txs = []
        try:
            txs = client.list_transactions()
            print(f"wallet transactions: {len(txs)}")
            for t in txs[:10]:
                print(f"   {t.get('created_at', '')[:19]}  {t.get('kind'):<16} "
                      f"{t.get('amount')} {t.get('currency') or ''}")
        except HedraError as exc:
            print(f"transactions: could not list ({str(exc)[:120]})")

        legacy_ws = str(config["hedra"].get("workspace_id") or "")
        print("\n--- verdict ---")
        if amount > 0:
            print("Funded. Renders will bill this wallet.")
        elif key_ws and legacy_ws and str(key_ws) != legacy_ws:
            print(f"This key bills workspace {key_ws}, but the money was in "
                  f"{legacy_ws}. Create the key inside workspace {legacy_ws} "
                  f"(Hedra console, switch workspace first, then API keys).")
        elif not txs:
            print("This workspace's API wallet has never been funded. v3 bills "
                  "the API wallet, which is separate from plan credits: money "
                  "bought as plan credits does not show up here. Add funds to "
                  "the API wallet in the Hedra console.")
        else:
            print("The wallet had activity but is empty now — it was spent or "
                  "refunded. See the transactions above.")
        return 0

    if args.credits_available:
        # Shell preflights compare this against a small floor. v3 reports money,
        # not credits, so print minor units (cents) for a real currency: the
        # floor of 20 then means "under $0.20", i.e. cannot render anything.
        try:
            bal = client.get_balance()
        except HedraError as exc:
            log.error("check_credits_failed", extra={"err": str(exc)})
            return 2
        amount = float(bal.get("balance") or 0)
        currency = str(bal.get("currency") or "").lower()
        print(int(amount) if "credit" in currency else int(amount * 100))
        return 0

    if not el_cfg.get("voice_id"):
        log.error("v3_needs_audio",
                  extra={"note": "hedra-avatar is audio-driven; configure the "
                                 "elevenlabs block in config.json"})
        return 2

    try:
        eleven = ElevenLabsClient()
        stability = resolve_stability(el_cfg.get("stability"))
    except ElevenLabsError as exc:
        log.error("elevenlabs_init_failed", extra={"err": str(exc)})
        return 2
    eleven_settings = {
        "voice_id": el_cfg["voice_id"],
        "model_id": el_cfg.get("model_id", "eleven_multilingual_v2"),
        "stability": stability,
        "similarity_boost": el_cfg.get("similarity_boost"),
        "style": el_cfg.get("style"),
        "speed": el_cfg.get("speed"),
        "use_speaker_boost": el_cfg.get("use_speaker_boost"),
        "output_format": el_cfg.get("output_format", "mp3_44100_128"),
        "language_code": el_cfg.get("language_code"),
    }
    hcfg = config["hedra"]
    # hedra-avatar's prompt steers delivery, not lip-sync (the audio does that),
    # so a short description beats pasting the whole narration.
    prompt = hcfg.get("v3_prompt") or (
        "A person speaking calmly and naturally to the camera.")
    log.info("render_plan", extra={
        "api": "v3", "model": "hedra-avatar",
        "resolution": hcfg["resolution"], "aspect_ratio": hcfg["aspect_ratio"],
        "voice_id": el_cfg["voice_id"], "speed": el_cfg.get("speed"),
        "slides": [s.id for s in slides]})

    avatar_source = (config.get("avatar_image") or {}).get("source_url", "")
    if not _ensure_avatar_file(paths["avatar"], avatar_source, log):
        log.error("avatar_missing", extra={"path": str(paths["avatar"])})
        return 2
    try:
        # Presigned upload URLs expire, so the avatar is uploaded once per run.
        image_url = client.upload_file(paths["avatar"])
    except HedraError as exc:
        log.error("avatar_upload_failed", extra={"err": str(exc)})
        return 2

    ok, skipped, failed = [], [], []
    for slide in slides:
        target = paths["videos_dir"] / slide.filename(filename_pattern)
        prev = manifest.get_slide(slide.id)
        if (slide.id not in regen and target.exists()
                and prev.get("text_sha256") == slide.text_sha256
                and prev.get("status") == "ok"):
            log.info("slide_skip", extra={"slide": slide.id})
            skipped.append(slide.id)
            continue
        try:
            log.info("slide_audio_elevenlabs", extra={"slide": slide.id})
            audio = eleven.synthesize(text=slide.narration, **eleven_settings)
            with tempfile.TemporaryDirectory() as tmpdir:
                mp3 = Path(tmpdir) / f"{repo.lecture.id}-{slide.id}.mp3"
                mp3.write_bytes(audio)
                audio_url = client.upload_file(mp3)
            job_id = client.submit_avatar(
                image_url=image_url, audio_url=audio_url, prompt=prompt,
                aspect_ratio=hcfg["aspect_ratio"], resolution=hcfg["resolution"])
            log.info("slide_submitted", extra={"slide": slide.id, "job_id": job_id})
            result = client.wait_for_video(
                job_id, timeout=args.poll_timeout, interval=args.poll_interval)
            client.download(client.video_url(result), target)
        except (HedraError, ElevenLabsError, requests.RequestException) as exc:
            log.error("slide_failed", extra={"slide": slide.id, "err": str(exc)})
            manifest.merge_slide_result(slide.id, status="failed", error=str(exc),
                                        text_sha256=slide.text_sha256)
            manifest.write_atomic()
            failed.append(slide.id)
            continue

        if args.compress:
            _compress_in_place(target, log)
        manifest.merge_slide_result(
            slide.id, status="ok", hedra_generation_id=job_id,
            text_sha256=slide.text_sha256, file_sha256=_file_sha256(target))
        manifest.write_atomic()
        log.info("slide_ok", extra={"slide": slide.id, "file": target.name,
                                    "size": target.stat().st_size,
                                    "cost": result.get("cost"),
                                    "currency": result.get("currency")})
        ok.append(slide.id)

    print(f"OK: {len(ok)} / SKIPPED: {len(skipped)} / FAILED: {len(failed)}")
    if failed:
        print(f"FAILED ids: {sorted(failed)}")
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    log = setup_logging()

    repo_root = Path(__file__).resolve().parents[2]
    lecture_root = repo_root / args.lecture
    if not lecture_root.is_dir():
        log.error("lecture_dir_not_found", extra={"path": str(lecture_root)})
        return 3

    config_path = args.config or (lecture_root / "data/config.json")
    config = _load_config(config_path)
    paths = _resolve_paths(lecture_root, config)
    paths["videos_dir"].mkdir(parents=True, exist_ok=True)

    repo = SlideRepository(paths["slides"], paths["schema"])
    try:
        repo.load()
    except SlidesSchemaError as exc:
        log.error("slides_schema_error", extra={"err": str(exc)})
        return 3

    manifest = ManifestStore(paths["manifest"])
    manifest.load()
    manifest.set_top("lecture_id", repo.lecture.id)
    manifest.set_top("voice_id", config["hedra"]["voice_id"])

    # config.output.filename_pattern was accepted but never read until now;
    # every existing dataset sets "{id}.mp4", so honouring it changes nothing
    # for them and lets a dataset name its files (levels_en uses "{slug}.mp4").
    filename_pattern = config["output"].get("filename_pattern", "{id}.mp4")

    regen = _parse_id_set(args.regenerate)
    all_slides = list(repo.iter_slides())
    all_ids = [s.id for s in all_slides]
    from_id = (args.from_id if args.from_id is not None
               else (min(all_ids) if all_ids else 1))
    to_id = (args.to_id if args.to_id is not None
             else (max(all_ids) if all_ids else 0))
    slides = [s for s in all_slides if from_id <= s.id <= to_id]
    if args.limit:
        slides = slides[: args.limit]

    if args.dry_run:
        log.info(
            "dry_run_plan",
            extra={
                "n_slides": len(slides),
                "regenerate": sorted(regen),
                "from": from_id,
                "to": to_id,
            },
        )
        return 0

    if args.audio_only:
        el_cfg = config.get("elevenlabs") or {}
        if not el_cfg.get("voice_id"):
            log.error("audio_only_needs_elevenlabs")
            return 2
        try:
            eleven = ElevenLabsClient()
            stability = resolve_stability(el_cfg.get("stability"))
        except ElevenLabsError as exc:
            log.error("elevenlabs_init_failed", extra={"err": str(exc)})
            return 2
        out_dir = paths["videos_dir"].parent / "audio"
        out_dir.mkdir(parents=True, exist_ok=True)
        failed = []
        for slide in slides:
            name = Path(slide.filename(filename_pattern)).with_suffix(".mp3").name
            try:
                audio = eleven.synthesize(
                    text=slide.narration, voice_id=el_cfg["voice_id"],
                    model_id=el_cfg.get("model_id", "eleven_multilingual_v2"),
                    stability=stability,
                    similarity_boost=el_cfg.get("similarity_boost"),
                    style=el_cfg.get("style"), speed=el_cfg.get("speed"),
                    use_speaker_boost=el_cfg.get("use_speaker_boost"),
                    output_format=el_cfg.get("output_format", "mp3_44100_128"),
                    language_code=el_cfg.get("language_code"))
            except ElevenLabsError as exc:
                log.error("audio_failed", extra={"slide": slide.id, "err": str(exc)})
                failed.append(slide.id)
                continue
            (out_dir / name).write_bytes(audio)
            # 128 kbps CBR: bytes * 8 / 128000 = seconds
            print(f"  {out_dir.relative_to(paths['videos_dir'].parent.parent)}/{name}"
                  f"   ~{len(audio) * 8 / 128000:.1f}s")
        return 1 if failed else 0

    # --- Hedra API v3 ---------------------------------------------------------
    # Keys issued since Hedra moved to /v3 are "<key_id>:<secret>" and are not
    # accepted by the legacy /web-app/public API. Route on the key's shape so the
    # same commands keep working whichever key is on disk.
    hedra_key = os.environ.get("HEDRA_API_KEY") or HedraV3Client._key_from_file()
    if is_v3_key(hedra_key):
        return _main_v3(args=args, config=config, paths=paths, repo=repo,
                        manifest=manifest, all_slides=all_slides, slides=slides,
                        regen=regen, filename_pattern=filename_pattern, log=log)

    # --- Hedra setup ----------------------------------------------------------
    client = HedraClient()

    if args.check_keys:
        # Both keys, tested against cheap read-only endpoints, before anything is
        # submitted. A dead key otherwise surfaces mid-run as a cascade of 401/403s.
        ok = True
        try:
            client.get_credits()
            print("hedra:      OK")
        except HedraError as exc:
            ok = False
            print(f"hedra:      INVALID  {str(exc)[:160]}")
        el_cfg_check = config.get("elevenlabs") or {}
        if el_cfg_check.get("voice_id"):
            el_ok, line = _probe_elevenlabs(el_cfg_check)
            ok &= el_ok
            print(line)
        return 0 if ok else 2

    if args.check_credits:
        try:
            data = client.get_credits()
        except HedraError as exc:
            log.error("check_credits_failed", extra={"err": str(exc)})
            return 2
        print(json.dumps(data, ensure_ascii=False, indent=2))
        print("\n--- what matters ---")
        print(f"remaining (subscription/Studio view): {data.get('remaining')}")
        pools = data.get("workspace_credit_pool") or {}
        if not pools:
            print("workspace_credit_pool: (empty — personal account, no "
                  "per-workspace API wallet reported)")
        for ws_id, pool in pools.items():
            micros = pool.get("api_usd_micros")
            usd = None if micros is None else micros / 1_000_000
            print(f"workspace {ws_id}: available={pool.get('available')} "
                  f"api_credits={pool.get('api_credits')} "
                  f"api_wallet_usd={usd}")
        cfg_ws = config["hedra"].get("workspace_id")
        print(f"\nconfigured workspace_id: {cfg_ws}")
        if cfg_ws and str(cfg_ws) not in {str(k) for k in pools}:
            print(f"  !! this key's account has no workspace {cfg_ws}. "
                  f"It has: {', '.join(str(k) for k in pools) or '(none)'}")
            print(f"  !! generations would bill the wrong pool. Set "
                  f"workspace_id in <lecture>/data/config.json to one of the "
                  f"above, or pass --workspace-id.")
        print("\nNB: on this account api_usd_micros is null and programmatic "
              "usage is debited from the subscription pool of the workspace "
              "named in workspace_id. A run costs ~273 credits per slide. "
              "If 'available' here is low, the top-up did not reach this "
              "workspace — or this key belongs to a different account.")
        return 0

    if args.credits_available:
        # Machine-readable single number, so shell preflights can gate a run.
        try:
            data = client.get_credits()
        except HedraError as exc:
            log.error("check_credits_failed", extra={"err": str(exc)})
            return 2
        ws = config["hedra"].get("workspace_id")
        pools = data.get("workspace_credit_pool") or {}
        if ws and str(ws) not in {str(k) for k in pools}:
            # Reporting the account-wide 'remaining' here would green-light a
            # run that then bills a workspace this key cannot reach.
            print(
                f"configured workspace_id={ws} not in this account "
                f"({', '.join(str(k) for k in pools) or 'no workspaces'})",
                file=sys.stderr,
            )
            print(0)
            return 0
        pool = pools.get(str(ws)) if ws else None
        if pool is not None:
            print(int(pool.get("available") or 0))
        else:
            print(int(data.get("remaining") or 0))
        return 0

    if args.list_models:
        try:
            models = client.list_models()
        except HedraError as exc:
            log.error("list_models_failed", extra={"err": str(exc)})
            return 2
        for m in models:
            mid = m.get("id") or m.get("ai_model_id") or "?"
            name = m.get("name") or "?"
            mtype = m.get("type") or m.get("model_type") or "?"
            print(f"{mid}\t{mtype:8s}\t{name}")
        print(f"\nTotal: {len(models)} models")
        return 0

    if args.list_voices:
        try:
            voices = client.list_voices()
        except HedraError as exc:
            log.error("list_voices_failed", extra={"err": str(exc)})
            return 2
        for v in voices:
            vid = v.get("id") or v.get("voice_id") or "?"
            name = v.get("name") or v.get("display_name") or "?"
            lang = v.get("language") or v.get("locale") or ""
            print(f"{vid}\t{lang:8s}\t{name}")
        print(f"\nTotal: {len(voices)} voices")
        return 0
    avatar_source = (config.get("avatar_image") or {}).get("source_url", "")
    avatar_asset_id = manifest.data.get("avatar_asset_id")
    if not avatar_asset_id:
        if not _ensure_avatar_file(paths["avatar"], avatar_source, log):
            log.error("avatar_missing", extra={"path": str(paths["avatar"])})
            return 2
        try:
            avatar_asset_id = client.create_image_asset(
                name=f"{repo.lecture.id}-avatar")
            client.upload_asset_binary(avatar_asset_id, paths["avatar"])
        except HedraError as exc:
            log.error("avatar_upload_failed", extra={"err": str(exc)})
            return 2
        log.info("avatar_uploaded",
                 extra={"asset_id": avatar_asset_id,
                        "workspace_id": config["hedra"].get("workspace_id")})
        manifest.set_top("avatar_asset_id", avatar_asset_id)
        manifest.write_atomic()

    # Resolve the AI model ID once for the whole run.
    ai_model_id = args.ai_model_id or manifest.data.get("ai_model_id")
    if not ai_model_id:
        try:
            ai_model_id = client.resolve_video_model_id(name_hint=args.model_name)
        except HedraError as exc:
            log.error("model_resolution_failed", extra={"err": str(exc)})
            return 2
        manifest.set_top("ai_model_id", ai_model_id)
        manifest.write_atomic()
    log.info("ai_model_id_resolved", extra={"ai_model_id": ai_model_id})

    # Resolve the voice id (UUID). Hedra rejects display-name `voice_id`
    # values with "video generation without valid audio input".
    # Precedence: --voice-id > manifest cache > config.voice_id_known > /voices lookup.
    # --- TTS provider ---------------------------------------------------------
    el_cfg = config.get("elevenlabs") or {}
    provider = (args.tts_provider
                or el_cfg.get("provider")
                or ("elevenlabs" if el_cfg.get("voice_id") else "hedra"))

    voice_hint = config["hedra"].get("voice_id", "aisala")
    voice_id = ""
    if provider == "elevenlabs":
        # ElevenLabs synthesises the narration and Hedra only lip-syncs a
        # finished audio asset, so no Hedra voice is involved. Resolving one
        # here would fail outright on an account that has no such clone.
        log.info("voice_resolution_skipped",
                 extra={"reason": "tts_provider=elevenlabs"})
    else:
        voice_id = (
            args.voice_id
            or manifest.data.get("voice_id_uuid")
            or config["hedra"].get("voice_id_known")
        )
        if not voice_id:
            try:
                voice_id = client.resolve_voice_id(name_hint=voice_hint)
            except HedraError as exc:
                log.error("voice_resolution_failed", extra={"err": str(exc)})
                return 2
        manifest.set_top("voice_id_uuid", voice_id)
        manifest.set_top("voice_name", voice_hint)
        manifest.write_atomic()
        log.info("voice_id_resolved",
                 extra={"voice_id": voice_id, "voice_name": voice_hint})

    # Voice tuning: CLI flag wins, else config.hedra, else default.
    tts_speed = (args.speed if args.speed is not None
                 else float(config["hedra"].get("speed", 1.0)))
    tts_stability = (args.stability if args.stability is not None
                     else config["hedra"].get("stability"))
    if tts_stability is not None:
        tts_stability = float(tts_stability)
    tts_model_id = config["hedra"].get("tts_model_id")
    tts_language = config["hedra"].get("language")
    workspace_id = args.workspace_id or config["hedra"].get("workspace_id")
    tts_model_slug = (args.tts_model_slug
                      or config["hedra"].get("tts_model_slug"))
    # These are Hedra's own TTS knobs. On the ElevenLabs path they are not sent
    # anywhere, and logging them next to a different real speed reads as a lie —
    # the tts_provider line below carries the settings actually in force.
    if provider != "elevenlabs":
        log.info("voice_tuning",
                 extra={"speed": tts_speed, "stability": tts_stability,
                        "tts_model_id": tts_model_id, "language": tts_language,
                        "workspace_id": workspace_id,
                        "tts_model_slug": tts_model_slug})
    else:
        log.info("hedra_render_target",
                 extra={"language": tts_language, "workspace_id": workspace_id,
                        "resolution": config["hedra"]["resolution"],
                        "aspect_ratio": config["hedra"]["aspect_ratio"]})

    eleven = None
    eleven_settings: dict[str, object] = {}
    if provider == "elevenlabs":
        if not el_cfg.get("voice_id"):
            log.error("elevenlabs_not_configured",
                      extra={"note": "set elevenlabs.voice_id in config.json "
                                     "or pass --tts-provider hedra"})
            return 2
        try:
            eleven = ElevenLabsClient()
            stability = resolve_stability(el_cfg.get("stability"))
        except ElevenLabsError as exc:
            log.error("elevenlabs_init_failed", extra={"err": str(exc)})
            return 2
        eleven_settings = {
            "voice_id": el_cfg["voice_id"],
            "model_id": el_cfg.get("model_id", "eleven_multilingual_v2"),
            "stability": stability,
            "similarity_boost": el_cfg.get("similarity_boost"),
            "style": el_cfg.get("style"),
            "speed": el_cfg.get("speed"),
            "use_speaker_boost": el_cfg.get("use_speaker_boost"),
            "output_format": el_cfg.get("output_format", "mp3_44100_128"),
            "language_code": el_cfg.get("language_code"),
        }
        el_max_seconds = el_cfg.get("max_duration_sec")
        el_chars_per_sec = el_cfg.get("chars_per_sec")
        log.info("tts_provider",
                 extra={"provider": "elevenlabs",
                        "max_duration_sec": el_max_seconds,
                        "chars_per_sec": el_chars_per_sec,
                        "settings": {k: v for k, v in eleven_settings.items()
                                     if v is not None}})
    else:
        log.info("tts_provider", extra={"provider": "hedra"})

    ok, skipped, failed = [], [], []
    consecutive_failures = 0

    for slide in slides:
        target_file = paths["videos_dir"] / slide.filename(filename_pattern)
        prev = manifest.get_slide(slide.id)

        # Idempotency check (NR-F1-9)
        if (
            slide.id not in regen
            and target_file.exists()
            and prev.get("text_sha256") == slide.text_sha256
            and prev.get("status") == "ok"
        ):
            log.info("slide_skip", extra={"slide": slide.id})
            skipped.append(slide.id)
            continue

        try:
            audio_id: str | None = None
            if eleven is not None:
                # ElevenLabs synthesises, Hedra only lip-syncs. Skips Hedra's
                # text_to_speech charge, which is the expensive half.
                log.info("slide_audio_elevenlabs", extra={"slide": slide.id})
                call = dict(eleven_settings)
                if el_max_seconds and el_chars_per_sec:
                    # Keep every circle under the cap by speaking faster, not
                    # by cutting the author's text.
                    spd, predicted, fits = speed_for_duration(
                        chars=len(slide.narration),
                        max_seconds=float(el_max_seconds),
                        base_speed=float(call.get("speed") or 1.0),
                        chars_per_sec_at_base=float(el_chars_per_sec),
                    )
                    call["speed"] = spd
                    log.info("speed_fitted",
                             extra={"slide": slide.id,
                                    "chars": len(slide.narration),
                                    "speed": spd,
                                    "predicted_sec": round(predicted, 1),
                                    "max_sec": el_max_seconds})
                    if not fits:
                        log.warning(
                            "duration_cap_unreachable",
                            extra={"slide": slide.id,
                                   "predicted_sec": round(predicted, 1),
                                   "max_sec": el_max_seconds,
                                   "note": "already at the fastest speed "
                                           "ElevenLabs accepts; the narration "
                                           "has to get shorter"})
                audio_bytes = eleven.synthesize(
                    text=slide.narration, **call
                )
                # Kept out of videos_dir on purpose: that whole directory is
                # `git add`-ed, and a stray .mp3 from a crashed run would be
                # committed alongside the videos.
                with tempfile.TemporaryDirectory() as tmpdir:
                    audio_file = Path(tmpdir) / f"{repo.lecture.id}-{slide.id}.mp3"
                    audio_file.write_bytes(audio_bytes)
                    asset_id = client.create_audio_asset(audio_file.name)
                    client.upload_asset_binary(asset_id, audio_file)
                audio_path, audio_gen_id = "/assets", asset_id
                log.info("slide_audio_uploaded",
                         extra={"slide": slide.id, "asset_id": asset_id,
                                "bytes": len(audio_bytes)})
            else:
                log.info("slide_audio_submit", extra={"slide": slide.id})
                audio_path, audio_gen_id = client.submit_audio_generation(
                    text=slide.narration, voice_id=voice_id,
                    model_id=ai_model_id, speed=tts_speed,
                    stability=tts_stability,
                    tts_model_id=tts_model_id, language=tts_language,
                    workspace_id=workspace_id, tts_model_slug=tts_model_slug,
                )
            # If the endpoint returned a generation_id (not yet ready),
            # poll for it. Asset ids from /audio are usable immediately.
            audio_id = audio_gen_id
            if "/generations" in audio_path:
                deadline = time.monotonic() + args.poll_timeout
                while time.monotonic() < deadline:
                    try:
                        st = client.get_generation_status(audio_gen_id)
                    except HedraError:
                        st = client.get_generation(audio_gen_id)
                    status = (st.get("status") or "").lower()
                    if status in {"complete", "completed", "succeeded", "ok"}:
                        audio_id = (
                            st.get("asset_id")
                            or st.get("audio_id")
                            or st.get("output_id")
                            or audio_gen_id
                        )
                        break
                    if status in {"failed", "error"}:
                        raise HedraError(
                            f"audio generation failed: {st.get('error')}"
                        )
                    time.sleep(args.poll_interval)
            log.info("slide_audio_ok",
                     extra={"slide": slide.id, "audio_id": audio_id})

            log.info("slide_submit", extra={"slide": slide.id})
            generation_id = client.submit_generation(
                ai_model_id=ai_model_id,
                avatar_asset_id=avatar_asset_id,
                text=slide.narration,
                voice_id=voice_id,
                audio_id=audio_id,
                resolution=config["hedra"]["resolution"],
                aspect_ratio=config["hedra"]["aspect_ratio"],
                workspace_id=workspace_id,
            )
        except (HedraError, ElevenLabsError) as exc:
            log.error("slide_submit_failed", extra={"slide": slide.id, "err": str(exc)})
            manifest.merge_slide_result(
                slide.id, status="failed", error=str(exc),
                text_sha256=slide.text_sha256,
            )
            manifest.write_atomic()
            failed.append(slide.id)
            consecutive_failures += 1
            if consecutive_failures >= args.max_consecutive_failures:
                log.error(
                    "abort_consecutive_failures",
                    extra={"count": consecutive_failures,
                           "threshold": args.max_consecutive_failures},
                )
                print(
                    f"ABORT: {consecutive_failures} consecutive submit failures "
                    f"(structural error?). Stopping run."
                )
                break
            continue

        manifest.merge_slide_result(
            slide.id,
            status="submitted",
            hedra_generation_id=generation_id,
            text_sha256=slide.text_sha256,
        )
        manifest.write_atomic()

        # Poll (NR-F1-3, UC-F1-1-4)
        deadline = time.monotonic() + args.poll_timeout
        result: dict | None = None
        while time.monotonic() < deadline:
            try:
                result = client.get_generation_status(generation_id)
            except HedraError:
                # try the alternative GET shape
                try:
                    result = client.get_generation(generation_id)
                except HedraError as exc:
                    log.warning(
                        "poll_transient_error",
                        extra={"slide": slide.id, "err": str(exc)},
                    )
                    time.sleep(args.poll_interval)
                    continue
            status = (result.get("status") or "").lower()
            if status in {"complete", "completed", "succeeded", "ok"}:
                break
            if status in {"failed", "error"}:
                break
            time.sleep(args.poll_interval)

        if not result or (result.get("status") or "").lower() not in {
            "complete", "completed", "succeeded", "ok",
        }:
            err = (result or {}).get("error", "timeout")
            log.error(
                "slide_failed",
                extra={"slide": slide.id, "status": (result or {}).get("status"), "err": err},
            )
            manifest.merge_slide_result(
                slide.id, status="failed", error=str(err),
                hedra_generation_id=generation_id,
                text_sha256=slide.text_sha256,
            )
            manifest.write_atomic()
            failed.append(slide.id)
            continue

        video_url = (
            result.get("video_url")
            or result.get("url")
            or (result.get("output") or {}).get("video_url")
        )
        if not video_url:
            log.error("no_video_url", extra={"slide": slide.id, "result": result})
            manifest.merge_slide_result(
                slide.id, status="failed",
                error="no video_url in response",
                hedra_generation_id=generation_id,
                text_sha256=slide.text_sha256,
            )
            manifest.write_atomic()
            failed.append(slide.id)
            continue

        try:
            client.download(video_url, target_file)
        except HedraError as exc:
            log.error("download_failed", extra={"slide": slide.id, "err": str(exc)})
            manifest.merge_slide_result(
                slide.id, status="failed", error=f"download: {exc}",
                hedra_generation_id=generation_id,
                text_sha256=slide.text_sha256,
            )
            manifest.write_atomic()
            failed.append(slide.id)
            continue

        size = target_file.stat().st_size
        sha = _file_sha256(target_file)
        manifest.merge_slide_result(
            slide.id,
            status="ok",
            hedra_generation_id=generation_id,
            text_sha256=slide.text_sha256,
            file_sha256=sha,
            duration_sec=None,  # could be measured with ffprobe; out of MVP
        )
        manifest.write_atomic()
        log.info(
            "slide_ok",
            extra={"slide": slide.id, "size": size, "sha256": sha[:8]},
        )
        ok.append(slide.id)
        consecutive_failures = 0

    # --- Summary (NR-F1-8) ----------------------------------------------------
    summary = (
        f"OK: {len(ok)} / SKIPPED: {len(skipped)} / FAILED: {len(failed)}"
    )
    print(summary)
    if failed:
        print(f"FAILED ids: {sorted(failed)}")

    # --- Compress videos (NFR-F4-1: keep batch ≤ 500 MB) ---------------------
    if args.compress and ok:
        import subprocess
        # Must honour filename_pattern like the download step does. Looking for
        # "{id}.mp4" under a "{slug}.mp4" dataset silently found nothing and
        # left four 30+ MB videos uncompressed.
        by_id = {s.id: s for s in all_slides}
        for sid in sorted(ok):
            slide_obj = by_id.get(sid)
            name = (slide_obj.filename(filename_pattern) if slide_obj
                    else f"{sid}.mp4")
            src = paths["videos_dir"] / name
            if not src.exists():
                continue
            size_before = src.stat().st_size
            if size_before < 5 * 1024 * 1024:
                continue
            tmp = src.with_suffix(".compressed.mp4")
            log.info("compress_start",
                     extra={"slide": sid, "size_before": size_before})
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-i", str(src),
                     "-vcodec", "libx264", "-crf", "28", "-preset", "fast",
                     "-acodec", "aac", "-b:a", "96k", "-movflags", "+faststart",
                     str(tmp)],
                    check=True, capture_output=True,
                )
            except (subprocess.CalledProcessError, FileNotFoundError) as exc:
                log.warning("compress_skipped",
                            extra={"slide": sid, "err": str(exc)[:200]})
                tmp.unlink(missing_ok=True)
                continue
            size_after = tmp.stat().st_size
            tmp.replace(src)
            log.info("compress_ok",
                     extra={"slide": sid, "size_before": size_before,
                            "size_after": size_after,
                            "ratio": round(size_after / max(size_before, 1), 3)})

    # --- Git publish (F4) -----------------------------------------------------
    if not args.no_git and ok:
        publisher = GitPublisher(repo_root, config["git"]["branch"])
        paths_to_commit = [paths["videos_dir"] / f"{i}.mp4" for i in sorted(ok)]
        paths_to_commit.append(paths["manifest"])
        try:
            lec = repo.lecture.id
            publisher.publish(
                paths_to_commit,
                commit_message=(
                    f"feat({lec}): hedra video(s) for {lec} "
                    f"(slide{'s' if len(ok) != 1 else ''}: {sorted(ok)})"
                ),
            )
        except GitError as exc:
            log.error("git_publish_failed", extra={"err": str(exc)})
            return 1

    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
