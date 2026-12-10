"""SQLite storage for tracking already-seen listings and sent alerts."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from scraper import Listing


class ListingStore:
    """Persist seen listings so the bot only alerts once per listing."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_listings (
                platform TEXT NOT NULL,
                item_id TEXT NOT NULL,
                title TEXT NOT NULL,
                price_eur REAL,
                url TEXT NOT NULL,
                search_name TEXT NOT NULL,
                notified INTEGER NOT NULL DEFAULT 0,
                deal_reason TEXT,
                first_seen_utc TEXT NOT NULL,
                PRIMARY KEY (platform, item_id)
            )
            """
        )
        self._conn.commit()

    def is_seen(self, platform: str, item_id: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM seen_listings WHERE platform = ? AND item_id = ?",
            (platform, item_id),
        )
        return cur.fetchone() is not None

    def mark_seen(
        self,
        listing: Listing,
        notified: bool = False,
        deal_reason: str | None = None,
    ) -> None:
        now_utc = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            INSERT OR IGNORE INTO seen_listings (
                platform, item_id, title, price_eur, url,
                search_name, notified, deal_reason, first_seen_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                listing.platform,
                listing.item_id,
                listing.title,
                listing.price_eur,
                listing.url,
                listing.search_name,
                1 if notified else 0,
                deal_reason,
                now_utc,
            ),
        )
        self._conn.commit()

    def count_seen(self) -> int:
        cur = self._conn.execute("SELECT COUNT(*) FROM seen_listings")
        row = cur.fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ListingStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
