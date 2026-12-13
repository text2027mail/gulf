#!/usr/bin/env python3
"""Track public VOX UAE showtimes and estimate seat sales from seat maps.

Unavailable seats are a proxy for tickets sold, not confirmed sales. Gross is
estimated from the first published ticket price found for each show.

Logging:
    (default)  WARNING only — progress lines still printed to stdout
    -v         INFO  — per-request timing, per-movie counts, per-seat-map detail
    -vv        DEBUG — full URLs and intermediate parse results
"""

from __future__ import annotations

import argparse
import logging
import re
import sqlite3
import sys
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from bs4.element import Tag


LOGGER = logging.getLogger("voxuae")

BASE_URL = "https://uae.voxcinemas.com"
SESSIONS_URL = f"{BASE_URL}/showtimes"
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
    "assamese",
    "bengali",
    "gujarati",
    "hindi",
    "kannada",
    "malayalam",
    "marathi",
    "punjabi",
    "sanskrit",
    "tamil",
    "telugu",
    "urdu",
)
LANGUAGE_PATTERN = re.compile(
    r"\b(" + "|".join(INDIAN_LANGUAGES) + r")\b", re.IGNORECASE
)
PRICE_PATTERN = re.compile(r"(\d+(?:\.\d{1,2})?)")


# ---------------------------------------------------------------------------
# Logging + HTTP helpers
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


def _get(session: requests.Session, url: str) -> requests.Response:
    """GET with detailed logging: URL, status, timing, and byte size."""
    LOGGER.debug("GET %s", url)
    started = time.monotonic()
    response = session.get(url, timeout=30)
    elapsed = time.monotonic() - started
    LOGGER.info(
        "GET %s -> %s (%.2fs, %d bytes)",
        url,
        response.status_code,
        elapsed,
        len(response.content),
    )
    response.raise_for_status()
    return response


# ---------------------------------------------------------------------------
# URL building
# ---------------------------------------------------------------------------


def build_showtimes_url(selected_date: date) -> str:
    params = [("c", cinema) for cinema in UAE_CINEMAS]
    params.append(("d", selected_date.strftime("%Y%m%d")))
    return f"{SESSIONS_URL}?{urlencode(params)}"


# ---------------------------------------------------------------------------
# HTML parsing
# ---------------------------------------------------------------------------


def movie_details(article: Tag) -> tuple[str, str | None, str]:
    text = " ".join(
        [
            article.get_text(" ", strip=True),
            " ".join(str(value) for value in article.attrs.values()),
            " ".join(
                str(value)
                for element in article.select("[data-language], [lang]")
                for value in (
                    element.get("data-language"),
                    element.get("lang"),
                )
                if value
            ),
        ]
    )
    match = LANGUAGE_PATTERN.search(text)
    language = match.group(1).title() if match else None

    title = ""
    for selector in ("[data-title]", ".movie-title", "h1", "h2"):
        element = article.select_one(selector)
        if element:
            title = (
                element.get("data-title")
                or element.get_text(" ", strip=True)
            ).strip()
            if title:
                break

    if not title:
        poster = article.select_one("img[alt]")
        if poster:
            title = poster.get("alt", "").strip()
    if not title:
        movie_link = article.select_one('a[href*="/movies/"]')
        if movie_link and movie_link.get("href"):
            title = movie_link["href"].rstrip("/").rsplit("/", 1)[-1]
            title = title.replace("-", " ").title()
    movie_id_match = re.search(r"(HO\d{5,})", str(article), re.IGNORECASE)
    if not movie_id_match:
        return title or "Unknown title", language, ""
    return title or "Unknown title", language, movie_id_match.group(0).upper()


def parse_movie_listings(
    html: str, selected_movie: str | None = None
) -> list[dict[str, str]]:
    LOGGER.info("Parsing showtimes page (%d bytes)", len(html))
    soup = BeautifulSoup(html, "html.parser")
    movies: list[dict[str, str]] = []
    seen: set[str] = set()

    articles = soup.select("article.movie-compare")
    LOGGER.info("Found %d movie listing articles", len(articles))
    if not articles:
        raise ValueError("VOX showtimes page did not contain movie listings.")

    for article in articles:
        title, language, movie_id = movie_details(article)
        LOGGER.debug(
            "Article -> title=%r language=%r id=%r", title, language, movie_id
        )
        if not language or not movie_id:
            continue
        normalized_title = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
        normalized_filter = (
            re.sub(r"[^a-z0-9]+", " ", selected_movie.lower()).strip()
            if selected_movie
            else ""
        )
        if normalized_filter and normalized_filter not in normalized_title:
            continue
        if movie_id in seen:
            continue
        seen.add(movie_id)
        movies.append(
            {"title": title, "language": language, "movie_id": movie_id}
        )

    LOGGER.info(
        "Matched %d Indian-language movies with VOX IDs", len(movies)
    )
    for movie in movies:
        LOGGER.info(
            "  - %s [%s] %s",
            movie["title"],
            movie["language"],
            movie["movie_id"],
        )
    return movies


# ---------------------------------------------------------------------------
# Session API
# ---------------------------------------------------------------------------


def fetch_showtimes(
    session: requests.Session, selected_date: date, movie: dict[str, str]
) -> list[dict[str, str]]:
    api_url = (
        f"https://uae-apife.voxcinemas.com/v1/vox2-0/groups/api/"
        f"Sessions/UAE/{movie['movie_id']}/{selected_date.isoformat()}"
    )
    LOGGER.info(
        "Sessions API %s (%s) | %s",
        movie["title"],
        movie["movie_id"],
        selected_date.isoformat(),
    )
    LOGGER.debug("Sessions URL: %s", api_url)

    response = _get(session, api_url)
    payload = response.json()
    cinemas = payload.get("cinemas") if isinstance(payload, dict) else None
    if not isinstance(cinemas, list):
        raise ValueError(
            f"VOX session API returned an unexpected response for {movie['title']}."
        )

    shows: list[dict[str, str]] = []
    for cinema in cinemas:
        if not isinstance(cinema, dict):
            raise ValueError(
                f"VOX returned an invalid cinema record for {movie['title']}."
            )
        groups = cinema.get("sessionGroups")
        if not isinstance(groups, list):
            raise ValueError(
                f"VOX returned invalid session groups for {movie['title']}."
            )
        for group in groups:
            if not isinstance(group, dict):
                raise ValueError(
                    f"VOX returned an invalid session group for {movie['title']}."
                )
            sessions = group.get("sessions")
            if not isinstance(sessions, list):
                raise ValueError(
                    f"VOX returned invalid sessions for {movie['title']}."
                )
            for item in sessions:
                if not isinstance(item, dict):
                    raise ValueError(
                        f"VOX returned an invalid session for {movie['title']}."
                    )
                session_id = str(item.get("sessionId", "")).strip()
                session_code = str(group.get("code", "")).strip()
                cinema_code = str(cinema.get("cinemaCode", "")).strip()
                if not session_id or not session_code or not cinema_code:
                    raise ValueError(
                        f"VOX session is missing identifiers for {movie['title']}."
                    )
                shows.append(
                    {
                        **movie,
                        "cinema": str(cinema.get("cinemaName", "Unknown cinema")),
                        "cinema_code": cinema_code,
                        "format": str(group.get("experience", "")),
                        "session_code": session_code,
                        "session_id": session_id,
                        "time": str(item.get("showtime", "")),
                        "booking_id": (
                            f"{selected_date.isoformat()}:{movie['movie_id']}:"
                            f"{cinema_code}:{session_id}:{session_code}"
                        ),
                    }
                )

    LOGGER.info(
        "  -> %s: %d cinemas, %d sessions",
        movie["title"],
        len(cinemas),
        len(shows),
    )
    return shows


# ---------------------------------------------------------------------------
# Seat map
# ---------------------------------------------------------------------------


def parse_seat_map(html: str) -> tuple[int, int, Decimal | None]:
    soup = BeautifulSoup(html, "html.parser")
    seats = soup.select("td.seat")
    capacity = len(seats)
    unavailable = len(soup.select("td.seat.sold"))

    if not capacity:
        seat_grid = soup.select_one('[class*="custom-scrollbar"][class*="grid"]')
        if seat_grid:
            paths = seat_grid.select('div[style*="grid-column"] svg path[fill]')
            fills = [path.get("fill", "").strip().lower() for path in paths]
            capacity = len(fills)
            unavailable = sum(fill == "#4d4d5c" for fill in fills)

    price = None
    price_elements = soup.select("ul.key li[data-price]")
    if price_elements:
        raw_price = price_elements[0].get("data-price", "")
        match = PRICE_PATTERN.search(raw_price)
        if match:
            try:
                price = Decimal(match.group(1))
            except InvalidOperation:
                price = None
    if price is None:
        regular = soup.select_one('[title="Regular"]')
        if regular:
            for ancestor in regular.parents:
                if not isinstance(ancestor, Tag):
                    continue
                price_element = ancestor.select_one('[class*="font-bold"]')
                if not price_element:
                    continue
                match = PRICE_PATTERN.search(
                    price_element.get_text(" ", strip=True)
                )
                if match:
                    try:
                        price = Decimal(match.group(1))
                    except InvalidOperation:
                        price = None
                    break

    return capacity, unavailable, price


def fetch_seat_map(
    session: requests.Session, show: dict[str, str], selected_date: date
) -> tuple[int, int, Decimal | None]:
    params = {
        "movieId": show["movie_id"],
        "cinemaId": show["cinema_code"],
        "seatsNumber": "",
        "sessionDate": selected_date.isoformat(),
        "sessionId": show["session_id"],
        "sessionCode": show["session_code"],
        "step": "seats",
    }
    url = f"{BASE_URL}/booking?{urlencode(params)}"
    LOGGER.info(
        "Seat map %s | %s | %s",
        show["cinema"],
        show["title"],
        show["time"],
    )
    LOGGER.debug("Seat map URL: %s", url)

    response = _get(session, url)
    capacity, unavailable, price = parse_seat_map(response.text)

    LOGGER.info(
        "  -> capacity=%d unavailable=%d price=%s",
        capacity,
        unavailable,
        f"AED {price}" if price is not None else "n/a",
    )

    if capacity <= 0:
        raise ValueError("No seat data was found on the booking page.")
    if unavailable > capacity:
        raise ValueError("Seat map reports more unavailable seats than capacity.")
    return capacity, unavailable, price


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def store_snapshot(
    connection: sqlite3.Connection,
    show: dict[str, str],
    selected_date: date,
    capacity: int,
    unavailable: int,
    price: Decimal | None,
    run_id: str,
    captured_at: str,
) -> int | None:
    previous = connection.execute(
        """
        SELECT unavailable
        FROM snapshots
        WHERE booking_id = ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (show["booking_id"],),
    ).fetchone()
    prior_unavailable = previous[0] if previous else None

    gross = unavailable * price if price is not None else None
    connection.execute(
        """
        INSERT INTO snapshots (
            run_id, captured_at, show_date, title, language, cinema,
            showtime, booking_id, capacity, unavailable, price_aed,
            estimated_gross_aed
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            captured_at,
            selected_date.isoformat(),
            show["title"],
            show["language"],
            show["cinema"],
            show["time"],
            show["booking_id"],
            capacity,
            unavailable,
            str(price) if price is not None else None,
            str(gross) if gross is not None else None,
        ),
    )
    return (
        unavailable - prior_unavailable
        if prior_unavailable is not None
        else None
    )


def initialize_database(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY,
            run_id TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            show_date TEXT NOT NULL,
            title TEXT NOT NULL,
            language TEXT NOT NULL,
            cinema TEXT NOT NULL,
            showtime TEXT NOT NULL,
            booking_id TEXT NOT NULL,
            capacity INTEGER NOT NULL,
            unavailable INTEGER NOT NULL,
            price_aed TEXT,
            estimated_gross_aed TEXT
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS snapshots_booking_idx "
        "ON snapshots (booking_id, id)"
    )
    connection.commit()
    return connection


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Estimate VOX UAE Indian-movie attendance from public seat maps. "
            "Unavailable seats are a proxy, not confirmed ticket sales."
        )
    )
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        default=datetime.now(ZoneInfo("Asia/Dubai")).date(),
        help="Show date in YYYY-MM-DD format (default: today in UAE)",
    )
    parser.add_argument(
        "--movie",
        help="Optional movie title filter; omit to scan all Indian-language movies",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("vox_tracker.sqlite3"),
        help="SQLite file used to keep snapshots (default: ./vox_tracker.sqlite3)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="Increase log verbosity (-v info, -vv debug)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    setup_logging(args.verbose)

    LOGGER.info(
        "VOX UAE tracker starting | date=%s | movie_filter=%s | db=%s",
        args.date.isoformat(),
        args.movie or "(any)",
        args.db,
    )

    session = requests.Session()
    session.headers.update(
        {
            "Accept": "text/html,application/xhtml+xml",
            "User-Agent": "VOX-UAE-seat-tracker/1.0",
        }
    )

    url = build_showtimes_url(args.date)
    LOGGER.info("Showtimes URL: %s", url)
    response = _get(session, url)

    movies = parse_movie_listings(response.text, args.movie)
    if not movies:
        print(
            "No Indian-language movie listings with VOX movie IDs were found "
            f"for {args.date.isoformat()}.",
            file=sys.stderr,
        )
        return 1

    shows = []
    session_errors = 0
    for index, movie in enumerate(movies, start=1):
        LOGGER.info(
            "=== Movie %d/%d: %s (%s) ===",
            index,
            len(movies),
            movie["title"],
            movie["language"],
        )
        try:
            shows.extend(fetch_showtimes(session, args.date, movie))
        except (requests.RequestException, ValueError) as error:
            session_errors += 1
            LOGGER.error(
                "Could not load sessions for %s: %s", movie["title"], error
            )
            print(
                f"[ERROR] Could not load sessions for {movie['title']}: {error}",
                file=sys.stderr,
            )
        time.sleep(0.5)

    if not shows:
        print(
            "No Indian-language showtimes were found through the VOX session "
            "API for "
            f"{args.date.isoformat()}.",
            file=sys.stderr,
        )
        return 1

    LOGGER.info("Total shows to inspect: %d", len(shows))

    connection = initialize_database(args.db)
    run_id = str(uuid.uuid4())
    captured_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    results: list[tuple[dict[str, str], int, int, Decimal | None]] = []
    errors = 0

    print(
        f"VOX UAE | {args.date.isoformat()} | "
        f"{len(shows)} Indian-language shows"
    )
    for index, show in enumerate(shows, start=1):
        try:
            capacity, unavailable, price = fetch_seat_map(
                session, show, args.date
            )
        except (requests.RequestException, ValueError) as error:
            errors += 1
            LOGGER.error(
                "%s | %s | %s | %s",
                show["cinema"],
                show["title"],
                show["time"],
                error,
            )
            print(
                f"[ERROR] {show['cinema']} | {show['title']} | "
                f"{show['time']} | {error}",
                file=sys.stderr,
            )
            continue

        delta = store_snapshot(
            connection,
            show,
            args.date,
            capacity,
            unavailable,
            price,
            run_id,
            captured_at,
        )
        connection.commit()
        results.append((show, capacity, unavailable, price))
        delta_text = "first snapshot" if delta is None else f"change {delta:+d}"
        gross_text = (
            f"AED {unavailable * price:.2f}"
            if price is not None
            else "price unavailable"
        )
        print(
            f"[{index:03}/{len(shows):03}] {show['cinema']} | "
            f"{show['title']} ({show['language']}) | {show['time']} | "
            f"unavailable {unavailable}/{capacity} ({delta_text}) | "
            f"estimated gross {gross_text}"
        )
        time.sleep(0.5)

    connection.close()
    if not results:
        print("No seat maps could be read; see errors above.", file=sys.stderr)
        return 1

    total_capacity = sum(capacity for _, capacity, _, _ in results)
    total_unavailable = sum(unavailable for _, _, unavailable, _ in results)
    total_gross = sum(
        (
            unavailable * price
            for _, _, unavailable, price in results
            if price is not None
        ),
        Decimal("0"),
    )
    priced_shows = sum(price is not None for _, _, _, price in results)

    print("\nSUMMARY (estimates)")
    print(f"Movies          : {len({show['title'] for show, *_ in results})}")
    print(f"Shows           : {len(results)}")
    print(f"Seats           : {total_capacity}")
    print(f"Unavailable seats: {total_unavailable}")
    print(
        f"Priced-show gross: AED {total_gross:.2f} "
        f"({priced_shows}/{len(results)} priced shows)"
    )
    print(f"Session errors  : {session_errors}")
    print(f"Seat-map errors : {errors}")
    print(f"Snapshots saved : {args.db}")

    LOGGER.info(
        "Run complete | shows=%d errors=%d session_errors=%d db=%s",
        len(results),
        errors,
        session_errors,
        args.db,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (requests.RequestException, ValueError) as error:
        print(f"VOX request failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error
