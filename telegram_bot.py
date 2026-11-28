#!/usr/bin/env python3
"""
MIDxCYBERZONE — Telegram Remote Control
Wraps app.py's console menu as Telegram inline buttons.
Run alongside the main app or as the sole entry point on Railway.
"""
import asyncio
import io
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

# ── dependency bootstrap ────────────────────────────────────────────────────
ROOT = Path(__file__).resolve().parent

def _pip_install(pkg: str):
    subprocess.run(
        [sys.executable, "-m", "pip", "install", pkg, "--break-system-packages", "-q"],
        check=True,
    )

try:
    from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import (
        Application,
        CommandHandler,
        CallbackQueryHandler,
        ContextTypes,
    )
except ImportError:
    print("Installing python-telegram-bot…")
    _pip_install("python-telegram-bot==20.7")
    from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import (
        Application,
        CommandHandler,
        CallbackQueryHandler,
        ContextTypes,
    )

# ── config ──────────────────────────────────────────────────────────────────
BOT_TOKEN: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
# Optional: restrict to one chat id. Leave blank to allow any.
ALLOWED_CHAT: str = os.environ.get("TELEGRAM_ALLOWED_CHAT", "")

if not BOT_TOKEN:
    sys.exit("TELEGRAM_BOT_TOKEN environment variable is not set.")

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("midx_tg")

# ── in-memory log buffer ─────────────────────────────────────────────────────
_LOG_LINES: list[str] = []
_LOG_LOCK = threading.Lock()
_MAX_LOG_LINES = 300


class _TeeStream(io.TextIOBase):
    """Writes to both the original stream and the in-memory log buffer."""
    def __init__(self, original):
        self._orig = original

    def write(self, s: str) -> int:
        if s:
            with _LOG_LOCK:
                for line in s.splitlines(keepends=True):
                    _LOG_LINES.append(line)
                    if len(_LOG_LINES) > _MAX_LOG_LINES:
                        _LOG_LINES.pop(0)
        return self._orig.write(s)

    def flush(self):
        self._orig.flush()


# install tees so app output ends up in the buffer
sys.stdout = _TeeStream(sys.__stdout__)
sys.stderr = _TeeStream(sys.__stderr__)


def get_recent_logs(n: int = 50) -> str:
    with _LOG_LOCK:
        lines = _LOG_LINES[-n:]
    return "".join(lines).strip() or "(no output yet)"


# ── subprocess handle for the main app ──────────────────────────────────────
_app_proc: subprocess.Popen | None = None
_app_lock = threading.Lock()


def _app_running() -> bool:
    with _app_lock:
        return _app_proc is not None and _app_proc.poll() is None


def _stream_proc(proc: subprocess.Popen):
    """Thread: forward subprocess stdout/stderr to our tee stream."""
    for raw in iter(proc.stdout.readline, b""):
        line = raw.decode("utf-8", errors="replace")
        sys.stdout.write(line)
        sys.stdout.flush()


def launch_app() -> str:
    """Start app.py as a subprocess if it isn't already running."""
    global _app_proc
    with _app_lock:
        if _app_proc is not None and _app_proc.poll() is None:
            return "already_running"
        _app_proc = subprocess.Popen(
            [sys.executable, str(ROOT / "app.py")],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
        )
        threading.Thread(target=_stream_proc, args=(_app_proc,), daemon=True).start()
        return "started"


def stop_app() -> str:
    global _app_proc
    with _app_lock:
        if _app_proc is None or _app_proc.poll() is not None:
            return "not_running"
        try:
            _app_proc.terminate()
            _app_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _app_proc.kill()
        return "stopped"


def restart_app() -> str:
    stop_app()
    time.sleep(1)
    return launch_app()


# ── option executor: runs the interactive app with stdin piped in ────────────
def _run_option_noninteractive(option: str, extra_inputs: list[str] | None = None) -> str:
    """
    Launch app.py and pipe the menu choice + any extra prompts into stdin.
    Returns combined stdout output (truncated to 3 000 chars for Telegram).
    """
    inputs = [option] + (extra_inputs or []) + ["0"]   # '0' exits after the action
    stdin_data = "\n".join(inputs) + "\n"

    result = subprocess.run(
        [sys.executable, str(ROOT / "app.py")],
        cwd=str(ROOT),
        input=stdin_data.encode(),
        capture_output=True,
        timeout=120,
    )
    out = result.stdout.decode("utf-8", errors="replace")
    err = result.stderr.decode("utf-8", errors="replace")
    combined = (out + ("\n[stderr]\n" + err if err.strip() else "")).strip()
    # strip ANSI escape codes so Telegram renders cleanly
    import re
    combined = re.sub(r"\x1b\[[0-9;]*m", "", combined)
    return combined[:3000] or "(no output)"


# ── auth guard ───────────────────────────────────────────────────────────────
def _allowed(update: Update) -> bool:
    if not ALLOWED_CHAT:
        return True
    return str(update.effective_chat.id) == ALLOWED_CHAT


# ── keyboards ────────────────────────────────────────────────────────────────
def _main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("1️⃣  Generate guest accounts", callback_data="opt_1")],
        [InlineKeyboardButton("2️⃣  Join guild manually",    callback_data="opt_2_start")],
        [InlineKeyboardButton("3️⃣  Start BR RANK matches",  callback_data="opt_3_start")],
        [InlineKeyboardButton("4️⃣  Show saved accounts",    callback_data="opt_4")],
        [
            InlineKeyboardButton("▶ App status", callback_data="status"),
            InlineKeyboardButton("🔁 Restart",   callback_data="restart"),
        ],
        [
            InlineKeyboardButton("📋 Logs",  callback_data="logs"),
            InlineKeyboardButton("🛑 Stop",  callback_data="stop"),
        ],
    ])


# ── pending multi-step state  (chat_id → state dict) ─────────────────────────
_pending: dict[int, dict] = {}


# ── handlers ─────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    await update.message.reply_text(
        "🎮 *MIDxCYBERZONE Control Panel*\nChoose an action:",
        parse_mode="Markdown",
        reply_markup=_main_keyboard(),
    )


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    status = "✅ Running" if _app_running() else "🔴 Stopped"
    await update.message.reply_text(f"App status: {status}")


async def cmd_logs(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    logs = get_recent_logs(60)
    await update.message.reply_text(f"```\n{logs[-3800:]}\n```", parse_mode="Markdown")


async def cmd_restart(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    r = restart_app()
    await update.message.reply_text(f"🔁 App {'restarted' if r == 'started' else r}.")


async def cmd_stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _allowed(update):
        return
    r = stop_app()
    await update.message.reply_text(f"🛑 App {r}.")


async def callback_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    chat_id = q.message.chat.id
    data = q.data

    # ── simple one-shot options ──────────────────────────────────────────────
    if data == "status":
        status = "✅ Running" if _app_running() else "🔴 Stopped"
        await q.message.reply_text(f"App status: {status}")

    elif data == "logs":
        logs = get_recent_logs(60)
        await q.message.reply_text(f"```\n{logs[-3800:]}\n```", parse_mode="Markdown")

    elif data == "stop":
        r = stop_app()
        await q.message.reply_text(f"🛑 App {r}.")

    elif data == "restart":
        await q.message.reply_text("🔁 Restarting…")
        r = restart_app()
        await q.message.reply_text(f"App {'restarted' if r == 'started' else r}.")

    # ── option 1: generate guest accounts ───────────────────────────────────
    elif data == "opt_1":
        await q.message.reply_text("⏳ Generating guest accounts… (may take ~30s)")
        loop = asyncio.get_event_loop()
        out = await loop.run_in_executor(None, _run_option_noninteractive, "1")
        await q.message.reply_text(f"```\n{out}\n```", parse_mode="Markdown")

    # ── option 2: join guild (needs guild ID prompt) ─────────────────────────
    elif data == "opt_2_start":
        _pending[chat_id] = {"step": "guild_accounts"}
        await q.message.reply_text(
            "💬 Option 2 — Join Guild\n"
            "Reply with account numbers, comma-separated, or type `all`:",
            parse_mode="Markdown",
        )

    # ── option 3: start matches (needs round count prompt) ───────────────────
    elif data == "opt_3_start":
        _pending[chat_id] = {"step": "match_rounds"}
        await q.message.reply_text(
            "💬 Option 3 — Start BR RANK matches\n"
            "Reply with the number of matches per squad (1–10000):",
        )

    # ── option 4: show saved accounts ───────────────────────────────────────
    elif data == "opt_4":
        loop = asyncio.get_event_loop()
        out = await loop.run_in_executor(None, _run_option_noninteractive, "4")
        await q.message.reply_text(f"```\n{out}\n```", parse_mode="Markdown")

    # re-show main menu
    await q.message.reply_text("🎮 Main menu:", reply_markup=_main_keyboard())


async def message_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handle free-text replies for multi-step flows (guild ID, round count, etc.)."""
    if not _allowed(update):
        return
    chat_id = update.effective_chat.id
    text = (update.message.text or "").strip()

    state = _pending.get(chat_id)
    if not state:
        # not in a pending flow — show menu
        await update.message.reply_text("🎮 Main menu:", reply_markup=_main_keyboard())
        return

    step = state.get("step")

    # ── option 2 flow ────────────────────────────────────────────────────────
    if step == "guild_accounts":
        state["accounts"] = text
        state["step"] = "guild_id"
        await update.message.reply_text("Reply with the Guild ID (numbers only):")

    elif step == "guild_id":
        accounts_input = state.get("accounts", "all")
        guild_id = text
        if not guild_id.isdigit():
            await update.message.reply_text("❌ Guild ID must be numeric. Try again or /start to cancel.")
            return
        await update.message.reply_text(f"⏳ Joining guild {guild_id}…")
        loop = asyncio.get_event_loop()
        out = await loop.run_in_executor(
            None, _run_option_noninteractive, "2", [accounts_input, guild_id]
        )
        await update.message.reply_text(f"```\n{out}\n```", parse_mode="Markdown")
        del _pending[chat_id]
        await update.message.reply_text("🎮 Main menu:", reply_markup=_main_keyboard())

    # ── option 3 flow ────────────────────────────────────────────────────────
    elif step == "match_rounds":
        if not text.isdigit() or not (1 <= int(text) <= 10000):
            await update.message.reply_text("❌ Enter a number between 1 and 10000.")
            return
        rounds = text
        await update.message.reply_text(f"⏳ Starting {rounds} BR RANK match(es) per squad… (runs in background)")
        loop = asyncio.get_event_loop()
        out = await loop.run_in_executor(
            None, _run_option_noninteractive, "3", [rounds]
        )
        await update.message.reply_text(f"```\n{out}\n```", parse_mode="Markdown")
        del _pending[chat_id]
        await update.message.reply_text("🎮 Main menu:", reply_markup=_main_keyboard())

    else:
        del _pending[chat_id]
        await update.message.reply_text("🎮 Main menu:", reply_markup=_main_keyboard())


# ── entry point ───────────────────────────────────────────────────────────────
def main():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )
    app.add_handler(CommandHandler("start",   cmd_start))
    app.add_handler(CommandHandler("status",  cmd_status))
    app.add_handler(CommandHandler("logs",    cmd_logs))
    app.add_handler(CommandHandler("restart", cmd_restart))
    app.add_handler(CommandHandler("stop",    cmd_stop))
    app.add_handler(CallbackQueryHandler(callback_handler))

    # catch text messages for multi-step flows
    from telegram.ext import MessageHandler, filters
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message_handler))

    log.info("MIDxCYBERZONE Telegram bot starting…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
