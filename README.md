# Fathom Extractor

Tools for downloading and browsing your organisation's [Fathom](https://fathom.video) meeting recordings, transcripts, and summaries.

## Contents

| File | Purpose |
|------|---------|
| `fathom_extractor.py` | Pulls all meeting metadata, transcripts, summaries, and action items from the Fathom API |
| `fathom_video_downloader.py` | Downloads the video files via browser automation |
| `viewer.html` | Single-file browser app for reading the extracted data |

---

## Setup

**Prerequisites:** Python 3.11+

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium   # for video downloader only
```

**API key:** Add your Fathom API key (from [fathom.video](https://fathom.video) → Settings → API Access) to your environment:

```bash
export FATHOM_API_KEY=your_key_here
```

---

## 1. Extract meetings

Fetches all meetings visible to your API key — your recordings plus any shared with your team.

```bash
python fathom_extractor.py
```

**Options:**

```bash
--output-dir DIR          Output directory (default: fathom_output/)
--created-after YYYY-MM-DD   Only fetch meetings after this date
--created-before YYYY-MM-DD  Only fetch meetings before this date
--fallback-api            Fetch transcript/summary per-recording if missing from /meetings
```

**Example:**

```bash
python fathom_extractor.py --created-after 2026-01-01 --output-dir fathom_output
```

The script does a fast count pass first so you know how many meetings to expect and how long the full fetch will take before it begins.

**Output structure:**

```
fathom_output/
  index.json                        ← index of all meetings
  2026-06-30_Meeting_Title/
    metadata.json                   ← all meeting fields from the API
    transcript.json                 ← structured [timestamp, speaker, text]
    transcript.txt                  ← human-readable plain text transcript
    summary.json                    ← raw summary from API
    summary.md                      ← formatted markdown summary
    action_items.json               ← action items with assignees
    share_url.txt                   ← link to the Fathom viewer
```

---

## 2. Download videos

Videos are not available via the API — this script uses browser automation (Playwright) to click the download button on each meeting page.

**First run — authenticate:**

```bash
python fathom_video_downloader.py --login
```

A Chrome window opens. Log in to Fathom (Google OAuth or email), navigate to your dashboard, then press Enter in the terminal. Your session is saved to `session/state.json` and reused on future runs.

**Download all videos:**

```bash
python fathom_video_downloader.py
```

**Options:**

```bash
--login                   Authenticate and save session, then exit
--headed                  Show the browser window (useful for debugging)
--output-dir DIR          Directory containing index.json (default: fathom_output/)
--created-after YYYY-MM-DD   Only download meetings after this date
--created-before YYYY-MM-DD  Only download meetings before this date
--recording-id ID         Download a single meeting by recording ID (for testing)
```

**Example — download just this year in batches:**

```bash
python fathom_video_downloader.py --created-after 2026-01-01 --created-before 2026-03-31
python fathom_video_downloader.py --created-after 2026-04-01 --created-before 2026-06-30
```

**Notes:**
- Already-downloaded videos are skipped automatically on re-run
- Videos are written as `recording.mp4` inside each meeting's folder
- Expect ~500 MB – 2 GB per meeting depending on length; check disk space with `df -h .` before a large batch
- If the browser can't find the download button, a debug screenshot is saved in the meeting folder

---

## 3. Browse with the viewer

Open `viewer.html` directly in Chrome or Edge (requires the [File System Access API](https://caniuse.com/native-filesystem-api) — Chromium-based browsers only).

1. Open `viewer.html` in Chrome or Edge
2. Click **Open fathom_output Folder** and select your output directory
3. Browse meetings in the sidebar; click any meeting to view its summary, transcript, action items, and metadata

The viewer reads files directly from disk — no server required.

---

## Rate limits

The Fathom API enforces:
- **60 requests/min** globally
- **30 requests/min** for heavy endpoints (meetings with transcript/summary included)

The extractor respects these automatically with built-in delays.
