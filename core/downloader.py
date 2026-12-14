"""
Multi-client batch episode downloader with low-quality-first prioritization and automatic fallback.
"""

from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import httpx

from core import scraper

log = logging.getLogger("downloader")

DOWNLOADS_ROOT = Path("downloads")

_SERVER_ORDER = {
    "mp4upload": 0,
    "mediafire": 1,
    "uqload": 2,
    "vidmoly": 3,
    "streamtape": 4,
    "highstream": 5,
}

_DIRECT_SERVERS = set(_SERVER_ORDER.keys())


def _find_binary(name: str, extra_patterns: list[str] | None = None) -> Optional[str]:
    """Locate an executable on PATH, in the current Python Scripts dir, or via glob patterns."""
    found = shutil.which(name)
    if found:
        return found

    scripts_dir = Path(sys.executable).parent
    for candidate_name in (name, f"{name}.exe"):
        candidate = scripts_dir / candidate_name
        if candidate.is_file():
            return str(candidate)

    for pattern in (extra_patterns or []):
        matches = glob.glob(pattern)
        if matches:
            return matches[0]
    return None


def detect_clients() -> list[dict]:
    """Return all supported download clients with availability and resolved binary path."""
    aria2_path = _find_binary("aria2c", ["tools/aria2c.exe", "tools/aria2-*/aria2c.exe"])
    ytdlp_path = _find_binary("yt-dlp")
    ffmpeg_path = _find_binary("ffmpeg")
    curl_path = _find_binary("curl.exe") or _find_binary("curl")

    return [
        {
            "id": "auto",
            "name": "Auto (Best Available)",
            "available": True,
            "path": None,
            "description": "Uses aria2c / yt-dlp / ffmpeg / httpx automatically",
        },
        {
            "id": "aria2c",
            "name": "aria2c (Multi-connection)",
            "available": bool(aria2_path),
            "path": aria2_path,
            "description": "Fast multi-connection downloader (falls back to ffmpeg for HLS)",
        },
        {
            "id": "yt-dlp",
            "name": "yt-dlp",
            "available": bool(ytdlp_path),
            "path": ytdlp_path,
            "description": "Supports both direct MP4 and HLS (.m3u8) streams",
        },
        {
            "id": "httpx",
            "name": "Built-in Python (httpx)",
            "available": True,
            "path": sys.executable,
            "description": "Built-in streaming downloader (uses ffmpeg for HLS)",
        },
        {
            "id": "ffmpeg",
            "name": "FFmpeg",
            "available": bool(ffmpeg_path),
            "path": ffmpeg_path,
            "description": "Stream/HLS remuxer and downloader",
        },
        {
            "id": "curl",
            "name": "cURL",
            "available": bool(curl_path),
            "path": curl_path,
            "description": "Standard command-line HTTP downloader",
        },
    ]


def _sanitize_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ")
    return cleaned or "Anime"


def _quality_rank(quality: str) -> int:
    """Lower number = lower quality (prioritized first)."""
    q = (quality or "").upper()
    m = re.search(r"(\d{3,4})P?", q)
    if m:
        val = int(m.group(1))
        if val in (240, 360, 480, 720, 1080, 1440, 2160):
            return val
    if "SD" in q:
        return 480
    if "HD" in q and "FHD" not in q:
        return 720
    if "FHD" in q:
        return 1080
    if "4K" in q:
        return 2160
    return 9999


def _quality_tag(quality: str) -> str:
    rank = _quality_rank(quality)
    return f"{rank}p" if rank < 9999 else _sanitize_name(quality or "unknown")


def sort_links_low_to_high(links: list[dict]) -> list[dict]:
    """
    Filter and sort episode links so lowest quality comes first,
    preferring direct-resolvable servers within each quality tier.
    """
    direct_links = [
        lnk for lnk in links
        if any(srv in (lnk.get("server") or "").lower() for srv in _DIRECT_SERVERS)
    ]
    candidates = direct_links if direct_links else links

    def _key(lnk: dict) -> tuple[int, int]:
        srv = (lnk.get("server") or "").lower()
        srv_rank = next((v for k, v in _SERVER_ORDER.items() if k in srv), 99)
        return (_quality_rank(lnk.get("quality", "")), srv_rank)

    return sorted(candidates, key=_key)


def _is_direct_media_url(url: str) -> bool:
    low = url.lower()
    if "mediafire.com" in low:
        return "/file/" not in low and "download" in low
    return ".m3u8" in low or ".mp4" in low or ".mkv" in low or ".zip" in low


@dataclass
class EpisodeTask:
    number: int
    title: str
    url: str
    status: str = "pending"  # pending | resolving | downloading | done | skipped | failed | cancelled
    quality: str = ""
    server: str = ""
    client_used: str = ""
    filename: str = ""
    progress: int = 0
    error: str = ""
    attempts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "status": self.status,
            "quality": self.quality,
            "server": self.server,
            "client_used": self.client_used,
            "filename": self.filename,
            "progress": self.progress,
            "error": self.error,
            "attempts": self.attempts,
        }


@dataclass
class DownloadJob:
    job_id: str
    anime_title: str
    anime_url: str
    ep_from: int
    ep_to: int
    client: str
    output_dir: Path
    episodes: list[EpisodeTask]
    status: str = "running"  # running | completed | cancelled | error
    error: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    active_proc: Optional[subprocess.Popen] = field(default=None, repr=False)

    def to_dict(self) -> dict:
        total = len(self.episodes)
        finished = sum(1 for e in self.episodes if e.status in ("done", "skipped"))
        failed = sum(1 for e in self.episodes if e.status == "failed")
        return {
            "job_id": self.job_id,
            "anime_title": self.anime_title,
            "anime_url": self.anime_url,
            "ep_from": self.ep_from,
            "ep_to": self.ep_to,
            "client": self.client,
            "output_dir": str(self.output_dir),
            "status": self.status,
            "error": self.error,
            "total": total,
            "finished": finished,
            "failed": failed,
            "episodes": [e.to_dict() for e in self.episodes],
        }


_jobs: dict[str, DownloadJob] = {}
_jobs_lock = threading.Lock()


def get_job(job_id: str) -> Optional[dict]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        return job.to_dict() if job else None


def list_jobs() -> list[dict]:
    with _jobs_lock:
        return [j.to_dict() for j in reversed(list(_jobs.values()))]


def cancel_job(job_id: str) -> bool:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return False
        job.cancel_event.set()
        if job.active_proc and job.active_proc.poll() is None:
            try:
                job.active_proc.terminate()
            except Exception:
                pass
        for ep in job.episodes:
            if ep.status in ("pending", "resolving"):
                ep.status = "cancelled"
        if job.status == "running":
            job.status = "cancelled"
        return True


def _pick_client_for_url(requested: str, is_hls: bool) -> str:
    clients = {c["id"]: c for c in detect_clients()}

    if requested == "auto":
        if is_hls:
            for cid in ("ffmpeg", "yt-dlp"):
                if clients[cid]["available"]:
                    return cid
            return "httpx"
        for cid in ("aria2c", "yt-dlp", "httpx", "curl", "ffmpeg"):
            if clients[cid]["available"]:
                return cid
        return "httpx"

    if is_hls and requested in ("aria2c", "curl", "httpx"):
        if clients["ffmpeg"]["available"]:
            return "ffmpeg"
        if clients["yt-dlp"]["available"]:
            return "yt-dlp"

    if requested in clients and clients[requested]["available"]:
        return requested
    return "httpx"


def _run_subprocess(job: DownloadJob, cmd: list[str], on_line=None) -> int:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    job.active_proc = proc
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if job.cancel_event.is_set():
                proc.terminate()
                break
            if on_line:
                on_line(line)
        return proc.wait()
    finally:
        job.active_proc = None


def _download_with_aria2c(job: DownloadJob, ep: EpisodeTask, url: str, headers: dict[str, str], dest: Path) -> None:
    aria2_bin = _find_binary("aria2c", ["tools/aria2c.exe", "tools/aria2-*/aria2c.exe"])
    if not aria2_bin:
        raise RuntimeError("aria2c binary not found")

    cmd = [
        aria2_bin,
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--file-allocation=none",
        "-x", "8",
        "-s", "8",
        "-k", "1M",
        "--summary-interval=1",
        "--user-agent", headers.get("User-Agent", scraper.HEADERS["User-Agent"]),
        "-d", str(dest.parent),
        "-o", dest.name,
    ]
    if "Referer" in headers:
        cmd.extend(["--header", f"Referer: {headers['Referer']}"])
    cmd.append(url)

    tail: list[str] = []

    def _parse(line: str):
        stripped = line.strip()
        if stripped:
            tail.append(stripped)
            if len(tail) > 5:
                tail.pop(0)
        m = re.search(r"\((\d+)%\)", line)
        if m:
            ep.progress = min(100, int(m.group(1)))

    rc = _run_subprocess(job, cmd, _parse)
    if rc != 0:
        detail = f" ({tail[-1]})" if tail else ""
        raise RuntimeError(f"aria2c exited with code {rc}{detail}")


def _download_with_ytdlp(job: DownloadJob, ep: EpisodeTask, url: str, headers: dict[str, str], dest: Path) -> None:
    ytdlp_bin = _find_binary("yt-dlp")
    if not ytdlp_bin:
        raise RuntimeError("yt-dlp binary not found")

    cmd = [
        ytdlp_bin,
        "--no-part",
        "--force-overwrites",
        "--newline",
        "--user-agent", headers.get("User-Agent", scraper.HEADERS["User-Agent"]),
        "-o", str(dest),
    ]
    if "Referer" in headers:
        cmd.extend(["--referer", headers["Referer"]])
    cmd.append(url)

    def _parse(line: str):
        m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
        if m:
            ep.progress = min(100, int(float(m.group(1))))

    rc = _run_subprocess(job, cmd, _parse)
    if rc != 0:
        raise RuntimeError(f"yt-dlp exited with code {rc}")


def _download_with_ffmpeg(job: DownloadJob, ep: EpisodeTask, url: str, headers: dict[str, str], dest: Path) -> None:
    ffmpeg_bin = _find_binary("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg binary not found")

    # Estimate duration (~24 min default) so HLS downloads show live progress instead of 0%.
    est_duration_us = 24 * 60 * 1_000_000
    if ".m3u8" in url.lower():
        try:
            r = httpx.get(url, headers=headers, timeout=10, follow_redirects=True)
            extinfs = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", r.text)]
            if extinfs:
                est_duration_us = int(sum(extinfs) * 1_000_000)
        except Exception:
            pass

    hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    cmd = [
        ffmpeg_bin,
        "-y",
        "-loglevel", "error",
        "-progress", "pipe:1",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-rw_timeout", "15000000",
        "-headers", hdr_lines,
        "-i", url,
        "-c", "copy",
        str(dest),
    ]
    tail: list[str] = []

    def _parse(line: str):
        s = line.strip()
        if s.startswith("out_time_us="):
            try:
                us = int(s.split("=", 1)[1])
                if est_duration_us > 0 and us > 0:
                    ep.progress = min(99, int(us * 100 / est_duration_us))
            except ValueError:
                pass
        elif s and not s.startswith(("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time", "dup_frames=", "drop_frames=", "speed=", "progress=")):
            tail.append(s)
            if len(tail) > 5:
                tail.pop(0)

    rc = _run_subprocess(job, cmd, _parse)
    if rc != 0:
        detail = f" ({tail[-1]})" if tail else ""
        raise RuntimeError(f"ffmpeg exited with code {rc}{detail}")


def _download_with_curl(job: DownloadJob, ep: EpisodeTask, url: str, headers: dict[str, str], dest: Path) -> None:
    curl_bin = _find_binary("curl.exe") or _find_binary("curl")
    if not curl_bin:
        raise RuntimeError("curl binary not found")

    cmd = [
        curl_bin,
        "-L",
        "--fail",
        "-sS",
        "-A", headers.get("User-Agent", scraper.HEADERS["User-Agent"]),
        "-o", str(dest),
    ]
    if "Referer" in headers:
        cmd.extend(["-H", f"Referer: {headers['Referer']}"])
    cmd.append(url)

    rc = _run_subprocess(job, cmd)
    if rc != 0:
        raise RuntimeError(f"curl exited with code {rc}")


def _download_with_httpx(job: DownloadJob, ep: EpisodeTask, url: str, headers: dict[str, str], dest: Path) -> None:
    with httpx.Client(headers=headers, timeout=60, follow_redirects=True) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").lower()
            if "text/html" in ctype:
                raise RuntimeError("Server returned HTML page instead of media")
            total = int(resp.headers.get("content-length") or 0)
            downloaded = 0
            with open(dest, "wb") as f:
                for chunk in resp.iter_bytes(65536):
                    if job.cancel_event.is_set():
                        raise RuntimeError("Cancelled")
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        ep.progress = min(100, int(downloaded * 100 / total))


def _execute_download(job: DownloadJob, ep: EpisodeTask, direct_url: str, headers: dict[str, str], dest: Path) -> str:
    is_hls = ".m3u8" in direct_url.lower()
    client_id = _pick_client_for_url(job.client, is_hls)
    ep.client_used = client_id if client_id == job.client or job.client == "auto" else f"{client_id} (HLS fallback)"

    dispatch = {
        "aria2c": _download_with_aria2c,
        "yt-dlp": _download_with_ytdlp,
        "ffmpeg": _download_with_ffmpeg,
        "curl": _download_with_curl,
        "httpx": _download_with_httpx,
    }
    fn = dispatch.get(client_id, _download_with_httpx)
    fn(job, ep, direct_url, headers, dest)

    if not dest.exists() or dest.stat().st_size < 1024:
        raise RuntimeError("Downloaded file is missing or empty")
    ep.progress = 100
    return ep.client_used


def _try_candidates(job: DownloadJob, ep: EpisodeTask, candidates: list[dict], source_tag: str = "") -> bool:
    """Attempt to resolve and download from sorted candidates; return True on first success."""
    for lnk in candidates:
        if job.cancel_event.is_set():
            ep.status = "cancelled"
            return False

        q = lnk.get("quality", "")
        srv = lnk.get("server", "")
        tag = lnk.get("_source") or source_tag
        ep.quality = q
        ep.server = f"{srv} ({tag})" if tag else srv

        try:
            direct_url, req_headers = scraper.resolve_with_headers(lnk["url"])
        except Exception as exc:
            ep.attempts.append(f"{q} / {ep.server}: resolve error ({exc})")
            continue

        if not direct_url or not _is_direct_media_url(direct_url):
            ep.attempts.append(f"{q} / {ep.server}: not a direct media link")
            continue

        ext = ".zip" if ".zip" in direct_url.lower() else ".mkv" if ".mkv" in direct_url.lower() else ".mp4"
        filename = f"Ep_{ep.number:02d}_{_quality_tag(q)}{ext}"
        dest = job.output_dir / filename
        ep.filename = filename
        ep.status = "downloading"
        ep.progress = 0

        try:
            _execute_download(job, ep, direct_url, req_headers, dest)
            ep.status = "done"
            return True
        except Exception as exc:
            for p in (dest, Path(str(dest) + ".aria2")):
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
            if job.cancel_event.is_set():
                ep.status = "cancelled"
                return False
            ep.attempts.append(f"{q} / {ep.server}: {exc}")
    return False


def _run_job(job: DownloadJob) -> None:
    try:
        job.output_dir.mkdir(parents=True, exist_ok=True)
        a4u_ep_map: Optional[dict[int, str]] = None
        as_ep_map: Optional[dict[int, str]] = None
        am_ep_map: Optional[dict[int, str]] = None
        bk_ep_map: Optional[dict[int, str]] = None
        witanime_rate_limited = False
        blkom_captured_this_job = False

        for idx, ep in enumerate(job.episodes):
            if job.cancel_event.is_set():
                ep.status = "cancelled"
                continue

            ep.status = "resolving"
            all_candidates: list[dict] = []

            def _tag(links: list[dict], source: str) -> list[dict]:
                tagged = []
                for lnk in links:
                    copy = dict(lnk)
                    copy["_source"] = source
                    tagged.append(copy)
                return tagged

            # 1. witanime
            if not witanime_rate_limited:
                if idx > 0:
                    time.sleep(0.75)
                try:
                    all_candidates.extend(_tag(scraper.episode_links(ep.url), "witanime"))
                except Exception as exc:
                    if "429" in str(exc):
                        witanime_rate_limited = True
                    ep.attempts.append(f"witanime: {exc}")

            # 2. anime4up
            if a4u_ep_map is None:
                a4u_ep_map = scraper.anime4up_find_episodes(job.anime_title)
            if ep.number in a4u_ep_map:
                all_candidates.extend(_tag(scraper.anime4up_episode_links(a4u_ep_map[ep.number]), "anime4up"))

            # 3. animesilver
            if as_ep_map is None:
                as_ep_map = scraper.animesilver_find_episodes(job.anime_title)
            if ep.number in as_ep_map:
                all_candidates.extend(_tag(scraper.animesilver_episode_links(as_ep_map[ep.number]), "animesilver"))

            # 4. animerco
            if am_ep_map is None:
                am_ep_map = scraper.animerco_find_episodes(job.anime_title)
            if ep.number in am_ep_map:
                all_candidates.extend(_tag(scraper.animerco_episode_links(am_ep_map[ep.number]), "animerco"))

            # 5. blkom
            for _attempt in range(2):
                try:
                    if bk_ep_map is None:
                        bk_ep_map = scraper.blkom_find_episodes(job.anime_title)
                    if ep.number in bk_ep_map:
                        all_candidates.extend(_tag(scraper.blkom_episode_links(bk_ep_map[ep.number]), "blkom"))
                    break
                except PermissionError as exc:
                    if _attempt == 0 and not blkom_captured_this_job:
                        blkom_captured_this_job = True
                        try:
                            scraper.capture_blkom_token_via_browser()
                            continue
                        except Exception as cap_exc:
                            ep.attempts.append(f"blkom: {cap_exc}")
                            break
                    ep.attempts.append(f"blkom: {exc}")
                    break

            sorted_candidates = sort_links_low_to_high(all_candidates)
            success = _try_candidates(job, ep, sorted_candidates)

            if not success and ep.status != "cancelled":
                ep.status = "failed"
                ep.error = ep.attempts[-1] if ep.attempts else "All sources failed"

        if job.cancel_event.is_set():
            job.status = "cancelled"
        else:
            job.status = "completed"
    except Exception as exc:
        log.exception("Auto-download job %s crashed", job.job_id)
        job.status = "error"
        job.error = str(exc)


def start_batch_download(anime_url: str, ep_from: int, ep_to: int, client: str = "auto") -> dict:
    """
    Fetch anime details, filter episodes in [ep_from, ep_to], and start a background download job.
    """
    if ep_from > ep_to:
        ep_from, ep_to = ep_to, ep_from

    detail = scraper.anime_detail(anime_url)
    anime_title = detail.get("title") or "Anime"
    all_eps = detail.get("episodes") or []

    selected = [
        ep for ep in all_eps
        if ep.get("number") is not None and ep_from <= ep["number"] <= ep_to
    ]
    if not selected:
        raise ValueError(f"No episodes found in range {ep_from}..{ep_to}")

    job_id = uuid.uuid4().hex[:8]
    tasks = [
        EpisodeTask(number=ep["number"], title=ep.get("title", f"Episode {ep['number']}"), url=ep["url"])
        for ep in selected
    ]
    job = DownloadJob(
        job_id=job_id,
        anime_title=anime_title,
        anime_url=anime_url,
        ep_from=ep_from,
        ep_to=ep_to,
        client=client,
        output_dir=DOWNLOADS_ROOT / _sanitize_name(anime_title),
        episodes=tasks,
    )

    with _jobs_lock:
        _jobs[job_id] = job

    t = threading.Thread(target=_run_job, args=(job,), daemon=True, name=f"dl-job-{job_id}")
    t.start()
    return job.to_dict()
