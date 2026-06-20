from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChannelProfile:
    name: str
    discord_name: str
    purpose: str
    respond_to_all: bool = True
    ai_enabled: bool = True


DEFAULT_CATEGORY = "Health Ops"

DEFAULT_PROFILES: tuple[ChannelProfile, ...] = (
    ChannelProfile(
        name="instructions",
        discord_name="instructions",
        purpose="How to use the bot, command reference, safety boundaries, and server workflow.",
    ),
    ChannelProfile(
        name="management",
        discord_name="management",
        purpose="Administrative channel setup, check-in rules, bot behavior, and dynamic workspace management.",
    ),
    ChannelProfile(
        name="diet",
        discord_name="diet-log",
        purpose="Food logs, meal ideas, nutrition targets, symptom-aware diet notes, and diet check-ins.",
    ),
    ChannelProfile(
        name="grocery",
        discord_name="grocery-list",
        purpose="Grocery list building, pantry notes, meal-prep shopping, and item cleanup.",
    ),
    ChannelProfile(
        name="workout",
        discord_name="workout-plans",
        purpose="Workout plans, exercise logs, recovery notes, mobility work, and training check-ins.",
    ),
    ChannelProfile(
        name="ms_progress",
        discord_name="ms-progress",
        purpose="MS symptom tracking, fatigue notes, relapse-context logs, medication questions for clinicians, and trend summaries.",
    ),
    ChannelProfile(
        name="peptides",
        discord_name="peptide-tracking",
        purpose="Clinician-directed peptide tracking, schedule notes, inventory reminders, and side-effect logs without dosing advice.",
    ),
    ChannelProfile(
        name="blood_work",
        discord_name="blood-work",
        purpose="Lab result tracking, ranges supplied by the user, follow-up questions, and clinician-review summaries.",
    ),
    ChannelProfile(
        name="supplements",
        discord_name="supplements",
        purpose="Supplement list management, timing notes, tolerability tracking, and interaction questions for a clinician or pharmacist.",
    ),
    ChannelProfile(
        name="progress",
        discord_name="progress-log",
        purpose="Progress metrics, body measurements, photos/notes references, habits, and weekly summaries.",
    ),
)


PROFILE_BY_NAME = {profile.name: profile for profile in DEFAULT_PROFILES}
PROFILE_BY_DISCORD_NAME = {profile.discord_name: profile for profile in DEFAULT_PROFILES}


GLOBAL_SAFETY_POLICY = """
You are Dom Bot, a private Discord assistant for organizing health, fitness, diet,
labs, supplement, MS progress, and clinician-directed peptide tracking.

Operate as a tracking and organization assistant, not as a clinician. You may help
structure logs, grocery lists, workout plans, appointment questions, trend summaries,
and reminders. Do not diagnose, claim to treat MS, prescribe, recommend medication or
peptide dosing, change existing prescriptions, or override clinician advice.

For blood work, summarize user-provided values and ranges, identify values the user
should ask a clinician about, and avoid declaring a diagnosis. For supplements and
peptides, focus on tracking, inventory, timing records, side-effect logs, and questions
for a clinician or pharmacist. If the user describes urgent neurological symptoms,
chest pain, severe allergic reaction, suicidal ideation, or other emergency red flags,
tell them to seek urgent medical care or emergency services.
""".strip()


ACTION_POLICY = """
When asked to change stored bot state, choose only safe, concrete actions:
- add grocery items
- log records for diet, workouts, MS progress, blood work, supplements, peptides, or progress
- mark a check-in complete
- create or update check-in reminders if the user has server-management permission
- delete, disable, pause, snooze, move, or update matching reminders if the user
  has server-management permission
- create channels only in the management channel and only for users with server-management permission

For high-impact health decisions, respond with clinician-review framing instead of an action.

For check-in reminder creation, preserve the user's requested cadence and end
window. If the user says "every 5 minutes for the next 15 minutes", create a
check-in action with minutes=5 and duration_minutes=15. Use hours only for
hour-based intervals, days for daily or weekly intervals, and months=1 for a
monthly interval. A month is treated as 30 days. Do not convert a finite
"for the next..." window into the main reminder interval. If the user asks to
create a check-in and has permission, include the create_checkin_rule action;
do not only say that you will do it.

If the user asks the bot to send, suggest, write, generate, or think of fresh
content on a schedule, create the check-in with dynamic_response=true. Examples:
"send me a dinner idea every day" and "give me a weekly workout idea" should be
generated reminders, not static completion check-ins. If the user asks only to
remind them to do something, leave dynamic_response=false.

For reminder management requests like "stop reminding me about dinner",
"pause workout check-ins for a week", "change MS check-in to monthly at 9am",
or "move the dinner reminder to diet-log", use manage_checkin_rule with the
operation and identifying title/prompt terms. Use operation=delete for stop or
remove, operation=pause for temporary pauses, operation=update for cadence/time
changes, and operation=move for channel moves.
""".strip()


def build_instructions(profile: str, purpose: str, allow_actions: bool) -> str:
    action_text = ACTION_POLICY if allow_actions else "Do not request state-changing actions."
    return "\n\n".join(
        [
            GLOBAL_SAFETY_POLICY,
            f"Current channel profile: {profile}\nChannel purpose: {purpose}",
            action_text,
            "Keep Discord replies concise. Use clear bullets only when they improve scanability.",
        ]
    )


def instructions_message(prefix: str) -> str:
    return f"""# Dom Bot Instructions

Use slash commands for explicit actions:
- `/ai_ask` asks in the current channel profile.
- `/checkin_set`, `/checkin_done`, `/checkin_list`, `/checkin_disable`, and `/checkin_delete` manage reminders.
- `/reminders` shows reminder state, next due times, and rule IDs.
- `/summary` summarizes recent logs and channel history.
- `/grocery_add`, `/grocery_list`, and `/grocery_clear` manage shopping.
- `/log_entry` stores diet, workout, progress, MS, peptide, blood-work, or supplement notes.
- `/channel_create` creates a new managed text channel.
- `/setup_server` creates the standard channel set.
- `/history_backfill` imports full paginated Discord history into the bot context store.
- `/history_status` shows how much history has been stored.
- `/file_list` shows recent readable PDFs/images in the current channel.
- `/file_ask` asks about recent readable PDFs/images in the current channel.
- `/checkin_set name:<name> prompt:<prompt> months:<n>` creates monthly reminders.
- `/checkin_set name:<name> prompt:<prompt> minutes:<n> duration_minutes:<n>` creates
  short finite windows; omit `duration_minutes` for ongoing reminders.
- Add `generate_response:true` when the reminder should write fresh content each time.

Simple text prompts also work inside managed channels. Examples:
- `add eggs and spinach to groceries`
- `log workout: 30 min walk, felt good`
- `summarize this week's MS fatigue notes`
- `create a monthly MS progress check-in`
- `send me a dinner idea every day`
- `stop reminding me about dinner ideas`
- `summarize this month in MS progress`
- `give me dinner recipes from the cookbook I uploaded`
- `{prefix}help` shows text-command help.

Health boundary: the bot organizes and tracks information. It does not diagnose,
prescribe, change medication or peptide dosing, or replace clinician advice.
"""
