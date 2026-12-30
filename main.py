import asyncio
import csv
import logging
import os
import re
from collections import deque
from contextlib import asynccontextmanager
from http import HTTPStatus
from logging.handlers import RotatingFileHandler
from pathlib import Path

import aiohttp
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
STATE_DIR = BASE_DIR / "data"
STATE_DIR.mkdir(exist_ok=True)
DB_FILE = STATE_DIR / "contacts.csv"
CFG_FILE = BASE_DIR / "config.json"

PLACES_API_URL = "https://places.googleapis.com/v1/places:searchText"
PAGE_SIZE = 20
PLACES_ATTEMPTS = 3
PLACES_RETRY_STATUSES = {
    HTTPStatus.TOO_MANY_REQUESTS,
    HTTPStatus.INTERNAL_SERVER_ERROR,
    HTTPStatus.BAD_GATEWAY,
    HTTPStatus.SERVICE_UNAVAILABLE,
    HTTPStatus.GATEWAY_TIMEOUT,
}

class Config(BaseModel):
    search_terms: str = ""
    locations: str = ""
    max_results: int = Field(20, ge=0)
    concurrency: int = Field(5, ge=1, le=10)


FIELDS = [
    "Company", "Email", "Phone", "Website", "Category",
    "Address", "Rating", "Reviews", "Maps URL",
]
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}\b")
CONTACT_PATHS = ("contact", "about", "contact-us", "kontakt", "epikoinonia")


def load_config() -> dict:
    try:
        return Config.model_validate_json(CFG_FILE.read_text()).model_dump()
    except (OSError, ValidationError):
        return Config().model_dump()


class MemoryHandler(logging.Handler):
    def __init__(self, capacity=50):
        super().__init__()
        self.buffer = deque(maxlen=capacity)

    def emit(self, record):
        self.buffer.append(self.format(record))


log_handler = MemoryHandler()
log = logging.getLogger("scraper")
log.setLevel(logging.INFO)
log.addHandler(log_handler)
log.addHandler(
    RotatingFileHandler(STATE_DIR / "scraper.log", maxBytes=1_000_000, backupCount=3)
)
logging.getLogger("uvicorn.access").setLevel(logging.ERROR)


def _places_headers(api_key: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": (
            "places.id,places.displayName,places.primaryType,places.formattedAddress,"
            "places.nationalPhoneNumber,places.websiteUri,places.rating,"
            "places.userRatingCount,places.googleMapsUri,nextPageToken"
        ),
    }


async def _fetch_page(
    session: aiohttp.ClientSession, api_key: str, body: dict
) -> dict | None:
    for attempt in range(PLACES_ATTEMPTS):
        last_attempt = attempt == PLACES_ATTEMPTS - 1
        try:
            async with session.post(
                PLACES_API_URL, json=body, headers=_places_headers(api_key)
            ) as resp:
                if resp.status == HTTPStatus.OK:
                    return await resp.json()
                if resp.status == HTTPStatus.FORBIDDEN:
                    log.warning("Invalid API key or Places API not enabled.")
                    return None
                if resp.status in PLACES_RETRY_STATUSES and not last_attempt:
                    delay = 2**attempt
                    log.warning(
                        "Places API returned %s; retrying in %ds.",
                        resp.status,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                if resp.status == HTTPStatus.TOO_MANY_REQUESTS:
                    log.warning("Rate limited. Try again later.")
                else:
                    log.warning("Places API error %s", resp.status)
                return None
        except (TimeoutError, aiohttp.ClientError) as e:
            if not last_attempt:
                delay = 2**attempt
                log.warning(
                    "Places API request failed: %s; retrying in %ds.", e, delay
                )
                await asyncio.sleep(delay)
                continue
            log.warning("Places API request failed: %s", e)
            return None
        except ValueError as e:
            log.warning("Places API request failed: %s", e)
            return None
    return None


class Engine:
    def __init__(self):
        self.active = False
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._seen_urls: set[str] = set()
        if DB_FILE.exists():
            self._seen_urls = {
                r["Maps URL"] for r in self.read_leads() if r.get("Maps URL")
            }

    def read_leads(self) -> list[dict]:
        if not DB_FILE.exists():
            return []
        with DB_FILE.open(encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def _append(self, row: dict) -> None:
        empty = not DB_FILE.exists() or DB_FILE.stat().st_size == 0
        with DB_FILE.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            if empty:
                w.writeheader()
            w.writerow(row)

    def _rewrite(self, rows: list[dict]) -> None:
        tmp = DB_FILE.with_suffix(".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        tmp.replace(DB_FILE)

    def _done(self, task: asyncio.Task) -> None:
        if self._task is task:
            self._task = None
        if not task.cancelled() and (exc := task.exception()):
            log.error("Scraper crashed: %s", exc)

    def start(self, cfg: dict) -> bool:
        if self.active or (self._task and not self._task.done()):
            return False
        self._task = asyncio.create_task(self.run(cfg))
        self._task.add_done_callback(self._done)
        return True

    async def clear(self) -> None:
        await self.stop()
        async with self._lock:
            self._seen_urls.clear()
            DB_FILE.unlink(missing_ok=True)

    async def stop(self) -> None:
        self.active = False
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def run(self, cfg: dict) -> None:
        self.active = True
        try:
            await self._run(cfg)
        finally:
            self.active = False

    async def _run(self, cfg: dict) -> None:
        log.info("Starting scraper...")
        api_key = os.environ.get("PLACES_API_KEY", "").strip()
        if not api_key:
            log.info("No Google Places API key configured. Set PLACES_API_KEY.")
            return

        queries = [
            f"{t.strip()} {loc.strip()}"
            for t in cfg["search_terms"].split(",") if t.strip()
            for loc in cfg["locations"].split(",") if loc.strip()
        ]
        if not queries:
            log.info("No search queries configured.")
            return

        limit = int(cfg["max_results"])
        api_timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=api_timeout) as session:
            for q in queries:
                if not self.active:
                    break
                await self._search_places(session, api_key, q, limit)

        if not self.active:
            return

        async with self._lock:
            rows = self.read_leads()
        sites = [r for r in rows if r.get("Website") and not r.get("Email")]
        if not sites:
            log.info("Done.")
            return

        log.info("Enriching %d websites...", len(sites))
        sem = asyncio.Semaphore(int(cfg["concurrency"]))
        timeout = aiohttp.ClientTimeout(total=8)
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
        }
        async with (
            aiohttp.ClientSession(timeout=timeout, headers=headers) as session,
            asyncio.TaskGroup() as tg,
        ):
            for res in sites:
                tg.create_task(self._enrich(session, res, sem))

        async with self._lock:
            self._rewrite(rows)
        log.info("Done.")

    async def _search_places(
        self, session: aiohttp.ClientSession, api_key: str, q: str, limit: int
    ) -> None:
        page_token = None
        count = 0

        while self.active:
            if limit and count >= limit:
                break

            body = {
                "textQuery": q,
                "pageSize": min(PAGE_SIZE, limit - count) if limit else PAGE_SIZE,
            }
            if page_token:
                body["pageToken"] = page_token

            data = await _fetch_page(session, api_key, body)
            if data is None:
                return

            places = data.get("places", [])
            if not places:
                break

            page_info = "next" if page_token else "initial"
            log.info(
                "Searching: %s (%s page, %d results)", q, page_info, len(places)
            )
            for place in places:
                if not self.active:
                    return
                if limit and count >= limit:
                    break

                maps_url = (place.get("googleMapsUri") or "").rstrip("/")
                dedupe_key = maps_url or place.get("id", "")
                async with self._lock:
                    if dedupe_key and dedupe_key in self._seen_urls:
                        continue
                    if dedupe_key:
                        self._seen_urls.add(dedupe_key)

                    res = {
                        "Company": (place.get("displayName") or {}).get("text", ""),
                        "Category": place.get("primaryType", ""),
                        "Address": place.get("formattedAddress", ""),
                        "Phone": place.get("nationalPhoneNumber", ""),
                        "Website": (place.get("websiteUri") or "").rstrip("/"),
                        "Email": "",
                        "Rating": str(place.get("rating", "")),
                        "Reviews": str(place.get("userRatingCount", "")),
                        "Maps URL": maps_url,
                    }
                    self._append(res)

                count += 1
                log.info("Captured: %s", res["Company"])

            page_token = data.get("nextPageToken")
            if not page_token:
                break

    async def _enrich(
        self,
        session: aiohttp.ClientSession,
        res: dict,
        sem: asyncio.Semaphore,
    ) -> None:
        async with sem:
            if not self.active:
                return
            base = res["Website"]
            urls = dict.fromkeys(
                [base] + [f"{base.rstrip('/')}/{p}" for p in CONTACT_PATHS]
            )
            for url in urls:
                if not self.active:
                    return
                try:
                    async with session.get(url, allow_redirects=True) as resp:
                        if resp.status != HTTPStatus.OK:
                            continue
                        html = await resp.text(errors="ignore")
                    if m := EMAIL_RE.search(html):
                        res["Email"] = m.group(0).lower()
                        break
                except (TimeoutError, aiohttp.ClientError) as e:
                    log.debug("Fetch failed for %s: %s", url, e)
            log.info(
                "Enriched: %s %s",
                res.get("Company", base),
                "✓" if res.get("Email") else "—",
            )


engine = Engine()


@asynccontextmanager
async def lifespan(app):
    yield
    await engine.stop()


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/status")
async def status():
    async with engine._lock:
        leads = engine.read_leads()
    return {
        "running": engine.active,
        "leads": leads,
        "logs": list(log_handler.buffer),
        "config": load_config(),
    }


@app.post("/control/{action}")
async def control(action: str):
    match action:
        case "start":
            engine.start(load_config())
        case "stop":
            engine.active = False
        case "clear":
            await engine.clear()
            log_handler.buffer.clear()
            log.info("Results cleared.")
        case _:
            return JSONResponse(
                {"error": f"Unknown action: {action}"}, status_code=400
            )
    return {"success": True}


@app.post("/config")
async def save_config(cfg: Config):
    CFG_FILE.write_text(cfg.model_dump_json())
    return {"success": True}


@app.get("/download")
async def download():
    async with engine._lock:
        if not DB_FILE.exists():
            return JSONResponse({"error": "No data yet"}, status_code=404)
    return FileResponse(DB_FILE, filename="contacts.csv", media_type="text/csv")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
    )
