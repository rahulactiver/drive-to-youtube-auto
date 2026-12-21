# Docker + GitHub Actions Dual-Drive Render Pipeline Setup

## Required GitHub Repository Secrets
Add these under **Settings → Secrets and variables → Actions → Secrets**:

| Secret Name | Purpose |
| :--- | :--- |
| `ACCOUNT1_OUTPUT_FOLDER_ID` | Google Drive folder ID for Account 1 (`fintrik97@gmail.com` → `Manim video/Output/`) |
| `ACCOUNT1_DRIVE_CREDENTIALS` | OAuth2 JSON (`client_id`, `client_secret`, `refresh_token`) **or** Service Account JSON with Drive access to Account 1 |
| `ACCOUNT2_OUTPUT_FOLDER_ID` | Google Drive folder ID for Account 2 (`rahulactiver@gmail.com` → `Manim video/04_Output/`) |
| `ACCOUNT2_DRIVE_CREDENTIALS` | OAuth2 JSON (`client_id`, `client_secret`, `refresh_token`) **or** Service Account JSON with Drive access to Account 2 |
| `YOUTUBE_CLIENT_ID` | *(Optional if `GOOGLE_CLIENT_ID` is already set)* YouTube OAuth client ID |
| `YOUTUBE_CLIENT_SECRET` | *(Optional if `GOOGLE_CLIENT_SECRET` is already set)* YouTube OAuth client secret |
| `YOUTUBE_REFRESH_TOKEN` | *(Optional if `GOOGLE_REFRESH_TOKEN` is already set)* YouTube OAuth refresh token |

## Optional Repository Variables
| Variable Name | Default | Description |
| :--- | :--- | :--- |
| `SAVE_VIDEO_TO_DRIVE` | `true` | Save rendered `video.mp4` into `<Topic_Name>/final_video/` on Drive |

## Schedule & Publishing Mapping (IST = UTC + 5:30)
| Trigger | Cron (UTC) | IST Run Time | YouTube `publishAt` (Private until then) |
| :--- | :--- | :--- | :--- |
| Morning slot (`morning_10am`) | `30 4 * * *` | **10:00 AM IST** | **Next Day, 05:00 AM IST** |
| Evening slot (`evening_8pm`) | `30 14 * * *` | **08:00 PM IST** | **Next Day, 03:00 PM IST** |

Each run renders & uploads **at most 1 video** with a `concurrency:` lock (`drive-render-upload`).

## Locked Docker Stack
- `python:3.11-slim` (Python only — no Node.js, Java, Remotion, LaTeX, or `faster-whisper`)
- `ffmpeg` + `ffprobe`
- `libcairo2-dev`, `pkg-config`, `libpango-1.0-0`, `libpangocairo-1.0-0`, `libgdk-pixbuf-2.0-0`, `libffi-dev`
- **Noto Sans** & **Noto Sans Devanagari** (verified during build with `fc-list :lang=hi`)
- Exact Python pins: `pycairo==1.20.1`, `Pillow==11.1.0`, `numpy==2.1.3`, `weasyprint==70.0`, `manim==0.22.1`
