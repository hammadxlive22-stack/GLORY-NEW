# -*- coding: utf-8 -*-
"""
MIDxCYBERZONE — Telegram Remote Control
Bridges Telegram commands to app.py functions.
Runs as a concurrent asyncio task alongside the bot workers.

Required env vars:
  TG_BOT_TOKEN   — Telegram bot token from @BotFather
  TG_ADMIN_IDS   — comma-separated chat IDs (get yours from @userinfobot)
                   e.g.  123456789,987654321
"""

import asyncio
import logging
import os
import sys
import time
import traceback
from typing import Optional

logger = logging.getLogger("tg_control")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
TG_BOT_TOKEN: str = os.environ.get("9175483213:AAFpmQn6wdoQ2A91BLnxcW0wvEl-Omfvr-U", "")
_raw_admins = os.environ.get("8897755868", "")
ADMIN_IDS: set[int] = {
    int(x.strip()) for x in _raw_admins.split(",") if x.strip().isdigit()
}

POLL_TIMEOUT = 30
TELEGRAM_API = "https://api.telegram.org/bot"

# ---------------------------------------------------------------------------
# Lazy import of app.py symbols — avoids circular-import issues at module load
# ---------------------------------------------------------------------------
def _app():
    """Return the app module; imported lazily so tg_control can be imported
    before app.py's global state is fully initialised."""
    import app as _a
    return _a


# ---------------------------------------------------------------------------
# Minimal async Telegram client (httpx — already in requirements)
# ---------------------------------------------------------------------------
import httpx

_http: Optional[httpx.AsyncClient] = None


async def _get_http() -> httpx.AsyncClient:
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(timeout=60.0)
    return _http


async def tg_call(method: str, **params) -> dict:
    url = f"{TELEGRAM_API}{TG_BOT_TOKEN}/{method}"
    client = await _get_http()
    try:
        resp = await client.post(url, json=params)
        return resp.json()
    except Exception as exc:
        logger.error("tg_call %s failed: %s", method, exc)
        return {"ok": False, "description": str(exc)}


async def send_message(chat_id: int, text: str,
                       reply_markup: Optional[dict] = None,
                       parse_mode: str = "HTML") -> dict:
    params: dict = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode}
    if reply_markup:
        params["reply_markup"] = reply_markup
    return await tg_call("sendMessage", **params)


async def answer_callback(callback_id: str, text: str = "") -> None:
    await tg_call("answerCallbackQuery", callback_query_id=callback_id, text=text)


# ---------------------------------------------------------------------------
# Auth guard
# ---------------------------------------------------------------------------
def _is_admin(chat_id: int) -> bool:
    if not ADMIN_IDS:
        logger.warning("TG_ADMIN_IDS not set — accepting all users (insecure)")
        return True
    return chat_id in ADMIN_IDS


# ---------------------------------------------------------------------------
# Shared interaction state — one per chat session
# A lightweight queue-based "ask and wait" pattern so handlers can prompt
# the user mid-flow without blocking the poll loop.
# ---------------------------------------------------------------------------
_input_queues: dict[int, asyncio.Queue] = {}


def _get_queue(chat_id: int) -> asyncio.Queue:
    if chat_id not in _input_queues:
        _input_queues[chat_id] = asyncio.Queue()
    return _input_queues[chat_id]


async def _ask(chat_id: int, prompt: str, timeout: float = 120.0) -> Optional[str]:
    """Send prompt, wait for user's plain-text reply, return it (or None on timeout)."""
    q = _get_queue(chat_id)
    # Drain stale answers before asking.
    while not q.empty():
        q.get_nowait()
    await send_message(chat_id, prompt, reply_markup=_cancel_markup())
    try:
        answer = await asyncio.wait_for(q.get(), timeout=timeout)
        return None if answer.lower() == "cancel" else answer
    except asyncio.TimeoutError:
        await send_message(chat_id, "⏱ Timed out. Use /start to try again.")
        return None


# ---------------------------------------------------------------------------
# Markup builders
# ---------------------------------------------------------------------------
def _main_menu_markup() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "1️⃣  Generate & Launch Accounts", "callback_data": "menu:1"}],
            [{"text": "2️⃣  Join Clan",                  "callback_data": "menu:2"}],
            [{"text": "3️⃣  Start Matches (load accs)",  "callback_data": "menu:3"}],
            [{"text": "4️⃣  Show Accounts",              "callback_data": "menu:4"}],
        ]
    }


def _cancel_markup() -> dict:
    return {
        "inline_keyboard": [[{"text": "❌  Cancel", "callback_data": "cancel"}]]
    }


# ---------------------------------------------------------------------------
# Active background tasks (one per active action, keyed by chat_id)
# ---------------------------------------------------------------------------
_active_tasks: dict[int, asyncio.Task] = {}


def _cancel_active(chat_id: int) -> bool:
    t = _active_tasks.get(chat_id)
    if t and not t.done():
        t.cancel()
        return True
    return False


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------
async def cmd_start(chat_id: int) -> None:
    await send_message(
        chat_id,
        "🎮 <b>MIDxCYBERZONE Control Panel</b>\n\nSelect an option:",
        reply_markup=_main_menu_markup(),
    )


async def cmd_status(chat_id: int) -> None:
    a = _app()
    bs = a.bot_state
    n_accounts  = len(bs.accounts)
    n_running   = sum(1 for t in bs.account_workers.values() if not t.done())
    total_m     = bs.total_matches
    total_exp   = bs.total_exp_gained
    uptime_s    = int(time.time() - bs.start_time)
    h, rem      = divmod(uptime_s, 3600)
    m, s        = divmod(rem, 60)

    lines = [
        "📊 <b>Bot Status</b>\n",
        f"🕒 Uptime:   <code>{h:02d}:{m:02d}:{s:02d}</code>",
        f"👤 Accounts: <code>{n_accounts}</code>",
        f"⚙️  Workers:  <code>{n_running}</code> running",
        f"🎮 Matches:  <code>{total_m}</code> total",
        f"⭐ EXP:      <code>{total_exp}</code> gained",
    ]
    if bs.creating:
        lines.append("\n⏳ <i>Account creation in progress…</i>")

    await send_message(chat_id, "\n".join(lines))


async def cmd_logs(chat_id: int) -> None:
    a = _app()
    logs = a.bot_state.logs[-50:]
    if not logs:
        await send_message(chat_id, "📋 No log entries yet.")
        return
    chunk = ""
    for entry in logs:
        line = f"[{entry['time']}] {entry['message']}\n"
        if len(chunk) + len(line) > 3800:
            await send_message(chat_id, f"<pre>{chunk}</pre>")
            chunk = ""
        chunk += line
    if chunk:
        await send_message(chat_id, f"<pre>{chunk}</pre>")


async def cmd_stop(chat_id: int) -> None:
    a = _app()
    bs = a.bot_state
    n = 0
    for key, task in list(bs.account_workers.items()):
        if not task.done():
            task.cancel()
            n += 1
    also_local = _cancel_active(chat_id)
    if n or also_local:
        await send_message(chat_id, f"🛑 Cancelled {n} worker(s). They will drain gracefully.")
    else:
        await send_message(chat_id, "ℹ️ No active workers to stop.")


async def cmd_restart(chat_id: int) -> None:
    await send_message(chat_id, "♻️ Restarting process…")
    await asyncio.sleep(0.5)
    logger.info("Restart requested via Telegram by chat_id=%s", chat_id)
    os.execv(sys.executable, [sys.executable] + sys.argv)


# ---------------------------------------------------------------------------
# Menu action 1 — Generate & launch guest accounts
# ---------------------------------------------------------------------------
async def _action_generate_accounts(chat_id: int) -> None:
    region = await _ask(
        chat_id,
        "🌏 Enter <b>region</b> (e.g. <code>IND</code> / <code>ID</code> / <code>SG</code>):",
    )
    if not region:
        await send_message(chat_id, "❌ Cancelled.", reply_markup=_main_menu_markup())
        return
    region = region.upper().strip()

    clan_id = await _ask(chat_id, "🏰 Enter <b>Clan/Guild ID</b> (or <code>0</code> to skip):")
    if clan_id is None:
        await send_message(chat_id, "❌ Cancelled.", reply_markup=_main_menu_markup())
        return
    clan_id = clan_id.strip()

    count_raw = await _ask(chat_id, "🔢 How many accounts? (1–8, default 4):")
    if count_raw is None:
        await send_message(chat_id, "❌ Cancelled.", reply_markup=_main_menu_markup())
        return
    try:
        count = max(1, min(8, int(count_raw.strip())))
    except ValueError:
        count = 4

    await send_message(
        chat_id,
        f"⚙️ Creating <b>{count}</b> account(s) in <code>{region}</code>…\n"
        "Use /logs for progress.",
    )

    async def _run():
        try:
            a = _app()
            created = await a.create_four_accounts(
                region=region, clan_id=clan_id, count=count
            )
            if created:
                names = ", ".join(c.get("nickname", "?") for c in created)
                await send_message(
                    chat_id,
                    f"✅ Created & launched <b>{len(created)}</b> account(s):\n"
                    f"<code>{names}</code>",
                    reply_markup=_main_menu_markup(),
                )
            else:
                await send_message(
                    chat_id,
                    "❌ Account creation failed. Check /logs for details.",
                    reply_markup=_main_menu_markup(),
                )
        except asyncio.CancelledError:
            await send_message(chat_id, "🛑 Stopped.", reply_markup=_main_menu_markup())
        except Exception as exc:
            logger.error("generate_accounts error: %s", traceback.format_exc())
            await send_message(
                chat_id, f"❌ Error: <code>{exc}</code>", reply_markup=_main_menu_markup()
            )

    task = asyncio.create_task(_run())
    _active_tasks[chat_id] = task


# ---------------------------------------------------------------------------
# Menu action 2 — Join clan with loaded accounts
# ---------------------------------------------------------------------------
async def _action_join_clan(chat_id: int) -> None:
    a = _app()
    accounts = a.load_accounts()
    if not accounts:
        await send_message(
            chat_id,
            "❌ No accounts in <code>accounts.json</code>. Run option 1 first.",
            reply_markup=_main_menu_markup(),
        )
        return

    clan_id = await _ask(chat_id, "🏰 Enter <b>Clan/Guild ID</b> to join:")
    if not clan_id or not clan_id.strip():
        await send_message(chat_id, "❌ Cancelled.", reply_markup=_main_menu_markup())
        return
    clan_id = clan_id.strip()

    await send_message(
        chat_id,
        f"🔗 Sending join requests to clan <code>{clan_id}</code> "
        f"with <b>{len(accounts)}</b> account(s)…",
    )

    async def _run():
        results = []
        for rec in accounts:
            uid = str(rec.get("uid", "?"))
            pw  = rec.get("password", "SINGH")
            reg = rec.get("region", "IND")
            try:
                ad = await a.process_account_uid_pass(uid, pw, region_override=reg)
                if not ad:
                    results.append(f"  UID {uid}: ❌ login failed")
                    continue
                ok = await a.join_clan(ad["token"], clan_id)
                results.append(f"  UID {uid}: {'✅ joined' if ok else '⚠️ unconfirmed'}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                results.append(f"  UID {uid}: ❌ {type(exc).__name__}")

        await send_message(
            chat_id,
            "Results:\n" + "\n".join(results),
            reply_markup=_main_menu_markup(),
        )

    task = asyncio.create_task(_run())
    _active_tasks[chat_id] = task


# ---------------------------------------------------------------------------
# Menu action 3 — Start matches from accounts.json
# ---------------------------------------------------------------------------
async def _action_start_matches(chat_id: int) -> None:
    a = _app()
    accounts = a.load_accounts()
    if not accounts:
        await send_message(
            chat_id,
            "❌ No accounts in <code>accounts.json</code>. Run option 1 first.",
            reply_markup=_main_menu_markup(),
        )
        return

    n_running = sum(1 for t in a.bot_state.account_workers.values() if not t.done())
    if n_running:
        await send_message(
            chat_id,
            f"⚠️ {n_running} worker(s) already running. Use /stop first if you want to restart.",
            reply_markup=_main_menu_markup(),
        )
        return

    await send_message(
        chat_id,
        f"🚀 Launching <b>{len(accounts)}</b> account worker(s)…\n"
        "Use /status to monitor, /stop to halt.",
    )

    async def _run():
        try:
            groups = a.make_squad_groups(accounts)
            launched = 0
            for grp, chunk in groups:
                for rec in chunk:
                    uid = str(rec.get("uid"))
                    pw  = rec.get("password", "SINGH")
                    reg = rec.get("region", "IND")
                    clan = rec.get("clan_id", "")
                    coro = a.account_loop_guest(
                        uid, pw, grp,
                        region_override=reg,
                        clan_override=clan or None,
                    )
                    await a.spawn_worker_unique(uid, coro)
                    launched += 1
                    await asyncio.sleep(0.4)

            await send_message(
                chat_id,
                f"✅ <b>{launched}</b> worker(s) started.",
                reply_markup=_main_menu_markup(),
            )
        except asyncio.CancelledError:
            await send_message(chat_id, "🛑 Stopped.", reply_markup=_main_menu_markup())
        except Exception as exc:
            logger.error("start_matches error: %s", traceback.format_exc())
            await send_message(
                chat_id, f"❌ Error: <code>{exc}</code>", reply_markup=_main_menu_markup()
            )

    task = asyncio.create_task(_run())
    _active_tasks[chat_id] = task


# ---------------------------------------------------------------------------
# Menu action 4 — Show accounts
# ---------------------------------------------------------------------------
async def _action_show_accounts(chat_id: int) -> None:
    a = _app()
    # Prefer live bot_state over file, fall back to file.
    live = a.bot_state.accounts
    file_accs = a.load_accounts()

    if live:
        lines = [f"<b>Live accounts ({len(live)}):</b>\n"]
        for acc in list(live.values())[:40]:
            uid    = acc.get("uid", "?")
            name   = acc.get("nickname", "Guest")
            region = acc.get("region", "?")
            level  = acc.get("level", "?")
            status = acc.get("status", "?")
            matches = acc.get("matches", 0)
            lines.append(
                f"  • <code>{name}</code> | UID <code>{uid}</code> | "
                f"{region} | Lvl {level} | {status} | {matches}✦"
            )
        if len(live) > 40:
            lines.append(f"  … and {len(live) - 40} more")
        await send_message(chat_id, "\n".join(lines), reply_markup=_main_menu_markup())
    elif file_accs:
        lines = [f"<b>Saved accounts ({len(file_accs)}):</b>\n"]
        for rec in file_accs[:40]:
            uid    = rec.get("uid", "?")
            region = rec.get("region", "IND")
            clan   = rec.get("clan_id", "—")
            lines.append(f"  • UID <code>{uid}</code> | {region} | clan {clan}")
        await send_message(chat_id, "\n".join(lines), reply_markup=_main_menu_markup())
    else:
        await send_message(
            chat_id, "📂 No accounts yet.", reply_markup=_main_menu_markup()
        )


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------
async def _handle_message(msg: dict) -> None:
    chat_id: int = msg.get("chat", {}).get("id", 0)
    text: str    = (msg.get("text") or "").strip()

    if not _is_admin(chat_id):
        await send_message(chat_id, "⛔ Unauthorized.")
        return

    # Non-command text → feed into pending ask() queue if one is waiting.
    if text and not text.startswith("/"):
        q = _get_queue(chat_id)
        await q.put(text)
        return

    cmd = text.split()[0].lower() if text else ""
    if cmd in ("/start", "/menu"):
        await cmd_start(chat_id)
    elif cmd == "/status":
        await cmd_status(chat_id)
    elif cmd == "/logs":
        await cmd_logs(chat_id)
    elif cmd == "/stop":
        await cmd_stop(chat_id)
    elif cmd == "/restart":
        await cmd_restart(chat_id)
    elif cmd == "/help":
        await send_message(
            chat_id,
            (
                "📖 <b>Commands</b>\n\n"
                "/start   — Interactive menu\n"
                "/status  — Account & match stats\n"
                "/logs    — Recent log lines\n"
                "/stop    — Stop all workers\n"
                "/restart — Restart the process\n"
                "/help    — This message"
            ),
        )
    else:
        await send_message(chat_id, "❓ Unknown command. Use /start for the menu.")


async def _handle_callback(cb: dict) -> None:
    chat_id: int = cb.get("message", {}).get("chat", {}).get("id", 0)
    cb_id: str   = cb.get("id", "")
    data: str    = cb.get("data", "")

    if not _is_admin(chat_id):
        await answer_callback(cb_id, "Unauthorized")
        return

    await answer_callback(cb_id)

    if data == "cancel":
        await _get_queue(chat_id).put("cancel")
        _cancel_active(chat_id)
        await send_message(chat_id, "❌ Cancelled.", reply_markup=_main_menu_markup())
        return

    if data.startswith("menu:"):
        choice = data.split(":")[1]
        if choice == "1":
            await _action_generate_accounts(chat_id)
        elif choice == "2":
            await _action_join_clan(chat_id)
        elif choice == "3":
            await _action_start_matches(chat_id)
        elif choice == "4":
            await _action_show_accounts(chat_id)
        return

    logger.warning("Unhandled callback: %r", data)


# ---------------------------------------------------------------------------
# Long-poll loop
# ---------------------------------------------------------------------------
async def _poll_loop() -> None:
    offset = 0
    logger.info("Telegram long-poll started (admin_ids=%s)", ADMIN_IDS)
    while True:
        try:
            resp = await tg_call(
                "getUpdates",
                offset=offset,
                timeout=POLL_TIMEOUT,
                allowed_updates=["message", "callback_query"],
            )
            if not resp.get("ok"):
                await asyncio.sleep(5)
                continue
            for update in resp.get("result", []):
                offset = update["update_id"] + 1
                try:
                    if "message" in update:
                        await _handle_message(update["message"])
                    elif "callback_query" in update:
                        await _handle_callback(update["callback_query"])
                except Exception:
                    logger.exception("Error handling update %s", update.get("update_id"))
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Poll loop error — retrying in 5s")
            await asyncio.sleep(5)


# ---------------------------------------------------------------------------
# Public entry point — called from main.py
# ---------------------------------------------------------------------------
async def run() -> None:
    if not TG_BOT_TOKEN:
        logger.warning(
            "TG_BOT_TOKEN not set — Telegram control disabled.\n"
            "Set it as a Railway environment variable and restart."
        )
        return

    # Announce startup to all admins.
    for admin_id in ADMIN_IDS:
        try:
            await send_message(
                admin_id,
                "🟢 <b>MIDxCYBERZONE started.</b>\nUse /start for the control menu.",
            )
        except Exception:
            pass

    await _poll_loop()
