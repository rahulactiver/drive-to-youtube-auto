# Google Drive -> FFmpeg -> YouTube Auto Uploader (GitHub Actions)

Matches the locked Output structure for both Drive accounts:
- `15Rh0fhmwa7R2ul4qksjLauIE-lbWWild` (`rahulactiver@gmail.com` -> `Manim video/04_Output`)
- `1tXKkjf7ieKfnNhwOP-hUPMObKhvFtSCj` (`fintrik97@gmail.com` -> `Manim video/Output`, shared as Editor)

## Rules
- **No duplicates:** Skips any `<Topic_Name>/` containing `uploaded.txt`.
- **Ready gate:** Starts immediately if `READY.txt` exists **OR** if `clips/` + `audio/` have had no changes for **2 hours**.
- **Clips + Audio merge:** Merges `clips/01.mp4, 02.mp4, ...` + 1 or 2+ audio parts in `audio/` (`.m4a`/`.mp3`/`.wav`) using FFmpeg.
- **Metadata:** Reads `metadata.txt` (`Title:` / `Description:`) and `thumbnail.png`/`.jpg` directly inside `<Topic_Name>/`.
- **Marker:** Saves `final_video/<Topic_Name>.mp4` to Drive (optional) and creates `uploaded.txt`.

## GitHub Setup
1. Push `upload.py`, `requirements.txt`, `.gitignore`, `README.md`, and `.github/workflows/auto_upload.yml` to a **Private** GitHub repo.
2. Add **Repository Secrets** (`Settings -> Secrets and variables -> Actions`):
   - `GOOGLE_CLIENT_ID`
   - `GOOGLE_CLIENT_SECRET`
   - `GOOGLE_REFRESH_TOKEN`
3. Optional **Repository Variables**:
   - `YOUTUBE_PRIVACY`: `private` (default), `unlisted`, or `public`
   - `MAX_UPLOADS_PER_RUN`: `2` (default)
   - `INACTIVITY_WAIT_HOURS`: `2` (default)
   - `SAVE_MERGED_TO_DRIVE`: `true` (default)
