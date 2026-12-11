import logging
from datetime import datetime, timedelta
from typing import Optional

import duckdb
import pandas as pd

from tbr_deal_finder.book import Book
from tbr_deal_finder.config import Config
from tbr_deal_finder.retailer import RETAILER_MAP
from tbr_deal_finder.retailer.models import Retailer
from tbr_deal_finder.utils import get_duckdb_conn, execute_query, echo_warning

logger = logging.getLogger(__name__)

# How long a retailer's stored library is trusted before it is fetched again.
OWNED_BOOK_REFRESH_INTERVAL = timedelta(hours=8)

# How long a book can be missing from successful library fetches before it stops
# counting as owned.
OWNED_BOOK_RETENTION = timedelta(days=7)


def _now() -> datetime:
    return datetime.now()


def _last_successful_syncs(db_conn: duckdb.DuckDBPyConnection) -> dict[str, datetime]:
    rows = execute_query(
        db_conn,
        """
        SELECT retailer, MAX(timepoint) AS last_synced
        FROM owned_book_sync_history
        WHERE ran_successfully
        GROUP BY retailer
        """
    )
    return {row["retailer"]: row["last_synced"] for row in rows}


def _retailers_due_for_refresh(
    db_conn: duckdb.DuckDBPyConnection,
    config: Config,
    now: datetime,
) -> list[str]:
    last_synced = _last_successful_syncs(db_conn)
    return [
        retailer for retailer in config.tracked_retailers
        if retailer not in last_synced
        or now - last_synced[retailer] >= OWNED_BOOK_REFRESH_INTERVAL
    ]


def owned_books_are_fresh(config: Config) -> bool:
    """True if every tracked retailer's library was fetched recently enough to reuse."""
    return not _retailers_due_for_refresh(get_duckdb_conn(), config, _now())


def _str_or_none(value) -> Optional[str]:
    return None if value is None else str(value)


def _store_library(
    db_conn: duckdb.DuckDBPyConnection,
    retailer: str,
    books: list[Book],
    now: datetime,
):
    rows = {}
    for book in books:
        row = {
            "retailer": retailer,
            "title": book.title,
            "authors": book.authors,
            "format": book.format.value,
            "ebook_asin": _str_or_none(book.ebook_asin),
            "audiobook_isbn": _str_or_none(book.audiobook_isbn),
            "image_url": book.image_url,
        }
        rows[(row["title"], row["authors"], row["format"])] = row

    if rows:
        # dtype=object keeps identifiers as strings (no NaN -> float64 coercion).
        df = pd.DataFrame(list(rows.values()), dtype=object)
        db_conn.register("_owned_df", df)
        try:
            db_conn.execute(
                """
                UPDATE owned_book o
                SET last_seen = $now,
                    ebook_asin = COALESCE(d.ebook_asin, o.ebook_asin),
                    audiobook_isbn = COALESCE(d.audiobook_isbn, o.audiobook_isbn),
                    image_url = COALESCE(d.image_url, o.image_url)
                FROM _owned_df d
                WHERE o.retailer = d.retailer AND o.title = d.title
                  AND o.authors = d.authors AND o.format = d.format
                """,
                dict(now=now)
            )
            db_conn.execute(
                """
                INSERT INTO owned_book BY NAME
                SELECT d.*, $now AS first_seen, $now AS last_seen
                FROM _owned_df d
                WHERE NOT EXISTS (
                    SELECT 1 FROM owned_book o
                    WHERE o.retailer = d.retailer AND o.title = d.title
                      AND o.authors = d.authors AND o.format = d.format
                )
                """,
                dict(now=now)
            )
        finally:
            db_conn.unregister("_owned_df")

    db_conn.execute(
        "DELETE FROM owned_book WHERE retailer = $retailer AND last_seen < $cutoff",
        dict(retailer=retailer, cutoff=now - OWNED_BOOK_RETENTION)
    )


def _record_sync(
    db_conn: duckdb.DuckDBPyConnection,
    retailer: str,
    now: datetime,
    ran_successfully: bool,
    details: str,
):
    db_conn.execute(
        "INSERT INTO owned_book_sync_history (retailer, timepoint, ran_successfully, details) VALUES (?, ?, ?, ?)",
        [retailer, now, ran_successfully, details]
    )


async def _refresh_library(
    db_conn: duckdb.DuckDBPyConnection,
    config: Config,
    retailer_str: str,
    now: datetime,
):
    retailer: Retailer = RETAILER_MAP[retailer_str]()
    try:
        await retailer.set_auth()
        books = await retailer.get_library(config)
    except Exception as e:
        _record_sync(db_conn, retailer_str, now, False, str(e))
        if retailer_str not in _last_successful_syncs(db_conn):
            # Nothing to fall back on: carrying on would treat every book in this
            # library as unowned.
            raise

        logger.warning(f"Failed to fetch the {retailer_str} library: {e}")
        echo_warning(
            f"Couldn't fetch your {retailer_str} library, "
            "using the copy from its last successful sync."
        )
        return

    _store_library(db_conn, retailer_str, books, now)
    _record_sync(db_conn, retailer_str, now, True, "")


def _stored_owned_books(db_conn: duckdb.DuckDBPyConnection, retailers: list[str]) -> list[Book]:
    if not retailers:
        return []

    rows = execute_query(
        db_conn,
        """
        SELECT retailer, title, authors, format, ebook_asin, audiobook_isbn, image_url,
               last_seen AS timepoint
        FROM owned_book
        WHERE retailer IN $retailers
        ORDER BY retailer, title, authors, format
        """,
        dict(retailers=retailers)
    )
    return [Book(**row) for row in rows]


async def get_owned_books(config: Config, force_refresh: bool = False) -> list[Book]:
    """Books the user owns at their tracked retailers.

    Libraries are stored, so a retailer is only asked again once its stored copy is
    older than OWNED_BOOK_REFRESH_INTERVAL, or always with force_refresh. If a fetch
    fails, the stored copy is used instead.
    """
    db_conn = get_duckdb_conn()
    now = _now()

    if force_refresh:
        retailers = config.tracked_retailers
    else:
        retailers = _retailers_due_for_refresh(db_conn, config, now)

    for retailer_str in retailers:
        await _refresh_library(db_conn, config, retailer_str, now)

    return _stored_owned_books(db_conn, config.tracked_retailers)
