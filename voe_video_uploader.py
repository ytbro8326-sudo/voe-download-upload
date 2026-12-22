#!/usr/bin/env python3
"""
VOE.SX Batch & GitHub Actions Uploader v5
==========================================
Input file format (remote_video_links_to_be_uploaded.txt):

    https://example.com/video.mp4 # My Custom Title
    https://example.com/ep2.mkv   # Episode 2 Name
    https://example.com/ep3.mkv   # (no hash = filename used as title)

Features:
  - Remote upload (batch from file or single URL via --remote)
  - Direct upload (local file via --direct)
  - Clone upload (VOE file code or URL via --clone)
  - Custom title from # comment or --title, with auto-rename on VOE
  - Auto-retry on failed uploads (configurable attempts)
  - Skips already-completed URLs across runs (tracks in done_urls.txt)
  - Results table written to upload_results.txt
  - Live VOE Cloud File Manager HTML dashboard saved to index.html
  - Remote GitHub JSON database sync (reads token from REMOTE_GITHUB_TOKEN env/secret)
  - Duplicate file cleanup, single/multi delete, and delete-all via CLI
  - Full log to voe_upload.log
"""

from __future__ import annotations

import argparse
import base64
import configparser
import html as html_mod
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

try:
    import requests
except ImportError:
    sys.exit("❌  'requests' not installed. Run: pip install requests")

# ──────────────────────────────────────────────────────────────────────────────
# Paths
# ──────────────────────────────────────────────────────────────────────────────

BASE_DIR     = Path(__file__).parent
INPUT_FILE   = BASE_DIR / "remote_video_links_to_be_uploaded.txt"
CONFIG_FILE  = BASE_DIR / "config.ini"
LOG_FILE     = BASE_DIR / "voe_upload.log"
RESULTS_FILE = BASE_DIR / "upload_results.txt"
DONE_FILE    = BASE_DIR / "done_urls.txt"
HTML_FILE    = BASE_DIR / "index.html"
TRACKER_FILE = BASE_DIR / "track_remote_json_database.txt"

# ──────────────────────────────────────────────────────────────────────────────
# Logging
# ──────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("voe")

# ──────────────────────────────────────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────────────────────────────────────

HARDCODED_API_KEY = "K5npPDVzWDk6TVmDXmPnnCuOPVYvFBjA05dqDrBzUW3cnVhOFyvXi28aqer7sM3h"
API_BASE          = "https://voe.sx/api"
VOE_FILE_BASE     = "https://voe.sx"

RATE_LIMIT_S  = 0.30
POLL_INTERVAL = 10
MAX_POLLS     = 360
MAX_RETRIES   = 3

STATUS_MAP = {
    0: "Pending",
    1: "Downloading",
    2: "Processing",
    3: "Completed",
    4: "Failed",
    5: "Queued",
}

DEFAULT_CONFIG = {
    "voe": {
        "folder_id":             "0",
        "poll_interval_seconds": str(POLL_INTERVAL),
        "max_polls":             str(MAX_POLLS),
        "max_retries":           str(MAX_RETRIES),
    }
}

# Remote GitHub Database Configuration (set REMOTE_GITHUB_TOKEN in GitHub Secrets)
REMOTE_REPO_OWNER   = os.getenv("REMOTE_REPO_OWNER", "danka1567")
REMOTE_REPO_NAME    = os.getenv("REMOTE_REPO_NAME", "database")
REMOTE_FILE_PATH    = os.getenv("REMOTE_FILE_PATH", "movie_tv_anime_database.json")
REMOTE_BRANCH       = os.getenv("REMOTE_BRANCH", "main")
REMOTE_GITHUB_TOKEN = os.getenv("REMOTE_GITHUB_TOKEN", "")

# ──────────────────────────────────────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────────────────────────────────────

def load_config() -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    cfg.read_dict(DEFAULT_CONFIG)
    if not CONFIG_FILE.exists():
        with CONFIG_FILE.open("w", encoding="utf-8") as f:
            cfg.write(f)
        log.info("Created config.ini with defaults.")
    cfg.read(CONFIG_FILE, encoding="utf-8")
    return cfg


# ──────────────────────────────────────────────────────────────────────────────
# Input file parser
# ──────────────────────────────────────────────────────────────────────────────

def title_from_url(url: str) -> str:
    path = unquote(urlparse(url).path)
    stem = Path(path).stem
    return stem.replace("%20", " ").replace("_", " ").replace(".", " ").strip()


def read_input_file() -> list[dict]:
    if not INPUT_FILE.exists():
        INPUT_FILE.write_text(
            "# VOE Remote Upload — one URL per line\n"
            "# Add a custom title after  #\n"
            "# Example:\n"
            "# https://example.com/video.mp4 # Rurouni Kenshin Episode 01\n",
            encoding="utf-8",
        )
        log.info("Created template: %s — add your URLs and re-run.", INPUT_FILE)
        return []

    seen = set()
    entries = []

    for raw in INPUT_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        if "#" in line:
            url_part, _, title_part = line.partition("#")
            url = url_part.strip()
            title = title_part.strip()
        else:
            url = line.strip()
            title = ""

        if not url:
            continue
        if url in seen:
            log.warning("Duplicate skipped: %s", url)
            continue
        seen.add(url)

        if not title:
            title = title_from_url(url)

        entries.append({"url": url, "title": title})

    return entries


def load_done_urls() -> set[str]:
    if not DONE_FILE.exists():
        return set()
    return set(DONE_FILE.read_text(encoding="utf-8").splitlines())


def mark_done(url: str) -> None:
    with DONE_FILE.open("a", encoding="utf-8") as f:
        f.write(url + "\n")


# ──────────────────────────────────────────────────────────────────────────────
# HTTP helpers
# ──────────────────────────────────────────────────────────────────────────────

_session = requests.Session()
_session.headers.update({"User-Agent": "VOE-Batch-Uploader/5.0"})
_last_req_time: float = 0.0
API_KEY: str = os.getenv("VOE_API_KEY") or HARDCODED_API_KEY


def _throttle() -> None:
    global _last_req_time
    gap = time.time() - _last_req_time
    if gap < RATE_LIMIT_S:
        time.sleep(RATE_LIMIT_S - gap)
    _last_req_time = time.time()


def api_get(endpoint: str, params: Optional[dict] = None) -> dict:
    _throttle()
    query = dict(params or {})
    query.setdefault("key", API_KEY)
    url = f"{API_BASE}/{endpoint.lstrip('/')}"
    resp = _session.get(url, params=query, timeout=30)
    resp.raise_for_status()
    return resp.json()


def api_post(endpoint: str, params: Optional[dict] = None) -> dict:
    _throttle()
    query = dict(params or {})
    query.setdefault("key", API_KEY)
    url = f"{API_BASE}/{endpoint.lstrip('/')}"
    resp = _session.post(url, params=query, timeout=30)
    resp.raise_for_status()
    return resp.json()


# ──────────────────────────────────────────────────────────────────────────────
# Upload logic (Remote, Direct, Clone)
# ──────────────────────────────────────────────────────────────────────────────

def submit_url(video_url: str, folder_id: int) -> Optional[str]:
    try:
        data = api_post("upload/url", {"url": video_url, "folder_id": folder_id})
    except Exception as exc:
        log.error("  Submit error: %s", exc)
        return None

    if not data.get("success"):
        log.error("  API rejected URL: %s", data.get("message"))
        return None

    result = data.get("result") or {}
    qid = str(result.get("queueID", "?"))
    fcode = result.get("file_code", "?")
    log.info("  ↳ queued  queueID=%-10s  file_code=%s", qid, fcode)
    return qid


def poll_until_done(
    queue_id: str,
    poll_interval: int,
    max_polls: int,
) -> tuple[bool, str]:
    file_code = "?"
    for attempt in range(1, max_polls + 1):
        time.sleep(poll_interval)
        try:
            data = api_get("upload/url/list", {"id": queue_id})
        except Exception as exc:
            log.warning("  Poll %d/%d error: %s", attempt, max_polls, exc)
            continue

        entries = (data.get("list") or {}).get("data") or []
        if not entries:
            log.warning("  Poll %d/%d — no entry for queueID=%s", attempt, max_polls, queue_id)
            continue

        entry = entries[0]
        status = entry.get("status", -1)
        pct = entry.get("percent", 0)
        note = entry.get("status_note", "")
        label = STATUS_MAP.get(status, f"status:{status}")
        file_code = entry.get("file_code", file_code)

        log.info("  [%3d/%d] %-12s %3d%%  %s", attempt, max_polls, label, pct, note)

        if status == 3:
            return True, file_code
        if status == 4:
            return False, file_code

    log.error("  ⏰ Timed out after %d polls.", max_polls)
    return False, file_code


def rename_file(file_code: str, title: str) -> bool:
    if not title or file_code in ("?", "", None):
        return False
    try:
        data = api_get("file/rename", {"file_code": file_code, "title": title})
        if data.get("success"):
            log.info('  ✏️  Renamed → "%s"', title)
            return True
        log.warning("  Rename failed: %s", data.get("message"))
        return False
    except Exception as exc:
        log.warning("  Rename error: %s", exc)
        return False


def set_file_folder(file_code: str, folder_id: int) -> bool:
    if not file_code or folder_id <= 0:
        return False
    try:
        data = api_get("file/set_folder", {"file_code": file_code, "fld_id": folder_id})
        return bool(data.get("success"))
    except Exception as exc:
        log.warning("  Move folder error: %s", exc)
        return False


def extract_voe_code(file_code_or_url: str) -> str:
    value = file_code_or_url.strip().rstrip("/")
    match = re.search(r"https?://[^/]+/(?:e/)?([A-Za-z0-9]+)$", value)
    if match:
        return match.group(1)
    return value


def clone_file_on_voe(
    file_code_or_url: str,
    title: Optional[str] = None,
    folder_id: int = 0,
) -> Optional[str]:
    """Clones an existing VOE file code/URL into your account (if cloning is allowed)."""
    code = extract_voe_code(file_code_or_url)
    params = {"file_code": code, "fld_id": folder_id}
    try:
        data = api_get("file/clone", params)
        if not data.get("success"):
            log.error("Clone failed for %s: %s", code, data.get("message"))
            return None
        res = data.get("result") or {}
        new_code = res.get("filecode") or res.get("file_code") or ""
        if not new_code:
            log.error("Clone succeeded but no filecode returned: %s", data)
            return None
        if title:
            rename_file(new_code, title)
        embed_url = res.get("url_embed") or f"https://voe.sx/e/{new_code}"
        log.info("✅  Cloned %s → %s", code, embed_url)
        return embed_url
    except Exception as exc:
        log.error("Clone exception for %s: %s", code, exc)
        return None


def process_entry(
    entry: dict,
    folder_id: int,
    poll_interval: int,
    max_polls: int,
    max_retries: int,
) -> dict:
    video_url = entry["url"]
    title = entry["title"]

    log.info("──────────────────────────────────────────────────────")
    log.info("URL   : %s", video_url)
    log.info("Title : %s", title)

    result = {
        "url":       video_url,
        "title":     title,
        "queue_id":  None,
        "file_code": None,
        "voe_url":   None,
        "success":   False,
        "attempts":  0,
        "note":      "",
        "timestamp": datetime.now().isoformat(timespec="seconds"),
    }

    for attempt in range(1, max_retries + 1):
        result["attempts"] = attempt

        if attempt > 1:
            log.info("  🔄 Retry %d/%d for: %s", attempt, max_retries, video_url)
            time.sleep(5)

        queue_id = submit_url(video_url, folder_id)
        if queue_id is None:
            result["note"] = "Submit failed"
            continue

        result["queue_id"] = queue_id
        ok, fcode = poll_until_done(queue_id, poll_interval, max_polls)
        result["file_code"] = fcode

        if ok:
            result["success"] = True
            result["note"] = "Completed"
            result["voe_url"] = f"{VOE_FILE_BASE}/{fcode}"
            rename_file(fcode, title)
            log.info('✅  Done: "%s"  →  %s', title, result["voe_url"])
            break

        result["note"] = f"Failed (attempt {attempt}/{max_retries})"
        log.warning("❌  Attempt %d/%d failed for: %s", attempt, max_retries, video_url)

    if not result["success"]:
        log.error("💀  All %d attempts exhausted for: %s", max_retries, video_url)

    return result


def upload_local_file(
    file_path: str,
    title: Optional[str] = None,
    folder_id: int = 0,
    max_retries: int = 3,
) -> Optional[str]:
    """Uploads a local video file directly to VOE.sx via its upload server."""
    if not os.path.isfile(file_path):
        log.error("Local file not found: %s", file_path)
        return None

    file_sz = os.path.getsize(file_path)
    title = title or Path(file_path).stem
    size_mb = file_sz / (1024 * 1024)
    log.info("Uploading local file to VOE: %s (Title: %s, Size: %.1f MB)", file_path, title, size_mb)

    max_voe_file_bytes = 2800 * 1024 * 1024
    if file_sz > max_voe_file_bytes:
        log.warning(
            "⚠️  File size (%.2f GB) exceeds VOE host max upload limit (~2.8 GB). Skipping.",
            file_sz / (1024 * 1024 * 1024),
        )
        return None

    for attempt in range(1, max_retries + 1):
        try:
            data = api_get("upload/server")
            if not data.get("success") or not data.get("result"):
                log.warning("Failed to get upload server on attempt %d: %s", attempt, data.get("message"))
                time.sleep(2)
                continue

            upload_url = data["result"]
            with open(file_path, "rb") as f:
                files = {"file": (os.path.basename(file_path), f)}
                payload = {"key": API_KEY}
                resp = _session.post(upload_url, data=payload, files=files, timeout=(30, 600))

            resp_data = resp.json()
            if resp_data.get("success") or resp_data.get("status") == 200:
                file_info = resp_data.get("file") or resp_data.get("result") or {}
                file_code = ""
                if isinstance(file_info, dict):
                    file_code = file_info.get("file_code") or file_info.get("filecode") or ""
                elif isinstance(file_info, str):
                    file_code = file_info

                if file_code:
                    if folder_id:
                        set_file_folder(file_code, folder_id)
                    rename_file(file_code, title)
                    voe_url = f"https://voe.sx/e/{file_code}"
                    log.info('✅  VOE Upload Success: "%s" → %s', title, voe_url)
                    return voe_url

                log.warning("No file_code found in VOE response on attempt %d: %s", attempt, resp_data)
            else:
                log.warning("Upload rejected on attempt %d: %s", attempt, resp_data.get("message"))

        except Exception as exc:
            log.warning("Upload exception on attempt %d: %s", attempt, exc)
            time.sleep(3)

    return None


def upload_remote_url(
    video_url: str,
    title: Optional[str] = None,
    folder_id: int = 0,
) -> Optional[str]:
    """Submits remote URL to VOE and polls until completed."""
    title = title or title_from_url(video_url)
    entry = {"url": video_url, "title": title}
    cfg = load_config()
    poll_int = cfg.getint("voe", "poll_interval_seconds", fallback=POLL_INTERVAL)
    max_p = cfg.getint("voe", "max_polls", fallback=MAX_POLLS)
    max_r = cfg.getint("voe", "max_retries", fallback=MAX_RETRIES)

    res = process_entry(entry, folder_id, poll_int, max_p, max_r)
    if res.get("success") and res.get("voe_url"):
        fcode = res.get("file_code")
        return f"https://voe.sx/e/{fcode}" if fcode else res.get("voe_url")
    return None


# ──────────────────────────────────────────────────────────────────────────────
# Streamtape / Direct Downloader -> Direct Upload to VOE
# ──────────────────────────────────────────────────────────────────────────────

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def _sanitize_filename(name: str, fallback: str = "video") -> str:
    clean = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (name or "").strip())
    clean = re.sub(r"\s+", " ", clean).strip(" ._")
    return (clean[:120] or fallback)


def extract_streamtape_url(page_url: str) -> tuple[str, Optional[str]]:
    """
    Extracts the direct MP4 download URL and page title from a Streamtape
    embed/watch page (e.g. https://streamtape.to/e/<id>/).
    """
    headers = {"User-Agent": BROWSER_UA, "Referer": page_url}
    resp = _session.get(page_url, headers=headers, timeout=30)
    resp.raise_for_status()
    page_html = resp.text

    title_match = re.search(
        r'<meta\s+[^>]*name=["\']og:title["\'][^>]*content=["\']([^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    )
    page_title = html_mod.unescape(title_match.group(1)).strip() if title_match else None

    # Match: robotlink').innerHTML = '<prefix>' + ('<encoded>').substring(a).substring(b)...
    js_match = re.search(
        r"robotlink['\"]\)\.innerHTML\s*=\s*['\"]([^'\"]+)['\"]\s*\+\s*\(\s*['\"]([^'\"]+)['\"]\s*\)((?:\.substring\(\d+\))*)",
        page_html,
    )
    if js_match:
        prefix, encoded, subs_chain = js_match.groups()
        offsets = [int(n) for n in re.findall(r"\.substring\((\d+)\)", subs_chain)]
        trimmed = encoded
        for offset in offsets:
            trimmed = trimmed[offset:]
        raw_link = prefix + trimmed
    else:
        # Fallback: direct robotlink element text
        div_match = re.search(r'id=["\']robotlink["\'][^>]*>([^<]+)<', page_html)
        if not div_match:
            raise RuntimeError("Could not find Streamtape video link in page HTML.")
        raw_link = div_match.group(1).strip()

    if raw_link.startswith("//"):
        direct_url = "https:" + raw_link
    elif raw_link.startswith("/"):
        direct_url = "https:/" + raw_link
    elif not raw_link.startswith("http"):
        direct_url = "https://" + raw_link
    else:
        direct_url = raw_link

    if "stream=1" not in direct_url:
        sep = "&" if "?" in direct_url else "?"
        direct_url = f"{direct_url}{sep}stream=1"

    return direct_url, page_title


def download_video_to_dir(
    video_url: str,
    dest_dir: Path,
    custom_title: Optional[str] = None,
) -> tuple[Path, str]:
    """
    Downloads a video from Streamtape, direct HTTP(S) URL, or yt-dlp-supported site
    into dest_dir. Returns (downloaded_file_path, resolved_title).
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    host = urlparse(video_url).netloc.lower()

    if any(k in host for k in ("streamtape.", "strtape.", "tapecontent.", "shavetape.")):
        log.info("🔎 Extracting direct stream URL from Streamtape: %s", video_url)
        direct_url, page_title = extract_streamtape_url(video_url)
        resolved_title = custom_title or page_title or title_from_url(video_url)
        out_path = dest_dir / f"{_sanitize_filename(resolved_title)}.mp4"

        log.info("⬇️  Downloading from Streamtape → %s", out_path.name)
        headers = {"User-Agent": BROWSER_UA, "Referer": video_url}
        with _session.get(direct_url, headers=headers, stream=True, timeout=(30, 600)) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            downloaded = 0
            last_log = 0.0
            with out_path.open("wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        now = time.monotonic()
                        if now - last_log >= 5.0:
                            mb = downloaded / (1024 * 1024)
                            if total > 0:
                                pct = (downloaded / total) * 100
                                log.info("  ⬇️  %.1f / %.1f MB (%.1f%%)", mb, total / (1024 * 1024), pct)
                            else:
                                log.info("  ⬇️  %.1f MB downloaded", mb)
                            last_log = now

        size_mb = out_path.stat().st_size / (1024 * 1024)
        log.info("✅  Downloaded %.1f MB → %s", size_mb, out_path.name)
        return out_path, resolved_title

    # Non-Streamtape: try direct HTTP stream if URL looks like a direct file, else yt-dlp
    path_lower = urlparse(video_url).path.lower()
    is_direct_file = path_lower.endswith((".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".m4v", ".ts"))

    if not is_direct_file and shutil.which("yt-dlp"):
        log.info("⬇️  Downloading via yt-dlp: %s", video_url)
        out_tpl = str(dest_dir / "%(title).100s.%(ext)s")
        cmd = ["yt-dlp", "--no-playlist", "-o", out_tpl, video_url]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            files = [p for p in dest_dir.iterdir() if p.is_file()]
            if files:
                newest = max(files, key=lambda p: p.stat().st_mtime)
                return newest, (custom_title or newest.stem)
        log.warning("yt-dlp failed (%s), falling back to direct HTTP download.", proc.stderr.strip()[:200])

    resolved_title = custom_title or title_from_url(video_url) or "video"
    ext = Path(urlparse(video_url).path).suffix or ".mp4"
    out_path = dest_dir / f"{_sanitize_filename(resolved_title)}{ext}"
    log.info("⬇️  Downloading via HTTP → %s", out_path.name)
    with _session.get(video_url, headers={"User-Agent": BROWSER_UA}, stream=True, timeout=(30, 600)) as r:
        r.raise_for_status()
        with out_path.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
    return out_path, resolved_title


def process_download_and_direct_upload(
    entry: dict,
    folder_id: int,
    max_retries: int = 3,
) -> dict:
    """Downloads video locally (e.g. from Streamtape) then Direct Uploads it to VOE."""
    video_url = entry["url"]
    custom_title = entry.get("title") or ""

    log.info("──────────────────────────────────────────────────────")
    log.info("MODE  : Download → Direct Upload to VOE")
    log.info("URL   : %s", video_url)
    log.info("Title : %s", custom_title or "(auto)")

    result = {
        "url":       video_url,
        "title":     custom_title,
        "queue_id":  "direct",
        "file_code": None,
        "voe_url":   None,
        "success":   False,
        "attempts":  1,
        "note":      "",
        "timestamp": datetime.now().isoformat(timespec="seconds"),
    }

    tmp_dir = Path(tempfile.mkdtemp(prefix="voe_dl_"))
    try:
        local_file, resolved_title = download_video_to_dir(
            video_url,
            tmp_dir,
            custom_title=custom_title or None,
        )
        result["title"] = resolved_title

        voe_embed = upload_local_file(
            str(local_file),
            title=resolved_title,
            folder_id=folder_id,
            max_retries=max_retries,
        )
        if voe_embed:
            fcode = extract_voe_code(voe_embed)
            result["success"] = True
            result["file_code"] = fcode
            result["voe_url"] = f"{VOE_FILE_BASE}/{fcode}"
            result["note"] = "Direct Upload Completed"
        else:
            result["note"] = "Direct Upload Failed"
    except Exception as exc:
        log.error("❌  Download/Direct Upload error for %s: %s", video_url, exc)
        result["note"] = str(exc)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return result


def format_host_url(url: str) -> str:
    """Cleans and standardizes host URLs (e.g. mixdrop /f/ -> /e/, voe /e/)."""
    if not url:
        return ""
    u = url.strip()
    u = re.sub(r"^(https?):\s*//", r"\1://", u)

    if "mixdrop." in u.lower():
        u = re.sub(
            r"(mixdrop\.[a-zA-Z0-9]+)/f/([a-zA-Z0-9_-]+)",
            r"\1/e/\2",
            u,
            flags=re.IGNORECASE,
        )

    if "voe.sx/" in u and "/e/" not in u:
        code = u.split("voe.sx/")[-1].strip("/")
        u = f"https://voe.sx/e/{code}"

    return u


def clean_database_title(title: str) -> str:
    """Cleans unwanted prefixes like '_1:', 'title:_1:' from movie title."""
    if not title:
        return ""
    t = title.strip()
    t = re.sub(r"^(title[:_]+|title_\d+:*|_+\d+:*|\d+:\s*)", "", t, flags=re.IGNORECASE).strip()
    return t or title


# ──────────────────────────────────────────────────────────────────────────────
# Remote GitHub Database Manager
# ──────────────────────────────────────────────────────────────────────────────

def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "VOE-Sync-Uploader/5.0",
    }
    if REMOTE_GITHUB_TOKEN:
        headers["Authorization"] = f"token {REMOTE_GITHUB_TOKEN}"
    return headers


def fetch_remote_database() -> tuple[list[dict], Optional[str]]:
    """
    Fetches movie_tv_anime_database.json from remote GitHub repository.
    Handles both small (<1MB) and large (>1MB) files via Git Blob API.
    """
    if not REMOTE_GITHUB_TOKEN:
        log.info("REMOTE_GITHUB_TOKEN not set — skipping remote GitHub DB fetch.")
        return [], None

    url = f"https://api.github.com/repos/{REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME}/contents/{REMOTE_FILE_PATH}"
    headers = _github_headers()

    try:
        resp = requests.get(url, headers=headers, params={"ref": REMOTE_BRANCH}, timeout=30)
        if resp.status_code == 200:
            res_json = resp.json()
            sha = res_json.get("sha")
            content_b64 = res_json.get("content", "")

            if content_b64:
                decoded_bytes = base64.b64decode(content_b64)
                data = json.loads(decoded_bytes.decode("utf-8"))
                if isinstance(data, list):
                    log.info(
                        "🌐 Fetched %d entries from remote GitHub DB (%s/%s).",
                        len(data),
                        REMOTE_REPO_OWNER,
                        REMOTE_REPO_NAME,
                    )
                    return data, sha

            if sha:
                blob_url = f"https://api.github.com/repos/{REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME}/git/blobs/{sha}"
                blob_resp = requests.get(blob_url, headers=headers, timeout=60)
                if blob_resp.status_code == 200:
                    blob_b64 = blob_resp.json().get("content", "")
                    if blob_b64:
                        decoded_bytes = base64.b64decode(blob_b64)
                        data = json.loads(decoded_bytes.decode("utf-8"))
                        if isinstance(data, list):
                            log.info("🌐 Fetched %d entries via Git Blob API (sha: %s).", len(data), sha[:8])
                            return data, sha

            download_url = res_json.get("download_url")
            if download_url:
                raw_resp = requests.get(download_url, headers=headers, timeout=60)
                if raw_resp.status_code == 200:
                    data = raw_resp.json()
                    if isinstance(data, list):
                        log.info("🌐 Fetched %d entries via download_url.", len(data))
                        return data, sha

        elif resp.status_code == 404:
            log.info("🌐 Remote %s not found on %s. Starting fresh.", REMOTE_FILE_PATH, REMOTE_REPO_NAME)
            return [], None
        else:
            log.warning("GitHub API status %d for %s: %s", resp.status_code, url, resp.text[:200])
    except Exception as exc:
        log.warning("Error fetching remote GitHub database: %s", exc)

    return [], None


def push_remote_database(
    data: list[dict],
    commit_message: str = "Auto-sync remote database movie_tv_anime_database.json",
) -> bool:
    """Pushes updated JSON database to remote GitHub repository."""
    if not REMOTE_GITHUB_TOKEN:
        log.warning("REMOTE_GITHUB_TOKEN not set — skipping remote GitHub DB push.")
        return False

    headers = _github_headers()
    try:
        _, sha = fetch_remote_database()
        if not sha:
            try:
                c_url = f"https://api.github.com/repos/{REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME}/contents/{REMOTE_FILE_PATH}"
                c_resp = requests.get(c_url, headers=headers, params={"ref": REMOTE_BRANCH}, timeout=20)
                if c_resp.status_code == 200:
                    sha = c_resp.json().get("sha")
            except Exception:
                pass

        json_str = json.dumps(data, indent=2, ensure_ascii=False)
        content_b64 = base64.b64encode(json_str.encode("utf-8")).decode("utf-8")

        url = f"https://api.github.com/repos/{REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME}/contents/{REMOTE_FILE_PATH}"
        payload = {
            "message": commit_message,
            "content": content_b64,
            "branch": REMOTE_BRANCH,
        }
        if sha:
            payload["sha"] = sha

        resp = requests.put(url, headers=headers, json=payload, timeout=60)
        if resp.status_code in (200, 201):
            log.info("🚀 Pushed updated database to %s/%s@%s", REMOTE_REPO_OWNER, REMOTE_REPO_NAME, REMOTE_BRANCH)
            return True

        log.warning("PUT /contents returned %d. Falling back to Git Data API...", resp.status_code)

        # Fallback: Git Data API
        blob_resp = requests.post(
            f"https://api.github.com/repos/{REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME}/git/blobs",
            headers=headers,
            json={"content": content_b64, "encoding": "base64"},
            timeout=60,
        )
        if blob_resp.status_code not in (200, 201):
            log.error("Failed to create Git blob: %s", blob_resp.text[:200])
            return False
        new_blob_sha = blob_resp.json()["sha"]

        r_resp = requests.get(
            f"https://api.github.com/repos/{REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME}/git/ref/heads/{REMOTE_BRANCH}",
            headers=headers,
            timeout=20,
        )
        if r_resp.status_code != 200:
            log.error("Failed to get branch ref: %s", r_resp.text[:200])
            return False
        latest_commit_sha = r_resp.json()["object"]["sha"]

        t_resp = requests.post(
            f"https://api.github.com/repos/{REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME}/git/trees",
            headers=headers,
            json={
                "base_tree": latest_commit_sha,
                "tree": [{"path": REMOTE_FILE_PATH, "mode": "100644", "type": "blob", "sha": new_blob_sha}],
            },
            timeout=30,
        )
        if t_resp.status_code not in (200, 201):
            log.error("Failed to create Git tree: %s", t_resp.text[:200])
            return False
        new_tree_sha = t_resp.json()["sha"]

        cm_resp = requests.post(
            f"https://api.github.com/repos/{REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME}/git/commits",
            headers=headers,
            json={"message": commit_message, "tree": new_tree_sha, "parents": [latest_commit_sha]},
            timeout=30,
        )
        if cm_resp.status_code not in (200, 201):
            log.error("Failed to create Git commit: %s", cm_resp.text[:200])
            return False
        new_commit_sha = cm_resp.json()["sha"]

        patch_resp = requests.patch(
            f"https://api.github.com/repos/{REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME}/git/refs/heads/{REMOTE_BRANCH}",
            headers=headers,
            json={"sha": new_commit_sha, "force": False},
            timeout=30,
        )
        if patch_resp.status_code == 200:
            log.info("🚀 Pushed updated database via Git Data API!")
            return True

        log.error("Failed to update branch ref: %s", patch_resp.text[:200])
        return False

    except Exception as exc:
        log.error("Exception pushing to remote GitHub database: %s", exc)
        return False


def log_remote_db_change(action: str, details: str) -> None:
    """Appends an event (ADDED, DELETED, EDITED) to track_remote_json_database.txt."""
    try:
        if not TRACKER_FILE.exists():
            header = (
                "# ════════════════════════════════════════════════════════════════════════════════════════════════════\n"
                f"# REMOTE DATABASE CHANGE TRACKER: {REMOTE_REPO_OWNER}/{REMOTE_REPO_NAME} ({REMOTE_FILE_PATH})\n"
                "# ════════════════════════════════════════════════════════════════════════════════════════════════════\n"
                "# Format: [Timestamp UTC] [ACTION] Description\n"
                "# ────────────────────────────────────────────────────────────────────────────────────────────────────\n"
            )
            TRACKER_FILE.write_text(header, encoding="utf-8")

        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        line = f"[{now_utc}] [{action.upper()}] {details}\n"
        with TRACKER_FILE.open("a", encoding="utf-8") as f:
            f.write(line)
        log.info("📝 Tracker Updated (%s): [%s] %s", TRACKER_FILE.name, action.upper(), details)
    except Exception as exc:
        log.warning("Could not write to %s: %s", TRACKER_FILE, exc)


def append_to_custom_merged_data(
    title: str,
    tmdb_imdb: str,
    voe_url: str,
    extra_hosts: Optional[list[str]] = None,
) -> bool:
    """Appends newly uploaded movie entry to remote movie_tv_anime_database.json on GitHub."""
    if not voe_url or not REMOTE_GITHUB_TOKEN:
        return False

    try:
        data, _ = fetch_remote_database()
        if not isinstance(data, list):
            data = []

        max_serial = max((item.get("serial", 0) for item in data if isinstance(item.get("serial"), int)), default=0)
        next_serial = max_serial + 1 if max_serial > 0 else len(data) + 1

        clean_t = clean_database_title(title)
        formatted_voe = format_host_url(voe_url)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        new_entry = {
            "serial": next_serial,
            "title": clean_t,
            "tmdb/imdb": tmdb_imdb,
            "added_by_voe": now_iso,
            "host-1": formatted_voe,
        }

        if extra_hosts:
            host_idx = 2
            for h in extra_hosts:
                h_clean = format_host_url(h)
                if h_clean and h_clean != formatted_voe and h_clean not in new_entry.values():
                    new_entry[f"host-{host_idx}"] = h_clean
                    host_idx += 1
        else:
            new_entry["host-2"] = formatted_voe

        data.append(new_entry)
        success = push_remote_database(
            data,
            commit_message=f"Auto-sync: Added #{next_serial} {clean_t} ({tmdb_imdb})",
        )
        log_remote_db_change(
            "ADDED",
            f'Serial #{next_serial} | Title: "{clean_t}" | TMDB/IMDb: {tmdb_imdb or "N/A"} | VOE: {formatted_voe} | Mirrors: {len(extra_hosts or [])}',
        )
        return success
    except Exception as exc:
        log.error("Error saving to remote database: %s", exc)
        return False


def remove_from_custom_merged_data(file_codes: list[str]) -> int:
    """Removes entries from remote movie_tv_anime_database.json matching deleted file codes."""
    if not file_codes or not REMOTE_GITHUB_TOKEN:
        return 0

    codes_set = {c.strip().lower() for c in file_codes if c.strip()}
    try:
        data, _ = fetch_remote_database()
        if not isinstance(data, list) or not data:
            return 0

        initial_len = len(data)
        retained = [
            item
            for item in data
            if not any(
                isinstance(v, str) and any(code in v.lower() for code in codes_set)
                for v in item.values()
            )
        ]

        for idx, item in enumerate(retained, 1):
            item["serial"] = idx

        removed = initial_len - len(retained)
        if removed > 0:
            push_remote_database(
                retained,
                commit_message=f"Auto-sync: Removed {removed} deleted file entries from database",
            )
            log_remote_db_change(
                "DELETED",
                f"Removed {removed} file entry(s) matching codes: [{', '.join(sorted(codes_set))}] | Remaining: {len(retained)}",
            )
        return removed
    except Exception as exc:
        log.error("Error updating remote database after deletion: %s", exc)
        return 0


# ──────────────────────────────────────────────────────────────────────────────
# VOE API Listing & Account Helpers
# ──────────────────────────────────────────────────────────────────────────────

def fetch_voe_account_info() -> dict:
    try:
        data = api_get("account/info")
        if data.get("success") or data.get("status") == 200:
            return data.get("result") or {}
    except Exception as exc:
        log.warning("Could not fetch VOE account info: %s", exc)
    return {}


def fetch_all_voe_files() -> list[dict]:
    all_files = []
    page = 1
    max_pages = 50

    while page <= max_pages:
        try:
            data = api_get("file/list", {"page": page})
            if not data.get("success") and data.get("status") != 200:
                log.warning("file/list page %d returned failure: %s", page, data.get("message"))
                break

            result = data.get("result") or {}
            file_data = result.get("data") or []
            if not file_data:
                break

            all_files.extend(file_data)
            last_page = result.get("last_page", page)
            if page >= last_page:
                break
            page += 1
        except Exception as exc:
            log.warning("Error fetching VOE file/list page %d: %s", page, exc)
            break

    log.info("📥 Fetched %d total file(s) from VOE API across %d page(s).", len(all_files), page)
    return all_files


# ──────────────────────────────────────────────────────────────────────────────
# VOE File Manager HTML Dashboard Generator
# ──────────────────────────────────────────────────────────────────────────────

FILE_MANAGER_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>VOE Cloud File Manager</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet" />
  <style>
    :root {
      --bg-main: #0a0c14;
      --bg-card: rgba(18, 22, 36, 0.75);
      --border-color: rgba(255, 255, 255, 0.08);
      --text-primary: #f1f5f9;
      --text-secondary: #94a3b8;
      --text-muted: #64748b;
      --accent-primary: #6366f1;
      --accent-emerald: #10b981;
      --glow-indigo: rgba(99, 102, 241, 0.25);
      --radius-sm: 8px;
      --radius-md: 12px;
      --radius-lg: 18px;
      --shadow-card: 0 10px 30px -10px rgba(0, 0, 0, 0.5);
      --font-mono: 'JetBrains Mono', monospace;
    }
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      background: var(--bg-main);
      color: var(--text-primary);
      min-height: 100vh;
      padding: 2rem 1.25rem 5rem;
      overflow-x: hidden;
      background-image:
        radial-gradient(circle at 15% 15%, rgba(99, 102, 241, 0.12) 0%, transparent 40%),
        radial-gradient(circle at 85% 25%, rgba(168, 85, 247, 0.1) 0%, transparent 35%),
        radial-gradient(circle at 50% 80%, rgba(6, 182, 212, 0.08) 0%, transparent 45%);
      background-attachment: fixed;
    }
    .container { max-width: 1280px; margin: 0 auto; }
    header { text-align: center; margin-bottom: 2.2rem; }
    .badge-live {
      display: inline-flex; align-items: center; gap: 6px; padding: 4px 14px;
      border-radius: 9999px; background: rgba(16, 185, 129, 0.1);
      border: 1px solid rgba(16, 185, 129, 0.3); color: var(--accent-emerald);
      font-size: 0.75rem; font-weight: 600; letter-spacing: 0.05em; text-transform: uppercase;
      margin-bottom: 0.75rem;
    }
    .badge-live .pulse-dot {
      width: 7px; height: 7px; border-radius: 50%; background: var(--accent-emerald);
      box-shadow: 0 0 8px var(--accent-emerald); animation: pulse 2s infinite;
    }
    @keyframes pulse { 0%, 100% { opacity: 1; transform: scale(1); } 50% { opacity: 0.4; transform: scale(0.85); } }
    h1 {
      font-size: clamp(1.8rem, 4vw, 2.6rem); font-weight: 800; letter-spacing: -0.03em;
      background: linear-gradient(135deg, #ffffff 20%, #a5b4fc 60%, #c084fc 100%);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent; background-clip: text;
      margin-bottom: 0.4rem;
    }
    header p { font-size: 0.95rem; color: var(--text-secondary); max-width: 620px; margin: 0 auto; }
    .stats-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 1rem; margin-bottom: 2rem; }
    .stat-card {
      background: var(--bg-card); backdrop-filter: blur(14px); border: 1px solid var(--border-color);
      border-radius: var(--radius-md); padding: 1.1rem 1.3rem; display: flex; align-items: center; gap: 1rem;
      box-shadow: var(--shadow-card);
    }
    .stat-icon { width: 44px; height: 44px; border-radius: var(--radius-sm); display: flex; align-items: center; justify-content: center; font-size: 1.3rem; flex-shrink: 0; }
    .icon-files { background: rgba(99, 102, 241, 0.15); }
    .icon-db { background: rgba(245, 158, 11, 0.15); }
    .icon-matched { background: rgba(16, 185, 129, 0.15); }
    .icon-storage { background: rgba(168, 85, 247, 0.15); }
    .icon-time { background: rgba(6, 182, 212, 0.15); }
    .icon-sync { background: rgba(16, 185, 129, 0.15); }
    .stat-info { display: flex; flex-direction: column; }
    .stat-info span { font-size: 0.75rem; font-weight: 500; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.05em; }
    .stat-info strong { font-size: 1.35rem; font-weight: 700; color: var(--text-primary); }
    .toolbar {
      background: var(--bg-card); backdrop-filter: blur(14px); border: 1px solid var(--border-color);
      border-radius: var(--radius-lg); padding: 1.25rem; margin-bottom: 1.8rem;
      box-shadow: var(--shadow-card); display: flex; flex-direction: column; gap: 1rem;
    }
    .toolbar-top { display: flex; flex-wrap: wrap; gap: 0.85rem; align-items: center; justify-content: space-between; }
    .search-wrap { flex: 1; min-width: 260px; }
    .search-input {
      width: 100%; background: rgba(10, 12, 20, 0.8); border: 1px solid var(--border-color);
      border-radius: var(--radius-sm); padding: 0.65rem 1rem; color: var(--text-primary);
      font-size: 0.9rem; outline: none;
    }
    .search-input:focus { border-color: var(--accent-primary); box-shadow: 0 0 0 3px var(--glow-indigo); }
    .action-group { display: flex; gap: 0.6rem; flex-wrap: wrap; }
    .btn {
      display: inline-flex; align-items: center; gap: 0.45rem; padding: 0.58rem 0.95rem;
      border-radius: var(--radius-sm); font-size: 0.82rem; font-weight: 600; border: none;
      cursor: pointer; text-decoration: none; white-space: nowrap;
    }
    .btn-primary { background: linear-gradient(135deg, #6366f1, #4f46e5); color: #fff; }
    .btn-secondary { background: rgba(255, 255, 255, 0.05); color: var(--text-secondary); border: 1px solid var(--border-color); }
    .btn-watch { background: linear-gradient(135deg, #8b5cf6, #3b82f6); color: #fff; font-size: 0.78rem; padding: 0.42rem 0.85rem; }
    .toolbar-bottom {
      display: flex; flex-wrap: wrap; gap: 0.75rem; align-items: center; justify-content: space-between;
      border-top: 1px solid rgba(255, 255, 255, 0.05); padding-top: 0.85rem;
    }
    .filters-group { display: flex; gap: 0.4rem; flex-wrap: wrap; }
    .filter-chip {
      background: rgba(255, 255, 255, 0.04); border: 1px solid var(--border-color); color: var(--text-muted);
      font-size: 0.75rem; padding: 0.3rem 0.75rem; border-radius: 9999px; cursor: pointer;
    }
    .filter-chip.active { background: rgba(99, 102, 241, 0.2); border-color: var(--accent-primary); color: #a5b4fc; font-weight: 600; }
    .sort-select {
      background: rgba(10, 12, 20, 0.8); border: 1px solid var(--border-color);
      color: var(--text-primary); font-size: 0.8rem; padding: 0.35rem 0.65rem; border-radius: var(--radius-sm);
    }
    .table-container {
      background: var(--bg-card); backdrop-filter: blur(14px); border: 1px solid var(--border-color);
      border-radius: var(--radius-lg); overflow: hidden; box-shadow: var(--shadow-card);
    }
    table { width: 100%; border-collapse: collapse; text-align: left; }
    thead th {
      background: rgba(10, 12, 20, 0.6); padding: 0.85rem 1rem; font-size: 0.72rem; font-weight: 700;
      text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-muted); border-bottom: 1px solid var(--border-color);
    }
    tbody tr { border-bottom: 1px solid rgba(255, 255, 255, 0.04); }
    tbody tr:hover { background: rgba(255, 255, 255, 0.025); }
    tbody td { padding: 0.9rem 1rem; font-size: 0.86rem; vertical-align: middle; }
    .num-col { width: 40px; font-size: 0.78rem; color: var(--text-muted); font-family: var(--font-mono); text-align: center; }
    .movie-title { font-weight: 600; color: var(--text-primary); font-size: 0.92rem; display: block; margin-bottom: 0.25rem; }
    .raw-name { font-size: 0.74rem; color: var(--text-muted); font-family: var(--font-mono); display: block; max-width: 380px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .meta-badges { display: flex; flex-wrap: wrap; gap: 0.35rem; margin-top: 0.35rem; }
    .badge { display: inline-flex; font-size: 0.68rem; font-weight: 600; padding: 0.15rem 0.45rem; border-radius: 4px; }
    .badge-res { background: rgba(99, 102, 241, 0.15); color: #a5b4fc; border: 1px solid rgba(99, 102, 241, 0.3); }
    .badge-hevc { background: rgba(168, 85, 247, 0.15); color: #d8b4fe; border: 1px solid rgba(168, 85, 247, 0.3); }
    .badge-audio { background: rgba(6, 182, 212, 0.15); color: #67e8f9; border: 1px solid rgba(6, 182, 212, 0.3); }
    .badge-db { background: rgba(16, 185, 129, 0.15); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.35); }
    .badge-unmatched { background: rgba(239, 68, 68, 0.15); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.3); }
    .badge-tmdb { background: rgba(245, 158, 11, 0.12); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.25); text-decoration: none; }
    .code-tag {
      display: inline-flex; align-items: center; gap: 5px; font-family: var(--font-mono); font-size: 0.78rem;
      color: #94a3b8; background: rgba(0, 0, 0, 0.3); padding: 0.25rem 0.55rem; border-radius: 4px; cursor: pointer;
    }
    .size-time { font-size: 0.8rem; color: var(--text-secondary); white-space: nowrap; }
    .size-time .sub { display: block; font-size: 0.72rem; color: var(--text-muted); }
    .action-btns-wrap { display: flex; align-items: center; gap: 0.4rem; justify-content: flex-end; }
    .btn-icon {
      width: 30px; height: 30px; border-radius: var(--radius-sm); display: inline-flex; align-items: center; justify-content: center;
      background: rgba(255, 255, 255, 0.05); border: 1px solid var(--border-color); color: var(--text-secondary); cursor: pointer;
    }
    .empty-state { padding: 4rem 1rem; text-align: center; color: var(--text-muted); display: none; }
    #toast {
      position: fixed; bottom: 2rem; right: 2rem; background: rgba(18, 22, 36, 0.95);
      border: 1px solid var(--accent-emerald); color: var(--text-primary); padding: 0.75rem 1.25rem;
      border-radius: var(--radius-md); font-size: 0.85rem; transform: translateY(100px); opacity: 0;
      transition: all 0.25s ease; z-index: 100; pointer-events: none;
    }
    #toast.show { transform: translateY(0); opacity: 1; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="badge-live"><div class="pulse-dot"></div>Live VOE Host Storage</div>
      <h1>🎬 VOE Cloud File Manager</h1>
      <p>Instant file manager, real-time search, streaming links, and host mirrors</p>
    </header>
    <div class="stats-grid">
      <div class="stat-card"><div class="stat-icon icon-files">📁</div><div class="stat-info"><span>Active VOE Files</span><strong id="stat-total">0</strong></div></div>
      <div class="stat-card"><div class="stat-icon icon-db">🌐</div><div class="stat-info"><span>Remote DB Records</span><strong id="stat-db-total">0</strong></div></div>
      <div class="stat-card"><div class="stat-icon icon-matched">🔗</div><div class="stat-info"><span>Matched in DB</span><strong id="stat-matched">0</strong></div></div>
      <div class="stat-card"><div class="stat-icon icon-storage">💾</div><div class="stat-info"><span>Storage Used</span><strong id="stat-storage">0 GB</strong></div></div>
      <div class="stat-card"><div class="stat-icon icon-time">⏱️</div><div class="stat-info"><span>Total Duration</span><strong id="stat-duration">0h 0m</strong></div></div>
      <div class="stat-card"><div class="stat-icon icon-sync">🕒</div><div class="stat-info"><span>Last Synced</span><strong id="stat-sync">—</strong></div></div>
    </div>
    <div class="toolbar">
      <div class="toolbar-top">
        <div class="search-wrap">
          <input type="text" id="search-input" class="search-input" placeholder="🔍 Search by title, file code, TMDB ID, resolution..." oninput="renderTable()" />
        </div>
        <div class="action-group">
          <button class="btn btn-primary" onclick="copyAllVoeLinks()">Copy All VOE Links</button>
          <button class="btn btn-secondary" onclick="exportDataJSON()">Export JSON</button>
        </div>
      </div>
      <div class="toolbar-bottom">
        <div class="filters-group">
          <button class="filter-chip active" data-filter="all" onclick="setFilter('all', this)">All</button>
          <button class="filter-chip" data-filter="matched" onclick="setFilter('matched', this)">✅ Matched in DB</button>
          <button class="filter-chip" data-filter="unmatched" onclick="setFilter('unmatched', this)">❌ Not Matched</button>
          <button class="filter-chip" data-filter="1080p" onclick="setFilter('1080p', this)">1080p</button>
          <button class="filter-chip" data-filter="720p" onclick="setFilter('720p', this)">720p</button>
          <button class="filter-chip" data-filter="480p" onclick="setFilter('480p', this)">480p</button>
          <button class="filter-chip" data-filter="hevc" onclick="setFilter('hevc', this)">HEVC</button>
          <button class="filter-chip" data-filter="hindi" onclick="setFilter('hindi', this)">Hindi</button>
        </div>
        <div>
          <select id="sort-select" class="sort-select" onchange="renderTable()">
            <option value="date-desc">Newest Uploaded</option>
            <option value="date-asc">Oldest Uploaded</option>
            <option value="title-asc">Title (A to Z)</option>
            <option value="title-desc">Title (Z to A)</option>
            <option value="size-desc">Size (Largest)</option>
            <option value="length-desc">Duration (Longest)</option>
          </select>
        </div>
      </div>
    </div>
    <div class="table-container">
      <table id="files-table">
        <thead>
          <tr>
            <th class="num-col">#</th>
            <th>Title & Metadata</th>
            <th>File Code</th>
            <th>Size / Duration</th>
            <th style="text-align: right; padding-right: 1.5rem;">Actions</th>
          </tr>
        </thead>
        <tbody id="table-body"></tbody>
      </table>
      <div id="empty-state" class="empty-state"><p>No video files match your search criteria.</p></div>
    </div>
  </div>
  <div id="toast"><span id="toast-msg">Copied!</span></div>
  <script>
    const VOE_DATA = {voe_data_json};
    const ACCOUNT_INFO = {account_info_json};
    const REMOTE_DB_TOTAL = {remote_db_total};
    const LAST_SYNCED = "{sync_timestamp}";
  </script>
  <script>
    let activeFilter = 'all';
    function formatBytes(bytes) {
      if (!bytes || bytes <= 0) return '0 B';
      const k = 1024, sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
      const i = Math.floor(Math.log(bytes) / Math.log(k));
      return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
    }
    function formatDuration(sec) {
      if (!sec || sec <= 0) return '—';
      const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
      return h > 0 ? `${h}h ${m}m` : `${m}m`;
    }
    function showToast(msg) {
      const t = document.getElementById('toast');
      document.getElementById('toast-msg').textContent = msg;
      t.classList.add('show');
      setTimeout(() => t.classList.remove('show'), 2200);
    }
    function copyToClipboard(text, msg = 'Copied!') {
      navigator.clipboard.writeText(text).then(() => showToast(msg));
    }
    function setFilter(filter, btn) {
      activeFilter = filter;
      document.querySelectorAll('.filter-chip').forEach(c => c.classList.remove('active'));
      if (btn) btn.classList.add('active');
      renderTable();
    }
    function getFilteredFiles() {
      const q = document.getElementById('search-input').value.toLowerCase().trim();
      return VOE_DATA.filter(item => {
        const dbStatus = item.is_matched_db ? 'matched in db' : 'voe only unmatched';
        const text = `${item.title || ''} ${item.name || ''} ${item.file_code || ''} ${item.tmdb_imdb || ''} ${dbStatus}`.toLowerCase();
        if (q && !text.includes(q)) return false;
        if (activeFilter === 'matched') return !!item.is_matched_db;
        if (activeFilter === 'unmatched') return !item.is_matched_db;
        if (activeFilter !== 'all' && !text.includes(activeFilter)) return false;
        return true;
      });
    }
    function copyAllVoeLinks() {
      const filtered = getFilteredFiles();
      if (!filtered.length) return showToast('No links to copy.');
      const links = filtered.map(f => f.voe_watch_url || `https://voe.sx/e/${f.file_code}`).join('\\n');
      copyToClipboard(links, `Copied ${filtered.length} VOE link(s)!`);
    }
    function exportDataJSON() {
      const blob = new Blob([JSON.stringify(getFilteredFiles(), null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = `voe_files_${new Date().toISOString().slice(0,10)}.json`;
      document.body.appendChild(a); a.click(); document.body.removeChild(a); URL.revokeObjectURL(url);
    }
    function renderTable() {
      const files = getFilteredFiles();
      const sortVal = document.getElementById('sort-select').value;
      files.sort((a, b) => {
        if (sortVal === 'date-desc') return (b.uploaded || '').localeCompare(a.uploaded || '');
        if (sortVal === 'date-asc') return (a.uploaded || '').localeCompare(b.uploaded || '');
        if (sortVal === 'title-asc') return (a.title || '').localeCompare(b.title || '');
        if (sortVal === 'title-desc') return (b.title || '').localeCompare(a.title || '');
        if (sortVal === 'size-desc') return (b.size || 0) - (a.size || 0);
        if (sortVal === 'length-desc') return (b.length || 0) - (a.length || 0);
        return 0;
      });
      const tbody = document.getElementById('table-body');
      const empty = document.getElementById('empty-state');
      tbody.innerHTML = '';
      if (!files.length) { empty.style.display = 'block'; return; }
      empty.style.display = 'none';
      files.forEach((f, idx) => {
        const tr = document.createElement('tr');
        const watchUrl = f.voe_watch_url || `https://voe.sx/e/${f.file_code}`;
        const directUrl = f.voe_direct_url || `https://voe.sx/${f.file_code}`;
        const combined = `${f.title} ${f.name}`.toLowerCase();
        let badges = f.is_matched_db
          ? `<span class="badge badge-db">✓ ${f.db_serial ? 'DB #' + f.db_serial : 'Matched'}</span>`
          : `<span class="badge badge-unmatched">VOE Only</span>`;
        if (combined.includes('1080p')) badges += `<span class="badge badge-res">1080p</span>`;
        else if (combined.includes('720p')) badges += `<span class="badge badge-res">720p</span>`;
        else if (combined.includes('480p')) badges += `<span class="badge badge-res">480p</span>`;
        if (combined.includes('hevc') || combined.includes('10bit')) badges += `<span class="badge badge-hevc">HEVC</span>`;
        if (combined.includes('hindi')) badges += `<span class="badge badge-audio">Hindi</span>`;
        if (f.tmdb_imdb) {
          const tid = f.tmdb_imdb.split('/')[0];
          badges += `<a href="https://www.themoviedb.org/movie/${tid}" target="_blank" class="badge badge-tmdb">TMDB: ${tid}</a>`;
        }
        tr.innerHTML = `
          <td class="num-col">${idx + 1}</td>
          <td><span class="movie-title">${f.title || f.name || 'Untitled'}</span><span class="raw-name">${f.name || ''}</span><div class="meta-badges">${badges}</div></td>
          <td><span class="code-tag" onclick="copyToClipboard('${f.file_code}', 'File code copied!')">${f.file_code}</span></td>
          <td><div class="size-time"><span>${formatBytes(f.size)}</span><span class="sub">${formatDuration(f.length)} · ${f.uploaded ? f.uploaded.slice(0,10) : '—'}</span></div></td>
          <td><div class="action-btns-wrap">
            <a class="btn btn-watch" href="${watchUrl}" target="_blank" rel="noopener">Watch</a>
            <button class="btn-icon" onclick="copyToClipboard('${watchUrl}', 'Embed URL copied!')" title="Copy Embed">🔗</button>
            <button class="btn-icon" onclick="copyToClipboard('${directUrl}', 'Direct URL copied!')" title="Copy Direct">📋</button>
          </div></td>`;
        tbody.appendChild(tr);
      });
    }
    document.getElementById('stat-total').textContent = VOE_DATA.length;
    document.getElementById('stat-db-total').textContent = REMOTE_DB_TOTAL.toLocaleString();
    let matchedCount = 0, totalStorage = 0, totalDuration = 0;
    VOE_DATA.forEach(f => { if (f.is_matched_db) matchedCount++; totalStorage += (f.size || 0); totalDuration += (f.length || 0); });
    const matchPct = VOE_DATA.length ? Math.round((matchedCount / VOE_DATA.length) * 100) : 0;
    document.getElementById('stat-matched').textContent = `${matchedCount} (${matchPct}%)`;
    document.getElementById('stat-storage').textContent = formatBytes((ACCOUNT_INFO && ACCOUNT_INFO.storage_used) || totalStorage);
    document.getElementById('stat-duration').textContent = formatDuration(totalDuration);
    document.getElementById('stat-sync').textContent = LAST_SYNCED.slice(0, 16);
    renderTable();
  </script>
</body>
</html>
"""


def generate_file_manager_html(output_path: Path = HTML_FILE) -> bool:
    """Fetches live file list from VOE API and writes index.html dashboard."""
    log.info("🔄 Generating VOE File Manager webpage (%s)...", output_path)
    voe_raw_files = fetch_all_voe_files()
    account_info = fetch_voe_account_info()

    merged_db, _ = fetch_remote_database()
    merged_by_code = {}
    merged_by_title = {}
    if isinstance(merged_db, list):
        for item in merged_db:
            h1 = item.get("host-1") or ""
            if h1:
                merged_by_code[h1.rstrip("/").split("/")[-1].lower()] = item
            t = clean_database_title(item.get("title") or "").lower()
            if t:
                merged_by_title[t] = item

    unified_items = []
    for f in voe_raw_files:
        fcode = f.get("filecode") or f.get("file_code") or ""
        if not fcode:
            continue
        fcode_clean = fcode.strip().lower()
        raw_name = f.get("name") or ""
        raw_title = f.get("title") or raw_name or fcode
        clean_t = clean_database_title(raw_title)

        match_db = merged_by_code.get(fcode_clean) or merged_by_title.get(clean_t.lower())
        mirrors = []
        if match_db:
            mirrors = [
                v.strip()
                for k, v in match_db.items()
                if k.startswith("host-") and k != "host-1" and isinstance(v, str) and v.strip()
            ]

        unified_items.append({
            "file_code": fcode,
            "title": clean_t,
            "name": raw_name,
            "uploaded": f.get("uploaded") or "",
            "size": f.get("size") or f.get("size_1080p") or f.get("size_720p") or f.get("size_480p") or 0,
            "length": f.get("length") or 0,
            "tmdb_imdb": (match_db or {}).get("tmdb/imdb") or "",
            "is_matched_db": bool(match_db),
            "db_serial": (match_db or {}).get("serial"),
            "mirrors": mirrors,
            "voe_watch_url": f"https://voe.sx/e/{fcode}",
            "voe_direct_url": f"https://voe.sx/{fcode}",
        })

    db_total_count = len(merged_db) if isinstance(merged_db, list) else 0
    sync_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    html_content = (
        FILE_MANAGER_HTML_TEMPLATE
        .replace("{voe_data_json}", json.dumps(unified_items, ensure_ascii=False, indent=2))
        .replace("{account_info_json}", json.dumps(account_info, ensure_ascii=False, indent=2))
        .replace("{remote_db_total}", str(db_total_count))
        .replace("{sync_timestamp}", sync_iso)
    )

    try:
        output_path.write_text(html_content, encoding="utf-8")
        log.info("✅ Generated VOE File Manager → %s (%d files indexed)", output_path, len(unified_items))
        return True
    except Exception as exc:
        log.error("Failed to write %s: %s", output_path, exc)
        return False


# ──────────────────────────────────────────────────────────────────────────────
# Plain-text results
# ──────────────────────────────────────────────────────────────────────────────

def write_results(results: list[dict]) -> None:
    ok_count = sum(1 for r in results if r["success"])
    fail_count = len(results) - ok_count

    lines = [
        f"# VOE Upload Results — {datetime.now():%Y-%m-%d %H:%M:%S}",
        f"# Total: {len(results)}  ✅ OK: {ok_count}  ❌ Failed: {fail_count}",
        "",
        f"{'#':>3}  {'':3}  {'file_code':14}  {'tries':>5}  {'title':30}  url",
        "─" * 110,
    ]
    for i, r in enumerate(results, 1):
        icon = "✅" if r["success"] else "❌"
        fcode = r.get("file_code") or "—"
        tries = r.get("attempts", 1)
        title = (r.get("title") or "")[:30]
        lines.append(f"{i:>3}  {icon}   {fcode:14}  {tries:>5}  {title:30}  {r['url']}")

    lines += ["", "# Failed URLs (copy-paste to re-run):"]
    for r in results:
        if not r["success"]:
            lines.append(f"{r['url']} # {r.get('title', '')}")

    RESULTS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("Results written → %s", RESULTS_FILE)


# ──────────────────────────────────────────────────────────────────────────────
# VOE File Deletion & Deduplication Helpers
# ──────────────────────────────────────────────────────────────────────────────

def delete_file_on_voe(file_code: str, sync_remote_db: bool = True) -> bool:
    """Deletes a file on VOE using its file_code via API."""
    if not file_code:
        return False
    code = extract_voe_code(file_code)
    try:
        data = api_get("file/delete", {"del_code": code})
        if data.get("success") or data.get("status") == 200:
            log.info("🗑️  Deleted file on VOE: %s", code)
            if sync_remote_db:
                remove_from_custom_merged_data([code])
            return True
        log.warning("Failed to delete %s on VOE: %s", code, data.get("message"))
        return False
    except Exception as exc:
        log.error("Exception deleting %s on VOE: %s", code, exc)
        return False


def delete_multiple_files_on_voe(file_codes: list[str]) -> tuple[int, int]:
    clean_codes = [extract_voe_code(c) for c in file_codes if c.strip()]
    if not clean_codes:
        log.warning("No file codes provided to delete.")
        return 0, 0

    log.info("Deleting %d file(s) on VOE host...", len(clean_codes))
    succeeded_codes = []
    failed = 0
    for fc in clean_codes:
        if delete_file_on_voe(fc, sync_remote_db=False):
            succeeded_codes.append(fc)
        else:
            failed += 1

    if succeeded_codes:
        remove_from_custom_merged_data(succeeded_codes)

    generate_file_manager_html()
    log.info("Deletion summary: ✅ %d deleted, ❌ %d failed", len(succeeded_codes), failed)
    return len(succeeded_codes), failed


def delete_all_files_on_voe() -> int:
    files = fetch_all_voe_files()
    if not files:
        log.info("No files found on VOE account to delete.")
        generate_file_manager_html()
        return 0

    file_codes = [f.get("filecode") or f.get("file_code") for f in files if f.get("filecode") or f.get("file_code")]
    log.info("Found %d total file(s) on VOE account to delete.", len(file_codes))
    succ, _ = delete_multiple_files_on_voe(file_codes)
    return succ


def auto_delete_duplicate_voe_files(target_title: Optional[str] = None) -> int:
    """Keeps newest file per normalized title and deletes older duplicates on VOE."""
    files = fetch_all_voe_files()
    if not files:
        log.info("No files found on VOE account to check for duplicates.")
        return 0

    grouped: dict[str, list[dict]] = {}
    for f in files:
        fcode = f.get("filecode") or f.get("file_code") or ""
        if not fcode:
            continue
        norm_title = clean_database_title(f.get("title") or f.get("name") or "").strip().lower()
        if norm_title:
            grouped.setdefault(norm_title, []).append(f)

    target_norm = clean_database_title(target_title).strip().lower() if target_title else None
    to_delete = []

    for norm_t, file_list in grouped.items():
        if target_norm and norm_t != target_norm:
            continue
        if len(file_list) > 1:
            sorted_files = sorted(
                file_list,
                key=lambda item: (item.get("uploaded") or "", item.get("size") or 0),
                reverse=True,
            )
            keep_code = sorted_files[0].get("filecode") or sorted_files[0].get("file_code")
            for dup in sorted_files[1:]:
                dup_code = dup.get("filecode") or dup.get("file_code")
                if dup_code and dup_code != keep_code:
                    to_delete.append(dup_code)

    if not to_delete:
        log.info("No duplicate VOE files found.")
        return 0

    deleted, _ = delete_multiple_files_on_voe(to_delete)
    log.info("✅ Auto-duplicate cleanup finished: removed %d duplicate(s).", deleted)
    return deleted


# ──────────────────────────────────────────────────────────────────────────────
# Batch Runner & CLI Entry Point
# ──────────────────────────────────────────────────────────────────────────────

def run_batch(
    folder_id_override: Optional[int] = None,
    mode: str = "download-upload",
) -> None:
    cfg = load_config()
    folder_id = folder_id_override if folder_id_override is not None else cfg.getint("voe", "folder_id", fallback=0)
    poll_int = cfg.getint("voe", "poll_interval_seconds", fallback=POLL_INTERVAL)
    max_polls = cfg.getint("voe", "max_polls", fallback=MAX_POLLS)
    max_retries = cfg.getint("voe", "max_retries", fallback=MAX_RETRIES)

    entries = read_input_file()
    done_set = load_done_urls()
    pending = [e for e in entries if e["url"] not in done_set]
    skipped = len(entries) - len(pending)

    if not pending:
        log.info("All URLs already completed (or input file empty). Updating HTML file manager...")
        generate_file_manager_html()
        return

    log.info("═══════════════════════════════════════════════════════")
    log.info("VOE Batch Uploader v5  (mode=%s)", mode)
    log.info("Total entries : %d  (skipping %d already done)", len(entries), skipped)
    log.info("Pending       : %d  | Folder ID: %d", len(pending), folder_id)
    log.info("═══════════════════════════════════════════════════════")

    results = []
    for entry in pending:
        if mode == "remote":
            res = process_entry(entry, folder_id, poll_int, max_polls, max_retries)
        else:
            res = process_download_and_direct_upload(entry, folder_id, max_retries=max_retries)
        results.append(res)
        if res["success"]:
            mark_done(entry["url"])

    ok_count = sum(1 for r in results if r["success"])
    fail_count = len(results) - ok_count
    log.info("All done.  ✅ %d succeeded  ❌ %d failed", ok_count, fail_count)

    write_results(results)
    generate_file_manager_html()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="VOE.sx Batch & GitHub Actions Uploader")
    parser.add_argument("--batch", action="store_true", help="Batch download & direct upload from input file (default).")
    parser.add_argument("--batch-remote", action="store_true", help="Batch VOE remote upload from input file.")
    parser.add_argument("--download-upload", type=str, default=None, help="Download a single URL (e.g. Streamtape) then direct upload to VOE.")
    parser.add_argument("--remote", type=str, default=None, help="VOE remote upload a single URL.")
    parser.add_argument("--direct", type=str, default=None, help="Direct upload a local video file path.")
    parser.add_argument("--clone", type=str, default=None, help="Clone an existing VOE file code or URL.")
    parser.add_argument("--title", type=str, default=None, help="Optional custom title.")
    parser.add_argument("--folder-id", type=int, default=0, help="Target VOE folder ID (default: 0).")
    parser.add_argument("--sync-html", "--html", action="store_true", help="Regenerate index.html file manager.")
    parser.add_argument("--clean-duplicates", "--dedup", action="store_true", help="Delete duplicate VOE files.")
    parser.add_argument("--delete", type=str, default=None, help="Comma-separated VOE file codes to delete.")
    parser.add_argument("--delete-all", action="store_true", help="Delete all files on VOE account.")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.sync_html:
        generate_file_manager_html()
        return

    if args.clean_duplicates:
        auto_delete_duplicate_voe_files()
        return

    if args.delete_all:
        delete_all_files_on_voe()
        return

    if args.delete:
        codes = [c.strip() for c in args.delete.split(",") if c.strip()]
        delete_multiple_files_on_voe(codes)
        return

    if args.download_upload:
        entry = {"url": args.download_upload, "title": args.title or ""}
        res = process_download_and_direct_upload(entry, folder_id=args.folder_id)
        write_results([res])
        generate_file_manager_html()
        if not res["success"]:
            sys.exit(1)
        return

    if args.remote:
        voe_url = upload_remote_url(args.remote, title=args.title, folder_id=args.folder_id)
        if not voe_url:
            sys.exit(1)
        generate_file_manager_html()
        return

    if args.direct:
        voe_url = upload_local_file(args.direct, title=args.title, folder_id=args.folder_id)
        if not voe_url:
            sys.exit(1)
        generate_file_manager_html()
        return

    if args.clone:
        voe_url = clone_file_on_voe(args.clone, title=args.title, folder_id=args.folder_id)
        if not voe_url:
            sys.exit(1)
        generate_file_manager_html()
        return

    if args.batch_remote:
        run_batch(folder_id_override=args.folder_id if args.folder_id else None, mode="remote")
        return

    # Default action: download from URL (e.g. Streamtape) then direct upload to VOE
    run_batch(folder_id_override=args.folder_id if args.folder_id else None, mode="download-upload")


if __name__ == "__main__":
    main()
