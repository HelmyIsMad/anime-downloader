# Anime Downloader

> **Not actively maintained** — updated only when I need to use it myself.
> Expect it to break when the source sites change, and to stay broken until then.

A web app to search for anime, browse episodes, and download them at the
lowest available quality first.

## How it works

Run it with `run.bat` (or `uvicorn app:app --port 8000`) and open
http://127.0.0.1:8000.

```
search → pick an episode → resolve a download link → stream it in the browser
                                          └→ or batch-download to downloads/
```

**Sources** — no single site is reliable, so episodes are gathered from up to
five of them (`core/scraper.py`):

| Source | Role |
|---|---|
| witanime.site | primary; search, episode list, per-quality download links |
| anime4up.rest | fallback (its domain rotates, so links are taken from wherever it redirects) |
| animesilver.net | fallback; links hidden in base64 `data-src` payloads |
| jet.animerco.org | fallback; links hidden behind a token gate page |
| blkom.com | fallback; needs a Cloudflare clearance cookie (see Challenges) |

**Download hosts** — every episode carries links on several file hosts, and
each one is resolved differently:

- **MediaFire** — scrape the direct `download*.mediafire.com` link from the file page
- **MP4Upload / Uqload / Vidmoly / Highstream** — fetch the embed page, unpack
  the obfuscated player script, extract the `.mp4`/`.m3u8` source
- **Streamtape** — rebuild the URL from the split `robotlink` script on the page
- **WorkUpload / Linkbox / …** — no direct link; the browser is redirected to the host page

**Batch downloads** (`core/downloader.py`) collect candidates from *all* sources,
sort them lowest-quality-first (direct-resolvable servers preferred within a
quality), then try them one by one until one succeeds. Downloads run through
whichever client is available — aria2c (bundled in `tools/`), yt-dlp, ffmpeg
(used for HLS `.m3u8` streams), curl, or plain httpx.

## Challenges

### blkom.com and Cloudflare

blkom sits behind Cloudflare, so plain requests just get a 403 — there is no
API to call. The way through is a `cf_clearance` cookie, which is only valid
for the exact browser/User-Agent that solved the challenge, and it expires.

How I solved it:

1. The app can capture the cookie for you: `POST /api/blkom/capture` opens a
   real Chrome/Edge window (Selenium), you solve the Cloudflare check by hand,
   and the app polls the browser cookies until `cf_clearance` appears, then
   saves it together with that browser's User-Agent.
2. Requests to blkom are then made with `curl_cffi` impersonating Chrome,
   sending that exact cookie + User-Agent pair.
3. The pair is stored in `blkom_session.json` (git-ignored, never committed).
   A 403 means it expired — re-run the capture. Batch downloads do this
   automatically once, then move on to the other sources if it still fails.

### Token gates everywhere

None of the sources hand out plain links. Each hides them differently and the
tokens expire, so resolving is a small reverse-engineering exercise per site:

- **witanime** — read the CSRF token from the episode page, `POST /sources`
  for the link list, then `POST /watch/download-source/<token>` and follow the
  redirect from `/watch/download-gate/<token>` to the real host.
- **anime4up** — download buttons carry a hex token (`data-a4sl-download`) that
  must be exchanged at the episode URL with `?a4sl_media=1`.
- **animerco** — each link goes to a gate page whose button carries the real
  URL as base64, reversed.
- **animesilver** — server URLs are base64 blobs in `data-src` attributes.

When a token dies mid-session (404/419), the witanime resolver simply
re-fetches the episode sources, finds the fresh token for the same
quality/server, and retries.

### Packed player scripts

MP4Upload/Uqload-style embed pages don't contain the file URL in plain text —
it's inside Dean Edwards' `p,a,c,k,e,r` packed JavaScript. I wrote a small
unpacker (re-encode the indices in the site's base-N alphabet, substitute the
keywords back) and search the unpacked script for the stream URL.

### Sites keep moving

Domains rotate (anime4up), hosts die (highstream.tv stopped resolving), files
get deleted (hosts return error pages instead of media). Defences, in order:
take links from wherever a site currently redirects, fetch with Chrome
impersonation (`curl_cffi`), reject anything that isn't actually media
(e.g. an HTML page where a video was expected), and always fall through to the
next candidate — across hosts, qualities, and even source sites.

### Direct files vs. HLS

Some hosts serve a plain `.mp4`; others (Uqload, Vidmoly) only serve an HLS
`.m3u8` playlist. The browser download endpoint remuxes HLS on the fly with
ffmpeg (`-c copy` into an mp4 stream), and batch downloads use ffmpeg for HLS
too — estimating progress from the playlist's `#EXTINF` durations.

## Run

```powershell
python -m venv .venv
.\.venv\Scripts\pip install fastapi uvicorn httpx beautifulsoup4 lxml curl_cffi pydantic
.\run.bat
```

aria2c is bundled under `tools/`; ffmpeg and yt-dlp are optional (used when available).

## Related projects

- [anime3rb_downloader_V3](https://github.com/HelmyIsMad/anime3rb_downloader_V3) — Chrome extension that downloads anime from anime3rb.com
- [Anime3rb_Downloader_V2.0](https://github.com/HelmyIsMad/Anime3rb_Downloader_V2.0) — anime3rb downloader TUI app
- [anime3rb.com-scripts](https://github.com/HelmyIsMad/anime3rb.com-scripts) — JavaScript scripts for anime3rb.com
