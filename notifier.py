"""Telegram Bot API notification sender (standard library only)."""

from __future__ import annotations

import html
import json
import logging
import urllib.error
import urllib.parse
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


def _fmt_eur(amount: float) -> str:
    s = f"€{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return s[:-3] if s.endswith(",00") else s


def _format_price(match: DealMatch) -> str:
    listing = match.listing
    label = PRICE_TYPE_LABELS.get(listing.price_type, listing.price_type)
    if listing.price_type == "FREE":
        return "Gratis"
    if listing.price_eur is None:
        return label
    return f"{_fmt_eur(listing.price_eur)} ({label})"


def _pick_category_emoji(search_name: str) -> str:
    s = search_name.lower()
    if any(k in s for k in ("festool", "makita", "milwaukee", "dewalt", "gereedschap")):
        return "🔧"
    if any(k in s for k in ("fiets", "gravel", "garmin", "koers")):
        return "🚲"
    if any(k in s for k in ("koffie", "sage", "jura", "espresso")):
        return "☕"
    if any(k in s for k in ("macbook", "ipad", "sonos", "apple")):
        return "💻"
    if any(k in s for k in ("pokemon", "pokémon", "nintendo", "gameboy", "playstation", "ps5")):
        return "🎮"
    if any(k in s for k in ("stihl", "kamado", "robotmaaier", "tuin", "bbq")):
        return "🌿"
    if any(k in s for k in ("herman miller", "dyson", "kitchenaid", "design")):
        return "🪑"
    return "🏋️"


def format_deal_html(match: DealMatch, home_name: str = "") -> str:
    """Format a DealMatch (with optional AI retail valuation & offer message) as Telegram HTML."""
    listing = match.listing
    platform_name = PLATFORM_CONFIG.get(listing.platform, {}).get(
        "name", listing.platform
    )

    location_parts = [listing.city]
    if listing.distance_from_home_km is not None and home_name:
        local_tag = " 🏠 (lokaal)" if listing.is_local else ""
        location_parts.append(f"{listing.distance_from_home_km:g} km van {home_name}{local_tag}")
    elif listing.distance_km is not None:
        location_parts.append(f"{listing.distance_km:g} km")
    location_str = " • ".join(location_parts)

    emoji = "🎁" if listing.price_type == "FREE" else _pick_category_emoji(listing.search_name)
    free_badge = "GRATIS " if listing.price_type == "FREE" else ""
    local_badge = "🏠 LOKAAL " if listing.is_local else ""
    drop_badge = "📉 PRIJSDALING " if listing.previous_price_eur else ""
    lines = [
        f"{emoji} <b>{free_badge}{drop_badge}{local_badge}[{html.escape(platform_name)}] {html.escape(listing.search_name)}</b>",
        f"<b>{html.escape(listing.title)}</b>",
        "",
        f"💶 <b>Vraagprijs:</b> {html.escape(_format_price(match))}",
    ]

    if (
        listing.previous_price_eur is not None
        and listing.price_eur is not None
        and listing.previous_price_eur > listing.price_eur
    ):
        drop_pct = round(
            ((listing.previous_price_eur - listing.price_eur) / listing.previous_price_eur)
            * 100.0
        )
        lines.append(
            f"📉 <b>Prijs gezakt:</b> was {html.escape(_fmt_eur(listing.previous_price_eur))} "
            f"→ nu {html.escape(_fmt_eur(listing.price_eur))} (<b>-{drop_pct}%</b>)"
        )

    ai = match.ai_valuation
    if ai is not None:
        if ai.price_note_nl:
            lines.append(f"⚠️ <b>Prijsdetail:</b> {html.escape(ai.price_note_nl)}")
        if listing.highest_bid_eur is not None and listing.highest_bid_eur > 0:
            lines.append(
                f"🔨 <b>Hoogste bod nu:</b> {html.escape(_fmt_eur(listing.highest_bid_eur))}"
            )
        retail_str = _fmt_eur(ai.estimated_retail_eur)
        resale_str = _fmt_eur(ai.estimated_resale_eur)
        if ai.percent_of_retail is not None:
            lines.append(
                f"🏷️ <b>Nieuwprijs (schatting):</b> ~{html.escape(retail_str)} "
                f"(<b>{ai.percent_of_retail:g}%</b> van nieuw)"
            )
        else:
            lines.append(f"🏷️ <b>Nieuwprijs (schatting):</b> ~{html.escape(retail_str)}")

        profit_str = (
            f" (+~{_fmt_eur(ai.estimated_profit_eur)} winst)"
            if ai.estimated_profit_eur is not None
            else ""
        )
        lines.append(
            f"📈 <b>Snelle resell-waarde:</b> ~{html.escape(resale_str)}{html.escape(profit_str)}"
        )
        if (
            ai.market_comps_count
            and ai.market_comps_min_eur is not None
            and ai.market_comps_median_eur is not None
        ):
            lines.append(
                f"📊 <b>Marktcheck ({ai.market_comps_count} online):</b> "
                f"laagste {html.escape(_fmt_eur(ai.market_comps_min_eur))} • "
                f"mediaan {html.escape(_fmt_eur(ai.market_comps_median_eur))}"
            )
        # Smart flip asking-price tip (~10% above conservative fast-resale anchor)
        anchor = (
            min(ai.estimated_resale_eur, ai.market_comps_median_eur)
            if ai.market_comps_median_eur is not None
            else ai.estimated_resale_eur
        )
        list_price = max(50, int(round((anchor * 1.12) / 25.0) * 25))
        fast_sell = max(50, int(round(anchor / 25.0) * 25))
        lines.append(
            f"🏷️ <b>Doorverkooptip:</b> zet online voor ~{html.escape(_fmt_eur(list_price))} "
            f"→ snel weg rond {html.escape(_fmt_eur(fast_sell))}"
        )
        if ai.reasoning_nl:
            lines.append(f"💡 <i>{html.escape(ai.reasoning_nl)}</i>")
    else:
        lines.append(f"🔥 <b>Deal:</b> {html.escape(match.reason)}")

    lines.append(f"📍 <b>Locatie:</b> {html.escape(location_str)}")
    if listing.condition:
        lines.append(f"📦 <b>Staat:</b> {html.escape(listing.condition)}")
    if listing.date_label:
        lines.append(f"🕒 <b>Geplaatst:</b> {html.escape(listing.date_label)}")
    if listing.seller_name and listing.seller_name != "Onbekend":
        sid = f" (id: {listing.seller_id})" if listing.seller_id else ""
        lines.append(f"👤 <b>Verkoper:</b> {html.escape(listing.seller_name + sid)}")

    if ai is not None and ai.suggested_message_nl:
        offer_label = (
            f" (bod €{ai.suggested_offer_eur})" if ai.suggested_offer_eur else ""
        )
        lines.append("")
        lines.append(f"💬 <b>Tik om te kopiëren{html.escape(offer_label)}:</b>")
        lines.append(f"<code>{html.escape(ai.suggested_message_nl)}</code>")

    links = [
        f'🔗 <a href="{html.escape(listing.url, quote=True)}">Bekijk advertentie</a>'
    ]
    if listing.image_url:
        lens_url = (
            "https://lens.google.com/uploadbyurl?url="
            + urllib.parse.quote(listing.image_url, safe="")
        )
        links.append(f'🔍 <a href="{html.escape(lens_url, quote=True)}">Google Lens</a>')
    shop_q = (ai.market_search_query if ai and ai.market_search_query else listing.title).strip()
    if shop_q:
        shop_url = "https://www.google.com/search?tbm=shop&q=" + urllib.parse.quote_plus(shop_q)
        links.append(f'🛒 <a href="{html.escape(shop_url, quote=True)}">Nieuwprijs</a>')

    lines.append("")
    lines.append(" • ".join(links))

    message = "\n".join(lines)
    # Telegram photo caption limit is 1024 characters
    if len(message) > 1000:
        message = message[:997] + "..."
    return message


class TelegramNotifier:
    """Send notifications via a Telegram Bot token and chat_id."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout_seconds: int = 15,
        home_name: str = "",
    ) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = str(chat_id).strip()
        self.timeout_seconds = timeout_seconds
        self.home_name = home_name.strip()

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
        caption = format_deal_html(match, home_name=self.home_name)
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

    def send_daily_summary(self, stats: dict[str, int], day_key: str) -> bool:
        home_part = f" rond {self.home_name}" if self.home_name else " lokaal"
        text = "\n".join(
            [
                f"📊 <b>Dagelijkse status — Fitness Resell Bot ({html.escape(day_key)})</b>",
                f"✅ Bot draait actief ({stats.get('runs', 0)} controles vandaag)",
                f"• Nieuwe advertenties: <b>{stats.get('new_listings', 0)}</b> (waarvan <b>{stats.get('local_new', 0)}</b>{html.escape(home_part)} 🏠)",
                f"• Prijsdalingen (≥15%): <b>{stats.get('price_drops', 0)}</b>",
                f"• Door AI beoordeeld: <b>{stats.get('ai_checked', 0)}</b>",
                f"• Topdeals doorgestuurd: <b>{stats.get('deals_sent', 0)}</b>",
            ]
        )
        return self.send_text(text)
