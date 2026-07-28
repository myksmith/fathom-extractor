#!/usr/bin/env python3
"""
Fathom Extractor - Downloads meetings, transcripts, summaries, and recordings
from the Fathom.ai API.

Usage:
    python fathom_extractor.py [--output-dir OUTPUT_DIR] [--skip-recordings]
                                [--created-after YYYY-MM-DD] [--created-before YYYY-MM-DD]

Requirements:
    FATHOM_API_KEY environment variable must be set.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from tqdm import tqdm

BASE_URL = "https://api.fathom.ai/external/v1"

# Rate limit: 30 req/min for heavy endpoints (meetings with transcript/summary, recordings)
# We'll be conservative and stay well under
HEAVY_REQUEST_DELAY = 2.5   # seconds between heavy requests (24/min)
LIGHT_REQUEST_DELAY = 1.0   # seconds between light requests


def get_api_key() -> str:
    key = os.environ.get("FATHOM_API_KEY", "")
    if not key:
        print("ERROR: FATHOM_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)
    return key


def make_headers(api_key: str) -> dict:
    return {
        "X-Api-Key": api_key,
        "Accept": "application/json",
    }


def handle_rate_limit(response: requests.Response) -> None:
    """If we hit a 429, wait until the rate limit window resets."""
    if response.status_code == 429:
        reset = response.headers.get("RateLimit-Reset", "60")
        wait = max(int(reset), 5) + 1
        print(f"\n  Rate limited. Waiting {wait}s before retrying...")
        time.sleep(wait)


def api_get(url: str, headers: dict, params: dict = None, delay: float = LIGHT_REQUEST_DELAY, retries: int = 3) -> dict:
    """Make a GET request with automatic rate-limit retry."""
    for attempt in range(retries):
        response = requests.get(url, headers=headers, params=params, timeout=30)
        if response.status_code == 200:
            time.sleep(delay)
            return response.json()
        elif response.status_code == 429:
            handle_rate_limit(response)
            continue
        else:
            response.raise_for_status()
    raise RuntimeError(f"Failed after {retries} attempts: {url}")



def _date_params(created_after: str, created_before: str) -> dict:
    p = {}
    if created_after:
        p["created_after"] = created_after
    if created_before:
        p["created_before"] = created_before
    return p


def count_meetings(headers: dict, created_after: str = None, created_before: str = None) -> int:
    """Fast lightweight pass to count total meetings (no transcript/summary included)."""
    total = 0
    cursor = None
    base_params = _date_params(created_after, created_before)
    print("Counting meetings...", end="", flush=True)
    while True:
        params = {**base_params}
        if cursor:
            params["cursor"] = cursor
        data = api_get(f"{BASE_URL}/meetings", headers, params, delay=LIGHT_REQUEST_DELAY)
        total += len(data.get("items", []))
        cursor = data.get("next_cursor")
        print(f"\r Counting meetings... {total}", end="", flush=True)
        if not cursor:
            break
    print()
    return total


def fetch_all_meetings(headers: dict, total: int = 0,
                       created_after: str = None, created_before: str = None) -> list[dict]:
    """Paginate through all meetings, fetching transcript + summary inline."""
    meetings = []
    cursor = None
    base_params = _date_params(created_after, created_before)

    with tqdm(total=total or None, desc="Fetching meetings", unit="meeting") as bar:
        while True:
            params = {
                **base_params,
                "include_summary": "true",
                "include_transcript": "true",
                "include_action_items": "true",
            }
            if cursor:
                params["cursor"] = cursor

            data = api_get(f"{BASE_URL}/meetings", headers, params, delay=HEAVY_REQUEST_DELAY)
            items = data.get("items", [])
            meetings.extend(items)
            bar.update(len(items))
            cursor = data.get("next_cursor")
            if not cursor:
                break

    return meetings


def safe_filename(name: str, max_length: int = 80) -> str:
    """Sanitize a string for use as a filename."""
    safe = "".join(c if c.isalnum() or c in " -_.()" else "_" for c in name)
    safe = safe.strip().rstrip(".")
    return safe[:max_length] if safe else "untitled"


def meeting_dir_name(meeting: dict) -> str:
    """Build a directory name: YYYY-MM-DD_title."""
    created = meeting.get("created_at", "")
    date_str = created[:10] if created else "0000-00-00"
    title = meeting.get("title") or meeting.get("meeting_title") or "untitled"
    return f"{date_str}_{safe_filename(title)}"


def save_meeting(meeting: dict, output_dir: Path) -> None:
    """Save all artifacts for a single meeting."""
    dir_name = meeting_dir_name(meeting)
    meeting_path = output_dir / dir_name
    meeting_path.mkdir(parents=True, exist_ok=True)

    recording_id = meeting.get("recording_id")

    # --- metadata.json ---
    meta = {k: v for k, v in meeting.items() if k not in ("transcript", "default_summary", "action_items", "highlights")}
    (meeting_path / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # --- transcript.json + transcript.txt ---
    transcript = meeting.get("transcript") or []
    if transcript:
        (meeting_path / "transcript.json").write_text(json.dumps(transcript, indent=2), encoding="utf-8")
        lines = []
        for item in transcript:
            speaker = item.get("speaker", {})
            name = speaker.get("display_name", "Unknown")
            ts = item.get("timestamp", "")
            text = item.get("text", "")
            lines.append(f"[{ts}] {name}: {text}")
        (meeting_path / "transcript.txt").write_text("\n".join(lines), encoding="utf-8")

    # --- summary.json + summary.md ---
    summary = meeting.get("default_summary")
    if summary:
        (meeting_path / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        # summary may be a string or a structured object
        if isinstance(summary, str):
            (meeting_path / "summary.md").write_text(summary, encoding="utf-8")
        elif isinstance(summary, dict):
            parts = []
            for key, val in summary.items():
                parts.append(f"## {key.replace('_', ' ').title()}")
                if isinstance(val, list):
                    for item in val:
                        parts.append(f"- {item}")
                else:
                    parts.append(str(val))
                parts.append("")
            (meeting_path / "summary.md").write_text("\n".join(parts), encoding="utf-8")

    # --- action_items.json ---
    action_items = meeting.get("action_items") or []
    if action_items:
        (meeting_path / "action_items.json").write_text(json.dumps(action_items, indent=2), encoding="utf-8")

    # Note: Fathom does not expose a direct video download URL via its API.
    # The `url` field is an authenticated web player link, not a downloadable file.
    # Access recordings via share_url.txt in each meeting folder.

    # Write a share_url file for easy access
    share_url = meeting.get("share_url") or meeting.get("url", "")
    if share_url:
        (meeting_path / "share_url.txt").write_text(share_url, encoding="utf-8")


def fetch_recording_data(recording_id: int, headers: dict) -> tuple[dict | None, list | None]:
    """Fetch summary and transcript separately for a recording (fallback)."""
    summary = None
    transcript = None

    try:
        data = api_get(f"{BASE_URL}/recordings/{recording_id}/summary", headers, delay=HEAVY_REQUEST_DELAY)
        summary = data.get("summary")
    except Exception as e:
        print(f"    Warning: Could not fetch summary for recording {recording_id}: {e}")

    try:
        data = api_get(f"{BASE_URL}/recordings/{recording_id}/transcript", headers, delay=HEAVY_REQUEST_DELAY)
        transcript = data.get("transcript")
    except Exception as e:
        print(f"    Warning: Could not fetch transcript for recording {recording_id}: {e}")

    return summary, transcript


def main():
    parser = argparse.ArgumentParser(description="Extract all Fathom recordings, transcripts, and summaries.")
    parser.add_argument("--output-dir", default="fathom_output", help="Directory to save extracted data (default: fathom_output)")
    parser.add_argument("--created-after", metavar="YYYY-MM-DD", help="Only fetch meetings created after this date")
    parser.add_argument("--created-before", metavar="YYYY-MM-DD", help="Only fetch meetings created before this date")
    parser.add_argument("--fallback-api", action="store_true", help="Fetch transcript/summary per-recording as a fallback (slower)")
    args = parser.parse_args()

    api_key = get_api_key()
    headers = make_headers(api_key)

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"Output directory: {output_dir.resolve()}")

    # Convert date strings to ISO 8601 if provided
    created_after = f"{args.created_after}T00:00:00Z" if args.created_after else None
    created_before = f"{args.created_before}T23:59:59Z" if args.created_before else None

    total = count_meetings(headers, created_after=created_after, created_before=created_before)
    pages = -(-total // 10)  # ceiling division
    eta_mins = round(pages * HEAVY_REQUEST_DELAY / 60, 1)
    print(f"Found {total} meetings ({pages} pages) — estimated fetch time: ~{eta_mins} min\n")

    meetings = fetch_all_meetings(headers, total=total, created_after=created_after, created_before=created_before)
    print(f"Total meetings fetched: {len(meetings)}")

    if not meetings:
        print("No meetings found.")
        return

    print(f"\nSaving meetings to {output_dir}/...")
    for i, meeting in enumerate(tqdm(meetings, desc="Processing meetings", unit="meeting")):
        recording_id = meeting.get("recording_id")

        # If transcript/summary are missing and fallback is requested, fetch them individually
        if args.fallback_api and recording_id:
            if not meeting.get("transcript") or not meeting.get("default_summary"):
                summary, transcript = fetch_recording_data(recording_id, headers)
                if summary and not meeting.get("default_summary"):
                    meeting["default_summary"] = summary
                if transcript and not meeting.get("transcript"):
                    meeting["transcript"] = transcript

        save_meeting(meeting, output_dir)

    # Write an index file
    index = []
    for m in meetings:
        index.append({
            "recording_id": m.get("recording_id"),
            "title": m.get("title") or m.get("meeting_title"),
            "created_at": m.get("created_at"),
            "share_url": m.get("share_url"),
            "dir": meeting_dir_name(m),
            "has_transcript": bool(m.get("transcript")),
            "has_summary": bool(m.get("default_summary")),
        })
    (output_dir / "index.json").write_text(json.dumps(index, indent=2), encoding="utf-8")

    print(f"\nDone! Extracted {len(meetings)} meetings to '{output_dir}/'")
    print(f"  Index saved to: {output_dir}/index.json")

    # Summary stats
    with_transcript = sum(1 for m in meetings if m.get("transcript"))
    with_summary    = sum(1 for m in meetings if m.get("default_summary"))

    MAX_MEETING_MIN = 480  # cap at 8 hours — longer values are bad Fathom data
    durations_min = []
    outliers = []
    for m in meetings:
        start = m.get("recording_start_time")
        end   = m.get("recording_end_time")
        if start and end:
            delta = datetime.fromisoformat(end.replace("Z", "+00:00")) - \
                    datetime.fromisoformat(start.replace("Z", "+00:00"))
            mins = delta.total_seconds() / 60
            if mins <= MAX_MEETING_MIN:
                durations_min.append(mins)
            else:
                outliers.append({"title": m.get("title"), "minutes": round(mins)})

    total_hours  = sum(durations_min) / 60
    avg_min      = sum(durations_min) / len(durations_min) if durations_min else 0
    est_gb       = sum(durations_min) * (340 / 38) / 1024  # 340 MB per 38-min baseline

    stats = {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "total_meetings": len(meetings),
        "meetings_with_transcript": with_transcript,
        "meetings_with_summary": with_summary,
        "meetings_with_timing": len(durations_min) + len(outliers),
        "total_recording_hours": round(total_hours, 1),
        "average_meeting_minutes": round(avg_min, 1),
        "estimated_video_size_gb": round(est_gb, 1),
        "skipped_outliers": outliers,
    }
    (output_dir / "stats.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")

    print(f"  Meetings with transcript: {with_transcript}/{len(meetings)}")
    print(f"  Meetings with summary:    {with_summary}/{len(meetings)}")
    print(f"  Total recording time:     {total_hours:.0f} hours")
    print(f"  Average meeting length:   {avg_min:.0f} min")
    print(f"  Estimated video size:     ~{est_gb:.0f} GB")
    print(f"  Stats saved to: {output_dir}/stats.json")


if __name__ == "__main__":
    main()
