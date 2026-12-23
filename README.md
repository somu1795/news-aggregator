<div align="center">
  <h1>News Aggregator</h1>
  <p>
    A production-ready, containerized news aggregator application built with FastAPI and Redis.
  </p>
</div>

---

## Features
- **Fast & Asynchronous**: Built with FastAPI for high performance.
- **Background Refresh**: A dedicated `refresher` service fetches feeds on a schedule and publishes a snapshot to **Redis**. User requests never trigger upstream fetches, so traffic spikes don't reach the news sources.
- **High Concurrency Ready**: Each API worker serves an in-memory copy of the snapshot, re-synced from Redis every few seconds, and keeps serving it through Redis or upstream outages.
- **Regional News Without a Home-Country Bias**: Tabs for Asia, Europe, the Americas, Africa and Oceania, each built from that region's own local news (Google News local editions' national sections, BBC regional feeds and about 65 local outlets from Japan, Korea and Taiwan to the Baltics, the Caribbean, North Africa and the Pacific, such as the Japan Times, Yonhap, ANSA, Yle, MercoPress, Daily Maverick, ABC and RNZ Pacific). Every tab keeps the same mix: 75% news (that region's, or all regions equally on the home page), 15% science and 10% Hacker News.
- **Topic Tabs**: Every region can be filtered to uplifting, tech, science, nature, culture or sport news. A small model (`bge-small-en-v1.5`, fine-tuned on a GPU by `tagger/finetune.py` on 56,000 feed-labelled headlines) runs on the host's Intel NPU in its own `tagger` container (or on the CPU without one). It's trained on labels the feeds themselves imply (a Sports section is sport) and retrains itself daily on every headline it has stored.
- **Article Summaries**: The top 20 stories of every tab get a short summary, shown in place under the headline; its **snap** button saves the headline and summary as an image to share (it can be turned off in the advanced row). A `summarizer` service extracts each article's text and has an LLM (Ollama, e.g. on a GPU machine on your network) summarize it. Sites whose bot checks refuse plain requests are read with an isolated headless browser (`browser`, behind a public-only proxy); otherwise from the feed's own text or an archive.ph snapshot. Optional: set `SUMMARIZER_LLM_URL` in `.env`.
- **Search**: `[/]search` (or the `/` key) searches every tab's headlines and summaries as you type, entirely in the browser: opening it loads every tab's headlines in one request, then results update on every keystroke, each labelled with the tabs it's in. Results are stories: the same story from several outlets, tabs or days is one result, its other headlines listed under it. Older headlines from the archive join the same list (headline matches first, then summary matches, each newest first), 50 stories at a time, with a "more headlines" link for the next 50: searched on the server once typing pauses for 60 ms (in an index the refresher writes and the app's workers share in memory: about 0.2 ms a search), with misspelled words searched as the closest known word (`SEARCH_TYPO_FALLBACK`). Searches aren't written to the access logs.
- **World Heatmap**: The `heatmap` page shows a dot-matrix world map, blue for calm news and orange for stressful, judged on the tone of a country's stories rather than how many it gets, so thinly covered countries stay dim instead of looking calm. A red dot marks a country whose news jumps against its own past, usually within hours. It's built from every fetched headline by a separate `heatmap` service: if that stops, the site carries on and the map shows its age. It reflects English-language coverage, not how safe a place is.
- **One Item per Story**: When several outlets cover the same story under different headlines, a tab shows it once, with "+N sources" opening the others. A second small model on the NPU (`multilingual-e5-small`) recognises the same story, also across languages.
- **Reading Controls**: Sort each tab by the default mix (each feed's ranking, interleaved by weight; a headline leaves the top 10 after two hours there), newest, oldest or random; an *advanced* row has **reset** (back to the defaults), **install** (installs the site as an app; it has a web app manifest and icons) **site icons** (each website's icon before its headlines, served from the site's own domain) **snap** (saves a headline and its summary as an image, to share; it cycles image, url, text and off: the image alone, or with its link, or with the headline and its link, copied and given to the share sheet as the caption) **auto refresh** (off, 5m, 15m, 30m or 1h; refreshes the open tab while it's visible) and **back action** (whether Back leaves the site, the default, or returns to the last tab).
- **The Sky in the Header**: The moon's phase, drawn in pixels, as it looks from where the visitor is (their rough position from Cloudflare): tilted as they'd see it and turning through the night, sunk behind a horizon once set, beside a small sun by day, stars at night, the brightest planet, a meteor shower's streaks while one peaks, and lunar and solar eclipses as they happen there. Its tooltip gives the next moon and sun rise or set. All worked out in the browser (`app/static/sky.js`). Clicking it opens the **moon page**: the moon now (phase, age, distance, rise and set), its orbit around Earth in 3D with Earth and the moon as seen from the visitor's place (drag to turn it), its phase, and the next 30 days.
- **Configurable Sources and Weighting**: Regions, topics, their feeds and each feed's share, the site's name and the summary prompts are in the `config/` folder; the page's tabs follow it, and another site can run the same code with its own folder.
- **Balanced, Fresh Mix**: Sources are interleaved by weight so every part of the page has the configured mix; stale items, duplicates and over-represented publishers are dropped. Each refresh starts the mix with a random source, and a headline leaves a tab's top 10 after two hours there, so the top changes through the day; a topic tab shows at most 4 headlines about one subject.
- **Resilient Fetching**: Automatically retries failed requests to RSS feeds; a failed refresh keeps the previous headlines.
- **Publisher Links with a Fallback**: Google News links are resolved to the publisher's URL by the custom resolver; an independent fallback decoder takes over only for links the custom resolver fails on.
- **Rate Limited**: 100 requests/minute per real client IP by default, shared across all workers and safe against spoofed headers.
- **Containerized & Production-Ready**: Fully containerized with a production-optimized **Docker** build for a small, secure, and fast-starting image.
- **Orchestrated with Docker Compose**: Services are managed with a single `docker-compose.yml` file for easy setup and deployment.
- **Secure by Default**: Runs as a non-root user inside the container and uses an internal reverse proxy (**Caddy**) for load balancing.
- **Monitoring**: `/health` reports the headlines' age, and each service logs its refreshes, failed feeds and link resolution failures (see ARCHITECTURE.md).
- **Well-Tested**: Includes a suite of unit tests using `pytest` and `fakeredis`.

## Architecture Overview

The system is a set of services orchestrated by Docker Compose. An external reverse proxy (like Nginx or Traefik) is expected to handle TLS termination and route traffic to the internal **Caddy** service. Caddy load-balances requests across the **FastAPI/Uvicorn** API workers, which only read the latest headlines snapshot. A separate **refresher** service builds those snapshots every 5 minutes and stores them in **Redis**, which also holds the resolved-link cache and rate-limit counters. A **tagger** service tags headlines by topic for the topic views.

For the full details — diagram, how and when data is refreshed, link resolution and its fallback, rate limits, failure behaviour, logs and every tunable — see [ARCHITECTURE.md](ARCHITECTURE.md).

## Tech Stack

- **Backend**: FastAPI, Python 3.14.10 (Debian 13 "trixie" slim image)
- **Snapshot store, cache & rate limits**: Redis 8.10
- **Internal Proxy**: Caddy 2.11
- **Topic tagging**: bge-small-en-v1.5 on OpenVINO (Intel NPU), scikit-learn (CPU), SQLite
- **Site configuration**: YAML files in `config/` (regions, topics, sources, name, prompts)
- **Containerization**: Docker, Docker Compose
- **Testing**: Pytest, fakeredis, respx

## Getting Started

### Prerequisites

- Docker
- Docker Compose (v2+)
- For the tagger: an Intel NPU (`/dev/accel`, e.g. Core Ultra / Meteor Lake) is used if present. Set `RENDER_GID` in `.env` to `getent group render`'s id. Without one, remove the `devices` and `group_add` lines of the `tagger` service in `docker-compose.yml`; it then runs on the CPU.

### Installation

1.  **Clone the repository:**
    ```sh
    git clone https://github.com/your-username/news-aggregator.git
    cd news-aggregator
    ```

2.  **Configure your environment:**
    Copy the example environment file. This file contains all the necessary configuration variables.
    ```sh
    cp .env.example .env
    ```
    **Important:** You must edit `.env` and set `ALLOWED_HOSTS` to the domain name or IP address you will use to access the application. You should also set a secure `ADMIN_API_KEY`.

3.  **Build and start the services:**
    Instead of using raw docker-compose commands, use the provided robust management scripts which handle pre-flight checks, cleanup, and health verification:
    ```sh
    ./start.sh
    ```
    To stop the services gracefully:
    ```sh
    ./stop.sh
    ```

On this machine and the LAN the application is at `http://<this host>:7001` (or whichever port you set for `CADDY_HTTP_PORT`). The public site goes through the Cloudflare Tunnel (below).

## Cloudflare Tunnel (recommended)

The simplest public setup: no open ports, Cloudflare's DDoS protection, and the real client IP handled for you.

1. In Cloudflare Zero Trust, create a tunnel (Cloudflared, Docker) and copy its token.
2. Give it a public hostname (your site) with the service `http://caddy:7001`.
3. In `.env`, set `COMPOSE_PROFILES=cloudflare` and `CLOUDFLARE_TUNNEL_TOKEN=<token>`, then `docker compose up -d`. The `cloudflared` container connects out to Cloudflare.

Cloudflare sets `CF-Connecting-IP` to the visitor's IP and rejects requests that try to send their own, so the rate limit sees real IPs. Caddy adds HSTS and the other security headers itself.

To let Cloudflare answer most requests without reaching this server, add a cache rule (Caching → Cache Rules) for `/api/headlines`, `/api/search-index`, `/api/search` (keeping the query string in the cache key, the default), `/site-icon/*` and the icon files (`/manifest.webmanifest`, `/favicon.ico`, `/apple-touch-icon.png`, `/icon-192.png`, `/icon-512.png`): eligible for cache, edge TTL from the origin's Cache-Control header. Every response already says how long it stays fresh. The page's stylesheet and script (`/static/`) are cached without a rule. What is cached where, the settings it depends on (keep the caching level at Standard) and what happens after a deploy: ARCHITECTURE.md, §5, Caching.

## Configuration

Most configuration is managed via the `.env` file. See `.env.example` for a full list of available options and their descriptions.

What the site is about is in the `config/` folder: `site.yaml` (name, description, paywalled sites), `regions.yaml`, `topics.yaml`, `sources.yaml` (the feeds and their weights) and `prompts.yaml` (format and rules in [ARCHITECTURE.md §10](ARCHITECTURE.md#10-configuration-reference), and each file's header). It is mounted into the containers: after editing it run `docker compose restart app refresher summarizer`, no rebuild. To run your own site, copy the folder, edit it, and set `CONFIG_DIR` in `.env` to its path. Other tunables (timeouts, cache lifetimes, story grouping) are in `app/config.py`, the only place their defaults are written; a setting there can be set from `.env` only once `docker-compose.yml` passes it (by name) to the service that uses it, as it does for those in the table below.

| Variable           | Description                                                              | Default      |
| ------------------ | ------------------------------------------------------------------------ | ------------ |
| `ALLOWED_HOSTS`    | Comma-separated list of allowed hostnames. **Required.**                 | `localhost`  |
| `ENABLE_API_DOCS`  | Set to "true" to enable interactive API docs at `/docs`.                 | `false`      |
| `ADMIN_API_KEY`    | A secret key to protect administrative endpoints. **Required.**          | `changeme`   |
| `UVICORN_WORKERS`  | Uvicorn worker processes per container; keep equal to `APP_CPUS`.       | `4`          |
| `CADDY_HTTP_PORT`  | The port Caddy listens on (this machine and the LAN).                   | `7001`       |
| `API_RATE_LIMIT`   | Rate limit per client IP for `/`, `/api/headlines`, `/api/search-index` and `/api/search`. | `100/minute` |
| `APP_CPUS`         | Max CPU cores for each app container.                                    | `4`          |
| `APP_MEM_LIMIT`    | Max memory for each app container (e.g., `512m`, `2G`).                  | `2G`         |
| `RENDER_GID`       | Host group id owning the NPU (`getent group render`), for the tagger.    | `991`        |
| `HEATMAP_REDIS_PASSWORD` | Password of the heatmap worker's read-only Redis user. **Required.** Generate it the same way. | |
| `APP_REDIS_PASSWORD` | Password of the web app's own Redis user, which can't change the headlines. **Required.** Generate it the same way. | |
| `REDIS_PASSWORD`   | Password for Redis. **Required.** Generate with `openssl rand -hex 24`.  | none         |
| `SUMMARIZER_LLM_URL` | Ollama server for article summaries, e.g. `http://<host>:11434`; empty disables them. | empty |
| `SUMMARIZER_MODEL` | Ollama model for summaries and story pairs.                              | `gemma4:e4b` |
| `SUMMARY_TOP_N`    | The first N headlines of every tab get a summary.                        | `20`         |
| `DEFAULT_THEME`    | `light` or `dark`, for visitors who haven't toggled it with `d`.         | `light`      |
| `MAX_HEADLINES`    | Headlines per tab.                                                       | `100`        |
| `MAX_HEADLINE_AGE_HOURS` | Older headlines are dropped.                                       | `48`         |
| `MAX_PER_PUBLISHER` | At most this many headlines per publisher in a tab.                     | `3`          |
| `MAX_RELATED`      | Other outlets' headlines folded under a story.                           | `8`          |
| `REFRESH_INTERVAL_SECONDS` | How often the feeds are fetched.                                 | `300`        |
| `TOPIC_FEEDS_INTERVAL_SECONDS` | How often the topic feeds (Google News sections) are fetched. | `1800`       |

## Backup and Restore

For what needs reviewing and when (pinned versions, feeds, lists), see [MAINTENANCE.md](MAINTENANCE.md).

`scripts/backup.sh` runs daily at 03:30 UTC from the `pi` user's crontab and writes to `/mnt/media/app_bkp/news_aggregator` (its log, `backup.log`, is there too), readable by that user only. Each run saves a dated, compressed archive with a checksum:

- the **project folder** as it is: code, `.git` (including commits not pushed yet), `.env` (secrets: keep the backup disk private), and untracked notes;
- **Redis's** snapshot (`dump.rdb`: published views, summaries, resolved links, site icons, which sites need the browser);
- the **headline archive** (every published headline, link, summary and story, and each view's order hourly; copied with SQLite's online backup, before the tagger's: the archive records how far it has followed the tagger's story changes). It grows by a few MB a day, and so does each archive;
- the **tagger's** database (every stored headline, its labels, embeddings and story; the same way) and classifier.

The heatmap's database isn't backed up: it holds 30 days of derived data and can be rebuilt (MAINTENANCE.md).

Each database copy is checked with SQLite's `quick_check` before it's kept: a damaged tagger database fails the run (the older archives stay), a damaged headline archive is left out with a warning. The search index (`search-index.bin`) isn't backed up: the refresher writes it again within a minute.

It also saves each **Docker image** the stack runs on, once per version (`images/`), so a restore needs no downloads. It keeps the newest **8** archives and the images they use, and refuses to run if a destination folder is missing (an unmounted disk). Not backed up, as they rebuild themselves: the NPU compile cache, Byparr's GeoIP database, Caddy's volumes. Nothing is stopped: Redis saves in the background and the databases are copied while in use. A run takes about 20 seconds (about a minute and a half when images changed, compressing on every CPU); an archive is about 290 MB (Oct 31, 2026: the tagger's database is 400 MB of it), the images about 2.5 GB.

**Restore** on this machine or a new one (Docker installed; for the tagger's NPU, its driver and the `render` group: without `/dev/accel` the tagger runs on the CPU; Tailscale for the summarizer's LLM). Check the backup first: it changes nothing, and only then remove anything.

```bash
B=/mnt/media/app_bkp/news_aggregator
$B/restore.sh --check            # Checksums, both databases intact, every image there (~15 s)
docker compose down -v           # Only now, and only to replace this machine's install
$B/restore.sh                    # The latest archive into ~/news-aggregator
cd ~/news-aggregator && docker compose up -d   # Online: starts the Cloudflare Tunnel
```

It verifies the checksums and both databases, unpacks the project, loads the images, puts the data into fresh volumes and starts the stack **without the Cloudflare Tunnel**, so a restore never takes visitors before it's checked (and a second copy, a test or a new machine while the old one runs, never joins the live tunnel); its last lines say how to put it online (`ONLINE=1 restore.sh` starts the tunnel at once). Without an Intel NPU it writes a `docker-compose.override.yml` that starts the tagger on the CPU. If it fails, it removes what it created (folder, volumes, containers), so it can simply be run again. Give `restore.sh` an archive and a folder to restore an older one elsewhere; the folder and the project's volumes must not exist yet. For a copy beside the live site, also give it its own project and port: `PROJECT=na-restore CADDY_HTTP_PORT=17002 restore.sh <archive> <folder>`. Tested: a restore from the backup took 21 seconds, served the backed-up views and summaries at once, and the tagger kept its history and classifier. Backups made before the headline archive existed restore without one.

## Running Tests

The tests don't need Docker or a running Redis (they use `fakeredis` and `respx`). They also run in CI before images are built.

```sh
cd app
pip install -r requirements.txt && pip install -r requirements-dev.txt
python -m pytest
```

The pages' scripts (`app/static/retro.js`, `text.js`, `snap.js`, `settings.js`, `search.js`, `headermoon.js`, `sky.js` and `moonart.js`, and the moon page's `moon.js` and `earth.js`) are tested in jsdom, on the pages the server renders (`app/tests/page/`), and `sky.js`'s astronomy against JPL's ephemeris (`sky-reference.json`, see `scripts/sky-data.py`). Those tests run with the others when Node is installed and `npm ci` was run once in `app/tests/page`; without them that one test is skipped (in CI it fails instead).

The tagger's HTTP interface has one sample, `tagger/data/api_sample.json`: the app's tests check that it sends and reads exactly that, the tagger's that its routes take and answer it.

Dependencies are pinned in `app/requirements.txt`, with the hash of every file, generated from `app/requirements.in`. To change a dependency, edit `requirements.in` and run `pip-compile --generate-hashes --allow-unsafe --strip-extras requirements.in -o requirements.txt`.

The tagger has its own tests (a fake embedder, so no NPU or OpenVINO model needed):

```sh
cd tagger
pip install -r requirements.txt pytest
python -m pytest
```

So has the heatmap service:

```sh
cd heatmap
pip install -r requirements-dev.txt
python -m pytest
```

## Scaling for High Traffic

Because requests are served from memory and never fetch upstream, a single app container handles thousands of requests per second. Upstream load is constant (one refresh every 5 minutes) regardless of traffic.

1.  **Vertical Scaling (More Power to One Instance)**:
    -   In your `.env` file, raise `APP_CPUS` and set `UVICORN_WORKERS` to the same number. More workers than CPUs only adds memory use (measured: 4 workers on 4 CPUs ≈ 3,250 req/s, same as 9 workers, at half the memory).
    -   Increase `APP_MEM_LIMIT` as needed.

2.  **Horizontal Scaling (More Instances)**:
    -   The most effective way to scale is to run multiple instances of the `app` container. Docker Compose makes this easy:
        ```sh
        docker-compose up --build -d --scale app=3
        ```
    -   This will start 3 `app` containers, and Caddy will automatically load-balance traffic between them. All of them serve the same snapshot from Redis. Keep the `refresher` at a single replica.
```

## API Endpoints

- `GET /`: Serves the main page (minimalist retro design with region and topic tabs); JSON status only to clients that ask for JSON alone.
- `GET /robots.txt`, `GET /sitemap.xml`: For search engines. Search engines and AI assistants' search readers may crawl; AI training crawlers (GPTBot, ClaudeBot, CCBot, ...) are asked not to (`Content-Signal: search=yes, ai-train=no`). The sitemap lists the page. Built from the request's host, so no domain is hard-coded.
- `/archive` and `/retro` (old URLs) redirect to `/`.
- `GET /api/headlines?region=<view>&topic=<topic>`: Returns the latest snapshot for `all` (default) or a region (`asia`, `europe`, `americas`, `africa`, `oceania`), optionally for one topic (`uplifting`, `tech`, `science`, `nature`, `culture`, `sport`): `region`, `topic`, `data`, `fetched_at`, `expires_at`. 404 for an unknown region or topic; 503 with `Retry-After` only before that view's first refresh.
- `GET /api/search-index`: Every view's headlines in one response, for the page's search: `items` (each link once, with `views`, the views it's in), `fetched_at`, `expires_at`. 503 with `Retry-After` only before the first refresh.
- `GET /site-icon/<domain>`: A website's icon, when the refresher has cached it (404 otherwise).
- `GET /health`: Health check. Reports `healthy`, `degraded` (Redis down but still serving), or `unhealthy`, plus the headlines' age.
- `POST /admin/cache/clear`: Triggers an immediate refresh (requires `X-API-Key`; from this machine or the LAN only). Current headlines stay available meanwhile.

## Data Credits

The heatmap uses place names from [GeoNames](https://www.geonames.org/) (CC BY 4.0) and [world-countries](https://github.com/mledoze/countries) (ODbL; `heatmap/data/places.json` is derived from it and stays under that licence), and land shapes from [Natural Earth](https://www.naturalearthdata.com/) (public domain).
