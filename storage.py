"""SQLite storage for seen listings, price-drop detection, and daily summary stats."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from scraper import Listing


class ListingStore:
    """Persist seen listings, track price drops, and accumulate daily run stats."""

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
                last_price_eur REAL,
                last_checked_utc TEXT,
                PRIMARY KEY (platform, item_id)
            )
            """
        )

        # Safe migration for existing databases created before price-drop tracking
        cols = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(seen_listings)").fetchall()
        }
        if "last_price_eur" not in cols:
            self._conn.execute("ALTER TABLE seen_listings ADD COLUMN last_price_eur REAL")
            self._conn.execute(
                "UPDATE seen_listings SET last_price_eur = price_eur WHERE last_price_eur IS NULL"
            )
        if "last_checked_utc" not in cols:
            self._conn.execute(
                "ALTER TABLE seen_listings ADD COLUMN last_checked_utc TEXT"
            )
        if "seller_name" not in cols:
            self._conn.execute(
                "ALTER TABLE seen_listings ADD COLUMN seller_name TEXT"
            )

        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_stats (
                day_key TEXT PRIMARY KEY,
                runs INTEGER NOT NULL DEFAULT 0,
                fetched INTEGER NOT NULL DEFAULT 0,
                new_listings INTEGER NOT NULL DEFAULT 0,
                local_new INTEGER NOT NULL DEFAULT 0,
                price_drops INTEGER NOT NULL DEFAULT 0,
                ai_checked INTEGER NOT NULL DEFAULT 0,
                deals_sent INTEGER NOT NULL DEFAULT 0,
                summary_sent INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_queue (
                platform TEXT NOT NULL,
                item_id TEXT NOT NULL,
                listing_json TEXT NOT NULL,
                search_name TEXT NOT NULL,
                match_reason TEXT,
                detected_kg REAL,
                price_per_kg REAL,
                queued_utc TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (platform, item_id)
            )
            """
        )
        self._conn.commit()

    def get_state(self, key: str) -> str | None:
        cur = self._conn.execute(
            "SELECT value FROM bot_state WHERE key = ?",
            (key,),
        )
        row = cur.fetchone()
        return str(row[0]) if row and row[0] is not None else None

    def set_state(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO bot_state (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        self._conn.commit()

    def is_seen(self, platform: str, item_id: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM seen_listings WHERE platform = ? AND item_id = ?",
            (platform, item_id),
        )
        return cur.fetchone() is not None

    def check_status(
        self,
        platform: str,
        item_id: str,
        current_price_eur: float | None,
        min_drop_pct: float = 15.0,
    ) -> tuple[str, float | None]:
        """
        Check whether a listing is 'new', has a significant 'price_drop', or is 'seen'.

        Returns (status, previous_price_eur).
        """
        cur = self._conn.execute(
            "SELECT price_eur, last_price_eur FROM seen_listings WHERE platform = ? AND item_id = ?",
            (platform, item_id),
        )
        row = cur.fetchone()
        if row is None:
            return "new", None

        ref_price = row[1] if row[1] is not None else row[0]
        if (
            ref_price is not None
            and ref_price > 0
            and current_price_eur is not None
            and current_price_eur > 0
            and current_price_eur < ref_price
        ):
            drop_pct = ((ref_price - current_price_eur) / ref_price) * 100.0
            if drop_pct >= min_drop_pct:
                return "price_drop", float(ref_price)

        return "seen", (float(ref_price) if ref_price is not None else None)

    def was_notified_duplicate(
        self,
        title: str,
        seller_name: str,
        current_price_eur: float | None,
        min_drop_pct: float = 15.0,
    ) -> bool:
        """
        Detect cross-platform duplicates or seller reposts of an already-notified deal
        (same title + seller_name without a >= min_drop_pct price drop).
        """
        norm_title = (title or "").strip().lower()
        norm_seller = (seller_name or "").strip().lower()
        if not norm_title or not norm_seller or norm_seller == "onbekend":
            return False
        cur = self._conn.execute(
            """
            SELECT last_price_eur, price_eur
            FROM seen_listings
            WHERE notified = 1
              AND LOWER(TRIM(title)) = ?
              AND LOWER(TRIM(COALESCE(seller_name, ''))) = ?
            """,
            (norm_title, norm_seller),
        )
        rows = cur.fetchall()
        if not rows:
            return False
        for last_p, orig_p in rows:
            ref_price = last_p if last_p is not None else orig_p
            if (
                ref_price is not None
                and ref_price > 0
                and current_price_eur is not None
                and current_price_eur > 0
                and current_price_eur < ref_price
            ):
                drop_pct = ((ref_price - current_price_eur) / ref_price) * 100.0
                if drop_pct >= min_drop_pct:
                    continue
            return True
        return False

    def mark_seen(
        self,
        listing: Listing,
        notified: bool = False,
        deal_reason: str | None = None,
    ) -> None:
        now_utc = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            INSERT INTO seen_listings (
                platform, item_id, title, price_eur, url,
                search_name, notified, deal_reason, first_seen_utc,
                last_price_eur, last_checked_utc, seller_name
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, item_id) DO UPDATE SET
                last_price_eur = COALESCE(excluded.last_price_eur, seen_listings.last_price_eur),
                last_checked_utc = excluded.last_checked_utc,
                seller_name = COALESCE(excluded.seller_name, seen_listings.seller_name),
                notified = CASE WHEN excluded.notified = 1 THEN 1 ELSE seen_listings.notified END,
                deal_reason = COALESCE(excluded.deal_reason, seen_listings.deal_reason)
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
                listing.price_eur,
                now_utc,
                listing.seller_name,
            ),
        )
        self._conn.commit()

    def record_run_stats(
        self,
        day_key: str,
        fetched: int,
        new_listings: int,
        local_new: int,
        price_drops: int,
        ai_checked: int,
        deals_sent: int,
    ) -> dict[str, int]:
        self._conn.execute(
            """
            INSERT INTO daily_stats (
                day_key, runs, fetched, new_listings, local_new,
                price_drops, ai_checked, deals_sent, summary_sent
            )
            VALUES (?, 1, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(day_key) DO UPDATE SET
                runs = daily_stats.runs + 1,
                fetched = daily_stats.fetched + excluded.fetched,
                new_listings = daily_stats.new_listings + excluded.new_listings,
                local_new = daily_stats.local_new + excluded.local_new,
                price_drops = daily_stats.price_drops + excluded.price_drops,
                ai_checked = daily_stats.ai_checked + excluded.ai_checked,
                deals_sent = daily_stats.deals_sent + excluded.deals_sent
            """,
            (
                day_key,
                fetched,
                new_listings,
                local_new,
                price_drops,
                ai_checked,
                deals_sent,
            ),
        )
        self._conn.commit()
        return self.get_day_stats(day_key)

    def get_day_stats(self, day_key: str) -> dict[str, int]:
        cur = self._conn.execute(
            """
            SELECT runs, fetched, new_listings, local_new,
                   price_drops, ai_checked, deals_sent, summary_sent
            FROM daily_stats WHERE day_key = ?
            """,
            (day_key,),
        )
        row = cur.fetchone()
        if not row:
            return {
                "runs": 0,
                "fetched": 0,
                "new_listings": 0,
                "local_new": 0,
                "price_drops": 0,
                "ai_checked": 0,
                "deals_sent": 0,
                "summary_sent": 0,
            }
        return {
            "runs": int(row[0]),
            "fetched": int(row[1]),
            "new_listings": int(row[2]),
            "local_new": int(row[3]),
            "price_drops": int(row[4]),
            "ai_checked": int(row[5]),
            "deals_sent": int(row[6]),
            "summary_sent": int(row[7]),
        }

    def mark_summary_sent(self, day_key: str) -> None:
        self._conn.execute(
            "UPDATE daily_stats SET summary_sent = 1 WHERE day_key = ?",
            (day_key,),
        )
        self._conn.commit()

    def count_seen(self) -> int:
        cur = self._conn.execute("SELECT COUNT(*) FROM seen_listings")
        row = cur.fetchone()
        return int(row[0]) if row else 0

    def enqueue_candidate(
        self,
        listing: Listing,
        search_name: str,
        match_reason: str = "",
        detected_kg: float | None = None,
        price_per_kg: float | None = None,
    ) -> None:
        """Persist a candidate that couldn't be AI-checked this run so it runs next time."""
        now_utc = datetime.now(timezone.utc).isoformat()
        payload = asdict(listing)
        listing_json = json.dumps(payload, ensure_ascii=False)
        self._conn.execute(
            """
            INSERT INTO pending_queue (
                platform, item_id, listing_json, search_name,
                match_reason, detected_kg, price_per_kg, queued_utc, attempts
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(platform, item_id) DO UPDATE SET
                listing_json = excluded.listing_json,
                search_name = excluded.search_name,
                match_reason = excluded.match_reason,
                detected_kg = excluded.detected_kg,
                price_per_kg = excluded.price_per_kg,
                attempts = pending_queue.attempts + 1
            """,
            (
                listing.platform,
                listing.item_id,
                listing_json,
                search_name,
                match_reason,
                detected_kg,
                price_per_kg,
                now_utc,
            ),
        )
        self._conn.commit()

    def load_queued_candidates(
        self,
        max_age_hours: float = 72.0,
        max_attempts: int = 5,
    ) -> list[tuple[Listing, str, str, float | None, float | None]]:
        """Load still-valid queued candidates and prune expired/exhausted entries."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        cur = self._conn.execute(
            """
            SELECT platform, item_id, listing_json, search_name,
                   match_reason, detected_kg, price_per_kg, queued_utc, attempts
            FROM pending_queue
            ORDER BY queued_utc ASC
            """
        )
        rows = cur.fetchall()
        valid_fields = set(Listing.__dataclass_fields__.keys())
        results: list[tuple[Listing, str, str, float | None, float | None]] = []
        to_prune: list[tuple[str, str]] = []

        for (
            platform,
            item_id,
            listing_json,
            search_name,
            match_reason,
            detected_kg,
            price_per_kg,
            queued_utc,
            attempts,
        ) in rows:
            expired = False
            if int(attempts or 0) > max_attempts:
                expired = True
            else:
                try:
                    q_dt = datetime.fromisoformat(str(queued_utc))
                    if q_dt.tzinfo is None:
                        q_dt = q_dt.replace(tzinfo=timezone.utc)
                    if q_dt < cutoff:
                        expired = True
                except ValueError:
                    expired = True

            if expired:
                to_prune.append((str(platform), str(item_id)))
                continue

            try:
                raw: dict[str, Any] = json.loads(listing_json)
                if "image_urls" in raw and isinstance(raw["image_urls"], list):
                    raw["image_urls"] = tuple(raw["image_urls"])
                filtered = {k: v for k, v in raw.items() if k in valid_fields}
                listing = Listing(**filtered)
            except (json.JSONDecodeError, TypeError, ValueError):
                to_prune.append((str(platform), str(item_id)))
                continue

            results.append(
                (
                    listing,
                    str(search_name or listing.search_name),
                    str(match_reason or ""),
                    float(detected_kg) if detected_kg is not None else None,
                    float(price_per_kg) if price_per_kg is not None else None,
                )
            )

        if to_prune:
            self._conn.executemany(
                "DELETE FROM pending_queue WHERE platform = ? AND item_id = ?",
                to_prune,
            )
            self._conn.commit()

        return results

    def remove_from_queue(self, platform: str, item_id: str) -> None:
        self._conn.execute(
            "DELETE FROM pending_queue WHERE platform = ? AND item_id = ?",
            (platform, item_id),
        )
        self._conn.commit()

    def count_queued(self) -> int:
        cur = self._conn.execute("SELECT COUNT(*) FROM pending_queue")
        row = cur.fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ListingStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
