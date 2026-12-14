"""
witanime.site scraper — search, anime details, episode download links, and direct-link resolvers.
"""

import base64
import json
import re
import logging
import threading
import time
from typing import Optional
from urllib.parse import quote_plus, unquote

import httpx
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

log = logging.getLogger("scraper")

BASE_URL = "https://witanime.site"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}

_client: Optional[httpx.Client] = None
_last_csrf: str = ""


def _get_client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(
            headers=HEADERS,
            timeout=20,
            follow_redirects=True,
        )
    return _client


def _get(url: str) -> httpx.Response:
    r = _get_client().get(url, timeout=20)
    r.raise_for_status()
    return r


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


# ── PUBLIC API ──────────────────────────────────────────────────────────────

def search(query: str) -> list[dict]:
    """
    Returns list of:
      {title, url, poster, type}
    """
    url = f"{BASE_URL}/search?q={quote_plus(query)}"
    r = _get(url)
    soup = _soup(r.text)

    results = []
    seen = set()
    # Select only main search result cards (they contain an <h3> title),
    # excluding sidebar/trending lists that also link to /anime/.
    for a in soup.select('a[href*="/anime/"]'):
        h3 = a.select_one("h3")
        if not h3:
            continue
        href = a.get("href", "").strip()
        if not href or href in seen:
            continue
        seen.add(href)

        title = h3.get_text(strip=True)
        img = a.select_one("img")
        poster = (img.get("src") or img.get("data-src") or "") if img else ""

        badge = a.select_one("div.backdrop-blur-sm")
        anime_type = badge.get_text(strip=True) if badge else ""

        if title:
            results.append({
                "title": title,
                "url": href,
                "poster": poster,
                "type": anime_type,
            })

    return results


def anime_detail(anime_url: str) -> dict:
    """
    Returns:
      {title, poster, synopsis, episodes: [{number, title, url}]}
    """
    r = _get(anime_url)
    soup = _soup(r.text)

    h1 = soup.select_one("h1")
    title = h1.get_text(strip=True) if h1 else ""

    poster = ""
    og_img = soup.select_one('meta[property="og:image"]')
    if og_img:
        poster = og_img.get("content", "")

    synopsis = ""
    og_desc = soup.select_one('meta[property="og:description"], meta[name="description"]')
    if og_desc:
        synopsis = og_desc.get("content", "")

    episodes = []
    seen = set()
    for a in soup.select('a[href*="/watch/"]'):
        ep_url = a.get("href", "").strip()
        if not ep_url or ep_url in seen:
            continue
        seen.add(ep_url)
        num = _parse_ep_num(ep_url) or _parse_ep_num(a.get_text(strip=True))
        ep_title = f"Episode {num}" if num else a.get_text(strip=True)
        episodes.append({"number": num, "title": ep_title, "url": ep_url})

    episodes.sort(key=lambda e: e["number"] if e["number"] else 0)

    return {
        "title": title,
        "poster": poster,
        "synopsis": synopsis,
        "episodes": episodes,
    }


_QUALITY_LABELS = {
    "4K": "4K 2160p",
    "FHD": "FHD 1080p",
    "HD": "HD 720p",
    "SD": "SD 480p",
}

_VERSION_LABELS = {
    "sub": "Subbed",
    "dub": "Dubbed",
}


def _fetch_episode_sources(ep_url: str) -> tuple[dict, str]:
    """Fetch episode page, extract CSRF token, and POST to /sources."""
    global _last_csrf
    client = _get_client()
    r = client.get(ep_url, timeout=20)
    r.raise_for_status()
    soup = _soup(r.text)
    csrf_el = soup.select_one('meta[name="csrf-token"]')
    csrf = csrf_el.get("content", "") if csrf_el else ""
    _last_csrf = csrf

    sources_url = ep_url.rstrip("/") + "/sources"
    sr = client.post(
        sources_url,
        headers={
            "Accept": "application/json",
            "X-CSRF-TOKEN": csrf,
            "Origin": BASE_URL,
            "Referer": ep_url,
        },
        timeout=20,
    )
    sr.raise_for_status()
    return sr.json(), csrf


def episode_links(ep_url: str) -> list[dict]:
    """
    Returns list of:
      {server, quality, lang, url}
    sorted by quality desc.
    """
    data, _ = _fetch_episode_sources(ep_url)
    links = []
    for q_key, items in (data.get("downloads") or {}).items():
        q_label = _QUALITY_LABELS.get(q_key, q_key)
        for item in items:
            token = item.get("token", "")
            label = item.get("label", "")
            version = _VERSION_LABELS.get(item.get("version", "sub"), item.get("version", ""))
            encoded_url = f"witanime://{token}|{q_key}|{label}|{ep_url}"
            links.append({
                "server": label,
                "quality": q_label,
                "lang": version,
                "url": encoded_url,
            })

    _rank = {"4K": 4, "FHD": 3, "1080": 3, "HD": 2, "720": 2, "SD": 1, "480": 1}

    def _q_rank(link):
        for k, v in _rank.items():
            if k in link["quality"]:
                return v
        return 0

    links.sort(key=_q_rank, reverse=True)
    return links


# ── RESOLVERS ───────────────────────────────────────────────────────────────

def resolve_witanime_gate(witanime_url: str) -> Optional[str]:
    """
    Resolve a `witanime://<token>|<q_key>|<label>|<ep_url>` URI to the underlying host URL
    (e.g. MediaFire, MP4Upload, WorkUpload, Linkbox).
    """
    raw = witanime_url[len("witanime://"):]
    parts = raw.split("|", 3)
    token, q_key, label, ep_url = parts[0], parts[1], parts[2], parts[3]

    client = _get_client()
    csrf = _last_csrf
    if not csrf:
        _, csrf = _fetch_episode_sources(ep_url)

    def _try_gate(tok: str, tok_csrf: str) -> Optional[str]:
        hdrs = {
            "Accept": "application/json",
            "X-CSRF-TOKEN": tok_csrf,
            "Origin": BASE_URL,
            "Referer": ep_url,
        }
        r1 = client.post(f"{BASE_URL}/watch/download-source/{tok}", headers=hdrs, timeout=15)
        if r1.status_code in (404, 419):
            return None
        r1.raise_for_status()
        r2 = client.get(
            f"{BASE_URL}/watch/download-gate/{tok}",
            headers={"Referer": ep_url},
            follow_redirects=False,
            timeout=15,
        )
        if r2.status_code in (301, 302, 303, 307, 308):
            return r2.headers.get("location")
        return None

    host_url = _try_gate(token, csrf)
    if host_url:
        return host_url

    # Session/token expired — refresh episode sources and find matching entry
    data, fresh_csrf = _fetch_episode_sources(ep_url)
    for item in (data.get("downloads") or {}).get(q_key, []):
        if item.get("label") == label:
            return _try_gate(item["token"], fresh_csrf)
    return None


def resolve_mediafire(page_url: str) -> Optional[str]:
    """Resolve a MediaFire file page URL to a direct download URL."""
    client = _get_client()
    try:
        r = client.get(page_url, timeout=20)
        r.raise_for_status()
        m = re.search(r'href="(https://download\d+\.mediafire\.com/[^"]+)"', r.text)
        if m:
            return m.group(1)
    except Exception as e:
        log.error("mediafire resolve failed for %s: %s", page_url, e)
    return None


def _unpack_packer(html: str) -> str:
    """Unpack Dean Edwards p,a,c,k,e,r obfuscated JS if present."""
    m = re.search(
        r"eval\(function\(p,a,c,k,e,d\)\{.*?\}\('(.*?)',(\d+),(\d+),'(.*?)'\.split\('\|'\)",
        html,
        re.S,
    )
    if not m:
        return ""
    p, a, c_cnt, k = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4).split("|")
    chars = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

    def base_n(num: int) -> str:
        if num == 0:
            return "0"
        res = []
        while num:
            res.append(chars[num % a])
            num //= a
        return "".join(reversed(res))

    d = {}
    for i in range(c_cnt - 1, -1, -1):
        key = base_n(i)
        d[key] = k[i] if i < len(k) and k[i] else key
    return re.sub(r"\b\w+\b", lambda match: d.get(match.group(0), match.group(0)), p)


def resolve_mp4upload(page_url: str) -> Optional[str]:
    """Resolve an mp4upload.com page URL to a direct .mp4 stream URL."""
    client = _get_client()
    try:
        vid_id = page_url.rstrip("/").split("/")[-1]
        embed_url = f"https://www.mp4upload.com/embed-{vid_id}.html"
        r = client.get(embed_url, headers={**HEADERS, "Referer": page_url}, timeout=15)
        html = r.text
        if "File was deleted" in html or "File Not Found" in html:
            return None

        unpacked = _unpack_packer(html)
        search_in = unpacked + "\n" + html

        m = re.search(r'sources:\s*\[\s*\{[^}]*file\s*:\s*["\']([^"\']+\.mp4[^"\']*)["\']', search_in)
        if m:
            return m.group(1)

        m = re.search(r'player\.src\(["\']([^"\']+\.mp4[^"\']*)["\']', search_in)
        if m:
            return m.group(1)

        m = re.search(r'["\'](https?://[^"\']*mp4upload\.com[^"\']+\.mp4[^"\']*)["\']', search_in)
        if m:
            return m.group(1)
    except Exception as e:
        log.error("mp4upload resolve failed for %s: %s", page_url, e)
    return None


def resolve_uqload(page_url: str) -> Optional[str]:
    """Resolve a uqload.io / uqload.is / uqload.com page URL to a direct .mp4 or .m3u8 URL."""
    client = _get_client()
    try:
        r = client.get(page_url, headers={**HEADERS, "Referer": "https://uqload.io/"}, timeout=15)
        html = r.text
        if "File was deleted" in html or "File Not Found" in html:
            return None

        unpacked = _unpack_packer(html)
        search_in = unpacked + "\n" + html

        m = re.search(r'sources:\s*\[\s*\{?\s*(?:file\s*:\s*)?["\']([^"\']+\.(?:m3u8|mp4)[^"\']*)["\']', search_in)
        if m:
            return m.group(1)

        m = re.search(r'https?://[^\s"\'<>]+\.(?:m3u8|mp4)[^\s"\'<>]*', search_in)
        if m:
            return m.group(0)
    except Exception as e:
        log.error("uqload resolve failed for %s: %s", page_url, e)
    return None


def resolve_vidmoly(page_url: str) -> Optional[str]:
    """Resolve a vidmoly.me / vidmoly.to page URL to a direct .m3u8 or .mp4 URL."""
    try:
        vid_id = page_url.rstrip("/").split("/")[-1].replace(".html", "")
        embed_url = f"https://vidmoly.to/embed-{vid_id}.html"
        r = cffi_requests.get(embed_url, impersonate="chrome", headers={"Referer": page_url}, timeout=15)
        html = r.text
        if "File was deleted" in html or "File Not Found" in html:
            return None
        m = re.search(r'sources:\s*\[\s*\{[^}]*file\s*:\s*["\']([^"\']+\.(?:m3u8|mp4)[^"\']*)["\']', html)
        if m:
            return m.group(1)
        m = re.search(r'https?://[^\s"\'<>]+\.(?:m3u8|mp4)[^\s"\'<>]*', html)
        if m:
            return m.group(0)
    except Exception as e:
        log.error("vidmoly resolve failed for %s: %s", page_url, e)
    return None


def resolve_streamtape(page_url: str) -> Optional[str]:
    """Resolve a streamtape.to / streamtape.com embed/video URL to a direct MP4 URL."""
    try:
        r = cffi_requests.get(page_url, impersonate="chrome", timeout=15)
        if r.status_code == 404 or "Video not found" in r.text:
            return None
        m = re.search(
            r"getElementById\(['\"]robotlink['\"]\)\.innerHTML\s*=\s*['\"]([^'\"]+)['\"]\s*\+\s*\(['\"]([^'\"]+)['\"]\)(?:\.substring\((\d+)\))?",
            r.text,
        )
        if m:
            part1, part2 = m.group(1), m.group(2)
            skip = int(m.group(3)) if m.group(3) else 0
            url = "https:" + part1 + part2[skip:]
            return url + "&stream=1" if "stream=1" not in url else url
    except Exception as e:
        log.error("streamtape resolve failed for %s: %s", page_url, e)
    return None


def resolve_highstream(page_url: str) -> Optional[str]:
    """Resolve a highstream.tv embed URL to a direct .m3u8 or .mp4 URL."""
    try:
        r = cffi_requests.get(page_url, impersonate="chrome", timeout=15)
        if r.status_code == 404:
            return None
        search_in = _unpack_packer(r.text) + "\n" + r.text
        m = re.search(r'https?://[^\s"\'<>]+\.(?:m3u8|mp4)[^\s"\'<>]*', search_in)
        if m:
            return m.group(0)
    except Exception as e:
        log.error("highstream resolve failed for %s: %s", page_url, e)
    return None


def resolve_url(url: str) -> Optional[str]:
    """
    Resolve a witanime:// token or a host page URL to the best direct download URL.
    If the host itself has no direct resolver (e.g. workupload/linkbox), returns the host page URL.
    """
    direct, _ = resolve_with_headers(url)
    return direct


def resolve_with_headers(url: str) -> tuple[Optional[str], dict[str, str]]:
    """
    Resolve a witanime:// token or host page URL to `(direct_url, request_headers)`.
    """
    req_headers: dict[str, str] = {"User-Agent": HEADERS["User-Agent"]}
    if url.startswith("witanime://"):
        host_url = resolve_witanime_gate(url)
        if not host_url:
            return None, req_headers
        url = host_url

    if url.startswith("a4sl://"):
        _, tok, ep_url = url.split("|", 2)
        try:
            origin = "/".join(ep_url.split("/", 3)[:3])
            r = cffi_requests.post(
                ep_url.split("?")[0] + "?a4sl_media=1",
                json={"token": tok},
                impersonate="chrome",
                headers={"Origin": origin, "Referer": ep_url},
                timeout=15,
            )
            if r.status_code == 200:
                host_url = (r.json() or {}).get("url")
                if host_url:
                    url = host_url
                else:
                    return None, req_headers
            else:
                return None, req_headers
        except Exception:
            return None, req_headers

    if url.startswith("animerco://"):
        link_page = url[len("animerco://"):]
        try:
            r = cffi_requests.get(link_page, impersonate="chrome", timeout=15)
            r.raise_for_status()
            soup = _soup(r.text)
            btn = soup.select_one("#link[data-safe]")
            if not btn:
                return None, req_headers
            safe = (btn.get("data-safe") or "").strip()
            url = base64.b64decode(safe).decode("utf-8")[::-1]
        except Exception:
            return None, req_headers

    if "mediafire.com" in url:
        return resolve_mediafire(url), req_headers
    if "mp4upload" in url:
        req_headers["Referer"] = url
        return resolve_mp4upload(url), req_headers
    if "uqload" in url:
        req_headers["Referer"] = "https://uqload.io/"
        return resolve_uqload(url), req_headers
    if "vidmoly" in url:
        req_headers["Referer"] = "https://vidmoly.to/"
        return resolve_vidmoly(url), req_headers
    if "streamtape" in url:
        req_headers["Referer"] = "https://streamtape.to/"
        return resolve_streamtape(url), req_headers
    if "highstream" in url:
        req_headers["Referer"] = "https://highstream.tv/"
        return resolve_highstream(url), req_headers
    return url, req_headers


# ── HELPERS ─────────────────────────────────────────────────────────────────

def _parse_ep_num(text: str) -> Optional[int]:
    """Extract episode number from URL slug or title text."""
    if not text:
        return None
    text = unquote(text)
    m = re.search(r'(?:الحلقة|watch/[^/]+/)[^\d]*(\d+)', text, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r'episode[^\d]*(\d+)/?$', text, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r'/(\d+)/?$', text)
    if m:
        return int(m.group(1))
    m = re.search(r'(\d+)', text)
    if m:
        return int(m.group(1))
    return None


# ── ANIME4UP FALLBACK ───────────────────────────────────────────────────────

ANIME4UP_SEARCH_URL = "https://anime4up.rest/"


def anime4up_find_episodes(anime_title: str) -> dict[int, str]:
    """
    Search anime4up.rest for `anime_title` and return `{episode_number: episode_url}`.
    """
    try:
        r = cffi_requests.get(
            ANIME4UP_SEARCH_URL,
            params={"search_param": "animes", "s": anime_title},
            impersonate="chrome",
            timeout=15,
        )
        r.raise_for_status()
        soup = _soup(r.text)

        target = anime_title.strip().lower()
        chosen_url = None
        for a in soup.select(".anime-card-title h3 a, .anime-card-poster a"):
            href = (a.get("href") or "").strip()
            if not href:
                continue
            txt = a.get_text(strip=True).lower()
            if txt == target or target in txt:
                chosen_url = href
                break
            if chosen_url is None:
                chosen_url = href

        if not chosen_url:
            return {}

        r_anime = cffi_requests.get(chosen_url, impersonate="chrome", timeout=15)
        r_anime.raise_for_status()
        s_anime = _soup(r_anime.text)

        ep_map: dict[int, str] = {}
        for a in s_anime.select('a[href*="/episode/"]'):
            ep_url = (a.get("href") or "").strip()
            if not ep_url:
                continue
            num = _parse_ep_num(ep_url) or _parse_ep_num(a.get_text(strip=True))
            if num is not None and num not in ep_map:
                ep_map[num] = ep_url
        return ep_map
    except Exception as e:
        log.warning("anime4up_find_episodes failed for %r: %s", anime_title, e)
        return {}


def anime4up_episode_links(ep_url: str) -> list[dict]:
    """
    Parse download links from an anime4up episode page into `[{server, quality, lang, url}]`.
    """
    try:
        r = cffi_requests.get(ep_url, impersonate="chrome", timeout=15)
        r.raise_for_status()
        soup = _soup(r.text)
        links = []
        for tr in soup.select("table.table tbody tr, table.table tr"):
            tds = tr.select("td")
            a = tr.select_one("a[href], a[data-a4sl-download]")
            if not a or len(tds) < 3:
                continue
            href = (a.get("href") or "").strip()
            if not href:
                tok = (a.get("data-a4sl-download") or "").strip()
                if tok:
                    href = f"a4sl://|{tok}|{ep_url}"
            server = tds[1].get_text(strip=True) if len(tds) > 1 else ""
            quality = tds[2].get_text(strip=True) if len(tds) > 2 else ""
            lang = tds[3].get_text(strip=True) if len(tds) > 3 else ""
            if href:
                links.append({
                    "server": server,
                    "quality": quality,
                    "lang": lang,
                    "url": href,
                })
        return links
    except Exception as e:
        log.warning("anime4up_episode_links failed for %s: %s", ep_url, e)
        return []


# ── ANIMESILVER FALLBACK ────────────────────────────────────────────────────

ANIMESILVER_BASE = "https://www.animesilver.net"


def animesilver_find_episodes(anime_title: str) -> dict[int, str]:
    """
    Search animesilver.net for `anime_title` and return `{episode_number: episode_url}`.
    """
    try:
        r = cffi_requests.post(
            f"{ANIMESILVER_BASE}/searchq",
            data={"searchq": anime_title},
            impersonate="chrome",
            timeout=15,
        )
        r.raise_for_status()
        soup = _soup(r.text)

        target = anime_title.strip().lower()
        chosen_url = None
        for a in soup.select('a[href*="/anime/"]'):
            href = (a.get("href") or "").strip()
            if not href:
                continue
            txt = a.get_text(strip=True).lower()
            if txt == target or target in txt:
                chosen_url = href
                break
            if chosen_url is None:
                chosen_url = href

        if not chosen_url:
            return {}

        r_anime = cffi_requests.get(chosen_url, impersonate="chrome", timeout=15)
        r_anime.raise_for_status()
        s_anime = _soup(r_anime.text)

        ep_map: dict[int, str] = {}
        for a in s_anime.select('a[href*="/watch/"]'):
            ep_url = (a.get("href") or "").strip()
            if not ep_url:
                continue
            num = _parse_ep_num(ep_url) or _parse_ep_num(a.get_text(strip=True))
            if num is not None and num not in ep_map:
                ep_map[num] = ep_url
        return ep_map
    except Exception as e:
        log.warning("animesilver_find_episodes failed for %r: %s", anime_title, e)
        return {}


def _infer_quality_from_url(url: str) -> str:
    low = url.lower()
    if "fhd" in low or "1080" in low:
        return "FHD 1080p"
    if "sd" in low or "480" in low:
        return "SD 480p"
    return "HD 720p"


def animesilver_episode_links(ep_url: str) -> list[dict]:
    """
    Parse base64-encoded `data-src` server links from an animesilver.net watch page.
    """
    try:
        r = cffi_requests.get(ep_url, impersonate="chrome", timeout=15)
        r.raise_for_status()
        soup = _soup(r.text)
        links = []
        seen = set()

        def _add_url(u: str):
            u = u.strip()
            if not u or u in seen:
                return
            seen.add(u)
            srv = (
                "mediafire" if "mediafire.com" in u
                else "mp4upload" if "mp4upload" in u
                else "uqload" if "uqload" in u
                else "streamtape" if "streamtape" in u
                else "highstream" if "highstream" in u
                else "other"
            )
            links.append({
                "server": srv,
                "quality": _infer_quality_from_url(u),
                "lang": "Subbed",
                "url": u,
            })

        for el in soup.select("[data-src]"):
            b64 = (el.get("data-src") or "").strip()
            if not b64:
                continue
            try:
                dec = base64.b64decode(b64).decode("utf-8", errors="replace")
            except Exception:
                continue
            if "md=" in dec:
                md_b64 = dec.split("md=", 1)[1].split("&", 1)[0]
                try:
                    payload = json.loads(base64.b64decode(md_b64).decode("utf-8", errors="replace"))
                    urls = payload.values() if isinstance(payload, dict) else payload if isinstance(payload, list) else []
                    for u in urls:
                        if isinstance(u, str):
                            _add_url(u)
                except Exception:
                    pass
            elif dec.startswith("http") and "animesilver.net/embed" not in dec:
                _add_url(dec)

        return links
    except Exception as e:
        log.warning("animesilver_episode_links failed for %s: %s", ep_url, e)
        return []


# ── ANIMERCO FALLBACK ───────────────────────────────────────────────────────

ANIMERCO_BASE = "https://jet.animerco.org"


def animerco_find_episodes(anime_title: str) -> dict[int, str]:
    """
    Search jet.animerco.org for `anime_title` and return `{episode_number: episode_url}`.
    """
    try:
        r = cffi_requests.get(
            f"{ANIMERCO_BASE}/",
            params={"s": anime_title},
            impersonate="chrome",
            timeout=15,
        )
        r.raise_for_status()
        soup = _soup(r.text)

        target = anime_title.strip().lower()
        chosen_url = None
        for a in soup.select('a[href*="/animes/"]'):
            href = (a.get("href") or "").strip()
            if not href or href.rstrip("/") == f"{ANIMERCO_BASE}/animes":
                continue
            txt = a.get_text(strip=True).lower()
            if txt == target or target in txt:
                chosen_url = href
                break
            if chosen_url is None:
                chosen_url = href

        if not chosen_url:
            return {}

        r_anime = cffi_requests.get(chosen_url, impersonate="chrome", timeout=15)
        r_anime.raise_for_status()
        s_anime = _soup(r_anime.text)

        season_urls = [
            (a.get("href") or "").strip()
            for a in s_anime.select('a[href*="/seasons/"]')
            if (a.get("href") or "").strip().rstrip("/") != f"{ANIMERCO_BASE}/seasons"
        ]
        pages_to_scan = list(dict.fromkeys(season_urls)) if season_urls else [chosen_url]

        ep_map: dict[int, str] = {}
        for page_url in pages_to_scan:
            rp = cffi_requests.get(page_url, impersonate="chrome", timeout=15)
            rp.raise_for_status()
            sp = _soup(rp.text)
            for a in sp.select('a[href*="/episodes/"]'):
                ep_url = (a.get("href") or "").strip()
                if not ep_url or ep_url.rstrip("/") == f"{ANIMERCO_BASE}/episodes":
                    continue
                num = _parse_ep_num(ep_url) or _parse_ep_num(a.get_text(strip=True))
                if num is not None and num not in ep_map:
                    ep_map[num] = ep_url
        return ep_map
    except Exception as e:
        log.warning("animerco_find_episodes failed for %r: %s", anime_title, e)
        return {}


def animerco_episode_links(ep_url: str) -> list[dict]:
    """
    Parse download table links from a jet.animerco.org episode page.
    """
    try:
        r = cffi_requests.get(ep_url, impersonate="chrome", timeout=15)
        r.raise_for_status()
        soup = _soup(r.text)
        links = []
        for tr in soup.select("table tr"):
            tds = tr.select("td")
            a = tr.select_one('a[href*="/links/"]')
            if not a or len(tds) < 3:
                continue
            href = (a.get("href") or "").strip()
            img = tds[1].select_one("img") if len(tds) > 1 else None
            server = (
                (img.get("alt") or img.get("src") or "").strip()
                if img
                else tds[1].get_text(strip=True)
            ) or "animerco"
            quality = tds[2].get_text(strip=True) if len(tds) > 2 else "HD 720p"
            lang = tds[3].get_text(strip=True) if len(tds) > 3 else "Subbed"
            if href:
                links.append({
                    "server": server,
                    "quality": quality,
                    "lang": lang,
                    "url": f"animerco://{href}",
                })
        return links
    except Exception as e:
        log.warning("animerco_episode_links failed for %s: %s", ep_url, e)
        return []


# ── BLKOM.COM FALLBACK (USER-SUPPLIED CF_CLEARANCE) ─────────────────────────

BLKOM_BASE = "https://blkom.com"
BLKOM_SESSION_FILE = "blkom_session.json"
_blkom_session: dict[str, str] = {
    "cf_clearance": "",
    "user_agent": HEADERS["User-Agent"],
}
_blkom_lock = threading.Lock()


def _load_blkom_session() -> None:
    try:
        with open(BLKOM_SESSION_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("cf_clearance"):
            _blkom_session["cf_clearance"] = str(data["cf_clearance"]).strip()
            if data.get("user_agent"):
                _blkom_session["user_agent"] = str(data["user_agent"]).strip()
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("Failed to load %s: %s", BLKOM_SESSION_FILE, e)


_load_blkom_session()


def set_blkom_session(cf_clearance: str, user_agent: str = "") -> dict[str, str]:
    _blkom_session["cf_clearance"] = cf_clearance.strip()
    if user_agent.strip():
        _blkom_session["user_agent"] = user_agent.strip()
    try:
        with open(BLKOM_SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump(_blkom_session, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.warning("Failed to save %s: %s", BLKOM_SESSION_FILE, e)
    return get_blkom_status()


def capture_blkom_token_via_browser(timeout_sec: int = 120) -> dict[str, str]:
    """
    Open a visible Chrome/Edge window to blkom.com so the user can complete
    the Cloudflare challenge, then automatically capture `cf_clearance` and User-Agent.
    """
    with _blkom_lock:
        from selenium import webdriver

        driver = None
        try:
            try:
                opts = webdriver.ChromeOptions()
                opts.add_argument("--disable-blink-features=AutomationControlled")
                driver = webdriver.Chrome(options=opts)
            except Exception:
                opts = webdriver.EdgeOptions()
                opts.add_argument("--disable-blink-features=AutomationControlled")
                driver = webdriver.Edge(options=opts)

            driver.get(f"{BLKOM_BASE}/")
            deadline = time.time() + timeout_sec
            while time.time() < deadline:
                for c in driver.get_cookies():
                    if c.get("name") == "cf_clearance" and c.get("value"):
                        ua = driver.execute_script("return navigator.userAgent;") or HEADERS["User-Agent"]
                        return set_blkom_session(c["value"], ua)
                time.sleep(1)
            raise TimeoutError("Timed out waiting for cf_clearance cookie")
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass


def get_blkom_status() -> dict[str, str]:
    return {
        "configured": bool(_blkom_session["cf_clearance"]),
        "user_agent": _blkom_session["user_agent"],
    }


def _blkom_get(url: str, params: dict | None = None):
    if not _blkom_session["cf_clearance"]:
        raise PermissionError("blkom.com requires cf_clearance cookie")
    r = cffi_requests.get(
        url,
        params=params,
        cookies={"cf_clearance": _blkom_session["cf_clearance"]},
        headers={"User-Agent": _blkom_session["user_agent"], "Referer": f"{BLKOM_BASE}/"},
        impersonate="chrome",
        timeout=15,
    )
    if r.status_code == 403:
        raise PermissionError("blkom.com cf_clearance expired or invalid (403)")
    r.raise_for_status()
    return r


def blkom_find_episodes(anime_title: str) -> dict[int, str]:
    """
    Search blkom.com for `anime_title` using the user-supplied `cf_clearance` cookie.
    """
    r = _blkom_get(f"{BLKOM_BASE}/search", params={"query": anime_title})
    soup = _soup(r.text)

    target = anime_title.strip().lower()
    chosen_url = None
    for a in soup.select('a[href*="/anime/"]'):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        if href.startswith("/"):
            href = BLKOM_BASE + href
        txt = a.get_text(strip=True).lower()
        if txt == target or target in txt:
            chosen_url = href
            break
        if chosen_url is None:
            chosen_url = href

    if not chosen_url:
        return {}

    r_anime = _blkom_get(chosen_url)
    s_anime = _soup(r_anime.text)
    ep_map: dict[int, str] = {}
    for a in s_anime.select('a[href*="/watch/"], a[href*="/episode/"]'):
        ep_url = (a.get("href") or "").strip()
        if not ep_url:
            continue
        if ep_url.startswith("/"):
            ep_url = BLKOM_BASE + ep_url
        num = _parse_ep_num(ep_url) or _parse_ep_num(a.get_text(strip=True))
        if num is not None and num not in ep_map:
            ep_map[num] = ep_url
    return ep_map


def blkom_episode_links(ep_url: str) -> list[dict]:
    """
    Parse download links from a blkom.com episode page.
    """
    r = _blkom_get(ep_url)
    soup = _soup(r.text)
    links = []
    seen = set()
    for a in soup.select('a[href*="blkom"], a[href*="mediafire"], a[href*="mp4upload"], a[href*="uqload"], a[href*=".mp4"]'):
        href = (a.get("href") or "").strip()
        if not href or href in seen or "/watch/" in href or "/anime/" in href:
            continue
        seen.add(href)
        txt = a.get_text(" ", strip=True)
        srv = (
            "mediafire" if "mediafire.com" in href
            else "mp4upload" if "mp4upload" in href
            else "uqload" if "uqload" in href
            else "blkom"
        )
        links.append({
            "server": srv,
            "quality": _infer_quality_from_url(href + " " + txt),
            "lang": "مترجم",
            "url": href,
        })
    return links
