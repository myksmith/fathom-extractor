#!/usr/bin/env python3
"""
Fathom Video Downloader
Downloads recording MP4s via browser automation (Playwright).

One-time setup:
    pip install playwright && playwright install chromium

First run — log in and save session:
    python fathom_video_downloader.py --login

Subsequent runs (headless):
    python fathom_video_downloader.py

Debug a specific meeting visibly:
    python fathom_video_downloader.py --headed --recording-id 159356034
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

import requests
from playwright.async_api import async_playwright, TimeoutError as PWTimeout
from tqdm import tqdm

FATHOM_BASE   = "https://fathom.video"
SESSION_FILE  = Path("session/state.json")
BETWEEN_DELAY = 4   # seconds between meetings


# ─── Download helper ──────────────────────────────────────────────────────────

def stream_download(url: str, dest: Path, title: str) -> bool:
    """Stream a URL to dest with a tqdm progress bar. Returns True on success."""
    tmp = dest.with_suffix(".part")
    try:
        resp = requests.get(url, stream=True, timeout=60)
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        with open(tmp, "wb") as f, tqdm(
            total=total, unit="B", unit_scale=True,
            desc=title[:45], leave=True,
        ) as bar:
            for chunk in resp.iter_content(chunk_size=65_536):
                f.write(chunk)
                bar.update(len(chunk))
        tmp.rename(dest)
        return True
    except Exception as e:
        print(f"  Direct download failed: {e}")
        if tmp.exists():
            tmp.unlink()
        return False


# ─── Login ────────────────────────────────────────────────────────────────────

async def do_login(pw) -> None:
    browser = await pw.chromium.launch(headless=False)
    ctx     = await browser.new_context()
    page    = await ctx.new_page()
    await page.goto(f"{FATHOM_BASE}/login")
    print("\nLog in to Fathom in the browser window that just opened.")
    print("Navigate to your dashboard, then press Enter here to save the session.")
    input("  > ")
    SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    await ctx.storage_state(path=str(SESSION_FILE))
    print(f"Session saved → {SESSION_FILE}")
    await browser.close()


# ─── Per-meeting download ─────────────────────────────────────────────────────

async def download_recording(page, meeting_url: str, dest: Path, title: str) -> str:
    """
    Navigate to a meeting page, trigger the download, capture the URL.
    Returns: "ok" | "skipped" | "failed" | "auth"
    """
    if dest.exists() and dest.stat().st_size > 100_000:
        print(f"  Skipping — already downloaded ({dest.stat().st_size // 1_048_576} MB)")
        return "skipped"

    print(f"  Navigating to {meeting_url}")
    try:
        await page.goto(
            meeting_url,
            wait_until="domcontentloaded",
            timeout=30_000,
        )
    except PWTimeout:
        print("  Page load timed out.")
        return "failed"

    await page.wait_for_timeout(1_500)

    # Session check
    if any(s in page.url for s in ["/login", "/sign_in", "/auth", "/users/sign"]):
        print("  Session expired.")
        return "auth"

    # ── Step 1: open the three-dot / overflow menu ────────────────────────────
    # Fathom renders a vertical-ellipsis SVG button with no aria-label.
    # Match on the SVG path geometry (three circles), then fall back to the
    # known CSS class and other generic strategies.
    menu_opened = False
    for sel in [
        'button:has(path[d*="1.5 1.5 0 1 1-3 0"])',  # three-dots SVG path
        'button.css-19urstm',                          # known class (may change)
        'button:has(ui-icon)',                          # Fathom custom element
        '[aria-label*="more" i]',
        '[aria-label*="option" i]',
        '[data-testid*="more"]',
    ]:
        try:
            btn = page.locator(sel).first
            await btn.wait_for(state="visible", timeout=2_000)
            await btn.hover()
            menu_opened = True
            break
        except Exception:
            continue

    if not menu_opened:
        # Last-resort: screenshot for the user to inspect
        shot = dest.parent / "debug_no_menu.png"
        await page.screenshot(path=str(shot))
        print(f"  Could not find the three-dot menu (screenshot saved: {shot}).")
        print("  Downloads may be disabled by your Fathom admin, or the UI changed.")
        return "failed"

    await page.wait_for_timeout(800)

    # ── Step 2: click the download item ──────────────────────────────────────
    download_item = None
    for text in ["Download Video", "Download Recording", "Download"]:
        for strategy in [
            lambda t: page.get_by_role("menuitem", name=t, exact=False),
            lambda t: page.get_by_role("option",   name=t, exact=False),
            lambda t: page.get_by_text(t, exact=False),
        ]:
            try:
                loc = strategy(text)
                if await loc.count() > 0:
                    await loc.first.wait_for(state="visible", timeout=1_500)
                    download_item = loc.first
                    break
            except Exception:
                continue
        if download_item:
            break

    if download_item is None:
        shot = dest.parent / "debug_no_download.png"
        await page.screenshot(path=str(shot))
        print(f"  No 'Download' option found (screenshot: {shot}).")
        print("  Downloads may be disabled by your Fathom admin.")
        return "failed"

    # ── Step 3: intercept the download ───────────────────────────────────────
    try:
        async with page.expect_download(timeout=300_000) as dl_info:  # 5 min — Fathom can take a while to prepare
            await download_item.click()
        dl = await dl_info.value
    except PWTimeout:
        print("  Download did not start within 30 s.")
        return "failed"

    video_url = dl.url
    print(f"  URL: {video_url[:80]}…")

    # ── Step 4: stream-download directly (presigned S3 URLs are self-auth) ───
    dest.parent.mkdir(parents=True, exist_ok=True)
    success = stream_download(video_url, dest, title)

    if not success:
        # Fallback: use what Playwright already buffered
        print("  Falling back to browser-managed download…")
        tmp = dest.with_suffix(".part")
        await dl.save_as(str(tmp))
        if tmp.exists() and tmp.stat().st_size > 0:
            tmp.rename(dest)
            success = True
        else:
            print("  Browser download also failed.")

    return "ok" if success else "failed"


# ─── Main ─────────────────────────────────────────────────────────────────────

async def run(args) -> None:
    output_dir = Path(args.output_dir)
    index_path = output_dir / "index.json"

    if not index_path.exists():
        print(f"ERROR: {index_path} not found. Run fathom_extractor.py first.")
        sys.exit(1)

    all_meetings = json.loads(index_path.read_text())
    meetings = [m for m in all_meetings if m.get("recording_id") and m.get("dir")]

    # Date filters
    if args.created_after:
        meetings = [m for m in meetings if m.get("created_at", "") >= args.created_after]
    if args.created_before:
        meetings = [m for m in meetings if m.get("created_at", "") <= args.created_before + "T23:59:59Z"]

    # Optional filter by recording ID
    if args.recording_id:
        meetings = [m for m in meetings if m["recording_id"] == args.recording_id]
        if not meetings:
            print(f"No meeting found with recording_id={args.recording_id}")
            sys.exit(1)

    print(f"Meetings to process: {len(meetings)}")

    async with async_playwright() as pw:
        if not SESSION_FILE.exists():
            print(f"No session file at {SESSION_FILE}. Running --login flow.")
            await do_login(pw)

        browser = await pw.chromium.launch(headless=not args.headed)
        ctx     = await browser.new_context(storage_state=str(SESSION_FILE))
        page    = await ctx.new_page()

        counts = {"ok": 0, "skipped": 0, "failed": 0}
        failed_titles = []

        for i, meeting in enumerate(meetings, 1):
            title       = meeting.get("title") or meeting["dir"]
            meeting_dir = output_dir / meeting["dir"]
            dest        = meeting_dir / "recording.mp4"

            # Use share_url — the Fathom viewer page that has the Download button
            meeting_url = meeting.get("share_url")
            if not meeting_url:
                meta_path = meeting_dir / "metadata.json"
                if meta_path.exists():
                    meeting_url = json.loads(meta_path.read_text()).get("share_url")
            if not meeting_url:
                print(f"\n[{i}/{len(meetings)}] {title} — no share_url found, skipping")
                counts["failed"] += 1
                failed_titles.append(title)
                continue

            print(f"\n[{i}/{len(meetings)}] {title}")

            result = await download_recording(page, meeting_url, dest, title)

            if result == "auth":
                print("\nSession expired mid-run. Re-run with --login, then retry.")
                await browser.close()
                sys.exit(1)

            counts[result if result in counts else "failed"] += 1
            if result == "failed":
                failed_titles.append(title)

            if i < len(meetings):
                await asyncio.sleep(BETWEEN_DELAY)

        await browser.close()

    print(f"\n{'─' * 48}")
    print(f"Downloaded: {counts['ok']}  Skipped: {counts['skipped']}  Failed: {counts['failed']}")
    if failed_titles:
        print("Failed:")
        for t in failed_titles:
            print(f"  • {t}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download Fathom recording videos via browser automation.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--login",        action="store_true",
                        help="Open browser to log in and save session, then exit")
    parser.add_argument("--headed",       action="store_true",
                        help="Show browser window (useful for debugging)")
    parser.add_argument("--output-dir",   default="fathom_output",
                        help="Directory containing index.json (default: fathom_output)")
    parser.add_argument("--recording-id",   type=int, metavar="ID",
                        help="Download only this recording ID (for testing)")
    parser.add_argument("--created-after",  metavar="YYYY-MM-DD",
                        help="Only download meetings created after this date")
    parser.add_argument("--created-before", metavar="YYYY-MM-DD",
                        help="Only download meetings created before this date")
    args = parser.parse_args()

    async def _login():
        async with async_playwright() as pw:
            await do_login(pw)

    if args.login:
        asyncio.run(_login())
        return

    asyncio.run(run(args))


if __name__ == "__main__":
    main()
