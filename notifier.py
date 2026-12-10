"""Telegram Bot API notification sender (standard library only)."""

from __future__ import annotations

import html
import json
import logging
import urllib.error
import urllib.request
from typing import Any

from deals import DealMatch
from scraper import PLATFORM_CONFIG

logger = logging.getLogger(__name__)

PRICE_TYPE_LABELS: dict[str, str] = {
    "FIXED": "Vaste prijs",
    "MIN_BID": "Bieden vanaf",
    "BID": "Bieden",
    "FAST_BID": "Bieden",
    "FREE": "Gratis",
    "NOTK": "N.o.t.k.",
    "SEE_DESCRIPTION": "Zie omschrijving",
}


def _format_price(match: DealMatch) -> str:
    listing = match.listing
    label = PRICE_TYPE_LABELS.get(listing.price_type, listing.price_type)
    if listing.price_type == "FREE":
        return "Gratis"
    if listing.price_eur is None:
        return label
    price_str = f"€{listing.price_eur:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    if price_str.endswith(",00"):
        price_str = price_str[:-3]
    return f"{price_str} ({label})"


def format_deal_html(match: DealMatch) -> str:
    """Format a DealMatch as a clean Telegram HTML message."""
    listing = match.listing
    platform_name = PLATFORM_CONFIG.get(listing.platform, {}).get(
        "name", listing.platform
    )

    location_parts = [listing.city]
    if listing.distance_km is not None:
        location_parts.append(f"{listing.distance_km:g} km")
    location_str = " • ".join(location_parts)

    lines = [
        f"🏋️ <b>[{html.escape(platform_name)}] {html.escape(listing.search_name)}</b>",
        f"<b>{html.escape(listing.title)}</b>",
        "",
        f"💶 <b>Prijs:</b> {html.escape(_format_price(match))}",
        f"🔥 <b>Deal:</b> {html.escape(match.reason)}",
        f"📍 <b>Locatie:</b> {html.escape(location_str)}",
    ]

    if listing.condition:
        lines.append(f"📦 <b>Staat:</b> {html.escape(listing.condition)}")
    if listing.date_label:
        lines.append(f"🕒 <b>Geplaatst:</b> {html.escape(listing.date_label)}")

    lines.append("")
    lines.append(f'🔗 <a href="{html.escape(listing.url, quote=True)}">Bekijk advertentie</a>')

    message = "\n".join(lines)
    # Telegram photo caption limit is 1024 characters
    if len(message) > 1000:
        message = message[:997] + "..."
    return message


class TelegramNotifier:
    """Send notifications via a Telegram Bot token and chat_id."""

    def __init__(self, bot_token: str, chat_id: str, timeout_seconds: int = 15) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = str(chat_id).strip()
        self.timeout_seconds = timeout_seconds

    @property
    def is_configured(self) -> bool:
        return (
            bool(self.bot_token)
            and bool(self.chat_id)
            and "PLAK_HIER" not in self.bot_token
            and "PLAK_HIER" not in self.chat_id
        )

    def _post_json(self, method: str, payload: dict[str, Any]) -> bool:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                return bool(result.get("ok"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            logger.error("Telegram API fout (%s %s): %s", method, exc.code, err_body)
            return False
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.error("Telegram netwerkfout (%s): %s", method, exc)
            return False

    def send_text(self, html_text: str) -> bool:
        return self._post_json(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": html_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            },
        )

    def send_deal(self, match: DealMatch) -> bool:
        caption = format_deal_html(match)
        if match.listing.image_url:
            sent = self._post_json(
                "sendPhoto",
                {
                    "chat_id": self.chat_id,
                    "photo": match.listing.image_url,
                    "caption": caption,
                    "parse_mode": "HTML",
                },
            )
            if sent:
                return True
            logger.warning("sendPhoto mislukt, val terug op tekstbericht.")

        return self.send_text(caption)
