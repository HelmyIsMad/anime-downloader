# Anime Downloader

A working Python prototype for searching and downloading anime episodes.

> **Status: not actively maintained.** This project is updated only when I need
> to use it myself. Expect it to break as the source sites change — and to stay
> broken until I need it again. No support or pull requests guaranteed.

## Related projects

More of my anime3rb downloader projects:

- **[anime3rb_downloader_V3](https://github.com/HelmyIsMad/anime3rb_downloader_V3)** —
  a JavaScript-based Chrome extension that downloads anime from anime3rb.com automatically
- **[Anime3rb_Downloader_V2.0](https://github.com/HelmyIsMad/Anime3rb_Downloader_V2.0)** —
  an anime3rb downloader TUI app: give it the link, set it aside, and it does the rest
- **[anime3rb.com-scripts](https://github.com/HelmyIsMad/anime3rb.com-scripts)** —
  JavaScript scripts for simple tasks on anime3rb.com

Two transports, one shape — `search -> pick -> transfer`:

| Path | Transport | Needs seeders? | Used for |
|---|---|---|---|
| **XDCC** (primary) | IRC + DCC, direct TCP | **no** | current + most back catalog |
| **Nyaa** (fallback) | BitTorrent via aria2 | yes | old shows nobody packs |

---

## XDCC (primary)

A bot holds the files and pushes them over a direct TCP connection. There is no
swarm: the bot is the source. It is the same SubsPlease release you would get
from the torrent, just delivered by one host.

```
1. GET nibl.co.uk/api/search?query=frieren
   -> {bot_name: "Gattsu", number: 14670, name: "...", size: "1.5G"}
2. IRC connect irc.rizon.net:6667, join the bot's channel (#subsplease)
3. PRIVMSG Gattsu :xdcc send #14670
4. bot replies with CTCP DCC SEND <file> <ip> <port> <size>
5. connect to that ip:port outbound and stream the bytes to disk
```

Note the direction: **the bot listens, you connect**. That means client-side
NAT/CGNAT is not a problem. DCC REVERSE is only needed when the *sender* cannot
accept connections.

### Usage

```powershell
# search NIBL, prefer 480p, fall back to any quality
.\.venv\Scripts\python.exe xdcc_dl.py --query "Sousou no Frieren" --episode 1 --quality 480

# skip search and request a known pack
.\.venv\Scripts\python.exe xdcc_dl.py --bot Gattsu --pack 14670
```

Downloads land in `downloads/xdcc/`.

### Data sources

- **NIBL** — `https://nibl.co.uk/api/search?query=<q>` returns JSON with
  `bot_name`, `number`, `name`, `size`, `episode_number`. Indexes many groups.
- **SubsPlease** — `https://subsplease.org/xdcc/search.php?search=<q>` returns a
  JS packlist (`p.k[i] = {b:"bot", n:pack, s:sizeMB, f:"filename"}`).

### Caveats

- **Bots enforce channel membership.** NIBL does not publish channels, so
  `xdcc_dl.py` carries a small `KNOWN_CHANNELS` map and retries other candidates
  when a bot answers "you must be on a known channel".
- Bots have queues and per-user pack limits; some are batch-only
  (`batch_enable` in the NIBL bot info).
- Availability by quality is uneven: SubsPlease packs Frieren S1E1 in **1080p
  only**, no 480p.
- Python XDCC tooling is thin — this is a ~250-line raw implementation, not a
  battle-tested library like aria2.

---

## Nyaa + aria2 (fallback)

```
search (Nyaa RSS) -> pick release -> select file inside torrent -> aria2 downloads it
```

`frieren_ep1.py` implements that, including `--select-file` so a single episode
can be pulled out of a 39 GiB batch.

### Usage

```powershell
# see what would be picked, download nothing
.\.venv\Scripts\python.exe frieren_ep1.py --quality 480 --dry-run

# download Frieren S1E1 at 480p
.\.venv\Scripts\python.exe frieren_ep1.py --quality 480

# other episodes / seasons / qualities
.\.venv\Scripts\python.exe frieren_ep1.py --episode 3 --season 2 --quality 1080
```

### Seeding reality (Frieren, Nov 2026)

Lower quality is **not** faster on a public tracker — it's less popular:

| Quality | Best release | Seeders | Size |
|---|---|---|---|
| 1080p | S1 batch (01-28) | 83 | 39.3 GiB |
| 1080p | S2 batch (01-10) | 195 | 13.7 GiB |
| 720p | S1 batch | 12 | 20.1 GiB |
| 480p | S1 batch | 1 | 10.4 GiB |
| 480p | S1E1 single | 5 (all ghosts) | 395 MiB |

The 480p single episode reported 5 seeders and delivered **0 bytes**. Pick by
what is actually seeded, not by what is smallest.

---

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install httpx
```

- Portable aria2: `tools/aria2-1.37.0-win-64bit-build1/aria2c.exe`
- ffmpeg 9.1: system-wide via winget (`Gyan.FFmpeg`)

## Verify a download

```powershell
.\.venv\Scripts\python.exe verify.py                     # newest .mkv anywhere under downloads/
.\.venv\Scripts\python.exe verify.py path\to\file.mkv    # specific file
```

Prints container, resolution, duration, audio and subtitle tracks, and fails if
the file isn't a plausible episode.

---

## TL;DR on `animdl`

`animdl` (1.7.27, last release early 2023) **cannot download anything as of Nov 2026**.
All 16 bundled providers were probed and every one fails:

| Provider | Status |
|---|---|
| `allanime` | Cloudflare 403 on `api.allanime.day` (even with TLS impersonation) |
| `animepahe` | `animepahe.ru` now serves a parked ad-redirect, not the site |
| `animixplay`, `animeout` | Cloudflare 403 |
| `9anime` | SSL EOF, domain dead |
| `crunchyroll`, `kamyroll`, `twist` | DNS failure, domains gone |
| `gogoanime`, `zoro`, `yugen`, `haho`, `kawaiifu`, `animekaizoku`, `hentaistream` | empty results |

Also dead: `api.consumet.org` (451 DMCA), `crunchy-cli` (archived 2024,
Crunchyroll went DRM-only).

## Next steps if this becomes an app

1. **Metadata**: AniList GraphQL (Jikan timed out from this network).
2. **Search**: NIBL for XDCC, Nyaa RSS as fallback; unify into one result type.
3. **Selection**: parse `SxxEyy` / `- NN` and quality tags; rank by transport
   health, not just by quality.
4. **Bot channels**: resolve bot -> channel properly (scrape the packlist page or
   keep a maintained map) so requests stop being denied.
5. **Queue + resume**: DCC has no resume; keep partial files and a manifest.
6. **Post-process**: ffmpeg remux to mp4, subtitle extraction.
7. **UI**: queue with per-episode progress and transport shown (XDCC / torrent).
