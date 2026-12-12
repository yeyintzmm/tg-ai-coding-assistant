"""Telegram AI Chat & Coding Assistant — powered by Ashna.ai (OpenAI-compatible API) with Supabase chat history.

Env vars (loaded from .env automatically if present):
  TELEGRAM_BOT_TOKEN  - from @BotFather
  ASHNA_API_KEY       - from https://app.ashna.ai/account?tab=api
  ASHNA_BASE_URL      - default https://api.ashna.ai/v1/api
  ASHNA_MODEL         - default glm-5.3-flash (pin any catalog model)
  SUPABASE_DB_URL     - postgres connection string (Session pooler, port 5432)
  ALLOWED_TELEGRAM_IDS- optional comma-separated allowlist (empty = open)
"""
import os, asyncio, logging, textwrap

# Load .env file if present (no third-party dependency needed)
from pathlib import Path

if not os.environ.get("SUPABASE_DB_URL"):
    env_file = Path(__file__).with_name(".env")
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))

import httpx
import asyncpg
from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("tg-ai-bot")

# --- fail fast with clear messages if config is missing ---
_missing = [k for k in ("TELEGRAM_BOT_TOKEN", "ASHNA_API_KEY", "SUPABASE_DB_URL") if not os.environ.get(k)]
if _missing:
    raise SystemExit(
        f"Missing required env vars: {', '.join(_missing)}\n"
        "Create a .env file (copy .env.example) or export them, then rerun."
    )

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ASHNA_API_KEY = os.environ["ASHNA_API_KEY"]
ASHNA_BASE_URL = os.environ.get("ASHNA_BASE_URL", "https://api.ashna.ai/v1/api").rstrip("/")
DEFAULT_MODEL = os.environ.get("ASHNA_MODEL", "glm-5.3-flash")
SUPABASE_DB_URL = os.environ["SUPABASE_DB_URL"]  # postgresql://... (session pooler)
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_TELEGRAM_IDS", "").replace(" ", "").split(",") if x}

# Normalize common mistakes: allow libpq-style postgres:// and render-style URLs
if SUPABASE_DB_URL.startswith("postgres://"):
    SUPABASE_DB_URL = SUPABASE_DB_URL.replace("postgres://", "postgresql://", 1)
if not SUPABASE_DB_URL.startswith(("postgresql://", "postgres://")):
    raise SystemExit(
        "SUPABASE_DB_URL must start with postgresql:// — e.g. "
        "postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres"
    )

MAX_HISTORY = 12          # messages of context sent to the model
MAX_TG_LEN = 3900         # telegram message limit (safety margin)
SYSTEM_PROMPT = textwrap.dedent("""\
    You are Ashna Coding Assistant, an expert AI pair programmer inside Telegram.
    - Answer briefly and clearly; use Markdown code blocks with language tags.
    - For coding questions: give working code first, then a 1-2 line explanation.
    - If the request is ambiguous, state your assumption and answer anyway.
    """)

pool: asyncpg.Pool = None


# ---------- Supabase helpers ----------
async def db_upsert_user(u) -> None:
    async with pool.acquire() as c:
        await c.execute(
            """insert into tg_users (tg_user_id, username, first_name, last_seen_at)
               values ($1,$2,$3,now())
               on conflict (tg_user_id) do update set username=excluded.username,
                 first_name=excluded.first_name, last_seen_at=now()""",
            u.id, u.username, u.first_name,
        )


async def db_get_or_create_conversation(tg_user_id: int) -> tuple[int, bool]:
    """Returns (conversation_id, created_new). Auto-continues the latest active chat."""
    async with pool.acquire() as c:
        row = await c.fetchrow(
            """select id from tg_conversations
               where tg_user_id=$1 and updated_at > now() - interval '2 hours'
               order by updated_at desc limit 1""", tg_user_id)
        if row:
            return row["id"], False
        cid = await c.fetchval(
            "insert into tg_conversations (tg_user_id) values ($1) returning id", tg_user_id)
        return cid, True


async def db_get_history(conversation_id: int, limit: int = MAX_HISTORY):
    async with pool.acquire() as c:
        rows = await c.fetch(
            """select role, content from tg_messages
               where conversation_id=$1 order by id desc limit $2""",
            conversation_id, limit)
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


async def db_save_messages(cid: int, user_text: str, assistant_text: str) -> None:
    async with pool.acquire() as c:
        async with c.transaction():
            await c.execute(
                "insert into tg_messages (conversation_id, role, content) values ($1,'user',$2)",
                cid, user_text)
            await c.execute(
                "insert into tg_messages (conversation_id, role, content) values ($1,'assistant',$2)",
                cid, assistant_text)
            await c.execute(
                "update tg_conversations set updated_at=now(), title=left($2,60) where id=$1 and title='New chat'",
                cid, user_text)


async def db_reset_conversation(tg_user_id: int) -> None:
    async with pool.acquire() as c:
        await c.execute(
            "update tg_conversations set updated_at = now() - interval '3 hours' where tg_user_id=$1",
            tg_user_id)


async def db_get_model(tg_user_id: int) -> str:
    async with pool.acquire() as c:
        row = await c.fetchrow(
            """insert into tg_user_settings (tg_user_id, model) values ($1,$2)
               on conflict (tg_user_id) do nothing;
               select model from tg_user_settings where tg_user_id=$1""",
            tg_user_id, DEFAULT_MODEL)
        return row["model"]


async def db_set_model(tg_user_id: int, model: str) -> None:
    async with pool.acquire() as c:
        await c.execute(
            """insert into tg_user_settings (tg_user_id, model) values ($1,$2)
               on conflict (tg_user_id) do update set model=$2, updated_at=now()""",
            tg_user_id, model)


async def db_check_usage(tg_user_id: int, cap: int = 100) -> bool:
    """Increments today's counter; returns False if over daily cap."""
    async with pool.acquire() as c:
        row = await c.fetchrow(
            """insert into tg_usage (day, tg_user_id, n_requests) values (current_date,$1,1)
               on conflict (day, tg_user_id) do update set n_requests = tg_usage.n_requests + 1
               returning n_requests""", tg_user_id)
        return row["n_requests"] <= cap


# ---------- Ashna.ai (OpenAI-compatible) ----------
async def ask_ashna(messages: list[dict], model: str) -> str:
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(
            f"{ASHNA_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {ASHNA_API_KEY}", "Content-Type": "application/json"},
            json={"model": model, "messages": messages, "temperature": 0.3, "max_tokens": 2048},
        )
        r.raise_for_status()
        data = r.json()
        return data["choices"][0]["message"]["content"] or "(empty response)"


# ---------- Telegram handlers ----------
def split_message(text: str) -> list[str]:
    if len(text) <= MAX_TG_LEN:
        return [text]
    parts, cur = [], ""
    for chunk in text.split("\n\n"):
        if len(cur) + len(chunk) + 2 > MAX_TG_LEN:
            if cur:
                parts.append(cur.rstrip())
            cur = chunk
            while len(cur) > MAX_TG_LEN:  # single oversized paragraph
                parts.append(cur[:MAX_TG_LEN])
                cur = cur[MAX_TG_LEN:]
        else:
            cur = f"{cur}\n\n{chunk}" if cur else chunk
    if cur:
        parts.append(cur)
    return parts


async def send_reply(update: Update, text: str) -> None:
    """Send reply; fall back to plain text if Markdown parsing fails."""
    parts = split_message(text)
    for i, part in enumerate(parts):
        try:
            await update.message.reply_text(part, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            await update.message.reply_text(part)


async def cmd_start(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    if ALLOWED and update.effective_user.id not in ALLOWED:
        return
    await db_upsert_user(update.effective_user)
    await update.message.reply_text(
        "👋 I'm your *AI Chat \& Coding Assistant* (powered by Ashna.ai).\n\n"
        "Just send me any question or code task — I keep context for 2h per chat.\n\n"
        "Commands:\n"
        "/new – start a fresh conversation\n"
        "/model – show / switch AI model\n"
        "/help – this message",
        parse_mode=ParseMode.MARKDOWN,
    )


async def cmd_new(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await db_reset_conversation(update.effective_user.id)
    await update.message.reply_text("✨ New conversation started.")


MODELS = ["glm-5.3-flash", "ashna-x1"]  # edit to any model from the catalog


async def cmd_model(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    args = (update.message.text or "").split(maxsplit=1)
    current = await db_get_model(uid)
    if len(args) == 1:
        await update.message.reply_text(
            f"Current model: *{current}*\nSwitch with: `/model <name>`\nExamples: " + " ".join(MODELS),
            parse_mode=ParseMode.MARKDOWN)
        return
    new_model = args[1].strip()
    await db_set_model(uid, new_model)
    await update.message.reply_text(f"✅ Model set to *{new_model}*", parse_mode=ParseMode.MARKDOWN)


async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if ALLOWED and user.id not in ALLOWED:
        return
    text = (update.message.text or "").strip()
    if not text:
        return
    await db_upsert_user(user)

    if not await db_check_usage(user.id):
        await update.message.reply_text("⚠️ Daily limit reached (100 msgs). Try again tomorrow.")
        return

    model = await db_get_model(user.id)
    cid, _new_conv = await db_get_or_create_conversation(user.id)
    history = await db_get_history(cid)

    await update.message.chat.send_action(ChatAction.TYPING)
    typing_stop = asyncio.Event()

    async def keep_typing():
        while not typing_stop.is_set():
            await update.message.chat.send_action(ChatAction.TYPING)
            try:
                await asyncio.wait_for(typing_stop.wait(), timeout=4.5)
            except asyncio.TimeoutError:
                pass

    typing_task = asyncio.create_task(keep_typing())
    try:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, *history,
                    {"role": "user", "content": text}]
        answer = await ask_ashna(messages, model)
    except httpx.HTTPStatusError as e:
        log.exception("Ashna API error")
        answer = f"⚠️ AI provider error {e.response.status_code}. Check ASHNA_API_KEY / model name."
    except Exception:
        log.exception("Unhandled error")
        answer = "⚠️ Something went wrong. Try /new and resend."
    finally:
        typing_stop.set()
        typing_task.cancel()

    await db_save_messages(cid, text, answer)
    await send_reply(update, answer)


async def safe_handle(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await handle_message(update, ctx)
    except Exception:
        log.exception("handler crash")
        try:
            await update.message.reply_text("⚠️ Unexpected error.")
        except Exception:
            pass


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Update error: %s", ctx.error)


async def main() -> None:
    global pool
    log.info("Connecting to Supabase Postgres...")
    pool = await asyncpg.create_pool(
        SUPABASE_DB_URL, min_size=1, max_size=5, ssl="require",
        statement_cache_size=0,  # required for Supabase pooler (pgbouncer)
    )
    log.info("Database connected ✓")
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, safe_handle))
    app.add_error_handler(on_error)
    log.info("Bot starting (polling)... Send /start to @your_bot on Telegram.")
    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    await asyncio.Event().wait()  # run forever


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Bot stopped.")
