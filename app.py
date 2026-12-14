r"""
Anime downloader web app — FastAPI backend for anime4up scraper.

Run:  .venv\Scripts\uvicorn.exe app:app --reload --port 8000
Then open http://127.0.0.1:8000
"""

import logging
import os
import shutil
import subprocess
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from core import downloader, scraper

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(name)s  %(message)s")

app = FastAPI(title="Anime Downloader")
templates = Jinja2Templates(directory="templates")

# Mount static files (favicon, no-poster image, etc.)
os.makedirs("static", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")


# ── Pages ────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html")


@app.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, q: str = ""):
    if not q.strip():
        return RedirectResponse("/")

    results, error = [], None
    try:
        results = scraper.search(q.strip())
    except Exception as e:
        error = str(e)

    return templates.TemplateResponse(request, "search.html", {
        "query": q,
        "results": results,
        "error": error,
    })


@app.get("/anime", response_class=HTMLResponse)
async def anime_page(request: Request, url: str = ""):
    if not url:
        return RedirectResponse("/")

    detail, error = {}, None
    try:
        detail = scraper.anime_detail(url)
    except Exception as e:
        error = str(e)

    return templates.TemplateResponse(request, "anime.html", {
        "detail": detail,
        "anime_url": url,
        "clients": downloader.detect_clients(),
        "error": error,
    })


@app.get("/episode", response_class=HTMLResponse)
async def episode_page(request: Request, url: str = ""):
    if not url:
        return RedirectResponse("/")

    links, error = [], None
    try:
        links = scraper.episode_links(url)
    except Exception as e:
        error = str(e)

    return templates.TemplateResponse(request, "episode.html", {
        "ep_url": url,
        "links": links,
        "error": error,
    })


# ── API ───────────────────────────────────────────────────────────────────────

@app.get("/api/search")
async def api_search(q: str = ""):
    """JSON search endpoint."""
    if not q:
        return JSONResponse({"error": "missing query"}, status_code=400)
    try:
        return scraper.search(q)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/anime")
async def api_anime(url: str):
    try:
        return scraper.anime_detail(url)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/episode")
async def api_episode(url: str):
    try:
        return scraper.episode_links(url)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/resolve")
async def api_resolve(url: str):
    """
    Resolve a witanime:// token or hosting page URL to a direct streaming/download URL.
    """
    direct = scraper.resolve_url(url)
    if direct:
        return JSONResponse({"direct_url": direct, "source": url})
    return JSONResponse(
        {"error": "Could not resolve link (file may have been deleted)", "source": url},
        status_code=502,
    )


@app.get("/api/download")
async def api_download(url: str, name: str = ""):
    """
    Resolve and stream the episode download.
    - Direct .mp4 / .zip / CDN URLs (e.g. MediaFire, mp4upload) are streamed via httpx.
    - HLS .m3u8 URLs (e.g. uqload) are remuxed on the fly via ffmpeg.
    - Unresolvable third-party hosts (e.g. workupload, linkbox) redirect to their page.
    """
    direct, req_headers = scraper.resolve_with_headers(url)
    if not direct:
        return JSONResponse(
            {"error": "Could not resolve link (file may have been deleted)", "source": url},
            status_code=502,
        )

    # If it's still a webpage (not a direct media/archive URL), redirect the browser to it
    is_direct_file = (
        ".m3u8" in direct
        or ".mp4" in direct
        or ".zip" in direct
        or ".mkv" in direct
        or "download" in direct and "mediafire.com" in direct
    )
    if not is_direct_file:
        return RedirectResponse(direct, status_code=307)

    # Infer filename from URL if not provided
    if not name:
        name = direct.split("?")[0].rstrip("/").split("/")[-1] or "episode.mp4"

    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
    }

    if ".m3u8" in direct:
        ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
        referer = "https://uqload.io/" if "uqload" in url else url
        cmd = [
            ffmpeg_bin,
            "-loglevel", "error",
            "-headers", f"Referer: {referer}\r\nUser-Agent: {scraper.HEADERS['User-Agent']}\r\n",
            "-i", direct,
            "-c", "copy",
            "-movflags", "frag_keyframe+empty_moov",
            "-f", "mp4",
            "pipe:1",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def iter_ffmpeg():
            try:
                assert proc.stdout is not None
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()

        return StreamingResponse(iter_ffmpeg(), media_type="video/mp4", headers=headers)

    media_type = "application/zip" if name.endswith(".zip") else "video/mp4"

    async def iter_http():
        async with httpx.AsyncClient(headers=req_headers, timeout=60, follow_redirects=True) as client:
            async with client.stream("GET", direct) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes(65536):
                    yield chunk

    return StreamingResponse(iter_http(), media_type=media_type, headers=headers)


# ── Auto-Download API ─────────────────────────────────────────────────────────

class AutoDownloadRequest(BaseModel):
    anime_url: str
    ep_from: int
    ep_to: int
    client: str = "auto"


@app.get("/api/clients")
async def api_clients():
    return downloader.detect_clients()


@app.post("/api/auto-download")
async def api_auto_download(body: AutoDownloadRequest):
    try:
        job = downloader.start_batch_download(
            anime_url=body.anime_url,
            ep_from=body.ep_from,
            ep_to=body.ep_to,
            client=body.client,
        )
        return JSONResponse(job)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/jobs")
async def api_jobs():
    return downloader.list_jobs()


@app.get("/api/jobs/{job_id}")
async def api_job_status(job_id: str):
    job = downloader.get_job(job_id)
    if not job:
        return JSONResponse({"error": "Job not found"}, status_code=404)
    return job


@app.post("/api/jobs/{job_id}/cancel")
async def api_job_cancel(job_id: str):
    ok = downloader.cancel_job(job_id)
    if not ok:
        return JSONResponse({"error": "Job not found"}, status_code=404)
    return {"cancelled": True, "job_id": job_id}


class BlkomSessionRequest(BaseModel):
    cf_clearance: str
    user_agent: str = ""


@app.get("/api/blkom/status")
async def api_blkom_status():
    return scraper.get_blkom_status()


@app.post("/api/blkom/session")
async def api_blkom_session(body: BlkomSessionRequest):
    return scraper.set_blkom_session(body.cf_clearance, body.user_agent)


@app.post("/api/blkom/capture")
async def api_blkom_capture():
    try:
        return scraper.capture_blkom_token_via_browser()
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
