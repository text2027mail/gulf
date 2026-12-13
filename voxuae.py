#!/usr/bin/env python3
"""
VOX UAE showtime + seat-map tracker (v2).

Discovers Indian-language movies on the public VOX UAE showtimes page, pulls
their session lists from the VOX sessions API, then for each session opens the
public seat page and counts sold/available seats.

Sold seats are a proxy for tickets already purchased — not confirmed sales.
Gross is estimated from the Regular seat price shown on the seat page, with a
configurable fallback (default AED 50).

Usage:
    python voxuae.py                                # today, all Indian-language
    python voxuae.py --movie-id HO00015542          # single movie, today
    python voxuae.py --movie-id HO00015542 --date 2026-07-23
    python voxuae.py --date 2026-07-23 --movie "Kanguva"
    python voxuae.py -v                             # INFO logs
    python voxuae.py -vv                            # DEBUG (URLs + parse steps)
    python voxuae.py --dry-run                      # discover + sessions only

    Slow link / GitHub Actions:
    python voxuae.py -v --timeout 120 --retries 5
"""

from __future__ import annotations

import argparse
import logging
import re
import sqlite3
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

LOGGER = logging.getLogger("voxuae")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

BASE_URL = "https://uae.voxcinemas.com"
SHOWTIMES_URL = f"{BASE_URL}/showtimes"
SESSIONS_API = "https://uae-apife.voxcinemas.com/v1/vox2-0/groups/api/Sessions/UAE"
DEFAULT_PRICE = Decimal("50")

DEFAULT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
}

UAE_CINEMAS = (
    "abu-dhabi-mall-abu-dhabi",
    "al-hamra-mall-ras-al-khaimah",
    "al-jimi-mall",
    "burjuman",
    "city-centre-ajman",
    "city-centre-al-zahia",
    "city-centre-deira",
    "city-centre-fujairah",
    "city-centre-mirdif",
    "city-centre-sharjah",
    "city-centre-shindagha",
    "dubai-festival-city-mall",
    "galleria-mall-dubai-moonlight",
    "kempinski-mall-of-emirates",
    "megaplex-cineplex-grand-hyatt",
    "mall-of-the-emirates",
    "mercato",
    "nation-towers-abu-dhabi",
    "palm-jumeirah-mall",
    "reem-mall-abu-dhabi",
    "the-galleria-al-maryah-island",
    "wafi-mall-at-wafi-city",
    "yas-mall-abu-dhabi",
)
INDIAN_LANGUAGES = (
    "assamese", "bengali", "gujarati", "hindi", "kannada", "malayalam",
    "marathi", "punjabi", "sanskrit", "tamil", "telugu", "urdu",
)
LANGUAGE_PATTERN = re.compile(r"\b(" + "|".join(INDIAN_LANGUAGES) + r")\b", re.IGNORECASE)
MOVIE_ID_PATTERN = re.compile(r"(HO\d{5,})", re.IGNORECASE)
PRICE_NUM_PATTERN = re.compile(r"\d+(?:\.\d{1,2})?")

# VOX ships hashed Tailwind class names; anchor on stable prefixes.
CATEGORIES_BOX = '[class*="Seatmap_categories-box"]'
SEAT_GRID = ".custom-scrollbar.grid"
SOLD_FILL = "#4d4d5c"

# Mutated by main() from CLI args.
HTTP_TIMEOUT: float = 60.0
HTTP_RETRIES: int = 3

_SESSION: requests.Session | None = None

# ---------------------------------------------------------------------------
# Logging + HTTP (with retries, longer timeout, shared session)
# ---------------------------------------------------------------------------


def setup_logging(verbosity: int) -> None:
    level = logging.WARNING
    if verbosity == 1:
        level = logging.INFO
    elif verbosity >= 2:
        level = logging.DEBUG
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )


def _get_session() -> requests.Session:
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
        _SESSION.headers.update(DEFAULT_HEADERS)
    return _SESSION


def _get(
    url: str,
    timeout: float | None = None,
    retries: int | None = None,
) -> requests.Response:
    """GET with exponential-backoff retry on transient failures only."""
    client = _get_session()
    timeout = timeout if timeout is not None else HTTP_TIMEOUT
    retries = retries if retries is not None else HTTP_RETRIES
    last_exc: Exception | None = None

    for attempt in range(1, retries + 1):
        started = time.monotonic()
        LOGGER.debug(
            "GET %s (attempt %d/%d, timeout=%ss)",
            url, attempt, retries, timeout,
        )
        try:
            resp = client.get(url, timeout=timeout)
            elapsed = time.monotonic() - started
            LOGGER.info(
                "GET %s -> %s (%.2fs, %d bytes)",
                url, resp.status_code, elapsed, len(resp.content),
            )
            resp.raise_for_status()
            return resp
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_exc = exc
            elapsed = time.monotonic() - started
            if attempt < retries:
                backoff = min(2 ** (attempt - 1), 10)
                LOGGER.warning(
                    "GET timed out after %.1fs (attempt %d/%d) — "
                    "retrying in %ds: %s",
                    elapsed, attempt, retries, backoff, exc,
                )
                time.sleep(backoff)
            else:
                LOGGER.warning(
                    "GET failed after %.1fs (attempt %d/%d): %s",
                    elapsed, attempt, retries, exc,
                )
        except requests.HTTPError:
            # 4xx / 5xx: retrying won't help.
            raise

    assert last_exc is not None
    raise last_exc


# ---------------------------------------------------------------------------
# Showtimes discovery
# ---------------------------------------------------------------------------


def build_showtimes_url(
    show_date: date, cinemas: tuple[str, ...] | list[str] | None = None
) -> str:
    cinemas = cinemas if cinemas is not None else UAE_CINEMAS
    params = [("c", c) for c in cinemas] + [("d", show_date.strftime("%Y%m%d"))]
    return f"{SHOWTIMES_URL}?{urlencode(params)}"


def _parse_showtimes(
    html: str, title_filter: str | None
) -> list[dict[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    articles = soup.select("article.movie-compare")
    LOGGER.info("Found %d movie listing articles", len(articles))
    if not articles:
        raise ValueError("No movie listings on showtimes page.")

    movies: list[dict[str, str]] = []
    seen: set[str] = set()
    norm_filter = (
        re.sub(r"[^a-z0-9]+", " ", title_filter.lower()).strip()
        if title_filter else ""
    )

    for article in articles:
        m = MOVIE_ID_PATTERN.search(str(article))
        if not m:
            continue
        movie_id = m.group(1).upper()
        if movie_id in seen:
            continue

        title = ""
        for sel in ("[data-title]", ".movie-title", "h1", "h2", "img[alt]"):
            el = article.select_one(sel)
            if el:
                title = (
                    el.get("data-title")
                    or el.get("alt")
                    or el.get_text(" ", strip=True)
                ).strip()
                if title:
                    break
        if not title:
            link = article.select_one('a[href*="/movies/"]')
            if link and link.get("href"):
                slug = link["href"].rstrip("/").rsplit("/", 1)[-1]
                title = slug.replace("-", " ").title()
        title = title or "Unknown title"

        text = article.get_text(" ", strip=True) + " " + " ".join(
            str(v) for v in article.attrs.values()
        )
        lm = LANGUAGE_PATTERN.search(text)
        language = lm.group(1).title() if lm else None
        if not language:
            continue

        if norm_filter:
            norm_title = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
            if norm_filter not in norm_title:
                continue

        seen.add(movie_id)
        movies.append({"movie_id": movie_id, "title": title, "language": language})

    return movies


def discover_movies(
    show_date: date, title_filter: str | None = None
) -> list[dict[str, str]]:
    # ---- Phase 1: all cinemas in one call ----
    url = build_showtimes_url(show_date)
    LOGGER.info(
        "Discovery phase 1: full showtimes URL (%d cinemas, %s)",
        len(UAE_CINEMAS), show_date.isoformat(),
    )
    try:
        resp = _get(url)
        movies = _parse_showtimes(resp.text, title_filter)
        if not movies:
            raise ValueError("no Indian-language movies matched")
        LOGGER.info("Discovered %d movies", len(movies))
        for mv in movies:
            LOGGER.info("  - %s [%s] %s", mv["title"], mv["language"], mv["movie_id"])
        return movies
    except (requests.RequestException, ValueError) as exc:
        LOGGER.warning(
            "Phase 1 failed after %d retries: %s", HTTP_RETRIES, exc
        )
        LOGGER.warning("Falling back to per-chunk discovery…")

    # ---- Phase 2: chunked ----
    chunk_size = 8
    collected: dict[str, dict[str, str]] = {}
    total_chunks = -(-len(UAE_CINEMAS) // chunk_size)
    for i in range(0, len(UAE_CINEMAS), chunk_size):
        cinemas = UAE_CINEMAS[i : i + chunk_size]
        label = f"chunk {i // chunk_size + 1}/{total_chunks}"
        try:
            url = build_showtimes_url(show_date, cinemas)
            LOGGER.info(
                "Discovery %s: %d cinemas", label, len(cinemas)
            )
            resp = _get(url)
            for mv in _parse_showtimes(resp.text, title_filter):
                collected.setdefault(mv["movie_id"], mv)
        except (requests.RequestException, ValueError) as exc:
            LOGGER.warning("  %s failed: %s", label, exc)
        time.sleep(0.5)

    if not collected:
        raise ValueError(
            "Discovery failed after full URL and chunked fallbacks. "
            "Try --movie-id HO… or increase --timeout."
        )

    movies = list(collected.values())
    LOGGER.info("Discovered %d movies (chunked)", len(movies))
    for mv in movies:
        LOGGER.info("  - %s [%s] %s", mv["title"], mv["language"], mv["movie_id"])
    return movies


# ---------------------------------------------------------------------------
# Session API
# ---------------------------------------------------------------------------


def fetch_sessions(movie_id: str, show_date: date) -> list[dict[str, str]]:
    url = f"{SESSIONS_API}/{movie_id}/{show_date.isoformat()}"
    LOGGER.info("Sessions %s | %s", movie_id, show_date.isoformat())
    resp = _get(url)
    payload = resp.json()
    cinemas = payload.get("cinemas") if isinstance(payload, dict) else None
    if not isinstance(cinemas, list):
        raise ValueError(f"Unexpected sessions payload for {movie_id}.")

    rows: list[dict[str, str]] = []
    for cinema in cinemas:
        if not isinstance(cinema, dict):
            continue
        for group in cinema.get("sessionGroups") or []:
            for item in group.get("sessions") or []:
                sid = str(item.get("sessionId", "")).strip()
                scode = str(group.get("code", "")).strip()
                ccode = str(cinema.get("cinemaCode", "")).strip()
                if not (sid and scode and ccode):
                    continue
                rows.append({
                    "movie_id": movie_id,
                    "cinema_code": ccode,
                    "cinema_name": cinema.get("cinemaName") or "Unknown cinema",
                    "experience": group.get("experience") or "",
                    "session_code": scode,
                    "session_id": sid,
                    "showtime": item.get("showtime") or "",
                })

    LOGGER.info("  -> %d sessions across %d cinemas", len(rows), len(cinemas))
    return rows


# ---------------------------------------------------------------------------
# Seat-map parsing (new DOM)
# ---------------------------------------------------------------------------


def parse_seat_map(html: str) -> tuple[int, int, int, Decimal]:
    """Return (total, available, sold, price)."""
    soup = BeautifulSoup(html, "html.parser")

    # ---- price ----
    price = DEFAULT_PRICE
    box = soup.select_one(CATEGORIES_BOX)
    if box:
        for item in box.select(".w-auto.min-w-0"):
            if not item.select_one('[title="Regular"]'):
                continue
            span = (
                item.select_one('[class*="font-poppins"][class*="font-bold"]')
                or item.select_one('[class*="font-bold"]')
            )
            if span:
                m = PRICE_NUM_PATTERN.search(span.get_text(" ", strip=True))
                if m:
                    try:
                        price = Decimal(m.group(0))
                    except InvalidOperation:
                        pass
            break

    # ---- seats ----
    total = 0
    available = 0
    grid = soup.select_one(SEAT_GRID)
    if grid:
        for div in grid.select('div[style*="grid-column"]'):
            svg = div.find("svg")
            if not svg:
                continue
            path = svg.find("path")
            if not path:
                continue
            total += 1
            fill = (path.get("fill") or "").strip().lower()
            if fill != SOLD_FILL:
                available += 1

    sold = max(total - available, 0)
    return total, available, sold, price


def fetch_seat_map(sess: dict[str, str], show_date: date) -> dict[str, object]:
    qs = urlencode({
        "movieId": sess["movie_id"],
        "cinemaId": sess["cinema_code"],
        "seatsNumber": "",
        "sessionDate": show_date.isoformat(),
        "sessionId": sess["session_id"],
        "sessionCode": sess["session_code"],
        "step": "seats",
    })
    url = f"{BASE_URL}/booking?{qs}"
    LOGGER.debug("Seat-map GET %s", url)
    resp = _get(url)
    total, available, sold, price = parse_seat_map(resp.text)
    LOGGER.debug(
        "  parsed %s | %s | %s -> total=%d avail=%d sold=%d price=%s",
        sess["cinema_name"], sess["showtime"], sess["session_id"],
        total, available, sold, price,
    )
    return {
        **sess,
        "url": url,
        "total": total,
        "available": available,
        "sold": sold,
        "price": price,
    }


# ---------------------------------------------------------------------------
# SQLite storage
# ---------------------------------------------------------------------------


SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    show_date TEXT NOT NULL,
    title TEXT NOT NULL,
    language TEXT NOT NULL,
    cinema TEXT NOT NULL,
    experience TEXT,
    showtime TEXT NOT NULL,
    booking_id TEXT NOT NULL,
    total_seats INTEGER NOT NULL,
    available_seats INTEGER NOT NULL,
    sold_seats INTEGER NOT NULL,
    price_aed TEXT,
    estimated_gross_aed TEXT
);
CREATE INDEX IF NOT EXISTS snapshots_booking_idx
    ON snapshots (booking_id, id);
"""


def initialize_database(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def store_snapshot(
    conn: sqlite3.Connection,
    run_id: str,
    captured_at: str,
    show_date: date,
    r: dict[str, object],
) -> int | None:
    booking_id = (
        f"{show_date}:{r['movie_id']}:{r['cinema_code']}:"
        f"{r['session_id']}:{r['session_code']}"
    )
    prev = conn.execute(
        "SELECT sold_seats FROM snapshots WHERE booking_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (booking_id,),
    ).fetchone()
    prior = prev[0] if prev else None

    price = r["price"]  # Decimal
    sold = int(r["sold"])
    gross = price * sold

    conn.execute(
        """
        INSERT INTO snapshots (
            run_id, captured_at, show_date, title, language, cinema,
            experience, showtime, booking_id, total_seats, available_seats,
            sold_seats, price_aed, estimated_gross_aed
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id, captured_at, show_date.isoformat(),
            r["title"], r["language"], r["cinema_name"],
            r["experience"], r["showtime"], booking_id,
            int(r["total"]), int(r["available"]), sold,
            str(price), str(gross),
        ),
    )
    return None if prior is None else sold - prior


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Track VOX UAE Indian-language showtimes and estimate sold seats "
            "from public seat maps. Sold seats are a proxy, not confirmed sales."
        )
    )
    p.add_argument(
        "--date", type=date.fromisoformat, default=None,
        help="Show date YYYY-MM-DD (default: today in Asia/Dubai)",
    )
    p.add_argument(
        "--movie-id", default=None,
        help=(
            "VOX movie ID (e.g. HO00015542) or any string containing one. "
            "Skips discovery and processes only this movie."
        ),
    )
    p.add_argument(
        "--movie", default=None,
        help="Title substring filter (used only when --movie-id is not set).",
    )
    p.add_argument(
        "--db", type=Path, default=Path("vox_tracker.sqlite3"),
        help="SQLite file (default ./vox_tracker.sqlite3)",
    )
    p.add_argument(
        "--concurrency", type=int, default=5,
        help="Parallel seat-map fetches per batch (default 5)",
    )
    p.add_argument(
        "--delay", type=float, default=0.8,
        help="Seconds between batches (default 0.8)",
    )
    p.add_argument(
        "--timeout", type=float, default=60.0,
        help="Per-request timeout seconds (default 60; bump to 120 on slow links)",
    )
    p.add_argument(
        "--retries", type=int, default=3,
        help="Retries on timeout/connection error per request (default 3)",
    )
    p.add_argument(
        "--dry-run", action="store_true",
        help="Discover movies + sessions and print them, skip seat maps.",
    )
    p.add_argument(
        "-v", "--verbose", action="count", default=0,
        help="Verbosity: -v INFO, -vv DEBUG",
    )
    return p.parse_args()


def _extract_movie_id(raw: str) -> str:
    m = MOVIE_ID_PATTERN.search(raw)
    return m.group(1).upper() if m else raw.strip().upper()


def main() -> int:
    global HTTP_TIMEOUT, HTTP_RETRIES
    args = parse_args()
    setup_logging(args.verbose)
    HTTP_TIMEOUT = args.timeout
    HTTP_RETRIES = args.retries

    show_date = args.date or datetime.now(ZoneInfo("Asia/Dubai")).date()
    LOGGER.info(
        "VOX UAE v2 | date=%s | movie_id=%s | filter=%s | db=%s | "
        "timeout=%ss retries=%d",
        show_date.isoformat(), args.movie_id or "(discover)",
        args.movie or "(any)", args.db, HTTP_TIMEOUT, HTTP_RETRIES,
    )

    # Warm-up: seeds any WAF/session cookies and confirms connectivity fast.
    try:
        _get(BASE_URL, timeout=min(20.0, HTTP_TIMEOUT), retries=1)
        LOGGER.info("Warm-up OK")
    except requests.RequestException as exc:
        LOGGER.warning("Warm-up failed (continuing anyway): %s", exc)

    # ---- 1. Determine movies ----
    try:
        if args.movie_id:
            movie_id = _extract_movie_id(args.movie_id)
            movies = [{"movie_id": movie_id, "title": "(explicit)", "language": "?"}]
            LOGGER.info("Explicit movie_id: %s", movie_id)
        else:
            movies = discover_movies(show_date, args.movie)
    except (requests.RequestException, ValueError) as exc:
        print(f"Discovery failed: {exc}", file=sys.stderr)
        return 1

    if not movies:
        print(f"No Indian-language movies with VOX IDs for {show_date}.", file=sys.stderr)
        return 1

    # ---- 2. Fetch sessions ----
    all_sessions: list[dict[str, str]] = []
    session_errors = 0
    for mv in movies:
        try:
            rows = fetch_sessions(mv["movie_id"], show_date)
        except (requests.RequestException, ValueError) as exc:
            session_errors += 1
            print(f"[ERROR] sessions {mv['movie_id']}: {exc}", file=sys.stderr)
            time.sleep(0.4)
            continue
        for r in rows:
            r["title"] = mv["title"]
            r["language"] = mv["language"]
        all_sessions.extend(rows)
        time.sleep(0.4)

    if not all_sessions:
        print("No sessions found.", file=sys.stderr)
        return 1

    print(
        f"VOX UAE | {show_date.isoformat()} | "
        f"{len(movies)} movie(s) | {len(all_sessions)} session(s)"
    )

    if args.dry_run:
        for s in all_sessions:
            print(
                f"  {s['cinema_name']:<28} | {s['title']:<28} | "
                f"{s['experience']:<12} | {s['showtime']:<10} | {s['session_id']}"
            )
        return 0

    # ---- 3. Seat maps (concurrent, batched) ----
    conn = initialize_database(args.db)
    run_id = str(uuid.uuid4())
    captured_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    results: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []

    batch_size = max(1, args.concurrency)
    batches = [
        all_sessions[i : i + batch_size]
        for i in range(0, len(all_sessions), batch_size)
    ]

    for bi, batch in enumerate(batches, start=1):
        LOGGER.info("Batch %d/%d — %d sessions", bi, len(batches), len(batch))
        print(f"Processing batch {bi}/{len(batches)} ({len(batch)} sessions) ...")
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            futures = [pool.submit(fetch_seat_map, s, show_date) for s in batch]
            for sess, fut in zip(batch, futures):
                try:
                    r = fut.result()
                except (requests.RequestException, ValueError) as exc:
                    errors.append({**sess, "error": str(exc)})
                    print(
                        f"[ERROR] {sess['cinema_name']} | {sess['title']} | "
                        f"{sess['showtime']} | {exc}",
                        file=sys.stderr,
                    )
                    continue

                delta = store_snapshot(conn, run_id, captured_at, show_date, r)
                conn.commit()
                results.append(r)

                if r["total"] == 0:
                    print(
                        f"  {r['cinema_name']:<28} | {r['experience']:<12} | "
                        f"{r['showtime']:<10} | no seat grid (sold-out or "
                        f"not yet released)"
                    )
                    continue
                delta_txt = "first" if delta is None else f"{delta:+d}"
                gross = r["price"] * r["sold"]
                print(
                    f"  {r['cinema_name']:<28} | {r['experience']:<12} | "
                    f"{r['showtime']:<10} | sold {r['sold']:>4}/{r['total']:<4} "
                    f"({delta_txt:>5}) | AED {r['price']} x {r['sold']:>3} = "
                    f"AED {gross:.2f}"
                )
        if bi < len(batches) and args.delay > 0:
            time.sleep(args.delay)

    conn.close()

    # ---- 4. Summary ----
    valid = [r for r in results if r["total"] > 0]
    if not valid:
        print("No valid seat data found; see errors above.", file=sys.stderr)
        return 1

    print()
    print("SUMMARY (estimates)")
    print(f"Movies          : {len({r['movie_id'] for r in valid})}")
    print(f"Shows           : {len(valid)}")
    print(f"Venues          : {len({r['cinema_name'] for r in valid})}")
    print(f"Total seats     : {sum(int(r['total']) for r in valid)}")
    print(f"Available seats : {sum(int(r['available']) for r in valid)}")
    print(f"Sold (proxy)    : {sum(int(r['sold']) for r in valid)}")
    gross_total = sum((r["price"] * int(r["sold"]) for r in valid), Decimal("0"))
    print(f"Gross estimate  : AED {gross_total:.2f}")
    print(f"Session errors  : {session_errors}")
    print(f"Seat-map errors : {len(errors)}")
    print(f"DB              : {args.db}")
    if errors:
        print("\nErrors:", file=sys.stderr)
        for e in errors:
            print(
                f"  {e['cinema_name']} | {e['showtime']} | "
                f"{e['session_id']} | {e['error']}",
                file=sys.stderr,
            )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (requests.RequestException, ValueError) as exc:
        print(f"VOX request failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
