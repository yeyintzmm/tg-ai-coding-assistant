# tg-ai-coding-assistant

Telegram AI **chat & coding assistant** bot — AI provider: [Ashna.ai](https://ashna.ai) (OpenAI-compatible API), chat history: **Supabase** (Postgres).

## Features
- 💬 Multi-turn chat with 2-hour conversation memory (auto-context from Supabase)
- 💻 Coding-focused system prompt (code-first answers, fenced code blocks)
- 🔄 `/new` to reset conversation • `/model <name>` to switch models
- 🚦 Per-user daily rate limit (100 msgs/day, configurable)
- 🔒 Optional Telegram user allowlist (`ALLOWED_TELEGRAM_IDS`)
- ✂️ Long replies auto-split for Telegram; Markdown fallback safe

## Setup
1. **Schema**: run `schema.sql` in Supabase SQL Editor (idempotent).
2. **Config**: `cp .env.example .env` and fill in:
   - `TELEGRAM_BOT_TOKEN` — from [@BotFather](https://t.me/BotFather)
   - `ASHNA_API_KEY` — from <https://app.ashna.ai/account?tab=api>
   - `SUPABASE_DB_URL` — Supabase → Project Settings → Database → Session pooler URI
3. **Run**:
   ```bash
   pip install -r requirements.txt
   python bot.py
   # or
   docker build -t tg-ai-bot . && docker run --env-file .env tg-ai-bot
   ```

## Ashna.ai API
OpenAI-compatible: `POST {ASHNA_BASE_URL}/chat/completions` with `Authorization: Bearer <key>`.
Browse models at `GET {ASHNA_BASE_URL}/models` or <https://app.ashna.ai/models>.

## Deploy
Any host with Docker works (Railway, Fly.io, VPS). The bot uses long polling — no public URL/webhook needed.
