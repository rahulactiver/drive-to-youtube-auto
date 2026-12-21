"""Automated Drive -> FFmpeg -> YouTube uploader matching the locked Output contract.

Locked layout inside each Output folder:
  <Topic_Name>/
    clips/         -> 01.mp4, 02.mp4, ... (exact playback order)
    script/        -> script_final.md
    audio/         -> master_audio.* OR audio_01.*, audio_02.* (.m4a/.mp3/.wav)
    thumbnail.png  -> (or .jpg) optional
    metadata.txt   -> Title: ... / Description: ...
    READY.txt      -> empty file created ONLY when all files are uploaded
    uploaded.txt   -> created by this script after YouTube upload (never re-run)
"""

import io
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from PIL import Image

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/youtube.upload",
]

DEFAULT_OUTPUT_FOLDER_IDS = (
    "15Rh0fhmwa7R2ul4qksjLauIE-lbWWild,"  # rahulactiver@gmail.com -> Manim video/04_Output
    "1tXKkjf7ieKfnNhwOP-hUPMObKhvFtSCj"   # fintrik97@gmail.com    -> Manim video/Output
)

FOLDER_MIME = "application/vnd.google-apps.folder"
GDOC_MIME = "application/vnd.google-apps.document"
VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv", ".avi", ".webm")
AUDIO_EXTENSIONS = (".m4a", ".mp3", ".wav")
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg")

READY_FILENAME = "ready.txt"
UPLOADED_FILENAME = "uploaded.txt"
METADATA_FILENAME = "metadata.txt"


def natural_sort_key(name: str) -> list:
    """Sort filenames naturally so 02.mp4 < 10.mp4 and audio_01 < audio_02."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def parse_rfc3339(ts: str) -> datetime:
    """Parse Google Drive RFC3339 timestamp string into UTC datetime."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def get_credentials() -> Credentials:
    """Build OAuth2 credentials from environment variables."""
    creds = Credentials(
        token=None,
        refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        scopes=SCOPES,
    )
    creds.refresh(Request())
    return creds


def list_children(drive, parent_id: str, mime_type: Optional[str] = None) -> list[dict]:
    """List non-trashed children inside a Drive folder."""
    query_parts = [f"'{parent_id}' in parents", "trashed = false"]
    if mime_type:
        query_parts.append(f"mimeType = '{mime_type}'")
    query = " and ".join(query_parts)

    items: list[dict] = []
    page_token: Optional[str] = None
    while True:
        resp = (
            drive.files()
            .list(
                q=query,
                fields="nextPageToken, files(id, name, mimeType, size, modifiedTime)",
                pageToken=page_token,
                pageSize=100,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        items.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return items


def find_subfolder(drive, parent_id: str, name: str) -> Optional[dict]:
    """Find a direct subfolder by name (case-insensitive)."""
    target = name.strip().lower()
    for folder in list_children(drive, parent_id, mime_type=FOLDER_MIME):
        if folder["name"].strip().lower() == target:
            return folder
    return None


def find_file_by_name(items: list[dict], filename: str) -> Optional[dict]:
    """Find a non-folder item matching filename (case-insensitive)."""
    target = filename.strip().lower()
    for item in items:
        if item["mimeType"] != FOLDER_MIME and item["name"].strip().lower() == target:
            return item
    return None


def check_topic_ready(
    topic_name: str,
    topic_items: list[dict],
    clip_items: list[dict],
    audio_items: list[dict],
    inactivity_wait_hours: float,
) -> bool:
    """Return True if READY.txt is present OR folder is inactive for 2 hours."""
    if find_file_by_name(topic_items, READY_FILENAME):
        print(f"[READY] {topic_name}: READY.txt found; starting immediately.")
        return True

    now = datetime.now(timezone.utc)

    # Fallback: 2-hour inactivity gate when READY.txt is not present
    all_files = [
        item
        for item in (topic_items + clip_items + audio_items)
        if item["mimeType"] != FOLDER_MIME and item.get("modifiedTime")
    ]
    if not all_files:
        return False

    latest_mod = max(parse_rfc3339(item["modifiedTime"]) for item in all_files)
    inactive_hours = (now - latest_mod).total_seconds() / 3600.0
    if inactive_hours >= inactivity_wait_hours:
        print(f"[READY] {topic_name}: no READY.txt, but inactive for {inactive_hours:.2f}h (>= {inactivity_wait_hours}h).")
        return True

    print(f"[WAIT] {topic_name}: waiting for READY.txt or {inactivity_wait_hours}h inactivity (currently {inactive_hours:.2f}h).")
    return False


def download_drive_file(drive, file_id: str, dest_path: str) -> None:
    """Download a binary file from Drive to a local path."""
    request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
    with open(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request, chunksize=10 * 1024 * 1024)
        done = False
        while not done:
            status, done = downloader.next_chunk()
            if status:
                print(f"  Download progress: {int(status.progress() * 100)}%")


def read_text_file(drive, file_item: dict) -> str:
    """Read text from metadata.txt (plain text or Google Doc)."""
    buf = io.BytesIO()
    if file_item["mimeType"] == GDOC_MIME:
        request = drive.files().export_media(fileId=file_item["id"], mimeType="text/plain")
    else:
        request = drive.files().get_media(fileId=file_item["id"], supportsAllDrives=True)
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buf.getvalue().decode("utf-8", errors="replace").strip()


def parse_title_description(raw_text: str, fallback_title: str) -> Tuple[str, str]:
    """Parse exact 'Title:' / 'Description:' format from metadata.txt."""
    lines = [line.rstrip() for line in raw_text.splitlines()]
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return fallback_title, ""

    first = non_empty[0].strip()
    title = first.split(":", 1)[1].strip() if first.lower().startswith("title:") else first
    title = title or fallback_title

    idx = lines.index(non_empty[0])
    rest = "\n".join(lines[idx + 1 :]).strip()
    if rest.lower().startswith("description:"):
        rest = rest.split(":", 1)[1].strip()

    title = title.replace("<", "").replace(">", "")
    rest = rest.replace("<", "").replace(">", "")
    return title[:100], rest[:5000]


def get_metadata_and_thumbnail(drive, topic_name: str, topic_items: list[dict]) -> Tuple[str, str, Optional[dict]]:
    """Read metadata.txt and thumbnail.png/.jpg directly inside <Topic_Name>/."""
    fallback_title = topic_name.replace("_", " ").strip()[:100]
    title = fallback_title
    description = ""
    thumbnail: Optional[dict] = None

    meta_file = find_file_by_name(topic_items, METADATA_FILENAME)
    if meta_file:
        raw = read_text_file(drive, meta_file)
        title, description = parse_title_description(raw, fallback_title)

    for item in topic_items:
        if item["mimeType"] == FOLDER_MIME:
            continue
        name_lower = item["name"].lower()
        if name_lower.startswith("thumbnail") and name_lower.endswith(IMAGE_EXTENSIONS):
            thumbnail = item
            break

    return title, description, thumbnail


def merge_clips_and_audio(
    drive,
    clips: list[dict],
    audios: list[dict],
    tmpdir: str,
    output_path: str,
) -> None:
    """Concatenate ordered clips and 1 or more ordered audio parts using FFmpeg."""
    print(f"  Merging {len(clips)} clip(s)...")
    clips_list_path = os.path.join(tmpdir, "clips.txt")
    with open(clips_list_path, "w", encoding="utf-8") as fh:
        for idx, clip in enumerate(clips):
            ext = os.path.splitext(clip["name"])[1] or ".mp4"
            local_clip = os.path.join(tmpdir, f"clip_{idx:03d}{ext}")
            print(f"  Downloading clip: {clip['name']}")
            download_drive_file(drive, clip["id"], local_clip)
            fh.write(f"file '{local_clip}'\n")

    concat_video = os.path.join(tmpdir, "concat_video.mp4")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", clips_list_path, "-c", "copy", concat_video],
            check=True,
        )
    except subprocess.CalledProcessError:
        print("  Stream copy failed; re-encoding video clips uniformly...")
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", clips_list_path,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-an", concat_video,
            ],
            check=True,
        )

    if not audios:
        os.replace(concat_video, output_path)
        return

    local_audio_parts: list[str] = []
    for idx, audio in enumerate(audios):
        ext = os.path.splitext(audio["name"])[1] or ".m4a"
        local_audio = os.path.join(tmpdir, f"audio_{idx:03d}{ext}")
        print(f"  Downloading audio: {audio['name']}")
        download_drive_file(drive, audio["id"], local_audio)
        local_audio_parts.append(local_audio)

    if len(local_audio_parts) == 1:
        merged_audio = local_audio_parts[0]
    else:
        print(f"  Concatenating {len(local_audio_parts)} audio part(s)...")
        merged_audio = os.path.join(tmpdir, "merged_audio.m4a")
        inputs: list[str] = []
        filter_inputs: list[str] = []
        for idx, part in enumerate(local_audio_parts):
            inputs.extend(["-i", part])
            filter_inputs.append(f"[{idx}:a:0]")
        filter_expr = f"{''.join(filter_inputs)}concat=n={len(local_audio_parts)}:v=0:a=1[aout]"
        subprocess.run(
            ["ffmpeg", "-y", *inputs, "-filter_complex", filter_expr, "-map", "[aout]", "-c:a", "aac", "-b:a", "192k", merged_audio],
            check=True,
        )

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", concat_video,
            "-i", merged_audio,
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k",
            "-shortest",
            output_path,
        ],
        check=True,
    )


def ensure_drive_subfolder(drive, parent_id: str, name: str) -> str:
    """Return existing subfolder ID or create a new one."""
    existing = find_subfolder(drive, parent_id, name)
    if existing:
        return existing["id"]
    created = (
        drive.files()
        .create(
            body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    return created["id"]


def save_video_to_drive(drive, topic_folder_id: str, local_video: str, filename: str) -> None:
    """Save final merged video to <Topic_Name>/final_video/ on Google Drive."""
    final_folder_id = ensure_drive_subfolder(drive, topic_folder_id, "final_video")
    media = MediaFileUpload(local_video, mimetype="video/mp4", chunksize=10 * 1024 * 1024, resumable=True)
    drive.files().create(
        body={"name": filename, "parents": [final_folder_id]},
        media_body=media,
        fields="id",
        supportsAllDrives=True,
    ).execute()
    print(f"  Saved merged video to Drive: final_video/{filename}")


def get_next_day_publish_at_utc(slot_hhmm: str, tz_offset_hours: float = 5.5) -> str:
    """Return RFC3339 UTC timestamp for tomorrow at slot_hhmm (e.g. '05:00' or '15:00') in IST."""
    local_tz = timezone(timedelta(hours=tz_offset_hours))
    now_local = datetime.now(local_tz)
    tomorrow = (now_local + timedelta(days=1)).date()
    hour_str, minute_str = slot_hhmm.strip().split(":", 1)
    target_local = datetime(
        tomorrow.year,
        tomorrow.month,
        tomorrow.day,
        int(hour_str),
        int(minute_str),
        tzinfo=local_tz,
    )
    return target_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def prepare_thumbnail(src_path: str, out_path: str, max_bytes: int = 1_900_000) -> str:
    """Ensure thumbnail stays under YouTube's 2MB upload limit."""
    if os.path.getsize(src_path) <= max_bytes:
        return src_path
    img = Image.open(src_path).convert("RGB")
    img.thumbnail((1280, 720), Image.Resampling.LANCZOS)
    for quality in (92, 85, 78, 70):
        img.save(out_path, "JPEG", quality=quality, optimize=True)
        if os.path.getsize(out_path) <= max_bytes:
            print(f"  Compressed thumbnail to {os.path.getsize(out_path)} bytes (JPEG q={quality})")
            return out_path
    return out_path


def upload_to_youtube(
    youtube,
    video_path: str,
    title: str,
    description: str,
    privacy: str,
    publish_at: Optional[str] = None,
) -> str:
    """Upload video to YouTube using resumable upload with retries and optional scheduling."""
    status_body = {
        "privacyStatus": "private" if publish_at else privacy,
        "selfDeclaredMadeForKids": False,
    }
    if publish_at:
        status_body["publishAt"] = publish_at
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": "27",
        },
        "status": status_body,
    }
    media = MediaFileUpload(video_path, chunksize=10 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    retries = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                print(f"  Upload progress: {int(status.progress() * 100)}%")
        except HttpError as err:
            if err.resp.status in (500, 502, 503, 504) and retries < 5:
                retries += 1
                wait = 2 ** retries
                print(f"  Transient HTTP {err.resp.status}; retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise
        except ConnectionError:
            if retries < 5:
                retries += 1
                wait = 2 ** retries
                print(f"  Connection error; retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise

    return response["id"]


def create_uploaded_marker(drive, topic_folder_id: str, youtube_id: str) -> None:
    """Create uploaded.txt in <Topic_Name>/ so this topic is never processed again."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tmp:
        tmp.write(f"https://youtu.be/{youtube_id}\n")
        tmp_path = tmp.name
    try:
        drive.files().create(
            body={"name": UPLOADED_FILENAME, "parents": [topic_folder_id]},
            media_body=MediaFileUpload(tmp_path, mimetype="text/plain"),
            fields="id",
            supportsAllDrives=True,
        ).execute()
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def main() -> None:
    output_ids = [
        fid.strip()
        for fid in os.environ.get("OUTPUT_FOLDER_IDS", DEFAULT_OUTPUT_FOLDER_IDS).split(",")
        if fid.strip()
    ]
    privacy = os.environ.get("YOUTUBE_PRIVACY", "private").strip().lower()
    max_uploads = int(os.environ.get("MAX_UPLOADS_PER_RUN", "2"))
    save_merged = os.environ.get("SAVE_MERGED_TO_DRIVE", "true").strip().lower() == "true"
    inactivity_wait_hours = float(os.environ.get("INACTIVITY_WAIT_HOURS", "2"))
    schedule_slots_raw = os.environ.get("AUTO_SCHEDULE_SLOTS_IST", "05:00,15:00").strip()
    schedule_slots = [s.strip() for s in schedule_slots_raw.split(",") if s.strip()]

    creds = get_credentials()
    drive = build("drive", "v3", credentials=creds)
    youtube = build("youtube", "v3", credentials=creds)

    uploaded_count = 0
    for output_id in output_ids:
        if uploaded_count >= max_uploads:
            break
        topics = sorted(
            list_children(drive, output_id, mime_type=FOLDER_MIME),
            key=lambda f: natural_sort_key(f["name"]),
        )
        for topic in topics:
            if uploaded_count >= max_uploads:
                break

            topic_name = topic["name"]
            topic_items = list_children(drive, topic["id"])

            # Rule #1: Never re-process any folder with uploaded.txt
            if find_file_by_name(topic_items, UPLOADED_FILENAME):
                print(f"[SKIP] {topic_name}: uploaded.txt already exists.")
                continue

            clips_folder = find_subfolder(drive, topic["id"], "clips")
            if not clips_folder:
                print(f"[SKIP] {topic_name}: no clips/ folder (legacy or incomplete).")
                continue

            clip_items = list_children(drive, clips_folder["id"])
            clips = sorted(
                [
                    f for f in clip_items
                    if f["mimeType"] != FOLDER_MIME
                    and (f["mimeType"].startswith("video/") or f["name"].lower().endswith(VIDEO_EXTENSIONS))
                ],
                key=lambda f: natural_sort_key(f["name"]),
            )
            if not clips:
                print(f"[WAIT] {topic_name}: clips/ folder is empty.")
                continue

            audio_folder = find_subfolder(drive, topic["id"], "audio")
            audio_items = list_children(drive, audio_folder["id"]) if audio_folder else []
            audios = sorted(
                [
                    f for f in audio_items
                    if f["mimeType"] != FOLDER_MIME
                    and (f["mimeType"].startswith("audio/") or f["name"].lower().endswith(AUDIO_EXTENSIONS))
                ],
                key=lambda f: natural_sort_key(f["name"]),
            )

            if not check_topic_ready(
                topic_name,
                topic_items,
                clip_items,
                audio_items,
                inactivity_wait_hours,
            ):
                continue

            title, description, thumb_file = get_metadata_and_thumbnail(drive, topic_name, topic_items)
            print(f"[PROCESS] {topic_name} -> '{title}' (privacy={privacy})")

            try:
                with tempfile.TemporaryDirectory() as tmpdir:
                    local_video = os.path.join(tmpdir, f"{topic_name}.mp4")
                    merge_clips_and_audio(drive, clips, audios, tmpdir, local_video)

                    if save_merged:
                        save_video_to_drive(drive, topic["id"], local_video, f"{topic_name}.mp4")

                    publish_at = None
                    if schedule_slots:
                        slot = schedule_slots[min(uploaded_count, len(schedule_slots) - 1)]
                        publish_at = get_next_day_publish_at_utc(slot)
                        print(f"  Scheduled publish time: {slot} IST tomorrow ({publish_at})")

                    youtube_id = upload_to_youtube(youtube, local_video, title, description, privacy, publish_at=publish_at)
                    print(f"  Uploaded YouTube video: https://youtu.be/{youtube_id}")

                    if thumb_file:
                        thumb_ext = os.path.splitext(thumb_file["name"])[1] or ".png"
                        local_thumb = os.path.join(tmpdir, f"thumb{thumb_ext}")
                        opt_thumb = os.path.join(tmpdir, "thumb_opt.jpg")
                        download_drive_file(drive, thumb_file["id"], local_thumb)
                        final_thumb = prepare_thumbnail(local_thumb, opt_thumb)
                        try:
                            youtube.thumbnails().set(
                                videoId=youtube_id,
                                media_body=MediaFileUpload(final_thumb),
                            ).execute()
                            print("  Thumbnail set successfully.")
                        except HttpError as err:
                            print(f"  Warning: could not set thumbnail ({err.resp.status}).")

                create_uploaded_marker(drive, topic["id"], youtube_id)
                uploaded_count += 1
            except Exception as err:
                print(f"[ERROR] {topic_name}: {err}")

    print(f"Done. Uploaded {uploaded_count} video(s) in this run.")


if __name__ == "__main__":
    main()
