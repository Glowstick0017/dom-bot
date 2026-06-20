# Dom Bot

Python Discord bot for a single private server. It creates and manages channels
for diet, groceries, workout plans, MS progress, peptide tracking, blood work,
supplements, progress logging, and bot management.

## Safety Boundary

Dom Bot is for organization, reminders, trend summaries, and logs. It does not
diagnose, prescribe, recommend peptide or medication dosing, change treatment
plans, or replace clinician advice. The peptide, supplement, blood-work, and MS
channels are intentionally framed as tracking and clinician-question workflows.

## Setup

The bot loads `.env` first and falls back to `keys.txt`. The current `keys.txt`
format is supported directly, so copying secrets is optional.
The default attachment save limit is 300 MB so large cookbook PDFs can be
indexed locally; override `MAX_ATTACHMENT_BYTES` if you need a different limit.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

If you prefer `.env`, copy `.env.example` to `.env` and fill the values.

Required Discord bot permissions:
- `applications.commands`
- `Manage Channels`
- `View Channels`
- `Send Messages`
- `Mention Everyone` if check-ins should ping `@everyone`
- Message Content intent enabled in the Discord developer portal for simple text prompts
  and full message-content history backfills

## Bootstrap Channels

Preview server changes without mutating Discord:

```bash
dom-bot-bootstrap
```

Apply the standard layout and remove existing channels named `general`:

```bash
dom-bot-bootstrap --apply --delete-defaults
```

Also store all available text-channel history during bootstrap:

```bash
dom-bot-bootstrap --apply --delete-defaults --backfill-history
```

The standard layout creates a `Health Ops` category with:
- `#instructions`
- `#management`
- `#diet-log`
- `#grocery-list`
- `#workout-plans`
- `#ms-progress`
- `#peptide-tracking`
- `#blood-work`
- `#supplements`
- `#progress-log`

## Run

```bash
dom-bot
```

Slash commands are synced to the configured guild at startup.

## Remote Deploy

Deploy code changes to the current remote host and restart the bot:

```bash
scripts/deploy_remote.sh
```

The deploy script creates a timestamped backup under `backups/`, installs
dependencies, runs `compileall` and `pytest`, then restarts the bot. It uses a
user `systemd` service when available and falls back to tmux otherwise. By
default it preserves remote live state: `dom_bot.sqlite3`, `dom_bot.log`,
`attachments/`, `.env`, and `keys.txt` are not overwritten. Use
`--include-state` only for an explicit first-time migration or restore, and
`--include-secrets` only when you intentionally want to copy local credentials
to the server.

## Core Slash Commands

- `/setup_server delete_defaults:true` creates the default channel layout.
- `/instructions` posts usage notes.
- `/channel_create` creates a new managed channel.
- `/channel_list` lists managed channels and profiles.
- `/history_backfill` stores all available Discord history for one channel or all text channels.
- `/history_status` shows stored history counts and backfill status.
- `/file_list` lists recent readable PDFs/images in the current channel.
- `/file_ask` asks about recent readable PDFs/images, such as a cookbook PDF in `#diet-log`.
- `/ai_ask` asks in the current channel profile.
- `/log_entry` stores a diet, workout, progress, MS, peptide, blood-work, supplement, or general note.
- `/grocery_add`, `/grocery_list`, `/grocery_clear` manage groceries.
- `/checkin_set`, `/checkin_done`, `/checkin_list`, `/checkin_disable`, and
  `/checkin_delete` manage check-in reminders. Use `months` for monthly
  reminders, `minutes` for short check-ins, and `duration_minutes` for finite
  windows. Set `generate_response:true` when the reminder should write fresh
  content each time it fires.
- `/reminders` shows reminder state, next due times, and rule IDs.
- `/summary` summarizes recent logs and channel history.

## Text Prompts

Simple text prompts work in managed channels after bootstrap. The bot can answer
questions and, when safe, create structured actions such as adding groceries,
logging notes, or marking check-ins complete.

Examples:

```text
add eggs, spinach, and greek yogurt to groceries
log workout: 30 minute walk, fatigue was mild
summarize this channel's recent blood work notes
create a 12 hour hydration check-in
create a workout check-in every 5 minutes for the next 15 minutes
create a monthly MS progress check-in
send me a dinner idea every day
stop reminding me about dinner ideas
summarize this month in MS progress
give me dinner recipes from the cookbook I uploaded
```

Administrative side effects, like creating channels or check-in rules from text,
require the user to have Manage Server permission. Channel creation from text is
limited to `#management`.

## Data

State is stored in SQLite at `DATABASE_PATH` or `dom_bot.sqlite3` by default.
Tables include managed channels, check-in rules/completions, records, grocery
items, full ingested Discord message history, backfill runs, and response state
for multi-turn AI conversations.

Discord only returns messages through paginated API calls. Dom Bot uses
`channel.history(limit=None)` during backfill to walk beyond the default 100
messages, stores those messages locally, and then retrieves channel-local
history first plus relevant cross-channel matches for assistant context. New messages
and bot replies are stored incrementally while the bot is running.

PDF and image attachments are stored under `ATTACHMENT_STORE_DIR` when they are
smaller than `MAX_ATTACHMENT_BYTES`. The bot can read supported PDFs and images
directly in a turn. For example, upload a cookbook PDF in `#diet-log`, then ask
`give me high-protein dinner recipes from that cookbook`, or use `/file_ask`.

If the Discord developer portal does not have Message Content intent enabled,
set `DISCORD_MESSAGE_CONTENT_INTENT=false` so the bot can still run slash
commands. Simple text prompts and useful full-history content require enabling
that privileged intent.
