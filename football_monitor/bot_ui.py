"""Telegram control panel for the live Under monitor.

Handlers use module-level objects initialized by start_bot_polling. Edits use aiogram
conversation state, and authorization is enforced on both messages and callback queries.
"""

import asyncio
import html
import logging
import re
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional, Any, Callable, Awaitable
from uuid import uuid4
from zoneinfo import ZoneInfo

import aiohttp
from aiogram import Bot, Dispatcher, F, Router, BaseMiddleware
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, TelegramObject
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramBadRequest

from auto_sell import DWELL_SECONDS, mask_wallet, stop_history_text
from config_manager import (
    RuntimeConfig,
    MAX_ALERT_COOLDOWN_MINUTES,
    MAX_STOP_LOSS_PERCENT,
    MIN_ALERT_COOLDOWN_MINUTES,
    MIN_STOP_LOSS_PERCENT,
    SUPPORTED_LEAGUES,
    UNDER_DEFAULT_THRESHOLDS,
)
from daily_report import all_time_stats_text, clean_title
from stop_simulation import stop_simulation_text
from market_diagnostics import MarketDiagnostics
from market_discovery import POLL_INTERVAL_SECONDS
from nba_sell import PENDING as NBA_PENDING, REF_PATTERN as NBA_REF, parse_price as nba_price

logger = logging.getLogger("BotUI")

router = Router()
config: RuntimeConfig = None
# Set by start_bot_polling, like config.
health: Any = None
allowed_chat_id: Optional[int] = None
test_sender: Any = None
market_fetcher: Callable[[], Awaitable[dict]] | None = None
rearm_alert: Callable[[str, datetime], int | None] | None = None
market_diagnostics: MarketDiagnostics | None = None
alert_db: sqlite3.Connection | None = None
outcome_refresher: Callable[[], Awaitable[Any]] | None = None  # Records results that arrived since the last check.
auto_seller: Any = None  # The automatic stop loss, or None when no wallet is configured.
nba_seller: Any = None  # NBA sell orders, or None when no wallet is configured.
OUTCOME_REFRESH_TIMEOUT = 8


class AuthMiddleware(BaseMiddleware):
    """Silently ignores all events from unauthorized chat IDs."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        chat_id = None
        if isinstance(event, Message):
            chat_id = event.chat.id
        elif isinstance(event, CallbackQuery):
            chat_id = event.message.chat.id if event.message else None

        if allowed_chat_id is None or chat_id != allowed_chat_id:
            return  # silently ignore unauthorized users

        return await handler(event, data)


class BotStates(StatesGroup):
    """Input awaited after an authorized user selects a menu action."""
    waiting_for_under_threshold = State()
    waiting_for_schedule = State()
    waiting_for_alert_cooldown = State()
    waiting_for_stop_loss_percent = State()
    waiting_for_market_link = State()
    confirming_reported_match = State()
    approving_market_tag = State()

def get_main_menu_kb():
    buttons = [
        [InlineKeyboardButton(text="⚙️ Edit Thresholds", callback_data="menu_thresholds")],
        [InlineKeyboardButton(text="🏆 Manage Leagues", callback_data="menu_leagues")],
        [InlineKeyboardButton(text="⏸ Halftime 0-0 Alerts", callback_data="menu_halftime")],
        [InlineKeyboardButton(text="📋 View Thresholds", callback_data="view_thresholds:0")],
        [InlineKeyboardButton(text="⚽ Live Markets", callback_data="live_markets:0")],
        [InlineKeyboardButton(text="⚙️ Settings", callback_data="menu_settings")],
        [InlineKeyboardButton(text="❌ Close", callback_data="menu_close")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_settings_menu_kb():
    # fair_value = "On" if config.fair_value_enabled else "Off"  # Fair Value is switched off (commented out).
    buttons = [
        [InlineKeyboardButton(text="📊 Status", callback_data="menu_status")],
        [InlineKeyboardButton(text="🕒 Monitoring Schedule", callback_data="menu_schedule")],
        [InlineKeyboardButton(text="❄️ Edit Cooldown", callback_data="edit_alert_cooldown")],
        [InlineKeyboardButton(text=f"🛡️ Auto Stop Loss · {'On' if config.auto_sell_enabled else 'Off'}",
                              callback_data="menu_auto_sell")],
        [InlineKeyboardButton(text=f"🏀 NBA Sell Orders · {'On' if config.nba_sell_enabled else 'Off'}",
                              callback_data="menu_nba")],
        # [InlineKeyboardButton(text=f"📈 Fair Value · {fair_value}", callback_data="toggle_fair_value")],
        [InlineKeyboardButton(text="📈 All-Time Statistics", callback_data="all_time_stats")],
        [InlineKeyboardButton(text="🔎 Report Missing Alert", callback_data="report_market")],
        [InlineKeyboardButton(text="🔔 Send Test Notification", callback_data="test_notification")],
        [InlineKeyboardButton(text="⬅️ Back to Main Menu", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def paged_kb(prefix, page, count, page_size, refresh=False):
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Previous", callback_data=f"{prefix}:{page - 1}"))
    if (page + 1) * page_size < count:
        nav.append(InlineKeyboardButton(text="Next ➡️", callback_data=f"{prefix}:{page + 1}"))
    buttons = [nav] if nav else []
    if refresh:
        buttons.append([InlineKeyboardButton(text="🔄 Refresh", callback_data=f"{prefix}:{page}")])
    buttons.append([InlineKeyboardButton(text="🏠 Main menu", callback_data="menu_main")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_thresholds_menu_kb():
    buttons = [
        [InlineKeyboardButton(text=f"{data['flag']} {league}", callback_data=f"under_league:{league}")]
        for league, data in SUPPORTED_LEAGUES.items()
    ]
    buttons.append([InlineKeyboardButton(text="🌍 All leagues", callback_data="under_all")])
    buttons.append([InlineKeyboardButton(text="⬅️ Back to Main Menu", callback_data="menu_main")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

# The lines the edit buttons accept, built from the same list the buttons are made from
# (str(line), as in their callback_data), so a new line needs no change here.
COOLDOWN_CHOICES = (5, 10, 15, 20)  # quick buttons of Edit Cooldown
UNDER_LINE_PATTERN = "|".join(re.escape(str(line)) for line in UNDER_DEFAULT_THRESHOLDS)

def get_under_lines_kb(league: str):
    buttons = [
        [InlineKeyboardButton(
            text=f"Under {line} · {config.get_under_threshold(league, line) * 100:g}¢",
            callback_data=f"under_edit:{line}:{league}",
        )]
        for line in UNDER_DEFAULT_THRESHOLDS
    ]
    buttons.append([InlineKeyboardButton(text="⬅️ Leagues", callback_data="menu_thresholds")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_under_all_lines_kb():
    buttons = [[InlineKeyboardButton(text=f"Under {line}", callback_data=f"under_all_edit:{line}")]
               for line in UNDER_DEFAULT_THRESHOLDS]
    buttons.append([InlineKeyboardButton(text="⬅️ Leagues", callback_data="menu_thresholds")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_leagues_menu_kb():
    buttons = []
    for league, data in SUPPORTED_LEAGUES.items():
        is_active = league in config.active_leagues
        status = "✅" if is_active else "❌"
        flag = data.get("flag", "")
        disp_name = f"{league}   {flag}".strip()
        buttons.append([InlineKeyboardButton(text=f"{status}   {disp_name}", callback_data=f"toggle_league_{league}")])
        
    buttons.append([InlineKeyboardButton(text="⬅️ Back to Main Menu", callback_data="menu_main")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_halftime_menu_kb():
    buttons = [[InlineKeyboardButton(text="✅ All leagues", callback_data="halftime_all:1"),
                InlineKeyboardButton(text="❌ None", callback_data="halftime_all:0")]]
    for league, data in SUPPORTED_LEAGUES.items():
        status = "✅" if league in config.halftime_leagues else "❌"
        buttons.append([InlineKeyboardButton(text=f"{status}   {league}   {data.get('flag', '')}".strip(),
                                             callback_data=f"toggle_ht_{league}")])
    buttons.append([InlineKeyboardButton(text="⬅️ Back to Main Menu", callback_data="menu_main")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

HALFTIME_MENU_TEXT = ("⏸ *Halftime 0-0 Alerts*\nGet a message when a match in a selected league "
                      "goes into halftime goalless. Independent of the Under alerts and of Manage Leagues.")


@router.message(Command("menu", "start"))
async def cmd_menu(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("🛠 *Soccer Monitor Control Panel*", reply_markup=get_main_menu_kb(), parse_mode="Markdown")

@router.message(F.reply_to_message.text.regexp(NBA_REF, mode="search"))
async def nba_price_reply(message: Message):
    """A price typed as a reply to an NBA question (or to any message carrying its Ref)."""
    if nba_seller is None:
        await message.answer("NBA sell orders are not available: no selling wallet is set up.")
        return
    row_id = int(NBA_REF.search(message.reply_to_message.text).group(1))
    await message.answer(nba_seller.set_price(row_id, message.text or ""), parse_mode="HTML")


async def is_bare_nba_price(message: Message) -> bool:
    """A number sent on its own while an NBA price is being asked for.
    Async on purpose: aiogram runs a plain filter in another thread, where the database cannot be used."""
    return nba_seller is not None and nba_price(message.text or "") is not None and bool(nba_seller.asked())


@router.message(StateFilter(None), is_bare_nba_price)
async def nba_price_message(message: Message):
    if message.reply_to_message is not None and "NBA" in (message.reply_to_message.text or ""):
        await message.answer("Reply to the message of one bet (it ends with its Ref).")  # e.g. a reply to the menu
        return
    asked = nba_seller.asked()
    if len(asked) > 1:
        await message.answer("Several bets are waiting for a price. Reply to the message of the bet you mean.")
        return
    await message.answer(nba_seller.set_price(asked[0]["id"], message.text), parse_mode="HTML")


def nba_menu() -> tuple[str, InlineKeyboardMarkup]:
    lines = ["🏀 <b>NBA Sell Orders</b>", ""]
    rows = []
    if nba_seller is None:
        lines += ["⚠️ <b>Not available.</b> No selling wallet is set up.",
                  "Put SOCCER_SELL_PRIVATE_KEY and SOCCER_SELL_WALLET_ADDRESS in the server's .env and restart the bot.", ""]
    else:
        lines += [f"Status: <b>{nba_seller.status()}</b>", ""]
        lines += [f"⚠️ {html.escape(problem)}" for problem in nba_seller.setup_problems]
    lines += ["Buy a full-game NBA winner or spread in your selling wallet and you are asked for a sell price.",
              "📤 The limit sell is placed once the game is live and a point is scored. It sells <b>real shares</b>.",
              "⏱ 5 minutes to answer, then one reminder for 5 more.",
              "🔁 While the game is on, shares with no sell order get one again, up to 5 hours after the start.",
              "ℹ️ Asks about every NBA bet whose game has not ended, also ones held when you switch it on."]
    if nba_seller is not None:
        pending = nba_seller.rows(*NBA_PENDING)
        if pending:
            lines += ["", "<b>Waiting</b>"]
        for row in pending:
            state = (f"sell at {row['cents']}¢, game {nba_seller.local(row['start'])}" if row["state"] == "waiting"
                     else "no price yet")
            lines.append(f"• NBA-{row['id']} {html.escape(row['label'])}: {state}")
            rows.append([InlineKeyboardButton(text=f"✖️ Cancel NBA-{row['id']}", callback_data=f"nba_cancel:{row['id']}")])
        active = nba_seller.rows("active")
        if active:
            lines += ["", "<b>Selling</b>"]
        for row in active:
            state = "offered" if nba_seller.open_orders(row) else "no order on the book right now,"
            lines.append(f"• NBA-{row['id']} {html.escape(row['label'])}: {state} at {row['cents']}¢")
            rows.append([InlineKeyboardButton(text=f"✖️ Stop selling NBA-{row['id']}", callback_data=f"nba_cancel:{row['id']}")])
        rows.append([InlineKeyboardButton(text="⏹ Turn off" if config.nba_sell_enabled else "▶️ Turn on",
                                          callback_data="nba_toggle")])
        rows.append([InlineKeyboardButton(text="🔄 Refresh", callback_data="menu_nba")])
    rows.append([InlineKeyboardButton(text="⬅️ Settings", callback_data="menu_settings")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def show_nba_menu(callback: CallbackQuery) -> None:
    text, keyboard = nba_menu()
    try:
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc):
            raise


@router.callback_query(F.data == "menu_nba")
async def cb_menu_nba(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_nba_menu(callback)
    await callback.answer()


async def turn_nba_off(callback: CallbackQuery) -> None:
    if not config.set_nba_sell(False):
        await callback.answer("Could not save the setting. Try again.", show_alert=True)
        return
    if nba_seller is not None:
        nba_seller.forget()
    await show_nba_menu(callback)
    await callback.answer("NBA sell orders are off. Orders already on Polymarket stay there, without fill messages.", show_alert=True)


@router.callback_query(F.data == "nba_toggle")
async def cb_nba_toggle(callback: CallbackQuery):
    if nba_seller is None:
        await callback.answer("No selling wallet is set up.", show_alert=True)
        return
    if not config.nba_sell_enabled:
        if not config.set_nba_sell(True):
            await callback.answer("Could not save the setting. Try again.", show_alert=True)
            return
        nba_seller.wake.set()
        await show_nba_menu(callback)
        await callback.answer("NBA sell orders are on. You will be asked about new NBA bets.", show_alert=True)
        return
    waiting = len(nba_seller.rows("waiting", "active"))
    if not waiting:
        await turn_nba_off(callback)
        return
    await callback.message.edit_text(
        f"⚠️ <b>Turn off NBA Sell Orders?</b>\n\n{waiting} bet(s) are still being handled. Waiting ones get no order, "
        "and orders already on Polymarket stay there, but are no longer put back or reported.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⏹ Yes, turn off", callback_data="nba_off")],
            [InlineKeyboardButton(text="⬅️ Cancel", callback_data="menu_nba")],
        ]), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "nba_off")
async def cb_nba_off(callback: CallbackQuery):
    await turn_nba_off(callback)


@router.callback_query(F.data.regexp(r"^nba_(skip|cancel|stop):\d+$"))
async def cb_nba_cancel(callback: CallbackQuery):
    """"No order" under a question, "Stop selling" under an order message, or a button of the menu."""
    if nba_seller is None:
        await callback.answer("NBA sell orders are unavailable.", show_alert=True)
        return
    action, row_id = callback.data.split(":")
    reply = nba_seller.cancel(int(row_id)) if action == "nba_skip" else await nba_seller.stop(int(row_id))
    await callback.answer(reply, show_alert=True)
    if action == "nba_cancel":
        await show_nba_menu(callback)
    else:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass


@router.callback_query(F.data == "menu_main")
async def cb_menu_main(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("🛠 *Soccer Monitor Control Panel*", reply_markup=get_main_menu_kb(), parse_mode="Markdown")
    await callback.answer()

@router.callback_query(F.data == "menu_settings")
async def cb_menu_settings(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("⚙️ Settings", reply_markup=get_settings_menu_kb())
    await callback.answer()

@router.callback_query(F.data == "menu_close")
async def cb_menu_close(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await callback.answer()
    except TelegramBadRequest:
        pass
    
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass

@router.callback_query(F.data == "menu_status")
async def cb_menu_status(callback: CallbackQuery):
    active_cnt = len(config.active_leagues)
    text = f"📊 *Status*\n\nActive Leagues: {active_cnt}\n"
    hours = f"{config.monitor_start}–{config.monitor_end}"
    text += f"Polling: every {POLL_INTERVAL_SECONDS} seconds, {hours}"
    if health is not None:
        # Recorded from calls the daemon already makes; opening this menu probes nothing.
        text += "\n\n🔌 *API Health*\n" + "\n".join(health.status_lines())
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Settings", callback_data="menu_settings")]])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")
    await callback.answer()


@router.callback_query(F.data == "all_time_stats")
async def cb_all_time_stats(callback: CallbackQuery):
    """Win rates of all recorded alerts, computed from the alert log when opened."""
    if alert_db is None:
        await callback.answer("Statistics are unavailable.", show_alert=True)
        return
    if outcome_refresher is not None:
        # Results of finished matches are looked up now, so the screen is not behind the hourly refresh.
        try:
            await asyncio.wait_for(outcome_refresher(), OUTCOME_REFRESH_TIMEOUT)
        except Exception:
            logger.warning("Could not refresh alert outcomes before showing the statistics")
    try:
        text = all_time_stats_text(alert_db)
    except sqlite3.Error:
        logger.exception("Could not compute all-time statistics")
        await callback.answer("Could not read the alert history.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Settings", callback_data="menu_settings")]])
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()

@router.callback_query(F.data.regexp(r"^view_thresholds:\d+$"))
async def cb_view_thresholds(callback: CallbackQuery):
    leagues = list(SUPPORTED_LEAGUES)
    size = 5
    page = min(int(callback.data.split(":")[1]), (len(leagues) - 1) // size)
    lines = ["📋 Effective thresholds", "Custom values are marked with ✏️; other values are defaults.", ""]
    for league in leagues[page * size:(page + 1) * size]:
        status = "enabled" if league in config.active_leagues else "disabled"
        lines.append(f"{SUPPORTED_LEAGUES[league]['flag']} {league} ({status})")
        for line in UNDER_DEFAULT_THRESHOLDS:
            marker = " ✏️" if str(line) in config.under_thresholds.get(league, {}) else ""
            lines.append(f"  Under {line}: {config.get_under_threshold(league, line) * 100:g}¢{marker}")
        lines.append("")
    await callback.message.edit_text("\n".join(lines), reply_markup=paged_kb("view_thresholds", page, len(leagues), size))
    await callback.answer()

@router.callback_query(F.data.regexp(r"^live_markets:\d+$"))
async def cb_live_markets(callback: CallbackQuery):
    """Fetch and render current markets whenever the view is opened or paged."""
    await callback.answer()
    try:
        if market_fetcher is None:
            raise RuntimeError("Live market fetching is unavailable")
        snapshot = await market_fetcher()
    except Exception:
        logger.exception("Could not refresh live markets")
        await callback.message.edit_text(
            "⚽ Live markets\nCould not fetch current markets. Please try again.",
            reply_markup=paged_kb("live_markets", 0, 0, 6, refresh=True),
        )
        return
    markets = [(market, price) for market, price in snapshot.get("markets", [])
               if market.league in config.active_leagues and price is not None
               and 0 < price <= config.get_under_threshold(market.league, market.line)]
    markets.sort(key=lambda item: (item[0].league, item[0].title, item[0].line))
    size = 6
    page = min(int(callback.data.split(":")[1]), max(0, (len(markets) - 1) // size))
    at = snapshot["at"].astimezone(ZoneInfo(config.monitor_timezone)).strftime("%Y-%m-%d %H:%M %Z")
    text = f"⚽ Live markets\nFetched: {at}\nPrices may change at any time.\n"
    if not markets:
        text += "\nNo live markets at or below your limits in enabled leagues."
    for market, price in markets[page * size:(page + 1) * size]:
        ask = f"{price * 100:g}¢" if price is not None else "No ask"
        text += f"\n\n{clean_title(market.title)}\n{market.league} · Under {market.line}\nAsk: {ask}"
        if market.score:
            text += f" · Score: {market.score}"
        if market.elapsed:
            text += f" · ⏱ {market.elapsed}"
    text += "\n\nA qualifying price may already have alerted."
    try:
        await callback.message.edit_text(text, reply_markup=paged_kb("live_markets", page, len(markets), size, refresh=True))
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc):  # a refresh that finds nothing new is not an error
            raise


@router.callback_query(F.data.regexp(r"^rearm_alert:[0-9a-f]{32}$"))
async def cb_rearm_alert(callback: CallbackQuery):
    if rearm_alert is None:
        await callback.answer("Rearming is unavailable.", show_alert=True)
        return
    button_id = callback.data.split(":", 1)[1]
    now = datetime.now(timezone.utc)
    minutes = rearm_alert(button_id, now)
    if minutes is None:
        await callback.answer("This alert is already rearmed or has been replaced.", show_alert=True)
        return
    due = int(now.timestamp()) + minutes * 60
    # The button itself shows that the tap worked: green, with the time the line can alert again.
    try:
        await callback.message.edit_reply_markup(reply_markup=rearmed_kb(due))
    except TelegramBadRequest as exc:
        logger.warning("Could not update the rearm button: %s", exc)
    await callback.answer(f"Rearmed. This line can alert again in {minutes} minutes ({local_time(due)}).",
                          show_alert=True)


def local_time(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, ZoneInfo(config.monitor_timezone)).strftime("%H:%M")


def rearmed_kb(due: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=f"✅ Rearmed · alerts again from {local_time(due)}", callback_data=f"rearm_done:{due}", style="success",
    )]])


@router.callback_query(F.data.regexp(r"^rearm_done:\d+$"))
async def cb_rearm_done(callback: CallbackQuery):
    """A tap on an already rearmed button: nothing to do, just say when the line can alert again."""
    due = int(callback.data.split(":", 1)[1])
    await callback.answer(f"Already rearmed. This line can alert again from {local_time(due)}.")


@router.callback_query(F.data == "edit_alert_cooldown")
async def cb_edit_alert_cooldown(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_for_alert_cooldown)
    await callback.message.edit_text(
        f"Alert cooldown is currently {config.alert_cooldown_minutes} minutes.\n"
        f"Enter a whole number from {MIN_ALERT_COOLDOWN_MINUTES} to {MAX_ALERT_COOLDOWN_MINUTES}, or /cancel.\n"
        "The new delay appears on future alerts.",
        reply_markup=cooldown_kb(),
    )
    await callback.answer()


def cooldown_kb() -> InlineKeyboardMarkup:
    """One tap per quick value (the current one is marked), plus the way back."""
    choices = [minutes for minutes in COOLDOWN_CHOICES if MIN_ALERT_COOLDOWN_MINUTES <= minutes <= MAX_ALERT_COOLDOWN_MINUTES]
    row = [InlineKeyboardButton(text=f"✅ {m} min" if m == config.alert_cooldown_minutes else f"{m} min",
                                callback_data=f"set_cooldown:{m}") for m in choices]
    return InlineKeyboardMarkup(inline_keyboard=[row, [InlineKeyboardButton(text="⬅️ Settings", callback_data="menu_settings")]])


@router.callback_query(F.data.regexp(r"^set_cooldown:\d+$"))
async def cb_set_cooldown(callback: CallbackQuery, state: FSMContext):
    minutes = int(callback.data.split(":")[1])
    try:
        saved = config.set_alert_cooldown(minutes)
    except ValueError:
        await callback.answer("That cooldown is not allowed.", show_alert=True)
        return
    if not saved:
        await callback.answer("Could not save the cooldown. Try again.", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(
        f"Cooldown saved. Future alerts will offer a {config.alert_cooldown_minutes}-minute rearm.",
        reply_markup=get_settings_menu_kb(),
    )
    await callback.answer()


@router.message(BotStates.waiting_for_alert_cooldown, ~F.text.startswith("/"))
async def process_alert_cooldown(message: Message, state: FSMContext):
    try:
        saved = config.set_alert_cooldown(int(message.text or ""))
    except ValueError:
        await message.answer(
            f"Enter a whole number from {MIN_ALERT_COOLDOWN_MINUTES} to {MAX_ALERT_COOLDOWN_MINUTES}, or /cancel."
        )
        return
    if not saved:
        await message.answer("Could not save the cooldown. Try again or use /cancel.")
        return
    await state.clear()
    await message.answer(
        f"Cooldown saved. Future alerts will offer a {config.alert_cooldown_minutes}-minute rearm.",
        reply_markup=get_settings_menu_kb(),
    )


def auto_sell_text() -> str:
    percent = f"{config.stop_loss_percent:g}"
    lines = ["🛡️ <b>Auto Stop Loss</b>", ""]
    if auto_seller is None:
        lines += ["⚠️ <b>Not available.</b> No selling wallet is set up.",
                  "Put SOCCER_SELL_PRIVATE_KEY and SOCCER_SELL_WALLET_ADDRESS in the server's .env and restart the bot.", ""]
    else:
        lines += [f"Status: <b>{auto_seller.status()}</b>", ""]
    lines += [f"💸 Sells your <b>real shares</b> if the bid drops <b>{percent}%</b> below your entry price.",
              f"⏱ It waits {DWELL_SECONDS} seconds first, so a quick dip does not trigger a sale.",
              "⚽ Soccer Under markets only, in your selling wallet.",
              f"✏️ You can set the percent from {MIN_STOP_LOSS_PERCENT:g} to {MAX_STOP_LOSS_PERCENT:g}."]
    return "\n".join(lines)


def auto_sell_kb() -> InlineKeyboardMarkup:
    rows = []
    if auto_seller is not None:
        rows.append([InlineKeyboardButton(
            text="⏹ Turn off" if config.auto_sell_enabled else "▶️ Turn on", callback_data="toggle_auto_sell")])
    rows.append([InlineKeyboardButton(text=f"✏️ Percent · {config.stop_loss_percent:g}%", callback_data="edit_stop_loss")])
    rows.append([InlineKeyboardButton(text="📊 Stop History", callback_data="auto_sell_history")])
    rows.append([InlineKeyboardButton(text="🧪 Simulation", callback_data="auto_sell_simulation")])
    rows.append([InlineKeyboardButton(text="⬅️ Settings", callback_data="menu_settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "menu_auto_sell")
async def cb_menu_auto_sell(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(auto_sell_text(), reply_markup=auto_sell_kb(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "auto_sell_history")
async def cb_auto_sell_history(callback: CallbackQuery):
    if alert_db is None:
        await callback.answer("History is unavailable.", show_alert=True)
        return
    await callback.message.edit_text(stop_history_text(alert_db), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Auto Stop Loss", callback_data="menu_auto_sell")]]))
    await callback.answer()


@router.callback_query(F.data == "auto_sell_simulation")
async def cb_auto_sell_simulation(callback: CallbackQuery):
    """Replays the recorded alerts at other stop percents, computed when opened."""
    if alert_db is None:
        await callback.answer("The simulation is unavailable.", show_alert=True)
        return
    try:
        text = stop_simulation_text(alert_db, config.stop_loss_percent)
    except sqlite3.Error:
        logger.exception("Could not compute the stop loss simulation")
        await callback.answer("Could not read the alert history.", show_alert=True)
        return
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Percent", callback_data="edit_stop_loss")],
        [InlineKeyboardButton(text="⬅️ Auto Stop Loss", callback_data="menu_auto_sell")]]))
    await callback.answer()


@router.callback_query(F.data == "toggle_auto_sell")
async def cb_toggle_auto_sell(callback: CallbackQuery):
    if auto_seller is None:
        await callback.answer("No selling wallet is set up.", show_alert=True)
        return
    if config.auto_sell_enabled:
        if not config.set_auto_sell(False):
            await callback.answer("Could not save the setting. Try again.", show_alert=True)
            return
        await callback.message.edit_text(auto_sell_text(), reply_markup=auto_sell_kb(), parse_mode="HTML")
        await callback.answer("Auto stop loss is off. Nothing will be sold automatically.", show_alert=True)
        return
    # Turning it on needs a second tap: it starts selling real positions.
    await callback.message.edit_text(
        f"⚠️ <b>Turn on Auto Stop Loss?</b>\n\nFrom now on the bot sells positions in your selling wallet "
        f"by itself when a soccer Under bid falls "
        f"{config.stop_loss_percent:g}% below its entry price. Positions that are already down that far are sold right away.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Yes, turn on", callback_data="confirm_auto_sell_on")],
            [InlineKeyboardButton(text="⬅️ Cancel", callback_data="menu_auto_sell")],
        ]), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "confirm_auto_sell_on")
async def cb_confirm_auto_sell_on(callback: CallbackQuery):
    if auto_seller is None or not config.set_auto_sell(True):
        await callback.answer("Could not turn it on.", show_alert=True)
        return
    await callback.message.edit_text(auto_sell_text(), reply_markup=auto_sell_kb(), parse_mode="HTML")
    await callback.answer("Auto stop loss is on.", show_alert=True)


@router.callback_query(F.data == "edit_stop_loss")
async def cb_edit_stop_loss(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_for_stop_loss_percent)
    await callback.message.edit_text(
        f"Stop loss is currently {config.stop_loss_percent:g}%.\n"
        f"Send a number from {MIN_STOP_LOSS_PERCENT:g} to {MAX_STOP_LOSS_PERCENT:g} (one decimal at most), or /cancel.\n"
        "It also applies to positions that are already open.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Auto Stop Loss", callback_data="menu_auto_sell")],
        ]),
    )
    await callback.answer()


@router.message(BotStates.waiting_for_stop_loss_percent, ~F.text.startswith("/"))
async def process_stop_loss_percent(message: Message, state: FSMContext):
    try:
        percent = float((message.text or "").strip().rstrip("%").strip())
        saved = config.set_stop_loss_percent(percent)
    except ValueError:
        await message.answer(f"Send a number from {MIN_STOP_LOSS_PERCENT:g} to {MAX_STOP_LOSS_PERCENT:g} "
                             "(one decimal at most), or /cancel.")
        return
    if not saved:
        await message.answer("Could not save the percent. Try again or use /cancel.")
        return
    await state.clear()
    await message.answer("✅ Saved. It applies from the next check.\n\n" + auto_sell_text(),
                         reply_markup=auto_sell_kb(), parse_mode="HTML")


def schedule_text():
    now = datetime.now(timezone.utc)
    active = config.monitoring_active(now)
    text = f"🕒 Monitoring schedule\n{config.monitor_start}–{config.monitor_end} · {config.monitor_timezone}\nStatus: {'Active' if active else 'Outside monitoring hours'}"
    if not active:
        text += f"\nNext start: {config.next_monitor_start(now).strftime('%Y-%m-%d %H:%M %Z')}"
    return text

@router.callback_query(F.data == "menu_schedule")
async def cb_schedule(callback: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Change schedule", callback_data="edit_schedule")],
        [InlineKeyboardButton(text="⬅️ Settings", callback_data="menu_settings")],
    ])
    await callback.message.edit_text(schedule_text(), reply_markup=kb)
    await callback.answer()

@router.callback_query(F.data == "edit_schedule")
async def cb_edit_schedule(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_for_schedule)
    await callback.message.edit_text(
        "Send the start and end time as HH:MM-HH:MM (9:00 works too).\nExample: 13:00-23:30\n"
        f"Times are 24-hour, Jerusalem time. Overnight windows are supported. Type /cancel to stop.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Settings", callback_data="menu_settings")],
        ]),
    )
    await callback.answer()

@router.message(BotStates.waiting_for_schedule)
async def process_schedule(message: Message, state: FSMContext):
    """Validate and save a start-end input like 13:00-23:30 or retain edit state."""
    parts = re.split(r"\s*[-–—]\s*", (message.text or "").strip())
    try:
        if len(parts) != 2:
            raise ValueError
        saved = config.set_monitor_schedule(*parts)
    except (ValueError, TypeError):
        await message.answer("Please send two different valid 24-hour times as HH:MM-HH:MM, for example: 13:00-23:30. Or /cancel.")
        return
    if not saved:
        await message.answer("Could not save the schedule. Try again, or /cancel.")
        return
    await state.clear()
    await message.answer("✅ Schedule saved. It applies on the next poll.\n\n" + schedule_text(), reply_markup=get_settings_menu_kb())

@router.callback_query(F.data == "test_notification")
async def cb_test_notification(callback: CallbackQuery):
    """Exercise the configured alert sender without claiming a market alert."""
    if test_sender is None:
        await callback.answer("Test notification is unavailable.", show_alert=True)
        return
    result = await test_sender("🔔 <b>Test notification</b>\nYour Soccer Monitor notification channel is working.")
    status = "Test notification sent." if result is True else ("Delivery was uncertain. Check your messages." if result is None else "Test notification failed. Check Telegram settings and status.")
    await callback.answer(status, show_alert=True)

# Fair Value is switched off (commented out).
# @router.callback_query(F.data == "toggle_fair_value")
# async def cb_toggle_fair_value(callback: CallbackQuery):
#     enabled = not config.fair_value_enabled
#     if not config.set_fair_value(enabled):
#         await callback.answer("Could not save the setting. Try again.", show_alert=True)
#         return
#     await callback.message.edit_text("⚙️ Settings", reply_markup=get_settings_menu_kb())
#     await callback.answer()


@router.callback_query(F.data == "menu_thresholds")
async def cb_menu_thresholds(callback: CallbackQuery):
    await callback.message.edit_text("⚙️ *Edit Thresholds*\nChoose a league or all leagues.", reply_markup=get_thresholds_menu_kb(), parse_mode="Markdown")
    await callback.answer()

@router.callback_query(F.data == "under_all")
async def cb_under_all(callback: CallbackQuery):
    await callback.message.edit_text("All supported leagues, including disabled leagues.\nChoose a full-game Under line.", reply_markup=get_under_all_lines_kb())
    await callback.answer()

@router.callback_query(F.data.regexp(rf"^under_all_edit:({UNDER_LINE_PATTERN})$"))
async def cb_under_all_edit(callback: CallbackQuery, state: FSMContext):
    line_text = callback.data.split(":", 1)[1]
    await state.update_data(target_league=None, target_under_line=float(line_text))
    await state.set_state(BotStates.waiting_for_under_threshold)
    await callback.message.edit_text(
        f"All supported leagues · Under {line_text}\nEnter the price limit in cents, e.g. 80 or 85.5. This replaces existing limits for this line. Type /cancel to go back."
    )
    await callback.answer()

@router.callback_query(F.data.startswith("under_league:"))
async def cb_under_league(callback: CallbackQuery):
    league = callback.data.split(":", 1)[1]
    if league not in SUPPORTED_LEAGUES:
        await callback.answer("Open /menu to refresh.")
        return
    await callback.message.edit_text(f"{league}\nChoose a full-game Under line.", reply_markup=get_under_lines_kb(league))
    await callback.answer()

@router.callback_query(F.data.regexp(rf"^under_edit:({UNDER_LINE_PATTERN}):"))
async def cb_under_edit(callback: CallbackQuery, state: FSMContext):
    _, line_text, league = callback.data.split(":", 2)
    if league not in SUPPORTED_LEAGUES:
        await callback.answer("Open /menu to refresh.")
        return
    await state.update_data(target_league=league, target_under_line=float(line_text))
    await state.set_state(BotStates.waiting_for_under_threshold)
    await callback.message.edit_text(
        f"{league} · Under {line_text}\nEnter the price limit in cents, e.g. 80 or 85.5. Type /cancel to go back."
    )
    await callback.answer()

@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    current_state = await state.get_state()
    if current_state is None:
        return
    await state.clear()
    await message.answer("Cancelled. Type /menu to open panel again.")

@router.message(BotStates.waiting_for_under_threshold)
async def process_under_threshold(message: Message, state: FSMContext):
    """Convert cents to a price and save either one league or all supported leagues."""
    try:
        cents = Decimal((message.text or "").strip())
        if not cents.is_finite() or not 0 < cents <= 100:
            raise ValueError
        price = float(cents / 100)
        if not price:
            raise ValueError
    except (InvalidOperation, ValueError):
        await message.answer("Enter a price in cents, greater than 0 and at most 100, or /cancel.")
        return

    data = await state.get_data()
    league, line = data["target_league"], data["target_under_line"]
    saved = (config.set_under_threshold_all_leagues(line, price) if league is None
             else config.set_under_threshold(league, line, price))
    if not saved:
        await message.answer("Could not save the threshold. Try again, or /cancel.")
        return
    await state.clear()
    if league is None:
        await message.answer(f"All supported leagues · Under {line} limit saved at {price * 100:g}¢.", reply_markup=get_under_all_lines_kb())
    else:
        await message.answer(f"{league} · Under {line} limit saved at {price * 100:g}¢.", reply_markup=get_under_lines_kb(league))

@router.callback_query(F.data == "menu_leagues")
async def cb_menu_leagues(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("🏆 *Manage Leagues*\nTap to toggle monitoring:", reply_markup=get_leagues_menu_kb(), parse_mode="Markdown")
    await callback.answer()

@router.callback_query(F.data == "menu_halftime")
async def cb_menu_halftime(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(HALFTIME_MENU_TEXT, reply_markup=get_halftime_menu_kb(), parse_mode="Markdown")
    await callback.answer()

@router.callback_query(F.data.startswith("toggle_ht_"))
async def cb_toggle_halftime_league(callback: CallbackQuery):
    league = callback.data.replace("toggle_ht_", "")
    if league not in SUPPORTED_LEAGUES:
        await callback.answer("Unknown league")
        return
    enabled = config.toggle_halftime_league(league)
    await callback.message.edit_reply_markup(reply_markup=get_halftime_menu_kb())
    await callback.answer(f"{league}: halftime alert {'on' if enabled else 'off'}")

@router.callback_query(F.data.in_({"halftime_all:1", "halftime_all:0"}))
async def cb_halftime_all(callback: CallbackQuery):
    enable = callback.data.endswith("1")
    if not config.set_halftime_leagues(enable):
        await callback.answer("Could not save the setting", show_alert=True)
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=get_halftime_menu_kb())
    except TelegramBadRequest:
        pass  # nothing changed
    await callback.answer("All leagues on" if enable else "All leagues off")

@router.callback_query(F.data.startswith("toggle_league_"))
async def cb_toggle_league(callback: CallbackQuery):
    league = callback.data.replace("toggle_league_", "")
    config.toggle_league(league)
    await callback.message.edit_reply_markup(reply_markup=get_leagues_menu_kb())
    flag = SUPPORTED_LEAGUES.get(league, {}).get("flag", "")
    disp_name = f"{league} {flag}".strip()
    await callback.answer(f"Toggled {disp_name}")


def report_keyboard(buttons):
    return InlineKeyboardMarkup(inline_keyboard=[
        *buttons,
        [InlineKeyboardButton(text="⬅️ Settings", callback_data="menu_settings")],
    ])


@router.callback_query(F.data == "report_market")
async def cb_report_market(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer()
    await callback.message.edit_text("Which competition is the missing alert for?", reply_markup=report_keyboard([
        [InlineKeyboardButton(text=league, callback_data=f"report_league:{league}")]
        for league in SUPPORTED_LEAGUES
    ]))


@router.callback_query(F.data.startswith("report_league:"))
async def cb_report_league(callback: CallbackQuery, state: FSMContext):
    league = callback.data.split(":", 1)[1]
    if league not in SUPPORTED_LEAGUES or market_diagnostics is None:
        await callback.answer("Market diagnostics are unavailable.", show_alert=True)
        return
    await state.set_data({"report_league": league})
    await state.set_state(BotStates.waiting_for_market_link)
    await callback.answer()
    await callback.message.edit_text(
        f"{league}\nPaste the Polymarket link to the game or market, or use /cancel.",
        reply_markup=report_keyboard([]),
    )


@router.message(BotStates.waiting_for_market_link, F.text)
async def process_market_link(message: Message, state: FSMContext):
    try:
        match = await market_diagnostics.resolve(message.text)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError) as exc:
        logger.warning("Could not resolve reported match: %s", exc)
        await message.answer("Could not look up the match on Polymarket. Try sending the link again.")
        return

    data = await state.get_data()
    nonce = uuid4().hex
    market = next((market for _, market in match.markets()), None) if match.market_slug else None
    selection = f"\nMarket: {(market.get('question') or match.market_slug)[:250]}" if market else ""
    await state.update_data(report_match=match, report_nonce=nonce)
    await state.set_state(BotStates.confirming_reported_match)
    await message.answer(
        f"Confirm the match\n{data['report_league']} · {match.title[:250]}{selection}\n"
        f"https://polymarket.com/event/{match.slug}",
        reply_markup=report_keyboard([
            [InlineKeyboardButton(text="Check this match", callback_data=f"report_check:{nonce}")],
            [InlineKeyboardButton(text="Use a different link", callback_data=f"report_league:{data['report_league']}")],
        ]),
    )


@router.callback_query(F.data.regexp(r"^report_check:[0-9a-f]{32}$"))
async def cb_check_reported_match(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if (await state.get_state() != BotStates.confirming_reported_match.state
            or data.get("report_nonce") != callback.data.split(":")[1]):
        await callback.answer("This match confirmation has expired.", show_alert=True)
        return
    await callback.answer("Checking market…")
    try:
        report = await market_diagnostics.diagnose(
            data["report_match"], data["report_league"], datetime.now(timezone.utc),
        )
    except (aiohttp.ClientError, asyncio.TimeoutError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        logger.warning("Could not diagnose reported market: %s", exc)
        await callback.message.answer("Could not check the market. Tap Check this match to retry.")
        return

    buttons = []
    if report.tags_to_add:
        nonce = uuid4().hex
        await state.update_data(report_nonce=nonce, report_tags=report.tags_to_add)
        await state.set_state(BotStates.approving_market_tag)
        buttons = [
            [InlineKeyboardButton(text=f"Add tag: {tag}", callback_data=f"report_add_tag:{nonce}:{index}")]
            for index, tag in enumerate(report.tags_to_add)
        ]
    else:
        await state.clear()
    text = f"{data['report_league']} · {data['report_match'].title[:250]}\n\n{report.text}"
    if len(text) > 3700:
        text = text[:3700] + "\n…"
    await callback.message.edit_text(text, reply_markup=report_keyboard(buttons))


@router.callback_query(F.data.regexp(r"^report_add_tag:[0-9a-f]{32}:\d{1,4}$"))
async def cb_add_reported_tag(callback: CallbackQuery, state: FSMContext):
    _, nonce, index = callback.data.split(":")
    data = await state.get_data()
    tags = data.get("report_tags", ())
    if (await state.get_state() != BotStates.approving_market_tag.state
            or nonce != data.get("report_nonce") or int(index) >= len(tags)):
        await callback.answer("This tag proposal has expired.", show_alert=True)
        return
    league, label = data["report_league"], tags[int(index)]
    try:
        added = config.add_league_tag(league, label)
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    except sqlite3.Error as exc:
        logger.warning("Could not save the approved league tag: %s", exc)
        await callback.answer("Could not save the tag. Try again.", show_alert=True)
        return

    await state.clear()
    await callback.answer("Tag saved." if added else "Tag already saved.")
    await callback.message.edit_text(
        f"{label} is mapped to {league}. The next scheduled scan will use this mapping.",
        reply_markup=report_keyboard([]),
    )


@router.message()
async def catch_all_message(message: Message, state: FSMContext):
    """Debug: catches any message that didn't match another handler."""
    current_state = await state.get_state()
    # from_user is None for channel posts and some forwards, and this handler catches
    # everything that fell through -- so it must not be the thing that raises.
    from_id = message.from_user.id if message.from_user else None
    logger.warning(
        f"catch_all_message: text={message.text!r}, state={current_state}, "
        f"chat_id={message.chat.id}, from_id={from_id}"
    )


async def start_bot_polling(bot_token: str, runtime_config: RuntimeConfig,
                            chat_id: Optional[str], api_health: Any = None,
                            notification_sender: Any = None,
                            live_market_fetcher: Callable[[], Awaitable[dict]] | None = None,
                            alert_rearmer: Callable[[str, datetime], int | None] | None = None,
                            diagnostics: MarketDiagnostics | None = None,
                            history_db: sqlite3.Connection | None = None,
                            refresh_outcomes: Callable[[], Awaitable[Any]] | None = None,
                            seller: Any = None,
                            nba: Any = None):
    """Initialize shared UI dependencies and poll only when a valid chat ID is set."""
    global config, allowed_chat_id, health, test_sender, market_fetcher, rearm_alert, market_diagnostics, alert_db, outcome_refresher
    global auto_seller, nba_seller
    config = runtime_config
    health = api_health
    test_sender = notification_sender
    market_fetcher = live_market_fetcher
    rearm_alert = alert_rearmer
    market_diagnostics = diagnostics
    alert_db = history_db
    outcome_refresher = refresh_outcomes
    auto_seller = seller
    nba_seller = nba
    if chat_id:
        try:
            allowed_chat_id = int(chat_id)
        except ValueError:
            logger.error(f"TELEGRAM_CHAT_ID is not a number: {chat_id!r}")

    if allowed_chat_id is None:
        # Fail closed. Polling starts whenever the bot *token* alone is set, and this
        # control panel can change thresholds and toggle leagues, so an unset or
        # malformed chat id must stop the bot rather than open it to anyone who finds
        # it. Alerts have nowhere to go without a chat id in any case.
        logger.error(
            "TELEGRAM_CHAT_ID is unset or not a number — refusing to start the control "
            "bot, which would otherwise accept commands from any chat."
        )
        return

    bot = Bot(token=bot_token)
    dp = Dispatcher(events_isolation=SimpleEventIsolation())

    # Register auth middleware on all handler types
    router.message.middleware(AuthMiddleware())
    router.callback_query.middleware(AuthMiddleware())

    dp.include_router(router)
    
    logger.info("Starting aiogram polling loop...")
    try:
        # handle_signals defaults to True, which makes aiogram install its own SIGTERM
        # handler -- replacing Python's default "terminate on SIGTERM". It stopped
        # polling and returned, but nothing cancelled the daemon's other loops, so
        # the daemon hung until systemd SIGKILLed it 90s later on every restart.
        # main() owns the signal now and cancels everything.
        await dp.start_polling(bot, handle_signals=False)
    finally:
        logger.info("Shutting down aiogram bot session...")
        await bot.session.close()
