"""Production-grade, idempotent Dual-Drive -> Docker Render -> YouTube Scheduler.

Reads ALL account configuration from environment variables (GitHub Secrets/Variables):
  - ACCOUNT1_OUTPUT_FOLDER_ID
  - ACCOUNT1_DRIVE_CREDENTIALS   (OAuth2 authorized-user JSON or Service Account JSON)
  - ACCOUNT2_OUTPUT_FOLDER_ID
  - ACCOUNT2_DRIVE_CREDENTIALS   (OAuth2 authorized-user JSON or Service Account JSON)
  - YOUTUBE_CLIENT_ID / GOOGLE_CLIENT_ID
  - YOUTUBE_CLIENT_SECRET / GOOGLE_CLIENT_SECRET
  - YOUTUBE_REFRESH_TOKEN / GOOGLE_REFRESH_TOKEN
  - RUN_SLOT                     ('morning_10am' | 'evening_8pm' | 'auto')
  - FORCE_ACCOUNT                ('auto' | 'account1' | 'account2')
  - SAVE_VIDEO_TO_DRIVE          ('true' | 'false', default 'true')

Publishing slot mapping (IST = UTC + 5:30):
  - morning_10am -> Next Day 05:00 AM IST (privacyStatus='private', publishAt ISO UTC 'Z')
  - evening_8pm  -> Next Day 03:00 PM IST (privacyStatus='private', publishAt ISO UTC 'Z')
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple

from google.auth.transport.requests import Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

IST = timezone(timedelta(hours=5, minutes=30))
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

FOLDER_MIME = "application/vnd.google-apps.folder"
GDOC_MIME = "application/vnd.google-apps.document"
AUDIO_EXTENSIONS = (".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg")

READY_FILENAME = "ready.txt"
UPLOADED_FILENAME = "uploaded.txt"
SCHEDULE_LOG_FILENAME = "schedule_log.json"
PUBLISH_SLOTS_IST = ((5, 0), (15, 0))  # 2 videos/day: 05:00 AM IST and 03:00 PM IST
CODE_PACK_FILENAMES = ("code_pack.zip", "stage2_code_pack.zip")
RENDER_OUTPUT_FILENAMES = ("video.mp4", "final_video.mp4", "output.mp4")
METADATA_FILENAME = "metadata.txt"
THUMBNAIL_NAMES = ("thumbnail.png", "thumbnail.jpg", "thumbnail.jpeg")


@dataclass(frozen=True)
class AccountConfig:
    label: str
    folder_id: str
    credentials_json: str


@dataclass(frozen=True)
class SelectedTopic:
    account: AccountConfig
    drive: object
    topic_id: str
    topic_name: str
    topic_items: list[dict]
    ready_file: dict
    code_pack_file: dict
    audio_folder: dict
    metadata_file: Optional[dict]
    thumbnail_file: Optional[dict]


def log(msg: str) -> None:
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    print(f"[{now_ist}] {msg}", flush=True)


def natural_sort_key(name: str) -> list:
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def parse_rfc3339(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def resolve_slot(raw_slot: str) -> str:
    slot = (raw_slot or "auto").strip().lower()
    if slot in ("morning_10am", "evening_8pm"):
        return slot
    now_ist = datetime.now(IST)
    return "morning_10am" if now_ist.hour < 15 else "evening_8pm"


def compute_next_free_publish_at_utc(
    preferred_slot: str,
    booked_utc: set[str],
    now_ist: Optional[datetime] = None,
    max_days_ahead: int = 365,
) -> Tuple[str, str]:
    """Return the earliest FREE (publishAt_utc_iso_Z, human_ist) across 05:00 AM & 03:00 PM IST slots."""
    ref = now_ist.astimezone(IST) if now_ist else datetime.now(IST)
    start_date = (ref + timedelta(days=1)).date()

    first_day_slots = PUBLISH_SLOTS_IST if preferred_slot != "evening_8pm" else ((15, 0),)
    for day_offset in range(max_days_ahead):
        d = start_date + timedelta(days=day_offset)
        slots_today = first_day_slots if day_offset == 0 else PUBLISH_SLOTS_IST
        for hour, minute in slots_today:
            target_ist = datetime(d.year, d.month, d.day, hour, minute, tzinfo=IST)
            target_utc = target_ist.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if target_utc not in booked_utc:
                return target_utc, target_ist.strftime("%Y-%m-%d %I:%M %p IST")

    return compute_publish_at_utc(preferred_slot, ref)


def _extract_publish_at_from_text(text: str) -> Optional[str]:
    match = re.search(r"publishAt\s*=\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", text)
    return match.group(1) if match else None


def load_booked_slots(primary_drive, primary_folder_id: str) -> Tuple[set[str], list[dict], Optional[dict]]:
    """Read schedule_log.json from primary output folder; return (booked_utc_set, entries, file_item)."""
    items = list_children(primary_drive, primary_folder_id)
    log_file = find_item_ci(items, SCHEDULE_LOG_FILENAME, file_only=True)
    if not log_file:
        return set(), [], None
    try:
        raw = read_text_file(primary_drive, log_file)
        entries = json.loads(raw)
        if not isinstance(entries, list):
            return set(), [], log_file
    except Exception as err:
        log(f"[WARN] Could not parse {SCHEDULE_LOG_FILENAME}: {err}; starting fresh list.")
        return set(), [], log_file

    booked = {
        e["publish_at_utc"]
        for e in entries
        if isinstance(e, dict) and isinstance(e.get("publish_at_utc"), str)
    }
    return booked, entries, log_file


def save_booked_slot(
    primary_drive,
    primary_folder_id: str,
    entries: list[dict],
    existing_file: Optional[dict],
    new_entry: dict,
) -> None:
    """Persist updated schedule_log.json on Drive."""
    updated = [*entries, new_entry]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
        json.dump(updated, tmp, indent=2, ensure_ascii=False)
        tmp_path = Path(tmp.name)
    try:
        media = MediaFileUpload(str(tmp_path), mimetype="application/json")
        if existing_file:
            req = primary_drive.files().update(
                fileId=existing_file["id"],
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            execute_with_retry(req, "update_schedule_log")
        else:
            req = primary_drive.files().create(
                body={"name": SCHEDULE_LOG_FILENAME, "parents": [primary_folder_id]},
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            execute_with_retry(req, "create_schedule_log")
        log(f"Updated {SCHEDULE_LOG_FILENAME} with slot {new_entry['publish_at_ist']}")
    finally:
        tmp_path.unlink(missing_ok=True)


def compute_publish_at_utc(slot: str, now_ist: Optional[datetime] = None) -> Tuple[str, str]:
    """Return (publishAt_utc_iso_Z, human_readable_ist)."""
    ref = now_ist.astimezone(IST) if now_ist else datetime.now(IST)
    tomorrow = (ref + timedelta(days=1)).date()
    if slot == "morning_10am":
        hour, minute = 5, 0
    elif slot == "evening_8pm":
        hour, minute = 15, 0
    else:
        raise ValueError(f"Unsupported RUN_SLOT: {slot}")

    target_ist = datetime(tomorrow.year, tomorrow.month, tomorrow.day, hour, minute, tzinfo=IST)
    target_utc = target_ist.astimezone(timezone.utc)
    return target_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), target_ist.strftime("%Y-%m-%d %I:%M %p IST")


def build_drive_service(raw_json: str):
    """Build Google Drive v3 client from either OAuth2 user JSON or Service Account JSON."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as err:
        raise ValueError(f"Drive credentials secret is not valid JSON: {err}") from err
    if data.get("type") == "service_account":
        creds = service_account.Credentials.from_service_account_info(data, scopes=DRIVE_SCOPES)
    else:
        client_id = data.get("client_id") or data.get("installed", {}).get("client_id") or data.get("web", {}).get("client_id")
        client_secret = data.get("client_secret") or data.get("installed", {}).get("client_secret") or data.get("web", {}).get("client_secret")
        refresh_token = data.get("refresh_token")
        token_uri = data.get("token_uri", "https://oauth2.googleapis.com/token")
        if not (client_id and client_secret and refresh_token):
            raise ValueError("Drive OAuth JSON must contain client_id, client_secret, and refresh_token.")
        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=token_uri,
            client_id=client_id,
            client_secret=client_secret,
            scopes=DRIVE_SCOPES,
        )
        creds.refresh(Request())
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def build_youtube_service():
    """Build YouTube v3 client using YouTube secrets (with fallback to GOOGLE_* secrets)."""
    client_id = os.environ.get("YOUTUBE_CLIENT_ID") or os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET") or os.environ.get("GOOGLE_CLIENT_SECRET")
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN") or os.environ.get("GOOGLE_REFRESH_TOKEN")
    if not (client_id and client_secret and refresh_token):
        raise ValueError(
            "Missing YouTube OAuth credentials. Set YOUTUBE_CLIENT_ID/SECRET/REFRESH_TOKEN "
            "(or GOOGLE_CLIENT_ID/SECRET/REFRESH_TOKEN)."
        )
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=YOUTUBE_SCOPES,
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def execute_with_retry(req, label: str, max_retries: int = 4):
    for attempt in range(max_retries + 1):
        try:
            return req.execute()
        except HttpError as err:
            if err.resp.status in (429, 500, 502, 503, 504) and attempt < max_retries:
                wait = 2 ** (attempt + 1)
                log(f"Transient Drive/API HTTP {err.resp.status} during {label}; retrying in {wait}s...")
                time.sleep(wait)
                continue
            raise
        except ConnectionError:
            if attempt < max_retries:
                wait = 2 ** (attempt + 1)
                log(f"Connection error during {label}; retrying in {wait}s...")
                time.sleep(wait)
                continue
            raise


def list_children(drive, parent_id: str, mime_type: Optional[str] = None) -> list[dict]:
    query_parts = [f"'{parent_id}' in parents", "trashed = false"]
    if mime_type:
        query_parts.append(f"mimeType = '{mime_type}'")
    query = " and ".join(query_parts)

    items: list[dict] = []
    page_token: Optional[str] = None
    while True:
        req = drive.files().list(
            q=query,
            fields="nextPageToken, files(id, name, mimeType, size, createdTime, modifiedTime)",
            pageToken=page_token,
            pageSize=100,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        resp = execute_with_retry(req, f"list_children({parent_id})")
        items.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return items


def find_item_ci(items: list[dict], name: str, folder_only: bool = False, file_only: bool = False) -> Optional[dict]:
    target = name.strip().lower()
    for item in items:
        is_folder = item.get("mimeType") == FOLDER_MIME
        if folder_only and not is_folder:
            continue
        if file_only and is_folder:
            continue
        if item["name"].strip().lower() == target:
            return item
    return None


def download_file(drive, file_id: str, dest_path: Path, max_retries: int = 3) -> None:
    for attempt in range(max_retries + 1):
        try:
            req = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
            with open(dest_path, "wb") as fh:
                downloader = MediaIoBaseDownload(fh, req, chunksize=10 * 1024 * 1024)
                done = False
                while not done:
                    status, done = downloader.next_chunk()
                    if status:
                        log(f"  Download {dest_path.name}: {int(status.progress() * 100)}%")
            return
        except HttpError as err:
            if err.resp.status in (429, 500, 502, 503, 504) and attempt < max_retries:
                wait = 2 ** (attempt + 1)
                log(f"  Transient HTTP {err.resp.status} downloading {dest_path.name}; retrying in {wait}s...")
                time.sleep(wait)
                continue
            raise
        except (ConnectionError, OSError):
            if attempt < max_retries:
                wait = 2 ** (attempt + 1)
                log(f"  Connection error downloading {dest_path.name}; retrying in {wait}s...")
                time.sleep(wait)
                continue
            raise


def read_text_file(drive, file_item: dict) -> str:
    buf = io.BytesIO()
    if file_item.get("mimeType") == GDOC_MIME:
        req = drive.files().export_media(fileId=file_item["id"], mimeType="text/plain")
    else:
        req = drive.files().get_media(fileId=file_item["id"], supportsAllDrives=True)
    downloader = MediaIoBaseDownload(buf, req)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buf.getvalue().decode("utf-8-sig", errors="replace").strip()


def parse_metadata(raw_text: str, fallback_title: str) -> Tuple[str, str]:
    """Parse exact 'Title:' / 'Description:' format from metadata.txt."""
    lines = [line.rstrip() for line in raw_text.splitlines()]
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return fallback_title[:100], ""

    first = non_empty[0].strip()
    title = first.split(":", 1)[1].strip() if first.lower().startswith("title:") else first
    title = (title or fallback_title).replace("<", "").replace(">", "")

    idx = lines.index(non_empty[0])
    rest = "\n".join(lines[idx + 1 :]).strip()
    if rest.lower().startswith("description:"):
        rest = rest.split(":", 1)[1].strip()
    rest = rest.replace("<", "").replace(">", "")

    return title[:100], rest[:5000]


def _default_oauth_json_from_env() -> str:
    """Build OAuth JSON string from existing GOOGLE_* repo secrets if per-account creds aren't set."""
    cid = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    csec = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("GOOGLE_REFRESH_TOKEN", "").strip()
    if cid and csec and rtok:
        return json.dumps({
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": rtok,
            "token_uri": "https://oauth2.googleapis.com/token",
        })
    return ""


def load_accounts(force_account: str) -> list[AccountConfig]:
    accounts: list[AccountConfig] = []
    fallback_creds = _default_oauth_json_from_env()
    for idx in (1, 2):
        folder_id = os.environ.get(f"ACCOUNT{idx}_OUTPUT_FOLDER_ID", "").strip()
        creds_json = os.environ.get(f"ACCOUNT{idx}_DRIVE_CREDENTIALS", "").strip() or fallback_creds
        if folder_id and creds_json:
            accounts.append(AccountConfig(label=f"account{idx}", folder_id=folder_id, credentials_json=creds_json))
        elif folder_id or os.environ.get(f"ACCOUNT{idx}_DRIVE_CREDENTIALS", "").strip():
            log(f"[WARN] account{idx} is only partially configured (missing folder ID or credentials); skipping.")

    force = (force_account or "auto").strip().lower()
    if force in ("account1", "account2"):
        accounts = [a for a in accounts if a.label == force]
    return accounts


def select_next_topic(accounts: list[AccountConfig]) -> Optional[SelectedTopic]:
    """Scan accounts in order (account1 -> account2); pick oldest READY.txt without uploaded.txt."""
    for account in accounts:
        log(f"Scanning {account.label} output folder ({account.folder_id})...")
        drive = build_drive_service(account.credentials_json)
        topic_folders = list_children(drive, account.folder_id, mime_type=FOLDER_MIME)

        candidates: list[Tuple[datetime, SelectedTopic]] = []
        for folder in topic_folders:
            topic_name = folder["name"]
            topic_items = list_children(drive, folder["id"])

            if find_item_ci(topic_items, UPLOADED_FILENAME, file_only=True):
                log(f"  [SKIP] {account.label}/{topic_name}: uploaded.txt already exists.")
                continue

            ready_file = find_item_ci(topic_items, READY_FILENAME, file_only=True)
            if not ready_file:
                log(f"  [SKIP] {account.label}/{topic_name}: no READY.txt.")
                continue

            code_pack = None
            for zip_name in CODE_PACK_FILENAMES:
                code_pack = find_item_ci(topic_items, zip_name, file_only=True)
                if code_pack:
                    break
            audio_folder = find_item_ci(topic_items, "audio", folder_only=True)
            if not code_pack:
                log(f"  [SKIP] {account.label}/{topic_name}: READY.txt present but missing {' / '.join(CODE_PACK_FILENAMES)}.")
                continue
            if not audio_folder:
                log(f"  [SKIP] {account.label}/{topic_name}: READY.txt present but missing audio/ folder.")
                continue

            metadata_file = find_item_ci(topic_items, METADATA_FILENAME, file_only=True)
            thumb_file = None
            for tname in THUMBNAIL_NAMES:
                thumb_file = find_item_ci(topic_items, tname, file_only=True)
                if thumb_file:
                    break

            ready_ts_raw = ready_file.get("createdTime") or ready_file.get("modifiedTime") or "1970-01-01T00:00:00Z"
            ready_dt = parse_rfc3339(ready_ts_raw)
            candidates.append(
                (
                    ready_dt,
                    SelectedTopic(
                        account=account,
                        drive=drive,
                        topic_id=folder["id"],
                        topic_name=topic_name,
                        topic_items=topic_items,
                        ready_file=ready_file,
                        code_pack_file=code_pack,
                        audio_folder=audio_folder,
                        metadata_file=metadata_file,
                        thumbnail_file=thumb_file,
                    ),
                )
            )

        if candidates:
            candidates.sort(key=lambda pair: pair[0])
            chosen_dt, chosen = candidates[0]
            log(f"Selected {chosen.account.label}/{chosen.topic_name} (oldest READY.txt: {chosen_dt.isoformat()})")
            return chosen

    return None


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """Safely extract zip archive, preventing Zip-Slip path traversal."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (dest_dir / member.filename).resolve()
            if not str(member_path).startswith(str(dest_resolved) + os.sep) and member_path != dest_resolved:
                raise RuntimeError(f"Blocked unsafe zip entry path: {member.filename}")
        zf.extractall(dest_dir)


def _link_or_copy(src: Path, dest: Path) -> None:
    """Expose src at dest using a hardlink (falling back to copy) without duplicating disk usage."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        try:
            if os.path.samefile(src, dest):
                return
        except OSError:
            pass
        dest.unlink(missing_ok=True)
    try:
        os.link(src, dest)
    except OSError:
        shutil.copy2(src, dest)


def _mirror_audio_locations(master_out: Path, work_dir: Path, extra_names: list[str] | None = None) -> None:
    """Ensure master_audio.m4a is available at both work_dir/ and work_dir/audio/."""
    audio_dir = work_dir / "audio"
    _link_or_copy(master_out, audio_dir / "master_audio.m4a")
    for raw_name in extra_names or []:
        safe_name = Path(raw_name).name
        if not safe_name or safe_name.lower() == "master_audio.m4a":
            continue
        if Path(safe_name).suffix.lower() != ".m4a":
            continue
        _link_or_copy(master_out, work_dir / safe_name)
        _link_or_copy(master_out, audio_dir / safe_name)
    log("Audio ready at master_audio.m4a and audio/master_audio.m4a")


def prepare_master_audio(drive, audio_folder_id: str, work_dir: Path) -> Path:
    """Download single master_audio.m4a or concatenate 2+ parts into work_dir/master_audio.m4a.

    Also mirrors the result to work_dir/audio/master_audio.m4a so render_all.py scripts
    referencing either 'master_audio.m4a' or 'audio/master_audio.m4a' always succeed.
    """
    items = list_children(drive, audio_folder_id)
    audio_files = sorted(
        [
            f for f in items
            if f.get("mimeType") != FOLDER_MIME
            and (f.get("mimeType", "").startswith("audio/") or f["name"].lower().endswith(AUDIO_EXTENSIONS))
        ],
        key=lambda f: natural_sort_key(f["name"]),
    )
    if not audio_files:
        raise RuntimeError("No audio files found inside audio/ folder.")

    master_out = work_dir / "master_audio.m4a"
    if len(audio_files) == 1:
        single = audio_files[0]
        local_single = work_dir / f"raw_{single['name']}"
        log(f"Downloading single audio: {single['name']}")
        download_file(drive, single["id"], local_single)
        if local_single.suffix.lower() == ".m4a":
            shutil.move(str(local_single), str(master_out))
        else:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(local_single), "-c:a", "aac", "-b:a", "192k", str(master_out)],
                check=True,
            )
            local_single.unlink(missing_ok=True)
        _mirror_audio_locations(master_out, work_dir, extra_names=[single["name"]])
        return master_out

    log(f"Downloading & concatenating {len(audio_files)} audio parts into master_audio.m4a...")
    part_paths: list[Path] = []
    for idx, af in enumerate(audio_files):
        local_part = work_dir / f"audio_part_{idx:02d}{Path(af['name']).suffix or '.m4a'}"
        download_file(drive, af["id"], local_part)
        part_paths.append(local_part)

    inputs: list[str] = []
    filter_parts: list[str] = []
    filter_refs: list[str] = []
    for idx, part in enumerate(part_paths):
        inputs.extend(["-i", str(part)])
        filter_parts.append(f"[{idx}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{idx}]")
        filter_refs.append(f"[a{idx}]")
    filter_complex = ";".join(filter_parts) + f";{''.join(filter_refs)}concat=n={len(part_paths)}:v=0:a=1[aout]"
    subprocess.run(
        ["ffmpeg", "-y", *inputs, "-filter_complex", filter_complex, "-map", "[aout]", "-c:a", "aac", "-b:a", "192k", str(master_out)],
        check=True,
    )
    for part in part_paths:
        part.unlink(missing_ok=True)
    _mirror_audio_locations(master_out, work_dir)
    return master_out


def probe_media_streams(video_path: Path) -> dict:
    """Return parsed ffprobe JSON for streams and format."""
    probe = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries", "stream=codec_type,codec_name,width,height,r_frame_rate,duration",
            "-show_entries", "format=duration,size",
            "-of", "json",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(probe.stdout)


def find_rendered_video(work_dir: Path) -> Path:
    """Locate the video produced by render_all.py (video.mp4, final_video.mp4, etc.)."""
    for name in RENDER_OUTPUT_FILENAMES:
        candidate = work_dir / name
        if candidate.exists() and candidate.stat().st_size > 0:
            if name != "video.mp4":
                log(f"render_all.py produced {name} instead of video.mp4; using {name}.")
            return candidate

    mp4s = [
        p for p in work_dir.glob("*.mp4")
        if p.is_file() and p.stat().st_size > 0
    ]
    if mp4s:
        mp4s.sort(key=lambda p: p.stat().st_size, reverse=True)
        chosen = mp4s[0]
        log(f"render_all.py produced {chosen.name} instead of video.mp4; using {chosen.name}.")
        return chosen

    entries = sorted(p.name for p in work_dir.iterdir()) if work_dir.exists() else []
    raise RuntimeError(f"render_all.py did not produce a non-empty MP4 file. Contents: {entries}")


def ensure_video_has_audio(video_path: Path, master_audio_path: Path, target_path: Path) -> Path:
    """If render_all.py output is video-only, mux master_audio.m4a into target_path."""
    data = probe_media_streams(video_path)
    streams = data.get("streams", [])
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not v_streams:
        raise RuntimeError(f"{video_path.name} has no video stream.")
    if a_streams:
        return video_path

    if not master_audio_path.exists() or master_audio_path.stat().st_size == 0:
        raise RuntimeError(f"{video_path.name} has no audio stream and master_audio.m4a is missing.")

    log(f"{video_path.name} has no audio stream; muxing {master_audio_path.name} into {target_path.name}...")
    tmp_out = target_path.with_name(f".mux_{target_path.name}")
    try:
        audio_info = probe_media_streams(master_audio_path)
        audio_streams = [s for s in audio_info.get("streams", []) if s.get("codec_type") == "audio"]
        audio_codec = audio_streams[0].get("codec_name", "") if audio_streams else ""
        if audio_codec == "aac":
            cmd = [
                "ffmpeg", "-y",
                "-i", str(video_path),
                "-i", str(master_audio_path),
                "-map", "0:v:0",
                "-map", "1:a:0",
                "-c:v", "copy",
                "-c:a", "copy",
                "-movflags", "+faststart",
                str(tmp_out),
            ]
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                log("Direct AAC copy failed; re-encoding audio to AAC 192k...")
                subprocess.run(
                    [
                        "ffmpeg", "-y",
                        "-i", str(video_path),
                        "-i", str(master_audio_path),
                        "-map", "0:v:0",
                        "-map", "1:a:0",
                        "-c:v", "copy",
                        "-c:a", "aac",
                        "-b:a", "192k",
                        "-movflags", "+faststart",
                        str(tmp_out),
                    ],
                    check=True,
                )
        else:
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-i", str(video_path),
                    "-i", str(master_audio_path),
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-c:v", "copy",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-movflags", "+faststart",
                    str(tmp_out),
                ],
                check=True,
            )
        tmp_out.replace(target_path)
        return target_path
    except Exception:
        tmp_out.unlink(missing_ok=True)
        raise


def verify_video_with_ffprobe(video_path: Path) -> None:
    """Ensure video.mp4 is valid, has both video and audio streams, and log A/V drift."""
    if not video_path.exists() or video_path.stat().st_size == 0:
        raise RuntimeError(f"render_all.py did not produce a non-empty {video_path.name}.")

    data = probe_media_streams(video_path)
    streams = data.get("streams", [])
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not v_streams:
        raise RuntimeError(f"{video_path.name} has no video stream.")
    if not a_streams:
        raise RuntimeError(f"{video_path.name} has no audio stream.")

    fmt_dur = float(data.get("format", {}).get("duration", 0.0))
    v_dur = float(v_streams[0].get("duration") or fmt_dur)
    a_dur = float(a_streams[0].get("duration") or fmt_dur)
    drift_ms = abs(v_dur - a_dur) * 1000.0
    size_mb = video_path.stat().st_size / (1024 * 1024)
    log(
        f"Verified {video_path.name}: {size_mb:.2f} MB | {v_streams[0].get('width')}x{v_streams[0].get('height')} "
        f"| V={v_dur:.3f}s A={a_dur:.3f}s | drift={drift_ms:.1f} ms"
    )


def ensure_drive_subfolder(drive, parent_id: str, name: str) -> str:
    items = list_children(drive, parent_id, mime_type=FOLDER_MIME)
    existing = find_item_ci(items, name, folder_only=True)
    if existing:
        return existing["id"]
    req = drive.files().create(
        body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
        fields="id",
        supportsAllDrives=True,
    )
    return execute_with_retry(req, f"ensure_drive_subfolder({name})")["id"]


def upload_final_video_to_drive(drive, topic_id: str, video_path: Path, filename: str) -> None:
    final_id = ensure_drive_subfolder(drive, topic_id, "final_video")
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", chunksize=10 * 1024 * 1024, resumable=True)
    req = drive.files().create(
        body={"name": filename, "parents": [final_id]},
        media_body=media,
        fields="id",
        supportsAllDrives=True,
    )
    execute_with_retry(req, f"save_video_to_drive({filename})")
    log(f"Saved rendered video to Drive: final_video/{filename}")


def upload_to_youtube(youtube, video_path: Path, title: str, description: str, publish_at_utc: str) -> str:
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": "27",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at_utc,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", chunksize=10 * 1024 * 1024, resumable=True)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    retries = 0
    while response is None:
        try:
            status, response = req.next_chunk()
            if status:
                log(f"  YouTube upload progress: {int(status.progress() * 100)}%")
        except HttpError as err:
            if err.resp.status in (500, 502, 503, 504) and retries < 5:
                retries += 1
                wait = 2 ** retries
                log(f"  Transient YouTube HTTP {err.resp.status}; retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise
        except ConnectionError:
            if retries < 5:
                retries += 1
                wait = 2 ** retries
                log(f"  YouTube connection error; retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise
    return response["id"]


def create_uploaded_marker(drive, topic_id: str, youtube_id: str, publish_at_utc: str, slot: str) -> None:
    content = f"https://youtu.be/{youtube_id}\nslot={slot}\npublishAt={publish_at_utc}\n"
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)
    try:
        req = drive.files().create(
            body={"name": UPLOADED_FILENAME, "parents": [topic_id]},
            media_body=MediaFileUpload(str(tmp_path), mimetype="text/plain"),
            fields="id",
            supportsAllDrives=True,
        )
        execute_with_retry(req, "create_uploaded_marker")
        log(f"Created uploaded.txt in topic {topic_id}")
    finally:
        tmp_path.unlink(missing_ok=True)


def main() -> int:
    slot = resolve_slot(os.environ.get("RUN_SLOT", "auto"))
    force_account = os.environ.get("FORCE_ACCOUNT", "auto")
    save_to_drive = os.environ.get("SAVE_VIDEO_TO_DRIVE", "true").strip().lower() == "true"

    log(f"Starting run | slot={slot} | force_account={force_account} | daily_cap=2 (05:00 AM & 03:00 PM IST)")

    all_accounts = load_accounts("auto")
    accounts = load_accounts(force_account)
    if not accounts:
        log("No configured Drive accounts matched FORCE_ACCOUNT. Exiting cleanly.")
        return 0

    selected = select_next_topic(accounts)
    if not selected:
        log("No ready topics found in either account.")
        return 0

    # Zero-overlap scheduling: load booked slots from primary folder's schedule_log.json
    # and compute the earliest FREE 05:00 AM / 03:00 PM IST slot.
    primary_account = all_accounts[0] if all_accounts else selected.account
    primary_drive = selected.drive if primary_account.folder_id == selected.account.folder_id else build_drive_service(primary_account.credentials_json)
    booked_utc, schedule_entries, schedule_log_file = load_booked_slots(primary_drive, primary_account.folder_id)

    # Also merge any publishAt= entries from uploaded.txt across configured accounts (self-healing).
    for acc in all_accounts:
        acc_drive = selected.drive if acc.folder_id == selected.account.folder_id else build_drive_service(acc.credentials_json)
        for folder in list_children(acc_drive, acc.folder_id, mime_type=FOLDER_MIME):
            up_file = find_item_ci(list_children(acc_drive, folder["id"]), UPLOADED_FILENAME, file_only=True)
            if not up_file:
                continue
            try:
                pub = _extract_publish_at_from_text(read_text_file(acc_drive, up_file))
                if pub:
                    booked_utc.add(pub)
            except Exception:
                pass

    publish_at_utc, publish_at_ist = compute_next_free_publish_at_utc(slot, booked_utc)
    log(f"Assigned next FREE publishAt slot: {publish_at_ist} ({publish_at_utc}) | booked_count={len(booked_utc)}")

    fallback_title = selected.topic_name.replace("_", " ").strip()
    if selected.metadata_file:
        raw_meta = read_text_file(selected.drive, selected.metadata_file)
        title, description = parse_metadata(raw_meta, fallback_title)
    else:
        title, description = fallback_title[:100], ""

    youtube = build_youtube_service()

    with tempfile.TemporaryDirectory(prefix="render_job_") as tmp_str:
        tmp_dir = Path(tmp_str)
        zip_name = selected.code_pack_file["name"]
        zip_path = tmp_dir / zip_name
        work_dir = tmp_dir / "work"
        work_dir.mkdir(parents=True, exist_ok=True)

        log(f"Downloading {zip_name} for {selected.topic_name}...")
        download_file(selected.drive, selected.code_pack_file["id"], zip_path)
        safe_extract_zip(zip_path, work_dir)

        render_script = work_dir / "render_all.py"
        if not render_script.exists():
            # Handle case where zip wraps everything inside a single top-level directory
            nested = list(work_dir.glob("*/render_all.py"))
            if len(nested) == 1:
                work_dir = nested[0].parent
                render_script = nested[0]
            else:
                raise RuntimeError("code_pack.zip does not contain render_all.py.")

        master_audio_path = prepare_master_audio(selected.drive, selected.audio_folder["id"], work_dir)

        log(f"Running render_all.py in {work_dir} (thumbnail.py is NEVER executed)...")
        subprocess.run([sys.executable, str(render_script)], cwd=str(work_dir), check=True)

        rendered_path = find_rendered_video(work_dir)
        video_path = ensure_video_has_audio(rendered_path, master_audio_path, work_dir / "video.mp4")
        verify_video_with_ffprobe(video_path)

        log(f"Uploading to YouTube (private, publishAt={publish_at_ist}): {title}")
        yt_id = upload_to_youtube(youtube, video_path, title, description, publish_at_utc)
        log(f"YOUTUBE_URL=https://youtu.be/{yt_id}")

        # Immediately write uploaded.txt before optional steps so a thumbnail/backup failure
        # can NEVER cause a duplicate YouTube upload on the next run.
        create_uploaded_marker(selected.drive, selected.topic_id, yt_id, publish_at_utc, slot)
        try:
            save_booked_slot(
                primary_drive,
                primary_account.folder_id,
                schedule_entries,
                schedule_log_file,
                {
                    "topic": selected.topic_name,
                    "account": selected.account.label,
                    "youtube_url": f"https://youtu.be/{yt_id}",
                    "publish_at_utc": publish_at_utc,
                    "publish_at_ist": publish_at_ist,
                    "slot": slot,
                },
            )
        except Exception as err:
            log(f"[WARN] Could not update {SCHEDULE_LOG_FILENAME}: {err}")

        if selected.thumbnail_file:
            thumb_ext = Path(selected.thumbnail_file["name"]).suffix or ".png"
            thumb_path = tmp_dir / f"thumbnail{thumb_ext}"
            log(f"Downloading ready thumbnail ({selected.thumbnail_file['name']}) and uploading as-is...")
            try:
                download_file(selected.drive, selected.thumbnail_file["id"], thumb_path)
                if thumb_path.stat().st_size > 2 * 1024 * 1024:
                    log(f"[WARN] thumbnail exceeds 2MB ({thumb_path.stat().st_size} bytes); uploading as-is may be rejected by YouTube.")
                youtube.thumbnails().set(
                    videoId=yt_id,
                    media_body=MediaFileUpload(str(thumb_path)),
                ).execute()
                log("THUMBNAIL_OK=true")
            except Exception as err:
                log(f"THUMBNAIL_WARNING={err}")
        else:
            log("[WARN] No thumbnail.png found in topic folder.")

        if save_to_drive:
            try:
                upload_final_video_to_drive(selected.drive, selected.topic_id, video_path, f"{selected.topic_name}.mp4")
            except Exception as err:
                log(f"[WARN] Could not save backup video.mp4 to Drive final_video/: {err}")

    log(f"SUCCESS: {selected.account.label}/{selected.topic_name} -> https://youtu.be/{yt_id} (scheduled {publish_at_ist})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
