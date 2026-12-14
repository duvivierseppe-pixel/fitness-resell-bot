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
from pokemon_checker import is_pokemon_listing
from scraper import PLATFORM_CONFIG

logger = logging.getLogger(__name__)

PRICE_TYPE_LABELS: dict[str, str] = {
    "FIXED": "Vaste prijs",
    "MIN_BID": "Bieden vanaf",
    "BID": "Bieden",
    "FAST_BID": "Bieden",
    "FREE": "Gratis",
    "AUCTION": "Veiling (all-in schatting)",
    "NOTK": "N.o.t.k.",
    "SEE_DESCRIPTION": "Zie omschrijving",
}


def _fmt_eur(amount: float) -> str:
    s = f"€{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return s[:-3] if s.endswith(",00") else s


def _clip(text: str, max_len: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 1)].rstrip() + "…"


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
    if any(k in s for k in ("macbook", "ipad", "sonos", "apple", "tweakers", "tech")):
        return "💻"
    if any(k in s for k in ("pokemon", "pokémon", "nintendo", "gameboy", "playstation", "ps5")):
        return "🎮"
    if any(k in s for k in ("stihl", "kamado", "robotmaaier", "tuin", "bbq")):
        return "🌿"
    if any(k in s for k in ("herman miller", "dyson", "kitchenaid", "design")):
        return "🪑"
    return "🏋️"


def build_deal_reply_markup(match: DealMatch) -> dict[str, Any]:
    """Build native Telegram inline URL buttons (never count toward caption length)."""
    listing = match.listing
    ai = match.ai_valuation

    btn_label = "🔨 Naar veilingkavel" if listing.price_type == "AUCTION" else "🔗 Bekijk advertentie"
    row1 = [{"text": btn_label, "url": listing.url}]

    lens_btn: dict[str, str] | None = None
    if listing.image_url and listing.image_url.startswith("http"):
        lens_url = (
            "https://lens.google.com/uploadbyurl?url="
            + urllib.parse.quote(listing.image_url, safe="")
        )
        lens_btn = {"text": "🔍 Google Lens", "url": lens_url}

    shop_q = (
        ai.market_search_query if ai and ai.market_search_query else listing.title
    ).strip()
    is_poke = is_pokemon_listing(listing.search_name, listing.title)
    is_gaming = any(
        k in f"{listing.search_name} {listing.title}".lower()
        for k in ("nintendo", "switch", "gameboy", "game boy", "gamecube", "playstation", "ps5")
    )

    extra_rows: list[list[dict[str, str]]] = []
    if is_poke:
        cm_q = (
            f"{ai.pokemon_card_prices[0].card_name} {ai.pokemon_card_prices[0].card_number}".strip()
            if ai and ai.pokemon_card_prices
            else shop_q
        )
        cm_url = (
            "https://www.cardmarket.com/en/Pokemon/Products/Search?searchString="
            + urllib.parse.quote_plus(cm_q[:80])
        )
        vinted_q = cm_q if "pokemon" in cm_q.lower() or "pokémon" in cm_q.lower() else f"pokemon {cm_q}"
        vinted_url = (
            "https://www.vinted.be/catalog?search_text="
            + urllib.parse.quote_plus(vinted_q[:80])
            + "&order=price_low_to_high"
        )
        extra_rows.append(
            [
                {"text": "🃏 Cardmarket", "url": cm_url},
                {"text": "🔵 Vinted", "url": vinted_url},
            ]
        )
        if lens_btn:
            extra_rows.append([lens_btn])
    elif is_gaming and shop_q:
        shop_url = (
            "https://www.google.com/search?tbm=shop&q="
            + urllib.parse.quote_plus(shop_q[:80])
        )
        vinted_url = (
            "https://www.vinted.be/catalog?search_text="
            + urllib.parse.quote_plus(shop_q[:80])
            + "&order=price_low_to_high"
        )
        extra_rows.append(
            [
                {"text": "🛒 Nieuwprijs", "url": shop_url},
                {"text": "🔵 Vinted", "url": vinted_url},
            ]
        )
        if lens_btn:
            extra_rows.append([lens_btn])
    else:
        row2: list[dict[str, str]] = []
        if lens_btn:
            row2.append(lens_btn)
        if shop_q:
            shop_url = (
                "https://www.google.com/search?tbm=shop&q="
                + urllib.parse.quote_plus(shop_q[:80])
            )
            row2.append({"text": "🛒 Nieuwprijs", "url": shop_url})
        if row2:
            extra_rows.append(row2)

    keyboard: list[list[dict[str, Any]]] = [row1]
    if (
        ai is not None
        and ai.suggested_message_nl
        and listing.price_type != "AUCTION"
    ):
        offer_part = f" (€{ai.suggested_offer_eur})" if ai.suggested_offer_eur else ""
        # Telegram Bot API native copy_text button (max 256 chars)
        keyboard.append(
            [
                {
                    "text": f"📋 Kopieer bodbericht{offer_part}",
                    "copy_text": {"text": _clip(ai.suggested_message_nl, 250)},
                }
            ]
        )
    keyboard.extend(extra_rows)
    return {"inline_keyboard": keyboard}


def estimate_drive_stats(
    straight_line_km: float,
    fuel_l_per_100km: float = 8.5,
    fuel_price_eur_per_l: float = 1.70,
    road_factor: float = 1.22,
    cargo_weight_kg: float | None = None,
    needs_trailer: bool = False,
) -> dict[str, float | int]:
    """
    Estimate realistic BE/NL round-trip road distance, driving time, and fuel cost
    from straight-line Haversine distance, including return-trip cargo weight penalty
    (and trailer drag if an aanhanger/busje is needed).
    """
    one_way_km = max(1.0, straight_line_km * road_factor)
    round_trip_km = round(one_way_km * 2.0)
    # Realistic BE/NL speed profile: first 15 km regional (~50 km/h), highway portion (~95 km/h; ~85 km/h w/ trailer)
    local_part = min(one_way_km, 15.0)
    highway_part = max(0.0, one_way_km - 15.0)
    hwy_speed = 85.0 if needs_trailer else 95.0
    one_way_hours = (local_part / 50.0) + (highway_part / hwy_speed)
    round_trip_minutes = max(5, int(round(one_way_hours * 2.0 * 60.0)))

    # Outbound leg empty (or empty trailer); return leg loaded with cargo_weight_kg
    weight_kg = max(0.0, float(cargo_weight_kg or 0.0))
    trailer_extra = 2.5 if needs_trailer else 0.0
    outbound_l_per_100 = fuel_l_per_100km + trailer_extra
    return_l_per_100 = fuel_l_per_100km + trailer_extra + (weight_kg / 100.0) * 0.4
    total_liters = (one_way_km / 100.0) * (outbound_l_per_100 + return_l_per_100)
    fuel_eur = round(total_liters * fuel_price_eur_per_l)
    return {
        "round_trip_km": int(round_trip_km),
        "round_trip_minutes": round_trip_minutes,
        "fuel_eur": int(fuel_eur),
        "cargo_weight_kg": round(weight_kg, 1),
    }


def _fmt_duration_nl(total_minutes: int) -> str:
    hours, mins = divmod(max(1, total_minutes), 60)
    if hours == 0:
        return f"{mins} min"
    return f"{hours}u{mins:02d}"


def format_deal_html(
    match: DealMatch,
    home_name: str = "",
    car_name: str = "BMW X3",
    fuel_l_per_100km: float = 8.5,
    fuel_price_eur_per_l: float = 1.70,
) -> str:
    """Format a DealMatch as safe Telegram HTML guaranteed <= 1024 chars with closed tags."""
    listing = match.listing
    platform_name = PLATFORM_CONFIG.get(listing.platform, {}).get(
        "name", listing.platform
    )

    location_parts = [_clip(listing.city, 40)]
    if listing.distance_from_home_km is not None and home_name:
        local_tag = " 🏠 (lokaal)" if listing.is_local else ""
        location_parts.append(
            f"{listing.distance_from_home_km:g} km van {home_name}{local_tag}"
        )
    elif listing.distance_km is not None:
        location_parts.append(f"{listing.distance_km:g} km")
    location_str = " • ".join(location_parts)

    if listing.price_type == "FREE":
        emoji = "🎁"
    elif listing.price_type == "AUCTION":
        emoji = "🔨"
    else:
        emoji = _pick_category_emoji(listing.search_name)
    free_badge = "GRATIS " if listing.price_type == "FREE" else ""
    auction_badge = "VEILING " if listing.price_type == "AUCTION" else ""
    gem_badge = (
        "💎 VAGE KANS "
        if match.ai_valuation is not None and match.ai_valuation.is_hidden_gem
        else ""
    )
    local_badge = "🏠 LOKAAL " if listing.is_local else ""
    drop_badge = "📉 PRIJSDALING " if listing.previous_price_eur else ""

    ai = match.ai_valuation

    # Compute drive/cargo stats up front so net profit after fuel can be shown right inside the DEAL block!
    cargo_kg = (
        ai.estimated_weight_kg
        if ai is not None and ai.estimated_weight_kg is not None
        else match.detected_kg
    )
    fit_code = ai.bmw_x3_fit if ai is not None else None
    if cargo_kg is not None and cargo_kg > 500.0:
        fit_code = "aanhanger_nodig"
    needs_trailer = fit_code == "aanhanger_nodig"

    drive: dict[str, float | int] | None = None
    if listing.distance_from_home_km is not None and listing.distance_from_home_km >= 0:
        drive = estimate_drive_stats(
            listing.distance_from_home_km,
            fuel_l_per_100km=fuel_l_per_100km,
            fuel_price_eur_per_l=fuel_price_eur_per_l,
            cargo_weight_kg=cargo_kg,
            needs_trailer=needs_trailer,
        )

    # ─── HEADER (1 compact title block, no redundant search-name wall) ───
    lines = [
        f"{emoji} <b>{gem_badge}{auction_badge}{free_badge}{drop_badge}{local_badge}[{html.escape(platform_name)}]</b>",
        f"<b>{html.escape(_clip(listing.title, 100))}</b>",
    ]

    # ─── HIGHLIGHT PRICE BANNER (Telegram shaded blockquote) ───
    if listing.price_type == "AUCTION" and listing.highest_bid_eur is not None:
        buy_short = f"~{_fmt_eur(listing.price_eur or 0)} all-in"
    elif ai is not None and ai.effective_asking_price_eur is not None:
        buy_short = "GRATIS" if ai.effective_asking_price_eur == 0 else _fmt_eur(ai.effective_asking_price_eur)
    elif listing.price_type == "FREE":
        buy_short = "GRATIS"
    elif listing.price_eur is not None:
        buy_short = _fmt_eur(listing.price_eur)
    else:
        buy_short = PRICE_TYPE_LABELS.get(listing.price_type, listing.price_type)

    if ai is not None:
        resale_str = _fmt_eur(ai.estimated_resale_eur)
        retail_str = _fmt_eur(ai.estimated_retail_eur)
        retail_prefix = "" if ai.retail_price_source else "~"
        retail_meta = (
            f"{ai.percent_of_retail:g}% v/d nieuw ({retail_prefix}{retail_str})"
            if ai.percent_of_retail is not None
            else f"nieuw {retail_prefix}{retail_str}"
        )
        banner_lines = [
            f"🔴 <b>INKOOP:</b> <code>{html.escape(buy_short)}</code>  ➜  🟢 <b>VERKOOP:</b> <code>~{html.escape(resale_str)}</code>"
        ]
        if ai.estimated_profit_eur is not None:
            roi_tag = (
                f"+{int(round(ai.roi_percent))}% ROI"
                if ai.roi_percent is not None and ai.roi_percent > 0
                else ""
            )
            if drive is not None:
                fuel_eur = int(drive["fuel_eur"])
                net_after_fuel = round(ai.estimated_profit_eur - fuel_eur)
                meta_parts = [p for p in (roi_tag, retail_meta, f"na {_fmt_eur(fuel_eur)} benzine") if p]
                banner_lines.append(
                    f"💵 <b>NETTO WINST:</b> <code>+~{html.escape(_fmt_eur(net_after_fuel))}</code> "
                    f"<i>({html.escape(' • '.join(meta_parts))})</i>"
                )
            else:
                meta_parts = [p for p in (roi_tag, retail_meta) if p]
                banner_lines.append(
                    f"💵 <b>WINST:</b> <code>+~{html.escape(_fmt_eur(ai.estimated_profit_eur))}</code> "
                    f"<i>({html.escape(' • '.join(meta_parts))})</i>"
                )
        lines.append("")
        lines.append("<blockquote>" + "\n".join(banner_lines) + "</blockquote>")

    # ─── COMPACT DEAL DETAILS ───
    detail_lines: list[str] = []
    if listing.price_type == "AUCTION" and listing.highest_bid_eur is not None:
        bids_txt = (
            f" • {listing.auction_bids_count} bod(en)"
            if listing.auction_bids_count is not None
            else ""
        )
        detail_lines.append(
            f"🔨 <b>Bod:</b> {html.escape(_fmt_eur(listing.highest_bid_eur))} "
            f"(~{html.escape(_fmt_eur(listing.price_eur or 0))} all-in incl. opgeld & BTW{html.escape(bids_txt)})"
        )
    elif ai is None:
        detail_lines.append(
            f"🔴 <b>Inkoop:</b> <code>{html.escape(_format_price(match))}</code> • {html.escape(_clip(match.reason, 110))}"
        )

    if (
        listing.previous_price_eur is not None
        and listing.price_eur is not None
        and listing.previous_price_eur > listing.price_eur
    ):
        drop_pct = round(
            ((listing.previous_price_eur - listing.price_eur) / listing.previous_price_eur)
            * 100.0
        )
        detail_lines.append(
            f"📉 <b>Gezakt:</b> {html.escape(_fmt_eur(listing.previous_price_eur))} "
            f"→ {html.escape(_fmt_eur(listing.price_eur))} (<b>-{drop_pct}%</b>)"
        )

    if ai is not None:
        if ai.price_note_nl:
            detail_lines.append(f"⚠️ {html.escape(_clip(ai.price_note_nl, 85))}")
        if (
            listing.price_type != "AUCTION"
            and listing.highest_bid_eur is not None
            and listing.highest_bid_eur > 0
        ):
            detail_lines.append(
                f"🔨 <b>Hoogste bod nu:</b> {html.escape(_fmt_eur(listing.highest_bid_eur))}"
            )

        market_bits: list[str] = []
        if (
            ai.market_comps_count
            and ai.market_comps_min_eur is not None
            and ai.market_comps_median_eur is not None
        ):
            hi_eur = (
                ai.market_comps_max_eur
                if ai.market_comps_max_eur is not None
                else ai.market_comps_median_eur
            )
            if ai.market_comps_basis == "sold":
                market_bits.append(
                    f"📊 <b>Verkocht/geres. ({ai.market_comps_count}):</b> "
                    f"~{html.escape(_fmt_eur(ai.market_comps_median_eur))} "
                    f"({html.escape(_fmt_eur(ai.market_comps_min_eur))}–{html.escape(_fmt_eur(hi_eur))})"
                )
            else:
                sold_hint = (
                    f" (1 geres. {html.escape(_fmt_eur(ai.market_comps_sold_median_eur))})"
                    if ai.market_comps_sold_count == 1
                    and ai.market_comps_sold_median_eur is not None
                    else ""
                )
                market_bits.append(
                    f"📊 <b>Vraagprijzen ({ai.market_comps_count}):</b> "
                    f"{html.escape(_fmt_eur(ai.market_comps_min_eur))}–{html.escape(_fmt_eur(hi_eur))}{sold_hint}"
                )
        anchor = (
            min(ai.estimated_resale_eur, ai.market_comps_median_eur)
            if ai.market_comps_median_eur is not None
            else ai.estimated_resale_eur
        )
        list_price = max(50, int(round((anchor * 1.12) / 25.0) * 25))
        fast_sell = max(50, int(round(anchor / 25.0) * 25))
        market_bits.append(
            f"🏷️ <b>Zet:</b> {html.escape(_fmt_eur(list_price))} → {html.escape(_fmt_eur(fast_sell))}"
        )
        detail_lines.append(" • ".join(market_bits))

        if ai.reasoning_nl:
            detail_lines.append(f"💡 <i>{html.escape(_clip(ai.reasoning_nl, 115))}</i>")

        if ai.sell_speed == "moderate":
            risk_txt = (
                html.escape(_clip(ai.sell_risk_nl, 70))
                if ai.sell_risk_nl
                else "extra marge meegerekend"
            )
            detail_lines.append(f"⏳ <b>Trager (2–6 wk):</b> {risk_txt}")

        if ai.is_hidden_gem and ai.buyer_question_nl:
            q_txt = _clip(ai.buyer_question_nl.strip().strip('"').strip("'"), 75)
            if q_txt and not q_txt.endswith("?"):
                q_txt += "?"
            detail_lines.append(f'❓ <b>Koopvraag:</b> "{html.escape(q_txt)}"')

        # Compact 1-line Pokémon check (only when relevant)
        poke_bits: list[str] = []
        if ai.pokemon_authenticity:
            poke_bits.append(
                "✅ Lijkt echt"
                if ai.pokemon_authenticity == "likely_real"
                else "⚠️ Check echtheid"
            )
        if ai.pokemon_condition_grade and ai.pokemon_condition_grade != "UNKNOWN":
            poke_bits.append(f"<b>{html.escape(ai.pokemon_condition_grade)}</b>")
        if ai.pokemon_card_prices:
            card_snippets = [
                f"{_clip(c.card_name, 18)} #{c.card_number} ~{_fmt_eur(c.cardmarket_trend_eur)}"
                for c in ai.pokemon_card_prices[:2]
            ]
            total_adj = sum(c.adjusted_eur for c in ai.pokemon_card_prices)
            poke_bits.append(
                f"Cardmarket (live): {html.escape(', '.join(card_snippets))} "
                f"(~{html.escape(_fmt_eur(total_adj))})"
            )
        if poke_bits:
            detail_lines.append("🃏 " + " • ".join(poke_bits))

    if detail_lines:
        lines.append("")
        lines.extend(detail_lines)

    # ─── COMPACT PICKUP, BMW X3 & FRESHNESS ───
    footer_lines: list[str] = []
    city_short = html.escape(_clip(listing.city, 30))
    if drive is not None:
        dur_str = _fmt_duration_nl(int(drive["round_trip_minutes"]))
        fuel_eur = int(drive["fuel_eur"])
        rt_km = int(drive["round_trip_km"])
        home_icon = " 🏠" if listing.is_local else ""
        car_label = f"{car_name} H&T" if car_name else "H&T"
        footer_lines.append(
            f"🚗 <b>{city_short}</b> ({listing.distance_from_home_km:g} km{home_icon}) • "
            f"{html.escape(car_label)}: ~{html.escape(dur_str)} ({rt_km} km) • ~{html.escape(_fmt_eur(fuel_eur))} benzine"
        )
    else:
        footer_lines.append(f"📍 <b>{html.escape(location_str)}</b>")

    # Show Auto-check only when bulky/heavy (>=25 kg) or disassembly/trailer needed!
    show_fit = (
        fit_code in ("past_gedemonteerd", "aanhanger_nodig")
        or (cargo_kg is not None and cargo_kg >= 25.0)
    )
    if show_fit:
        fit_labels = {
            "past_makkelijk": "✅ Past in X3",
            "past_gedemonteerd": "🔧 Past gedemonteerd in X3",
            "aanhanger_nodig": "⚠️ Aanhanger/busje nodig!",
        }
        fit_txt = fit_labels.get(fit_code or "", "📦 Lading")
        kg_part = f" (~{cargo_kg:g} kg)" if cargo_kg is not None and cargo_kg >= 5 else ""
        note_part = (
            f" — {_clip(ai.bmw_x3_fit_note_nl, 45)}"
            if ai is not None and ai.bmw_x3_fit_note_nl
            else ""
        )
        footer_lines.append(f"📦 {html.escape(fit_txt + kg_part + note_part)}")

    meta_bits: list[str] = []
    if listing.date_label:
        meta_bits.append(f"🕒 {html.escape(_clip(listing.date_label, 28))}")
    if listing.view_count is not None or listing.favorited_count is not None:
        stat_bits: list[str] = []
        if listing.view_count is not None:
            stat_bits.append(f"👀 {listing.view_count} views")
        if listing.favorited_count is not None:
            fav_word = "fav" if listing.favorited_count == 1 else "favs"
            stat_bits.append(f"❤️ {listing.favorited_count} {fav_word}")
        fresh_tag = (
            " ⚡ <b>VERS!</b>"
            if listing.view_count is not None and listing.view_count <= 25
            else ""
        )
        meta_bits.append(" • ".join(stat_bits) + fresh_tag)
    if listing.condition:
        meta_bits.append(html.escape(_clip(listing.condition, 25)))
    if meta_bits:
        footer_lines.append(" • ".join(meta_bits))

    if footer_lines:
        lines.append("")
        lines.extend(footer_lines)

    return "\n".join(lines)


class TelegramNotifier:
    """Send notifications via a Telegram Bot token and chat_id."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout_seconds: int = 15,
        home_name: str = "",
        car_name: str = "BMW X3",
        fuel_l_per_100km: float = 8.5,
        fuel_price_eur_per_l: float = 1.70,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = str(chat_id).strip()
        self.timeout_seconds = timeout_seconds
        self.home_name = home_name.strip()
        self.car_name = car_name.strip()
        self.fuel_l_per_100km = float(fuel_l_per_100km)
        self.fuel_price_eur_per_l = float(fuel_price_eur_per_l)

    @property
    def is_configured(self) -> bool:
        return (
            bool(self.bot_token)
            and bool(self.chat_id)
            and "PLAK_HIER" not in self.bot_token
            and "PLAK_HIER" not in self.chat_id
        )

    def _post_json_result(
        self, method: str, payload: dict[str, Any]
    ) -> tuple[bool, dict[str, Any] | None, str]:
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
                return bool(result.get("ok")), result, ""
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if "message is not modified" in err_body.lower():
                return True, None, "not_modified"
            logger.error("Telegram API fout (%s %s): %s", method, exc.code, err_body)
            return False, None, err_body
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.error("Telegram netwerkfout (%s): %s", method, exc)
            return False, None, str(exc)

    def _post_json(self, method: str, payload: dict[str, Any]) -> bool:
        ok, _, _ = self._post_json_result(method, payload)
        return ok

    def send_text(
        self, html_text: str, reply_markup: dict[str, Any] | None = None
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._post_json("sendMessage", payload)

    def send_deal(self, match: DealMatch) -> bool:
        caption = format_deal_html(
            match,
            home_name=self.home_name,
            car_name=self.car_name,
            fuel_l_per_100km=self.fuel_l_per_100km,
            fuel_price_eur_per_l=self.fuel_price_eur_per_l,
        )
        reply_markup = build_deal_reply_markup(match)
        if match.listing.image_url:
            sent = self._post_json(
                "sendPhoto",
                {
                    "chat_id": self.chat_id,
                    "photo": match.listing.image_url,
                    "caption": caption,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup,
                },
            )
            if sent:
                return True
            logger.warning("sendPhoto mislukt, val terug op tekstbericht.")

        return self.send_text(caption, reply_markup=reply_markup)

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

    def format_live_status_html(
        self,
        checked_at_label: str,
        day_stats: dict[str, int],
        run_fetched: int,
        run_new: int,
        run_local_new: int,
        run_price_drops: int,
        run_deals_sent: int,
    ) -> str:
        """Build a compact single-message live status dashboard for Telegram."""
        home_part = f" rond {self.home_name}" if self.home_name else " lokaal"
        drop_part = f" • {run_price_drops} prijsdaling(en)" if run_price_drops > 0 else ""
        return "\n".join(
            [
                "🟢 <b>Resell Bot — Live Status</b>",
                f"🕒 <b>Laatste check:</b> {html.escape(checked_at_label)}",
                f"🔎 <b>Laatste run:</b> {run_fetched} gescand • <b>{run_new}</b> nieuw ({run_local_new}{html.escape(home_part)} 🏠){html.escape(drop_part)} • <b>{run_deals_sent}</b> topdeals",
                f"📊 <b>Vandaag totaal:</b> {day_stats.get('runs', 0)} checks • {day_stats.get('new_listings', 0)} nieuw • <b>{day_stats.get('deals_sent', 0)}</b> topdeals verstuurd",
            ]
        )

    def update_live_status(
        self,
        message_id: int | None,
        checked_at_label: str,
        day_stats: dict[str, int],
        run_fetched: int,
        run_new: int,
        run_local_new: int,
        run_price_drops: int,
        run_deals_sent: int,
    ) -> int | None:
        """Edit the single pinned live status message, or create & pin it on first run."""
        text = self.format_live_status_html(
            checked_at_label=checked_at_label,
            day_stats=day_stats,
            run_fetched=run_fetched,
            run_new=run_new,
            run_local_new=run_local_new,
            run_price_drops=run_price_drops,
            run_deals_sent=run_deals_sent,
        )
        if message_id is not None:
            ok, _, _ = self._post_json_result(
                "editMessageText",
                {
                    "chat_id": self.chat_id,
                    "message_id": int(message_id),
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            if ok:
                return int(message_id)
            logger.warning(
                "Kon live statusbericht %s niet bijwerken; maak een nieuw vastgezet bericht aan.",
                message_id,
            )

        ok, resp, _ = self._post_json_result(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "disable_notification": True,
            },
        )
        if not ok or not isinstance(resp, dict):
            return message_id
        new_id = (resp.get("result") or {}).get("message_id")
        if isinstance(new_id, int):
            self._post_json_result(
                "pinChatMessage",
                {
                    "chat_id": self.chat_id,
                    "message_id": new_id,
                    "disable_notification": True,
                },
            )
            return new_id
        return message_id
