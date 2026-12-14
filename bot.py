import asyncio
import io
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
import zipfile
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

import aiohttp
import discord
from discord import app_commands
from dotenv import load_dotenv
from verification import DiscordVerification, VerificationError

PANEL_CHANNEL_ID = 1575942894982922560
TICKET_CATEGORY_ID = 1580254770948743339
STAFF_ROLE_ID = 1580250287354937515
BOT_OWNER_ID = 1276893794188656661
BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = Path(
    os.getenv("DATABASE_PATH", str(BASE_DIR / "tickets.sqlite3"))
)
APPLICATION_PANEL_CHANNEL_ID = 1575943639799046144
APPLICATIONS_CHANNEL_ID = 1580291011723395212
VERIFICATION_PANEL_CHANNEL_ID = 1580258325134573599
TEAM_PANEL_CHANNEL_ID = 1580277832142299186
TEAM_ROLE_IDS = (
    1575939186370937073,
    1575939445293715586,
    1575945326764752948,
    1579906453341471044,
    1575947330933497876,
    1575947440551493678,
    1575947617438007306,
    1575947734853361706,
    1575948144909357290,
    1575948285515005973,
    1575948422597316820,
    1575948557301588199,
    1580527650638667833,
)
TEAM_PANEL_STATE_KEY = "team_panel_message_id"
TEAM_PANEL_UPDATE_INTERVAL = 60
STAFF_CALL_INTERVAL = 60 * 60
INTERACTION_ROUTER_DELAY = 0.25
APPLICATION_INACTIVITY_TIMEOUT = 5 * 60
APPLICATION_QUESTIONS = [
    "Minecraft-Name und Discord-Name?",
    "Wie alt bist du?",
    "Für welche Position bewirbst du dich?",
    "Wie viele Stunden pro Woche bist du online?",
    "Zu welchen Zeiten bist du meistens aktiv?",
    "Wie lange spielst du schon auf NeroxSMP?",
    "Warst du schon in einem anderen Server-Team? Wenn ja, wo und welche Aufgaben hattest du?",
    "Welche Plugins oder Tools kennst du? (z. B. LuckPerms, CoreProtect)",
    "Ein Spieler beleidigt andere im Chat. Wie gehst du vor?",
    "Du siehst einen Spieler mit Cheats. Was machst du?",
    "Zwei Spieler streiten um ein Grundstück. Wie löst du das?",
    "Ein Freund bricht eine Regel. Wie reagierst du?",
    "Warum möchtest du ins Team?",
    "Warum sollten wir dich wählen?",
    "Was würdest du auf NeroxSMP verbessern?",
    "Was sind deine Stärken und Schwächen?",
    "Hast du Fragen an uns?",
    "Bestätigst du, dass alle Angaben stimmen und du dich an die Teamregeln hältst?",
]
CLEAR_MAX_MESSAGES = 1000
CLEAR_BATCH_SIZE = 100
CLEAR_BATCH_INTERVAL = 20
DISCORD_BULK_DELETE_MAX_AGE = timedelta(days=14)
CLEAR_LOCK = asyncio.Lock()
CLEAR_LAST_BATCH_AT: float | None = None
COMMAND_SYNC_RETRY_INTERVAL = 30
MAINTENANCE_STATE_KEY = "maintenance_mode"

CATEGORIES = {
    "support": ("Support", "🎫"),
    "appeal": ("Entbannung", "⚖️"),
    "help": ("Hilfe", "❓"),
    "report": ("Spieler melden", "🚨"),
    "bug": ("Bug melden", "🐛"),
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("nerox-ticket-bot")

load_dotenv(BASE_DIR / ".env")
if not os.getenv("DISCORD_TOKEN"):
    load_dotenv(BASE_DIR / "env")


class NeroxCommandTree(app_commands.CommandTree):
    def __init__(self, client: "NeroxBot") -> None:
        super().__init__(client)
        self.nerox_client = client

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        client = self.nerox_client
        return await client.allow_interaction(interaction)


class TicketStore:
    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(DATABASE_PATH, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS app_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tickets (
                    channel_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    owner_id INTEGER NOT NULL,
                    category_key TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    last_staff_call_at INTEGER,
                    status TEXT NOT NULL,
                    claimed_by INTEGER
                )
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS one_open_ticket_per_owner
                ON tickets (owner_id, guild_id)
                WHERE status = 'open'
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS applications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    applicant_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    current_question INTEGER NOT NULL DEFAULT 0,
                    question_started_at REAL,
                    created_at REAL NOT NULL,
                    submitted_at REAL,
                    review_channel_id INTEGER,
                    review_message_id INTEGER,
                    decision_by INTEGER,
                    decision_reason TEXT,
                    interview_channel_id INTEGER,
                    interview_message_id INTEGER
                )
                """
            )
            application_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(applications)"
                ).fetchall()
            }
            if "interview_message_id" not in application_columns:
                connection.execute(
                    "ALTER TABLE applications ADD COLUMN interview_message_id INTEGER"
                )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_application_per_user
                ON applications (applicant_id, guild_id)
                WHERE status IN ('ready', 'in_progress')
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS application_answers (
                    application_id INTEGER NOT NULL,
                    question_number INTEGER NOT NULL,
                    answer TEXT NOT NULL,
                    elapsed_seconds REAL NOT NULL,
                    PRIMARY KEY (application_id, question_number),
                    FOREIGN KEY (application_id) REFERENCES applications(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS application_review_posts (
                    application_id INTEGER NOT NULL,
                    segment INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    PRIMARY KEY (application_id, segment),
                    FOREIGN KEY (application_id) REFERENCES applications(id)
                )
                """
            )

    def get_state(self, key: str) -> str | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT value FROM app_state WHERE key = ?", (key,)
            ).fetchone()
        return str(row["value"]) if row else None

    def set_state(self, key: str, value: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO app_state (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def active_ticket_for(self, owner_id: int, guild_id: int) -> int | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT channel_id FROM tickets
                WHERE owner_id = ? AND guild_id = ? AND status = 'open'
                LIMIT 1
                """,
                (owner_id, guild_id),
            ).fetchone()
        return int(row["channel_id"]) if row else None

    def create_ticket(
        self,
        channel_id: int,
        guild_id: int,
        owner_id: int,
        category_key: str,
        created_at: int,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO tickets
                    (channel_id, guild_id, owner_id, category_key, created_at, status)
                VALUES (?, ?, ?, ?, ?, 'open')
                """,
                (channel_id, guild_id, owner_id, category_key, created_at),
            )

    def get_ticket(self, channel_id: int) -> dict[str, int | str | None] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM tickets WHERE channel_id = ?", (channel_id,)
            ).fetchone()
        return dict(row) if row else None

    def close_ticket(self, channel_id: int) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE tickets SET status = 'closed'
                WHERE channel_id = ? AND status = 'open'
                """,
                (channel_id,),
            )
        return cursor.rowcount == 1

    def mark_deleted(self, channel_id: int) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE tickets SET status = 'deleted'
                WHERE channel_id = ? AND status IN ('open', 'closed')
                """,
                (channel_id,),
            )
        return cursor.rowcount == 1

    def restore_status(self, channel_id: int, status: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE tickets SET status = ? WHERE channel_id = ?",
                (status, channel_id),
            )

    def create_application(self, guild_id: int, applicant_id: int) -> int:
        now = time.time()
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO applications
                    (guild_id, applicant_id, status, current_question, created_at)
                VALUES (?, ?, 'ready', 0, ?)
                """,
                (guild_id, applicant_id, now),
            )
            return int(cursor.lastrowid)

    def get_active_application(
        self, applicant_id: int, guild_id: int
    ) -> dict[str, int | float | str | None] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM applications
                WHERE applicant_id = ? AND guild_id = ?
                  AND status IN ('ready', 'in_progress')
                ORDER BY id DESC LIMIT 1
                """,
                (applicant_id, guild_id),
            ).fetchone()
        return dict(row) if row else None

    def get_active_application_for_user(
        self, applicant_id: int
    ) -> dict[str, int | float | str | None] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM applications
                WHERE applicant_id = ? AND status IN ('ready', 'in_progress')
                ORDER BY id DESC LIMIT 1
                """,
                (applicant_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_application(
        self, application_id: int
    ) -> dict[str, int | float | str | None] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM applications WHERE id = ?", (application_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_application_by_review_message(
        self, message_id: int
    ) -> dict[str, int | float | str | None] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM applications WHERE review_message_id = ?",
                (message_id,),
            ).fetchone()
        return dict(row) if row else None

    def start_application(self, application_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE applications
                SET status = 'in_progress', current_question = 1,
                    question_started_at = ?
                WHERE id = ? AND status = 'ready'
                """,
                (time.time(), application_id),
            )

    def cancel_application(self, application_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE applications SET status = 'cancelled'
                WHERE id = ? AND status IN ('ready', 'in_progress')
                """,
                (application_id,),
            )

    def expire_inactive_application(self, application_id: int, now: float) -> bool:
        cutoff = now - APPLICATION_INACTIVITY_TIMEOUT
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE applications
                SET status = 'cancelled'
                WHERE id = ?
                  AND (
                    (status = 'ready' AND created_at <= ?)
                    OR (
                        status = 'in_progress'
                        AND question_started_at IS NOT NULL
                        AND question_started_at <= ?
                    )
                  )
                """,
                (application_id, cutoff, cutoff),
            )
        return cursor.rowcount == 1

    def save_application_answer(
        self,
        application_id: int,
        question_number: int,
        answer: str,
        elapsed_seconds: float,
    ) -> bool:
        next_question = question_number + 1
        is_submitted = next_question > len(APPLICATION_QUESTIONS)
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO application_answers
                    (application_id, question_number, answer, elapsed_seconds)
                SELECT id, ?, ?, ?
                FROM applications
                WHERE id = ? AND status = 'in_progress' AND current_question = ?
                """,
                (
                    question_number,
                    answer,
                    elapsed_seconds,
                    application_id,
                    question_number,
                ),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """
                UPDATE applications
                SET current_question = ?,
                    question_started_at = ?,
                    status = ?,
                    submitted_at = ?
                WHERE id = ?
                """,
                (
                    next_question,
                    None if is_submitted else time.time(),
                    "submitted" if is_submitted else "in_progress",
                    time.time() if is_submitted else None,
                    application_id,
                ),
            )
        return is_submitted

    def list_application_answers(self, application_id: int) -> list[dict[str, int | float | str]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT question_number, answer, elapsed_seconds
                FROM application_answers
                WHERE application_id = ? ORDER BY question_number
                """,
                (application_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_application_review_message(
        self, application_id: int, channel_id: int, message_id: int
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE applications
                SET review_channel_id = ?, review_message_id = ?
                WHERE id = ?
                """,
                (channel_id, message_id, application_id),
            )

    def get_application_review_post(
        self, application_id: int, segment: int
    ) -> int | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT message_id FROM application_review_posts
                WHERE application_id = ? AND segment = ?
                """,
                (application_id, segment),
            ).fetchone()
        return int(row["message_id"]) if row else None

    def set_application_review_post(
        self, application_id: int, segment: int, message_id: int
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO application_review_posts
                    (application_id, segment, message_id)
                VALUES (?, ?, ?)
                ON CONFLICT(application_id, segment)
                DO UPDATE SET message_id = excluded.message_id
                """,
                (application_id, segment, message_id),
            )

    def decide_application(
        self, application_id: int, decision: str, staff_id: int, reason: str
    ) -> bool:
        if decision not in {"accepted", "rejected"}:
            raise ValueError(f"Ungültige Bewerbungsentscheidung: {decision}")
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE applications
                SET status = ?, decision_by = ?, decision_reason = ?
                WHERE id = ? AND status = 'submitted'
                """,
                (decision, staff_id, reason, application_id),
            )
        return cursor.rowcount == 1

    def finalize_application(
        self, application_id: int, decision: str, admin_id: int, reason: str
    ) -> bool:
        if decision not in {"accepted", "rejected"}:
            raise ValueError(f"Ungültige Bewerbungsentscheidung: {decision}")
        final_status = "hired" if decision == "accepted" else "rejected"
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE applications
                SET status = ?, decision_by = ?, decision_reason = ?
                WHERE id = ? AND status IN ('submitted', 'accepted')
                """,
                (final_status, admin_id, reason, application_id),
            )
        return cursor.rowcount == 1

    def set_interview_channel(self, application_id: int, channel_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE applications SET interview_channel_id = ? WHERE id = ?",
                (channel_id, application_id),
            )

    def set_interview_message(self, application_id: int, message_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE applications SET interview_message_id = ? WHERE id = ?",
                (message_id, application_id),
            )

    def get_application_by_interview_channel(
        self, channel_id: int
    ) -> dict[str, int | float | str | None] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM applications WHERE interview_channel_id = ?",
                (channel_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_resumable_applications(self) -> list[dict[str, int | float | str | None]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM applications
                WHERE status IN ('ready', 'in_progress')
                ORDER BY id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_submitted_without_review(
        self,
    ) -> list[dict[str, int | float | str | None]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM applications
                WHERE status = 'submitted' AND review_message_id IS NULL
                ORDER BY id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_interview_applications(
        self,
    ) -> list[dict[str, int | float | str | None]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM applications
                WHERE interview_channel_id IS NOT NULL
                  AND status IN ('submitted', 'accepted')
                ORDER BY id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def claim(self, channel_id: int, staff_id: int) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE tickets SET claimed_by = ?
                WHERE channel_id = ? AND status = 'open' AND claimed_by IS NULL
                """,
                (staff_id, channel_id),
            )
        return cursor.rowcount == 1

    def unclaim(self, channel_id: int) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE tickets SET claimed_by = NULL
                WHERE channel_id = ? AND claimed_by IS NOT NULL
                """,
                (channel_id,),
            )
        return cursor.rowcount == 1

    def try_staff_call(self, channel_id: int, now: int) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE tickets SET last_staff_call_at = ?
                WHERE channel_id = ? AND status = 'open'
                  AND (last_staff_call_at IS NULL OR last_staff_call_at <= ?)
                """,
                (now, channel_id, now - STAFF_CALL_INTERVAL),
            )
        return cursor.rowcount == 1

    def restore_staff_call(self, channel_id: int, now: int, previous: int | None) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE tickets SET last_staff_call_at = ?
                WHERE channel_id = ? AND last_staff_call_at = ?
                """,
                (previous, channel_id, now),
            )


store = TicketStore()


async def delete_recent_messages(
    channel: discord.TextChannel,
    amount: int,
    *,
    now: datetime | None = None,
) -> int:
    now = now or discord.utils.utcnow()
    cutoff = now - DISCORD_BULK_DELETE_MAX_AGE
    messages = [
        message
        async for message in channel.history(limit=amount, after=cutoff)
        if message.created_at >= cutoff
    ]

    global CLEAR_LAST_BATCH_AT
    deleted = 0
    batches = [
        messages[index : index + CLEAR_BATCH_SIZE]
        for index in range(0, len(messages), CLEAR_BATCH_SIZE)
    ]
    async with CLEAR_LOCK:
        for batch in batches:
            if CLEAR_LAST_BATCH_AT is not None:
                wait = CLEAR_BATCH_INTERVAL - (time.monotonic() - CLEAR_LAST_BATCH_AT)
                if wait > 0:
                    await asyncio.sleep(wait)
            if len(batch) == 1:
                await batch[0].delete()
            else:
                await channel.delete_messages(batch, reason="Administrator used /clear")
            deleted += len(batch)
            CLEAR_LAST_BATCH_AT = time.monotonic()
    return deleted


def is_staff(member: discord.Member) -> bool:
    return member.guild_permissions.administrator or any(
        role.id == STAFF_ROLE_ID for role in member.roles
    )


def ticket_embed(
    category_key: str,
    issue: str,
    created_at: int,
    owner: discord.Member,
) -> discord.Embed:
    category_name, emoji = CATEGORIES[category_key]
    embed = discord.Embed(
        title=f"{emoji} {category_name} – Ticket",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name="Ersteller",
        value=f"{owner.display_name} ({owner.mention})",
        inline=False,
    )
    embed.add_field(name="Erstellt", value=f"<t:{created_at}:F>", inline=False)
    embed.add_field(name="Kategorie", value=category_name, inline=False)
    embed.add_field(name="Anliegen", value=issue, inline=False)
    embed.set_footer(text="Nerox SMP | Ticket-System")
    return embed


async def report_interaction_error(
    interaction: discord.Interaction, error: Exception
) -> None:
    logger.error(
        "Discord-Interaktion fehlgeschlagen",
        exc_info=(type(error), error, error.__traceback__),
    )
    message = (
        "Die Aktion ist fehlgeschlagen. Das Team wurde über den Fehler informiert. "
        "Bitte versuche es erneut oder melde dich direkt beim Team."
    )
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        logger.exception("Fehlermeldung konnte nicht an den Benutzer gesendet werden")


class NeroxView(discord.ui.View):
    def __init__(
        self, bot: "NeroxBot", *, timeout: float | None = None
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.bot.allow_interaction(interaction)


class TicketPanel(NeroxView):
    def __init__(self, bot: "NeroxBot") -> None:
        super().__init__(bot, timeout=None)
        self.add_item(TicketCategorySelect(bot))

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[discord.ui.View],
    ) -> None:
        await report_interaction_error(interaction, error)


class LegacyTicketPanel(NeroxView):
    def __init__(self, bot: "NeroxBot") -> None:
        super().__init__(bot, timeout=None)
        for category_key, (category_name, emoji) in CATEGORIES.items():
            button = discord.ui.Button(
                label=category_name,
                emoji=emoji,
                style=discord.ButtonStyle.primary,
                custom_id=f"nerox:ticket:open:{category_key}",
            )

            async def callback(
                interaction: discord.Interaction, key: str = category_key
            ) -> None:
                await self.bot.open_ticket(interaction, key)

            button.callback = callback
            self.add_item(button)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[discord.ui.View],
    ) -> None:
        await report_interaction_error(interaction, error)


class TicketCategorySelect(discord.ui.Select):
    def __init__(self, bot: "NeroxBot") -> None:
        self.bot = bot
        options = [
            discord.SelectOption(
                label=category_name,
                value=category_key,
                emoji=emoji,
                description=f"Ticket für {category_name.lower()} erstellen",
            )
            for category_key, (category_name, emoji) in CATEGORIES.items()
        ]
        super().__init__(
            placeholder="Wähle hier dein Anliegen aus …",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="nerox:ticket:category",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        logger.info("Ticket-Kategorie ausgewählt (Interaktion %s)", interaction.id)
        if interaction.guild is None:
            await interaction.response.send_message(
                "Dieses Panel funktioniert nur auf dem Server.", ephemeral=True
            )
            return

        category_key = self.values[0]
        if category_key not in CATEGORIES:
            await interaction.response.send_message(
                "Diese Ticket-Kategorie ist ungültig. Bitte verwende das Panel erneut.",
                ephemeral=True,
            )
            return

        await self.bot.open_ticket(interaction, category_key)


class DeleteConfirmView(NeroxView):
    def __init__(self, bot: "NeroxBot", channel_id: int) -> None:
        super().__init__(bot, timeout=60)
        self.channel_id = channel_id

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[discord.ui.View],
    ) -> None:
        await report_interaction_error(interaction, error)

    @discord.ui.button(
        label="Ja, Ticket löschen",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
        custom_id="nerox:ticket:delete:confirm",
    )
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
            await interaction.response.send_message(
                "Nur das Nerox-SMP-Team darf Tickets löschen.", ephemeral=True
            )
            return
        if interaction.channel_id != self.channel_id or not isinstance(
            interaction.channel, discord.TextChannel
        ):
            await interaction.response.send_message(
                "Der Ticket-Kanal wurde nicht gefunden.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        ticket = store.get_ticket(self.channel_id)
        if ticket is None:
            await interaction.followup.send(
                "Dieses Ticket wurde nicht gefunden.", ephemeral=True
            )
            return
        if interaction.guild is None or interaction.guild.me is None:
            await interaction.followup.send(
                "Der Bot konnte seine Server-Berechtigungen nicht prüfen.",
                ephemeral=True,
            )
            return
        if not interaction.channel.permissions_for(
            interaction.guild.me
        ).manage_channels:
            await interaction.followup.send(
                "Dem Bot fehlt in diesem Ticket die Berechtigung "
                "„Kanäle verwalten“.",
                ephemeral=True,
            )
            return

        if not store.mark_deleted(self.channel_id):
            await interaction.followup.send(
                "Dieses Ticket wird bereits gelöscht oder wurde schon gelöscht.",
                ephemeral=True,
            )
            return
        try:
            await interaction.channel.delete(reason=f"Ticket von {interaction.user} gelöscht")
        except discord.HTTPException:
            store.restore_status(self.channel_id, str(ticket["status"]))
            logger.exception("Ticket %s konnte nicht gelöscht werden", self.channel_id)
            await interaction.followup.send(
                "Der Ticket-Kanal konnte nicht gelöscht werden. Bitte prüfe die Bot-Rechte.",
                ephemeral=True,
            )
            return
        await interaction.followup.send("Das Ticket wurde gelöscht.", ephemeral=True)

    @discord.ui.button(
        label="Abbrechen",
        emoji="↩️",
        style=discord.ButtonStyle.secondary,
        custom_id="nerox:ticket:delete:cancel",
    )
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content="Löschen abgebrochen.", view=None
        )


class TicketControls(NeroxView):
    def __init__(self, bot: "NeroxBot") -> None:
        super().__init__(bot, timeout=None)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[discord.ui.View],
    ) -> None:
        await report_interaction_error(interaction, error)

    async def ticket_for(
        self, interaction: discord.Interaction
    ) -> dict[str, int | str | None] | None:
        if interaction.channel_id is None:
            return None
        return store.get_ticket(interaction.channel_id)

    @discord.ui.button(
        label="Ticket schließen",
        emoji="🔒",
        style=discord.ButtonStyle.secondary,
        custom_id="nerox:ticket:close",
    )
    async def close(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
            await interaction.response.send_message(
                "Nur das Nerox-SMP-Team darf Tickets schließen.", ephemeral=True
            )
            return
        await interaction.response.defer(thinking=True)
        ticket = await self.ticket_for(interaction)
        if ticket is None or ticket["status"] != "open":
            await interaction.followup.send(
                "Dieses Ticket ist nicht offen.", ephemeral=True
            )
            return
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.followup.send(
                "Der Ticket-Kanal wurde nicht gefunden.", ephemeral=True
            )
            return

        if interaction.guild is None:
            await interaction.followup.send(
                "Dieser Button funktioniert nur auf dem Server.", ephemeral=True
            )
            return
        owner = interaction.guild.get_member(int(ticket["owner_id"]))
        try:
            if owner is not None:
                await interaction.channel.set_permissions(
                    owner,
                    view_channel=True,
                    send_messages=False,
                    read_message_history=True,
                    reason="Ticket geschlossen",
                )
            await interaction.channel.edit(
                name=f"geschlossen-{interaction.channel.name}"[:100],
                reason="Ticket geschlossen",
            )
        except discord.HTTPException:
            logger.exception("Ticket %s konnte nicht geschlossen werden", interaction.channel_id)
            await interaction.followup.send(
                "Das Ticket konnte wegen fehlender Bot-Rechte nicht geschlossen werden.",
                ephemeral=True,
            )
            return
        if not store.close_ticket(interaction.channel_id):
            await interaction.followup.send(
                "Das Ticket wurde bereits geschlossen.", ephemeral=True
            )
            return
        await interaction.followup.send(
            f"🔒 Ticket geschlossen von {interaction.user.mention}.",
            allowed_mentions=discord.AllowedMentions(users=False),
        )

    @discord.ui.button(
        label="Ticket löschen",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
        custom_id="nerox:ticket:delete",
    )
    async def delete(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
            await interaction.response.send_message(
                "Nur das Nerox-SMP-Team darf Tickets löschen.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if await self.ticket_for(interaction) is None:
            await interaction.followup.send(
                "Dieses Ticket wurde nicht gefunden.", ephemeral=True
            )
            return
        await interaction.followup.send(
            "Möchtest du diesen Ticket-Kanal wirklich dauerhaft löschen?",
            ephemeral=True,
            view=DeleteConfirmView(self.bot, interaction.channel_id),
        )

    @discord.ui.button(
        label="Ticket claimen",
        emoji="🙋",
        style=discord.ButtonStyle.success,
        custom_id="nerox:ticket:claim",
    )
    async def claim(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
            await interaction.response.send_message(
                "Nur das Nerox-SMP-Team darf Tickets claimen.", ephemeral=True
            )
            return
        await interaction.response.defer(thinking=True)
        if interaction.channel_id is None or not store.claim(
            interaction.channel_id, interaction.user.id
        ):
            await interaction.followup.send(
                "Das Ticket ist bereits geclaimt oder nicht mehr offen."
            )
            return
        await interaction.followup.send(
            f"🙋 {interaction.user.mention} hat das Ticket übernommen.",
            allowed_mentions=discord.AllowedMentions(users=False),
        )

    @discord.ui.button(
        label="Claim aufheben",
        emoji="↩️",
        style=discord.ButtonStyle.secondary,
        custom_id="nerox:ticket:unclaim",
    )
    async def unclaim(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
            await interaction.response.send_message(
                "Nur das Nerox-SMP-Team darf den Claim aufheben.", ephemeral=True
            )
            return
        await interaction.response.defer(thinking=True)
        if interaction.channel_id is None or not store.unclaim(interaction.channel_id):
            await interaction.followup.send(
                "Dieses Ticket ist aktuell nicht geclaimt."
            )
            return
        await interaction.followup.send(
            f"↩️ {interaction.user.mention} hat den Claim aufgehoben.",
            allowed_mentions=discord.AllowedMentions(users=False),
        )

    @discord.ui.button(
        label="Team rufen",
        emoji="🔔",
        style=discord.ButtonStyle.primary,
        custom_id="nerox:ticket:call-staff",
    )
    async def call_staff(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        ticket = await self.ticket_for(interaction)
        if (
            ticket is None
            or ticket["status"] != "open"
            or interaction.guild is None
            or interaction.user.id != int(ticket["owner_id"])
        ):
            await interaction.followup.send(
                "Nur der Ersteller darf das Team in einem offenen Ticket rufen.",
                ephemeral=True,
            )
            return

        now = int(time.time())
        created_at = int(ticket["created_at"])
        if now - created_at < STAFF_CALL_INTERVAL:
            remaining = STAFF_CALL_INTERVAL - (now - created_at)
            await interaction.followup.send(
                f"Das Team kann erst nach einer Stunde gerufen werden. "
                f"Bitte warte noch {remaining // 60} Minute(n).",
                ephemeral=True,
            )
            return

        previous = ticket["last_staff_call_at"]
        if previous is not None and now - int(previous) < STAFF_CALL_INTERVAL:
            remaining = STAFF_CALL_INTERVAL - (now - int(previous))
            await interaction.followup.send(
                f"Du kannst das Team nur einmal pro Stunde rufen. "
                f"Bitte warte noch {remaining // 60} Minute(n).",
                ephemeral=True,
            )
            return
        if interaction.channel is None or not store.try_staff_call(interaction.channel_id, now):
            await interaction.followup.send(
                "Das Team wurde gerade bereits gerufen. Bitte warte eine Stunde.",
                ephemeral=True,
            )
            return

        staff_role = interaction.guild.get_role(STAFF_ROLE_ID)
        if staff_role is None:
            store.restore_staff_call(interaction.channel_id, now, previous)
            await interaction.followup.send(
                "Die konfigurierte Team-Rolle wurde nicht gefunden. Bitte melde es einem Admin.",
                ephemeral=True,
            )
            return
        try:
            await interaction.channel.send(
                f"🔔 {staff_role.mention} wurde von {interaction.user.mention} gerufen.",
                allowed_mentions=discord.AllowedMentions(
                    roles=[staff_role], users=False, everyone=False
                ),
            )
        except discord.HTTPException:
            store.restore_staff_call(interaction.channel_id, now, previous)
            logger.exception("Team-Ping fehlgeschlagen in Ticket %s", interaction.channel_id)
            await interaction.followup.send(
                "Das Team konnte nicht benachrichtigt werden. Bitte versuche es erneut.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            "Das Nerox-SMP-Team wurde benachrichtigt.", ephemeral=True
        )


def application_review_embeds(
    application_id: int,
    answers: list[dict[str, int | float | str]],
    submitted_at: float,
) -> list[discord.Embed]:
    sections = [
        ("Allgemeines", 0, 5),
        ("Erfahrung", 5, 8),
        ("Situationen", 8, 12),
        ("Motivation", 12, 16),
        ("Abschluss", 16, 18),
    ]
    answer_by_number = {int(answer["question_number"]): answer for answer in answers}
    embeds: list[discord.Embed] = []
    elapsed_total = 0.0
    for section, start, end in sections:
        embed = discord.Embed(
            title=f"📋 Team-Bewerbung NeroxSMP · #{application_id}",
            description=(
                f"**Bereich: {section}**\n"
                f"Eingereicht: <t:{int(submitted_at)}:F>"
            )
            if not embeds
            else f"**Bereich: {section}**",
            color=discord.Color.blurple(),
        )
        for index in range(start, end):
            number = index + 1
            answer = answer_by_number.get(number)
            if answer is None:
                continue
            elapsed = float(answer["elapsed_seconds"])
            elapsed_total += elapsed
            text = str(answer["answer"]).strip()
            if len(text) > 700:
                text = text[:697] + "..."
            embed.add_field(
                name=f"{number}. {APPLICATION_QUESTIONS[index]}",
                value=f"{text}\n\n⏱️ Antwortzeit: {elapsed:.1f} Sekunden",
                inline=False,
            )
        embed.set_footer(text="Nerox SMP | Interne Bewerbungsübersicht")
        embeds.append(embed)

    embeds[-1].add_field(
        name="⏱️ Gesamtzeit",
        value=f"{elapsed_total:.1f} Sekunden",
        inline=False,
    )
    return embeds


class ApplicationPanelView(NeroxView):
    def __init__(self, bot: "NeroxBot") -> None:
        super().__init__(bot, timeout=None)

    @discord.ui.button(
        label="Bewerbung starten",
        emoji="📝",
        style=discord.ButtonStyle.success,
        custom_id="nerox:application:start",
    )
    async def start(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.bot.begin_application(interaction)


class ApplicationReadyView(NeroxView):
    def __init__(self, bot: "NeroxBot") -> None:
        super().__init__(bot, timeout=None)

    @discord.ui.button(
        label="Ja, ich bin bereit",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="nerox:application:ready",
    )
    async def ready(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.bot.start_application_answers(interaction)

    @discord.ui.button(
        label="Abbrechen",
        emoji="❌",
        style=discord.ButtonStyle.secondary,
        custom_id="nerox:application:cancel",
    )
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        application = store.get_active_application_for_user(interaction.user.id)
        if application is None or application["status"] != "ready":
            await interaction.response.send_message(
                "Es gibt keine Bewerbung, die abgebrochen werden kann.",
                ephemeral=True,
            )
            return
        store.cancel_application(int(application["id"]))
        self.bot.cancel_application_timeout(int(application["id"]))
        await interaction.response.edit_message(
            content="Bewerbung abgebrochen. Du kannst jederzeit neu starten.",
            embed=None,
            view=None,
        )


class ApplicationDecisionModal(discord.ui.Modal):
    def __init__(
        self,
        bot: "NeroxBot",
        application_id: int,
        decision: str,
    ) -> None:
        title = "Bewerbung annehmen" if decision == "accepted" else "Bewerbung ablehnen"
        super().__init__(title=title)
        self.bot = bot
        self.application_id = application_id
        self.decision = decision
        self.interview_final = False
        self.reason = discord.ui.TextInput(
            label="Begründung",
            placeholder="Gib dem Bewerber eine kurze, hilfreiche Begründung.",
            style=discord.TextStyle.paragraph,
            min_length=3,
            max_length=1000,
            required=True,
        )
        self.add_item(self.reason)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.bot.allow_interaction(interaction)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        authorized = (
            isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.administrator
            if self.interview_final
            else isinstance(interaction.user, discord.Member)
            and is_staff(interaction.user)
        )
        if not authorized:
            await interaction.followup.send(
                "Nur berechtigte Teammitglieder dürfen diese Bewerbung bearbeiten.",
                ephemeral=True,
            )
            return

        application = store.get_application(self.application_id)
        allowed_statuses = (
            {"submitted", "accepted"}
            if self.interview_final
            else {"submitted"}
        )
        if application is None or application["status"] not in allowed_statuses:
            await interaction.followup.send(
                "Diese Bewerbung wurde bereits bearbeitet oder nicht gefunden.",
                ephemeral=True,
            )
            return
        if self.interview_final:
            decided = store.finalize_application(
                self.application_id,
                self.decision,
                interaction.user.id,
                str(self.reason.value),
            )
        else:
            decided = store.decide_application(
                self.application_id,
                self.decision,
                interaction.user.id,
                str(self.reason.value),
            )
        if not decided:
            await interaction.followup.send(
                "Die Bewerbung wurde gerade bereits bearbeitet.",
                ephemeral=True,
            )
            return

        applicant = self.bot.get_user(int(application["applicant_id"]))
        if applicant is None:
            try:
                applicant = await self.bot.fetch_user(int(application["applicant_id"]))
            except discord.HTTPException:
                logger.exception(
                    "Bewerber %s konnte nicht geladen werden",
                    application["applicant_id"],
                )
                applicant = None

        decision_text = "angenommen" if self.decision == "accepted" else "abgelehnt"
        if applicant is not None:
            try:
                await applicant.send(
                    f"Deine NeroxSMP-Team-Bewerbung wurde **{decision_text}**.\n"
                    f"**Begründung:** {self.reason.value}"
                )
            except discord.Forbidden:
                logger.warning(
                    "DM an Bewerber %s nicht möglich; DMs sind geschlossen",
                    applicant.id,
                )

        review_channel_id = application["review_channel_id"]
        review_message_id = application["review_message_id"]
        if review_channel_id and review_message_id:
            channel = self.bot.get_channel(int(review_channel_id))
            if isinstance(channel, discord.TextChannel):
                try:
                    message = await channel.fetch_message(int(review_message_id))
                    await message.edit(view=None)
                except discord.HTTPException:
                    logger.exception(
                        "Bewerbungsnachricht %s konnte nicht aktualisiert werden",
                        review_message_id,
                    )

        if self.interview_final and application["interview_channel_id"]:
            interview_channel = self.bot.get_channel(
                int(application["interview_channel_id"])
            )
            interview_message_id = application["interview_message_id"]
            if (
                isinstance(interview_channel, discord.TextChannel)
                and interview_message_id
            ):
                try:
                    interview_message = await interview_channel.fetch_message(
                        int(interview_message_id)
                    )
                    await interview_message.edit(view=None)
                    await interview_channel.send(
                        f"✅ Finale Entscheidung: **{decision_text}**.\n"
                        f"**Begründung:** {self.reason.value}"
                    )
                except discord.HTTPException:
                    logger.exception(
                        "Finale Entscheidung konnte im Gesprächs-Ticket "
                        "für Bewerbung #%s nicht angezeigt werden",
                        self.application_id,
                    )

        await interaction.followup.send(
            f"Bewerbung #{self.application_id} wurde {decision_text}.",
            ephemeral=True,
        )


class ApplicationReviewView(NeroxView):
    def __init__(self, bot: "NeroxBot") -> None:
        super().__init__(bot, timeout=None)

    async def get_application(
        self, interaction: discord.Interaction
    ) -> dict[str, int | float | str | None] | None:
        if interaction.message is None:
            return None
        return store.get_application_by_review_message(interaction.message.id)

    @discord.ui.button(
        label="Annehmen",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="nerox:application:accept",
    )
    async def accept(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.open_decision(interaction, "accepted")

    @discord.ui.button(
        label="Ablehnen",
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id="nerox:application:reject",
    )
    async def reject(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.open_decision(interaction, "rejected")

    async def open_decision(
        self, interaction: discord.Interaction, decision: str
    ) -> None:
        if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
            await interaction.response.send_message(
                "Nur das Nerox-SMP-Team darf Bewerbungen bearbeiten.",
                ephemeral=True,
            )
            return
        application = await self.get_application(interaction)
        if application is None or application["status"] != "submitted":
            await interaction.response.send_message(
                "Diese Bewerbung wurde bereits bearbeitet oder nicht gefunden.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(
            ApplicationDecisionModal(self.bot, int(application["id"]), decision)
        )

    @discord.ui.button(
        label="Gesprächs-Ticket erstellen",
        emoji="🎙️",
        style=discord.ButtonStyle.primary,
        custom_id="nerox:application:interview",
        row=1,
    )
    async def interview(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if (
            not isinstance(interaction.user, discord.Member)
            or not is_staff(interaction.user)
        ):
            await interaction.response.send_message(
                "Nur das Nerox-SMP-Team darf ein Gesprächs-Ticket erstellen.",
                ephemeral=True,
            )
            return
        application = await self.get_application(interaction)
        if application is None or application["status"] not in {
            "submitted",
            "accepted",
        }:
            await interaction.response.send_message(
                "Für diese Bewerbung kann kein Gesprächs-Ticket erstellt werden.",
                ephemeral=True,
            )
            return
        await self.bot.create_interview_ticket(interaction, application)


class InterviewTicketView(NeroxView):
    def __init__(self, bot: "NeroxBot", application_id: int) -> None:
        super().__init__(bot, timeout=None)
        self.application_id = application_id

    @discord.ui.button(
        label="Annehmen",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="nerox:interview:accept",
    )
    async def accept(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.decide(interaction, "accepted")

    @discord.ui.button(
        label="Ablehnen",
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id="nerox:interview:reject",
    )
    async def reject(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.decide(interaction, "rejected")

    async def decide(self, interaction: discord.Interaction, decision: str) -> None:
        if (
            not isinstance(interaction.user, discord.Member)
            or not interaction.user.guild_permissions.administrator
        ):
            await interaction.response.send_message(
                "Nur Administratoren dürfen über diese Bewerbung entscheiden.",
                ephemeral=True,
            )
            return
        application_id = self.application_id
        if application_id == 0 and interaction.channel_id is not None:
            application = store.get_application_by_interview_channel(
                interaction.channel_id
            )
            if application is None:
                await interaction.response.send_message(
                    "Die Bewerbung zu diesem Gesprächs-Ticket wurde nicht gefunden.",
                    ephemeral=True,
                )
                return
            application_id = int(application["id"])
        await interaction.response.send_modal(
            self._final_decision_modal(application_id, decision)
        )

    def _final_decision_modal(
        self, application_id: int, decision: str
    ) -> ApplicationDecisionModal:
        modal = ApplicationDecisionModal(self.bot, application_id, decision)
        modal.interview_final = True
        return modal


class VerificationPanelView(NeroxView):
    def __init__(self, bot: "NeroxBot", website_url: str) -> None:
        super().__init__(bot, timeout=None)
        self.add_item(
            discord.ui.Button(
                label="🌐 Website öffnen",
                style=discord.ButtonStyle.link,
                url=f"{website_url}/",
                disabled=bot.maintenance_mode,
            )
        )


class NeroxBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        members_intent_enabled = os.getenv(
            "DISCORD_MEMBERS_INTENT", "true"
        ).strip().casefold() in {"1", "true", "yes", "on"}
        intents.members = members_intent_enabled
        super().__init__(intents=intents)
        self.members_intent_enabled = members_intent_enabled
        if not members_intent_enabled:
            logger.warning(
                "Server Members Intent ist deaktiviert; die Teamliste kann "
                "nur gecachte Mitglieder anzeigen."
            )
        self.tree = NeroxCommandTree(self)
        self.panel_view = TicketPanel(self)
        self.legacy_panel_view = LegacyTicketPanel(self)
        self.ticket_controls = TicketControls(self)
        self.application_panel_view = ApplicationPanelView(self)
        self.application_ready_view = ApplicationReadyView(self)
        self.application_review_view = ApplicationReviewView(self)
        self.interview_ticket_view = InterviewTicketView(self, 0)
        self._synced_guild_ids: set[int] = set()
        self._ticket_panel_ready = False
        self._application_panel_ready = False
        self._verification_panel_ready = False
        self._team_panel_ready = False
        self._applications_restored = False
        self._application_timeout_tasks: dict[int, asyncio.Task[None]] = {}
        self._discord_setup_task: asyncio.Task[None] | None = None
        self._team_panel_task: asyncio.Task[None] | None = None
        self._team_panel_update_lock = asyncio.Lock()
        self.maintenance_mode = False
        verification_database_path = Path(
            os.getenv(
                "VERIFICATION_DATABASE_PATH",
                str(DATABASE_PATH.with_name("verification.sqlite3")),
            )
        )
        self.verification = DiscordVerification(
            self,
            verification_database_path,
            legacy_database_path=DATABASE_PATH,
        )

    async def setup_hook(self) -> None:
        store.initialize()
        self.maintenance_mode = (
            store.get_state(MAINTENANCE_STATE_KEY) == "on"
        )
        if self.maintenance_mode:
            logger.warning("Wartungsmodus aus persistiertem Zustand aktiviert")
        self.add_view(self.panel_view)
        self.add_view(self.legacy_panel_view)
        self.add_view(self.ticket_controls)
        self.add_view(self.application_panel_view)
        self.add_view(self.application_ready_view)
        self.add_view(self.application_review_view)
        self.add_view(self.interview_ticket_view)
        await self.verification.start()

    async def close(self) -> None:
        if self._discord_setup_task is not None:
            self._discord_setup_task.cancel()
            try:
                await self._discord_setup_task
            except asyncio.CancelledError:
                pass
            self._discord_setup_task = None
        if self._team_panel_task is not None:
            self._team_panel_task.cancel()
            try:
                await self._team_panel_task
            except asyncio.CancelledError:
                pass
            self._team_panel_task = None
        try:
            await self.verification.close()
        finally:
            await super().close()

    async def allow_interaction(
        self,
        interaction: discord.Interaction,
        *,
        allow_owner: bool = True,
    ) -> bool:
        if (
            not self.maintenance_mode
            or (allow_owner and interaction.user.id == BOT_OWNER_ID)
        ):
            return True
        notice = (
            "🛠️ Der Bot befindet sich gerade wegen Wartungsarbeiten außer Betrieb. "
            "Bitte versuche es später erneut."
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(notice, ephemeral=True)
            else:
                await interaction.response.send_message(notice, ephemeral=True)
        except discord.HTTPException:
            logger.exception(
                "Wartungshinweis konnte für Interaktion %s nicht gesendet werden",
                interaction.id,
            )
        return False

    def cancel_application_timeout(self, application_id: int) -> None:
        task = self._application_timeout_tasks.pop(application_id, None)
        if task is not None and not task.done():
            task.cancel()

    def schedule_application_timeout(self, application_id: int) -> None:
        application = store.get_application(application_id)
        if application is None or application["status"] not in {"ready", "in_progress"}:
            self.cancel_application_timeout(application_id)
            return
        started_at = (
            float(application["created_at"])
            if application["status"] == "ready"
            else application["question_started_at"]
        )
        if started_at is None:
            logger.error(
                "Bewerbung #%s hat keinen Zeitstempel für den Inaktivitäts-Timeout",
                application_id,
            )
            return
        self.cancel_application_timeout(application_id)
        task = asyncio.create_task(
            self._expire_application_after_inactivity(
                application_id, float(started_at)
            ),
            name=f"application-timeout-{application_id}",
        )
        self._application_timeout_tasks[application_id] = task

    async def _expire_application_after_inactivity(
        self, application_id: int, started_at: float
    ) -> None:
        current_task = asyncio.current_task()
        try:
            remaining = (
                started_at + APPLICATION_INACTIVITY_TIMEOUT - time.time()
            )
            if remaining > 0:
                await asyncio.sleep(remaining)
            if not store.expire_inactive_application(application_id, time.time()):
                return
            logger.info(
                "Bewerbung #%s nach fünf Minuten Inaktivität abgebrochen",
                application_id,
            )
            application = store.get_application(application_id)
            if application is None:
                return
            applicant = self.get_user(int(application["applicant_id"]))
            if applicant is None:
                try:
                    applicant = await self.fetch_user(
                        int(application["applicant_id"])
                    )
                except discord.HTTPException:
                    logger.exception(
                        "Bewerber für abgelaufene Bewerbung #%s konnte nicht geladen werden",
                        application_id,
                    )
                    return
            try:
                await applicant.send(
                    "Deine NeroxSMP-Bewerbung wurde nach fünf Minuten ohne Antwort "
                    "abgebrochen. Du kannst jederzeit eine neue Bewerbung starten."
                )
            except discord.HTTPException:
                logger.exception(
                    "Abbruchnachricht für Bewerbung #%s konnte nicht gesendet werden",
                    application_id,
                )
        finally:
            if self._application_timeout_tasks.get(application_id) is current_task:
                self._application_timeout_tasks.pop(application_id, None)

    async def begin_application(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Bewerbungen können nur auf dem NeroxSMP-Server gestartet werden.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        existing = store.get_active_application(interaction.user.id, interaction.guild.id)
        if existing:
            await interaction.followup.send(
                "Du hast bereits eine offene Bewerbung. Schau bitte in deine DMs.",
                ephemeral=True,
            )
            return
        try:
            application_id = store.create_application(
                interaction.guild.id, interaction.user.id
            )
            await interaction.user.send(
                embed=discord.Embed(
                    title="📝 Team-Bewerbung NeroxSMP",
                    description=(
                        f"Hallo {interaction.user.mention}! Schön, dass du dich für "
                        "unser Team interessierst.\n\n"
                        "Ich stelle dir 18 Fragen nacheinander. Antworte jeweils direkt "
                        "auf diese DM. Deine Antwortzeiten werden für das Team "
                        "mitprotokolliert.\n\n"
                        "Wenn du bereit bist, starte unten. Du kannst vorher abbrechen."
                    ),
                    color=discord.Color.blurple(),
                ),
                view=self.application_ready_view,
            )
        except sqlite3.IntegrityError:
            logger.exception("Aktive Bewerbung für User %s existiert bereits", interaction.user.id)
            await interaction.followup.send(
                "Du hast bereits eine offene Bewerbung. Schau bitte in deine DMs.",
                ephemeral=True,
            )
            return
        except discord.Forbidden:
            store.cancel_application(application_id)
            await interaction.followup.send(
                "Ich kann dir keine DM senden. Aktiviere Direktnachrichten vom Server "
                "und starte die Bewerbung erneut.",
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            store.cancel_application(application_id)
            logger.exception("Bewerbungs-DM konnte nicht an User %s gesendet werden", interaction.user.id)
            await interaction.followup.send(
                "Die Bewerbungs-DM konnte nicht gesendet werden. Bitte versuche es erneut.",
                ephemeral=True,
            )
            return

        self.schedule_application_timeout(application_id)
        logger.info(
            "Bewerbung #%s für User %s gestartet",
            application_id,
            interaction.user.id,
        )
        await interaction.followup.send(
            "Ich habe dir die Bewerbungsfragen per DM geschickt.",
            ephemeral=True,
        )

    async def start_application_answers(
        self, interaction: discord.Interaction
    ) -> None:
        application = store.get_active_application_for_user(interaction.user.id)
        if application is None or application["status"] != "ready":
            await interaction.response.send_message(
                "Es gibt keine vorbereitete Bewerbung. Starte sie bitte über das Panel.",
                ephemeral=True,
            )
            return
        application_id = int(application["id"])
        if store.expire_inactive_application(application_id, time.time()):
            self.cancel_application_timeout(application_id)
            await interaction.response.send_message(
                "Diese Bewerbung wurde nach fünf Minuten ohne Aktivität abgebrochen. "
                "Starte bei Bedarf eine neue Bewerbung über das Panel.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(thinking=True)
        store.start_application(application_id)
        try:
            await interaction.user.send(
                f"**Frage 1/{len(APPLICATION_QUESTIONS)} – Allgemeines**\n"
                f"{APPLICATION_QUESTIONS[0]}"
            )
        except discord.HTTPException:
            logger.exception("Erste Bewerbungsfrage konnte nicht gesendet werden")
            store.cancel_application(application_id)
            self.cancel_application_timeout(application_id)
            await interaction.followup.send(
                "Die erste Frage konnte nicht gesendet werden. Bitte starte erneut "
                "und prüfe deine DM-Einstellungen."
            )
            return
        self.schedule_application_timeout(application_id)
        await interaction.followup.send("Los geht's! Beantworte die Frage per DM.")

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is not None:
            return
        application = store.get_active_application_for_user(message.author.id)
        if application is None:
            return
        if self.maintenance_mode and message.author.id != BOT_OWNER_ID:
            await message.reply(
                "🛠️ Bewerbungen sind wegen Wartungsarbeiten vorübergehend pausiert. "
                "Deine bisher gespeicherten Antworten bleiben erhalten.",
                mention_author=False,
            )
            return
        application_id = int(application["id"])
        if store.expire_inactive_application(application_id, time.time()):
            self.cancel_application_timeout(application_id)
            await message.channel.send(
                "Deine Bewerbung wurde nach fünf Minuten ohne Antwort abgebrochen. "
                "Du kannst über das Panel eine neue starten."
            )
            return
        if application["status"] == "ready":
            await message.channel.send(
                "Wenn du bereit bist, drücke zuerst **„Ja, ich bin bereit“** "
                "in meiner Bewerbungsnachricht."
            )
            return

        question_number = int(application["current_question"])
        if not 1 <= question_number <= len(APPLICATION_QUESTIONS):
            logger.error(
                "Ungültige Frage %s bei Bewerbung %s",
                question_number,
                application["id"],
            )
            return
        started_at = application["question_started_at"]
        elapsed = max(0.0, time.time() - float(started_at or time.time()))
        submitted = store.save_application_answer(
            int(application["id"]),
            question_number,
            message.content.strip() or "[Leere Antwort]",
            elapsed,
        )
        logger.info(
            "Antwort %s/%s bei Bewerbung #%s gespeichert (%.1f Sekunden)",
            question_number,
            len(APPLICATION_QUESTIONS),
            application["id"],
            elapsed,
        )
        if submitted:
            self.cancel_application_timeout(application_id)
            try:
                await self.publish_application(application_id)
            except (discord.HTTPException, RuntimeError, sqlite3.Error):
                logger.exception(
                    "Abgeschlossene Bewerbung #%s konnte nicht veröffentlicht werden",
                    application["id"],
                )
                await message.channel.send(
                    "Deine Antworten sind gespeichert, aber konnten gerade nicht im "
                    "Bewerbungs-Kanal zugestellt werden. Bitte informiere das Team, "
                    "damit es die Zustellung mit `/bewerbungen-senden` erneut versucht."
                )
                return
            await message.channel.send(
                "✅ Danke! Deine Bewerbung wurde vollständig gespeichert und ans "
                "NeroxSMP-Team weitergeleitet."
            )
            return

        self.schedule_application_timeout(application_id)
        next_question = question_number + 1
        section = (
            "Allgemeines" if next_question <= 5 else
            "Erfahrung" if next_question <= 8 else
            "Situationen" if next_question <= 12 else
            "Motivation" if next_question <= 16 else
            "Abschluss"
        )
        await message.channel.send(
            f"**Frage {next_question}/{len(APPLICATION_QUESTIONS)} – {section}**\n"
            f"{APPLICATION_QUESTIONS[next_question - 1]}"
        )

    async def publish_application(self, application_id: int) -> None:
        application = store.get_application(application_id)
        if application is None or application["status"] != "submitted":
            raise RuntimeError(f"Bewerbung #{application_id} ist nicht einreichbar.")
        channel = self.get_channel(APPLICATIONS_CHANNEL_ID)
        if channel is None:
            channel = await self.fetch_channel(APPLICATIONS_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("Der Bewerbungs-Kanal ist kein Textkanal.")
        if channel.guild.id != int(application["guild_id"]):
            raise RuntimeError(
                "Der konfigurierte Bewerbungs-Kanal liegt nicht auf dem Server, "
                f"auf dem Bewerbung #{application_id} gestartet wurde."
            )
        if channel.permissions_for(channel.guild.default_role).view_channel:
            raise RuntimeError(
                "Der Bewerbungs-Kanal ist für @everyone sichtbar. "
                "Bewerberdaten dürfen dort nicht veröffentlicht werden; "
                "beschränke den Kanal zuerst auf das Team."
            )
        bot_member = channel.guild.me
        if bot_member is None:
            raise RuntimeError("Die Bot-Mitgliedschaft im Bewerbungs-Server fehlt.")
        permissions = channel.permissions_for(bot_member)
        if not permissions.view_channel:
            raise RuntimeError("Der Bot kann den Bewerbungs-Kanal nicht sehen.")
        if not permissions.send_messages or not permissions.embed_links:
            raise RuntimeError(
                "Dem Bot fehlen im Bewerbungs-Kanal die Rechte "
                "'Nachrichten senden' oder 'Links einbetten'."
            )
        answers = store.list_application_answers(application_id)
        if len(answers) != len(APPLICATION_QUESTIONS):
            raise RuntimeError(
                f"Bewerbung #{application_id} hat {len(answers)} von "
                f"{len(APPLICATION_QUESTIONS)} gespeicherten Antworten."
            )
        embeds = application_review_embeds(
            application_id, answers, float(application["submitted_at"])
        )
        for segment, embed in enumerate(embeds):
            message_id = store.get_application_review_post(application_id, segment)
            if message_id:
                try:
                    message = await channel.fetch_message(message_id)
                except discord.NotFound:
                    message = await channel.send(
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    store.set_application_review_post(
                        application_id, segment, message.id
                    )
                else:
                    await message.edit(embed=embed)
            else:
                message = await channel.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                store.set_application_review_post(
                    application_id, segment, message.id
                )

        applicant = self.get_user(int(application["applicant_id"]))
        if applicant is None:
            try:
                applicant = await self.fetch_user(int(application["applicant_id"]))
            except discord.HTTPException:
                logger.exception("Bewerber für Bewerbung #%s nicht gefunden", application_id)
        summary = discord.Embed(
            title=f"📨 Neue Team-Bewerbung #{application_id}",
            description=(
                f"Bewerber: {applicant.mention if applicant else application['applicant_id']}\n"
                "Antworten und Antwortzeiten stehen in den Nachrichten darüber."
            ),
            color=discord.Color.gold(),
            timestamp=discord.utils.utcnow(),
        )
        review_message_id = application["review_message_id"]
        if review_message_id and application["review_channel_id"] == channel.id:
            try:
                review_message = await channel.fetch_message(int(review_message_id))
            except discord.NotFound:
                review_message = await channel.send(
                    embed=summary,
                    view=self.application_review_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                store.set_application_review_message(
                    application_id, channel.id, review_message.id
                )
            else:
                await review_message.edit(embed=summary, view=self.application_review_view)
        else:
            review_message = await channel.send(
                embed=summary,
                view=self.application_review_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            store.set_application_review_message(
                application_id, channel.id, review_message.id
            )
        logger.info(
            "Bewerbung #%s in Kanal %s zur Prüfung veröffentlicht",
            application_id,
            channel.id,
        )

    async def ensure_application_panel(
        self, target_channel: discord.TextChannel | None = None
    ) -> discord.TextChannel:
        channel = target_channel
        if channel is None:
            channel = self.get_channel(APPLICATION_PANEL_CHANNEL_ID)
        if channel is None:
            channel = await self.fetch_channel(APPLICATION_PANEL_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError(
                "Der ausgewählte Bewerbungs-Panel-Kanal ist kein Textkanal."
            )
        embed = discord.Embed(
            title="📝 Team-Bewerbung NeroxSMP",
            description=(
                "Du möchtest Teil des NeroxSMP-Teams werden?\n\n"
                "Drücke **Bewerbung starten**. Der Bot stellt dir anschließend "
                "18 Fragen direkt per DM.\n\n"
                "📩 Aktiviere Direktnachrichten vom Server, bevor du startest."
            ),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Nerox SMP | Ehrliche und vollständige Antworten erwünscht")
        state_key = (
            "application_panel_message_id"
            if channel.id == APPLICATION_PANEL_CHANNEL_ID
            else f"application_panel_message_id:{channel.id}"
        )
        message_id = store.get_state(state_key)
        message: discord.Message | None = None
        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
            except discord.NotFound:
                message = None
            except discord.HTTPException:
                logger.exception(
                    "Gespeichertes Bewerbungs-Panel %s in Kanal %s konnte nicht "
                    "geladen werden; ein neues Panel wird gesendet",
                    message_id,
                    channel.id,
                )
        if message is None:
            message = await channel.send(
                embed=embed, view=self.application_panel_view
            )
            store.set_state(state_key, str(message.id))
        else:
            await message.edit(embed=embed, view=self.application_panel_view)
        self.add_view(self.application_panel_view, message_id=message.id)
        if self.user:
            try:
                async for old_message in channel.history(limit=100):
                    if (
                        old_message.id != message.id
                        and old_message.author.id == self.user.id
                        and any(
                            old_embed.title == "📝 Team-Bewerbung NeroxSMP"
                            for old_embed in old_message.embeds
                        )
                    ):
                        await old_message.delete()
            except discord.HTTPException:
                logger.exception(
                    "Alte Bewerbungs-Panels in Kanal %s konnten nicht bereinigt werden",
                    channel.id,
                )
        return channel

    async def restore_applications(self) -> None:
        for application in store.list_submitted_without_review():
            try:
                await self.publish_application(int(application["id"]))
            except (discord.HTTPException, RuntimeError, sqlite3.Error):
                logger.exception(
                    "Bewerbung #%s konnte nach Neustart nicht veröffentlicht werden",
                    application["id"],
                )

        for application in store.list_resumable_applications():
            application_id = int(application["id"])
            self.schedule_application_timeout(application_id)
            applicant = self.get_user(int(application["applicant_id"]))
            if applicant is None:
                try:
                    applicant = await self.fetch_user(int(application["applicant_id"]))
                except discord.HTTPException:
                    logger.exception(
                        "Bewerber für Bewerbung #%s konnte nicht geladen werden",
                        application["id"],
                    )
                    continue
            current_application = store.get_application(application_id)
            if (
                current_application is None
                or current_application["status"] not in {"ready", "in_progress"}
            ):
                continue
            try:
                if current_application["status"] == "ready":
                    await applicant.send(
                        "Deine Bewerbung ist noch nicht gestartet. Wenn du bereit bist, "
                        "drücke unten auf **Ja, ich bin bereit**.",
                        view=self.application_ready_view,
                    )
                else:
                    question_number = int(current_application["current_question"])
                    if 1 <= question_number <= len(APPLICATION_QUESTIONS):
                        await applicant.send(
                            "Deine Bewerbung wird fortgesetzt. Bitte beantworte diese "
                            "Frage per DM:\n"
                            f"**Frage {question_number}/{len(APPLICATION_QUESTIONS)}**\n"
                            f"{APPLICATION_QUESTIONS[question_number - 1]}"
                        )
            except discord.HTTPException:
                logger.exception(
                    "Bewerbungsfortsetzung konnte nicht an User %s gesendet werden",
                    applicant.id,
                )

    async def create_interview_ticket(
        self,
        interaction: discord.Interaction,
        application: dict[str, int | float | str | None],
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Das Gesprächs-Ticket kann nur im Server erstellt werden.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        application_id = int(application["id"])
        existing_id = application["interview_channel_id"]
        if existing_id:
            await interaction.followup.send(
                f"Für diese Bewerbung gibt es bereits ein Gesprächs-Ticket: <#{existing_id}>",
                ephemeral=True,
            )
            return
        category = interaction.guild.get_channel(TICKET_CATEGORY_ID)
        applicant = interaction.guild.get_member(int(application["applicant_id"]))
        if applicant is None:
            try:
                applicant = await interaction.guild.fetch_member(
                    int(application["applicant_id"])
                )
            except discord.HTTPException:
                logger.exception("Bewerber für Gesprächs-Ticket nicht gefunden")
                await interaction.followup.send(
                    "Der Bewerber ist nicht mehr auf dem Server.", ephemeral=True
                )
                return
        if not isinstance(category, discord.CategoryChannel):
            await interaction.followup.send(
                "Die konfigurierte Ticket-Kategorie wurde nicht gefunden.",
                ephemeral=True,
            )
            return
        overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
            interaction.guild.default_role: discord.PermissionOverwrite(
                view_channel=False
            ),
            applicant: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
            ),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
            ),
        }
        bot_member = interaction.guild.me
        if bot_member:
            overwrites[bot_member] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True,
            )
        channel: discord.TextChannel | None = None
        try:
            channel = await interaction.guild.create_text_channel(
                name=f"gespraech-bewerbung-{application_id}",
                category=category,
                overwrites=overwrites,
                reason=f"Gespräch zu Bewerbung #{application_id}",
            )
            interview_message = await channel.send(
                content=applicant.mention,
                embed=discord.Embed(
                    title=f"🎙️ Bewerbungsgespräch #{application_id}",
                    description=(
                        f"Bewerber: {applicant.mention}\n"
                        f"Erstellt von: {interaction.user.mention}\n\n"
                        "Hier kann das Gespräch mit dem Bewerber stattfinden. "
                        "Die finale Entscheidung ist nur für Administratoren."
                    ),
                    color=discord.Color.blurple(),
                ),
                view=self.interview_ticket_view,
                allowed_mentions=discord.AllowedMentions(users=[applicant]),
            )
            store.set_interview_channel(application_id, channel.id)
            store.set_interview_message(application_id, interview_message.id)
        except (discord.HTTPException, sqlite3.Error):
            if channel is not None:
                try:
                    await channel.delete(
                        reason="Gesprächs-Ticket konnte nicht initialisiert werden"
                    )
                except discord.HTTPException:
                    logger.exception(
                        "Unvollständiges Gesprächs-Ticket %s konnte nicht entfernt werden",
                        channel.id,
                    )
            logger.exception(
                "Gesprächs-Ticket für Bewerbung #%s konnte nicht erstellt werden",
                application_id,
            )
            await interaction.followup.send(
                "Das Gesprächs-Ticket konnte nicht erstellt werden. Prüfe die Bot-Rechte.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"Gesprächs-Ticket erstellt: {channel.mention}", ephemeral=True
        )

    async def open_ticket(
        self, interaction: discord.Interaction, category_key: str
    ) -> None:
        if not await self.allow_interaction(interaction, allow_owner=False):
            return
        if (
            interaction.guild is None
            or not isinstance(interaction.user, discord.Member)
            or category_key not in CATEGORIES
        ):
            await interaction.response.send_message(
                "Dieses Ticket kann auf diesem Server nicht erstellt werden.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        owner = interaction.user
        guild = interaction.guild
        try:
            existing_channel_id = store.active_ticket_for(owner.id, guild.id)
            if existing_channel_id:
                await interaction.followup.send(
                    f"Du hast bereits ein offenes Ticket: <#{existing_channel_id}>",
                    ephemeral=True,
                )
                return

            if not await self.allow_interaction(interaction, allow_owner=False):
                return

            channel = await self.create_ticket_channel(
                guild,
                owner,
                category_key,
                "Bitte beschreibe dein konkretes Anliegen direkt in diesem Kanal.",
            )
        except (discord.HTTPException, RuntimeError, sqlite3.Error):
            logger.exception(
                "Ticket der Kategorie %s konnte für User %s nicht erstellt werden",
                category_key,
                owner.id,
            )
            await interaction.followup.send(
                "Der Ticket-Kanal konnte nicht erstellt werden. "
                "Bitte prüfe die Bot-Rechte oder wende dich direkt ans Team.",
                ephemeral=True,
            )
            return

        logger.info(
            "Ticket-Kanal %s für User %s und Interaktion %s erstellt",
            channel.id,
            owner.id,
            interaction.id,
        )
        await interaction.followup.send(
            f"Dein {CATEGORIES[category_key][0]}-Ticket wurde erstellt: {channel.mention}",
            ephemeral=True,
        )

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type in (
            discord.InteractionType.application_command,
            discord.InteractionType.component,
            discord.InteractionType.modal_submit,
        ):
            custom_id = (interaction.data or {}).get("custom_id", "-")
            logger.info(
                "Interaktion empfangen: type=%s custom_id=%s interaction_id=%s",
                interaction.type.name,
                custom_id,
                interaction.id,
            )
            if (
                self.maintenance_mode
                and interaction.user.id != BOT_OWNER_ID
                and interaction.type
                in (
                    discord.InteractionType.component,
                    discord.InteractionType.modal_submit,
                )
            ):
                if not interaction.response.is_done():
                    try:
                        await interaction.response.send_message(
                            "🛠️ Der Bot befindet sich gerade wegen Wartungsarbeiten "
                            "außer Betrieb. Bitte versuche es später erneut.",
                            ephemeral=True,
                        )
                    except discord.HTTPException:
                        logger.exception(
                            "Wartungshinweis konnte für Interaktion %s nicht "
                            "gesendet werden",
                            interaction.id,
                        )
                return
            if interaction.type is discord.InteractionType.component:
                asyncio.create_task(
                    self._route_component_interaction(interaction),
                    name=f"component-router-{interaction.id}",
                )

    async def _route_component_interaction(
        self, interaction: discord.Interaction
    ) -> None:
        await asyncio.sleep(INTERACTION_ROUTER_DELAY)
        if interaction.response.is_done():
            return

        data = interaction.data or {}
        custom_id = data.get("custom_id", "")
        category_key: str | None = None
        if custom_id == "nerox:ticket:category":
            values = data.get("values", [])
            if values:
                category_key = values[0]
        elif custom_id.startswith("nerox:ticket:open:"):
            category_key = custom_id.removeprefix("nerox:ticket:open:")

        if custom_id == "nerox:application:start":
            callback = self.begin_application
            callback_args = (interaction,)
        elif custom_id == "nerox:application:ready":
            callback = self.start_application_answers
            callback_args = (interaction,)
        elif custom_id in {
            "nerox:application:cancel",
            "nerox:application:accept",
            "nerox:application:reject",
            "nerox:application:interview",
        }:
            view = (
                self.application_ready_view
                if custom_id == "nerox:application:cancel"
                else self.application_review_view
            )
            item = next(
                (child for child in view.children if child.custom_id == custom_id),
                None,
            )
            if item is None:
                await report_interaction_error(
                    interaction,
                    RuntimeError(f"Unbekannter Bewerbungs-Button: {custom_id}"),
                )
                return
            callback = item.callback
            callback_args = (interaction,)
        elif custom_id in {
            "nerox:interview:accept",
            "nerox:interview:reject",
        }:
            if interaction.channel_id is None:
                await report_interaction_error(
                    interaction, RuntimeError("Gesprächs-Ticket-Kanal fehlt")
                )
                return
            application = store.get_application_by_interview_channel(
                interaction.channel_id
            )
            if application is None:
                await report_interaction_error(
                    interaction,
                    RuntimeError("Bewerbung zu diesem Gesprächs-Ticket nicht gefunden"),
                )
                return
            view = InterviewTicketView(self, int(application["id"]))
            item = next(
                (child for child in view.children if child.custom_id == custom_id),
                None,
            )
            if item is None:
                await report_interaction_error(
                    interaction,
                    RuntimeError(f"Unbekannter Interview-Button: {custom_id}"),
                )
                return
            callback = item.callback
            callback_args = (interaction,)
        elif category_key in CATEGORIES:
            logger.warning(
                "Panel-View hat Interaktion %s nicht beantwortet; "
                "route Ticket-Erstellung für Kategorie %s",
                interaction.id,
                category_key,
            )
            callback = self.open_ticket
            callback_args = (interaction, category_key)
        elif custom_id in {
            "nerox:ticket:close",
            "nerox:ticket:delete",
            "nerox:ticket:claim",
            "nerox:ticket:unclaim",
            "nerox:ticket:call-staff",
        }:
            item = next(
                (
                    child
                    for child in self.ticket_controls.children
                    if child.custom_id == custom_id
                ),
                None,
            )
            if item is None:
                logger.error("Kein Ticket-Button für custom_id=%s registriert", custom_id)
                await report_interaction_error(
                    interaction, RuntimeError(f"Unbekannter Ticket-Button: {custom_id}")
                )
                return
            logger.warning(
                "Ticket-View hat Interaktion %s nicht beantwortet; route Button %s",
                interaction.id,
                custom_id,
            )
            callback = item.callback
            callback_args = (interaction,)
        elif custom_id in {
            "nerox:ticket:delete:confirm",
            "nerox:ticket:delete:cancel",
        }:
            if interaction.channel_id is None:
                logger.error("Ticket-Kontext für Button %s fehlt", custom_id)
                await report_interaction_error(
                    interaction, RuntimeError("Ticket-Kontext für Löschbutton fehlt")
                )
                return
            view = DeleteConfirmView(self, interaction.channel_id)
            item = next(
                (child for child in view.children if child.custom_id == custom_id),
                None,
            )
            if item is None:
                logger.error("Kein Lösch-Button für custom_id=%s registriert", custom_id)
                await report_interaction_error(
                    interaction, RuntimeError(f"Unbekannter Löschbutton: {custom_id}")
                )
                return
            logger.warning(
                "Bestätigungs-View hat Interaktion %s nicht beantwortet; route %s",
                interaction.id,
                custom_id,
            )
            callback = item.callback
            callback_args = (interaction,)
        else:
            return

        try:
            await callback(*callback_args)
        except Exception as error:
            logger.exception(
                "Komponenten-Callback %s für Interaktion %s ist fehlgeschlagen",
                custom_id,
                interaction.id,
            )
            await report_interaction_error(interaction, error)

    async def create_ticket_channel(
        self,
        guild: discord.Guild,
        owner: discord.Member,
        category_key: str,
        issue: str,
    ) -> discord.TextChannel:
        category = guild.get_channel(TICKET_CATEGORY_ID)
        staff_role = guild.get_role(STAFF_ROLE_ID)
        bot_member = guild.me
        if not isinstance(category, discord.CategoryChannel):
            raise RuntimeError("Die konfigurierte Ticket-Kategorie wurde nicht gefunden.")
        if staff_role is None:
            raise RuntimeError("Die konfigurierte Team-Rolle wurde nicht gefunden.")
        if bot_member is None:
            raise RuntimeError("Der Bot konnte sich selbst auf dem Server nicht finden.")

        overwrites: dict[
            discord.Role | discord.Member, discord.PermissionOverwrite
        ] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            owner: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
                embed_links=True,
            ),
            staff_role: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_messages=True,
            ),
            bot_member: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True,
                embed_links=True,
            ),
        }
        safe_name = re.sub(r"[^a-z0-9-]+", "-", owner.name.lower()).strip("-")
        channel = await guild.create_text_channel(
            name=f"ticket-{category_key}-{safe_name}"[:100],
            category=category,
            overwrites=overwrites,
            reason=f"Ticket für {owner} ({CATEGORIES[category_key][0]})",
        )

        created_at = int(time.time())
        try:
            await channel.send(
                content=(
                    f"{staff_role.mention} Neues **{CATEGORIES[category_key][0]}**-Ticket "
                    f"von {owner.mention}."
                ),
                embed=ticket_embed(category_key, issue, created_at, owner),
                view=self.ticket_controls,
                allowed_mentions=discord.AllowedMentions(
                    roles=[staff_role], users=False, everyone=False
                ),
            )
            store.create_ticket(
                channel.id, guild.id, owner.id, category_key, created_at
            )
        except (discord.HTTPException, sqlite3.Error):
            try:
                await channel.delete(reason="Ticket konnte nicht initialisiert werden")
            except discord.HTTPException:
                logger.exception("Leerer Ticket-Kanal %s konnte nicht entfernt werden", channel.id)
            raise
        return channel

    async def ensure_verification_panel(self) -> discord.TextChannel:
        channel = self.get_channel(VERIFICATION_PANEL_CHANNEL_ID)
        if channel is None:
            channel = await self.fetch_channel(VERIFICATION_PANEL_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("Der konfigurierte Verify-Kanal ist kein Textkanal.")

        website_url = self.verification.public_url
        panel_embed = discord.Embed(
            title="✅ Nerox SMP – Verifizierung",
            description=(
                "Verifiziere dein Discord-Konto über unsere sichere Website, "
                "um dem Nerox-SMP-Server beizutreten und deine Verify-Rolle zu erhalten.\n\n"
                "🔒 Die Anmeldung und Zustimmung laufen direkt über Discord. "
                "Wir fragen niemals nach deinem Passwort."
            ),
            color=discord.Color.green(),
            url=website_url,
        )
        panel_embed.add_field(
            name="So geht's",
            value=(
                "1. Öffne die Website über den Button.\n"
                "2. Melde dich bei Discord an und stimme den angezeigten "
                "Berechtigungen zu.\n"
                "3. Kehre danach zum Server zurück."
            ),
            inline=False,
        )
        panel_embed.set_footer(text="Nerox SMP | Sichere Discord-OAuth2-Verifizierung")
        view = VerificationPanelView(self, website_url)

        previous_messages: dict[int, discord.Message] = {}
        message: discord.Message | None = None
        message_id = self.verification.get_panel_message_id()
        if message_id:
            try:
                stored_message = await channel.fetch_message(int(message_id))
            except discord.NotFound:
                stored_message = None
            else:
                if self.user and stored_message.author.id == self.user.id:
                    message = stored_message
                    previous_messages[stored_message.id] = stored_message

        if self.user:
            async for old_message in channel.history(limit=None):
                if self._is_verification_panel_message(old_message):
                    previous_messages[old_message.id] = old_message
                    if message is None:
                        message = old_message

        if message is None:
            message = await channel.send(embed=panel_embed, view=view)
        else:
            await message.edit(embed=panel_embed, view=view)
        self.verification.set_panel_message_id(message.id)
        for old_message in previous_messages.values():
            if old_message.id == message.id:
                continue
            try:
                await old_message.delete()
            except discord.HTTPException:
                logger.exception(
                    "Altes Verify-Panel %s konnte nicht gelöscht werden. "
                    "Der Bot benötigt im Verify-Kanal die Berechtigung "
                    "'Nachrichten verwalten'.",
                    old_message.id,
                )
        logger.info(
            "Verify-Panel in Kanal %s mit Website-Link %s bereit",
            channel.id,
            website_url,
        )
        return channel

    def _is_verification_panel_message(self, message: discord.Message) -> bool:
        if self.user is None or message.author.id != self.user.id:
            return False

        for embed in message.embeds:
            text = " ".join(
                (
                    embed.title or "",
                    embed.description or "",
                    embed.footer.text or "",
                    *(field.name + " " + field.value for field in embed.fields),
                )
            ).casefold()
            if (
                "nerox" in text
                and ("verifiz" in text or "verify" in text)
            ):
                return True

        return any(
            getattr(component, "url", None)
            and component.url.startswith(self.verification.public_url)
            for row in message.components
            for component in row.children
        )

    async def ensure_panel(self, *, recreate: bool = False) -> discord.TextChannel:
        channel = self.get_channel(PANEL_CHANNEL_ID)
        if channel is None:
            channel = await self.fetch_channel(PANEL_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("Der konfigurierte Panel-Kanal ist kein Textkanal.")

        panel_embed = discord.Embed(
            title="🎟️ Nerox SMP – Ticket-System",
            description=(
                "Wähle unten den passenden Bereich aus. Dein privater Ticket-Kanal "
                "wird sofort erstellt. Beschreibe dein Anliegen anschließend direkt dort.\n\n"
                "🔒 Sichtbar sind nur du und das Nerox-SMP-Team."
            ),
            color=discord.Color.blurple(),
        )
        panel_embed.add_field(
            name="Verfügbare Bereiche",
            value=(
                "🎫 Support · ⚖️ Entbannung · ❓ Hilfe\n"
                "🚨 Spieler melden · 🐛 Bug melden"
            ),
            inline=False,
        )
        panel_embed.set_footer(text="Nerox SMP | Bitte erstelle nur Tickets für echte Anliegen.")

        message_id = store.get_state("panel_message_id")
        message: discord.Message | None = None
        previous_messages: dict[int, discord.Message] = {}
        if recreate:
            if message_id:
                try:
                    old_message = await channel.fetch_message(int(message_id))
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    logger.exception(
                        "Gespeichertes Ticket-Panel %s konnte nicht geladen werden",
                        message_id,
                    )
                else:
                    if self.user and old_message.author.id == self.user.id:
                        previous_messages[old_message.id] = old_message
            if self.user:
                try:
                    async for old_message in channel.history(limit=100):
                        if (
                            old_message.author.id == self.user.id
                            and any(
                                embed.title == "🎟️ Nerox SMP – Ticket-System"
                                for embed in old_message.embeds
                            )
                        ):
                            previous_messages[old_message.id] = old_message
                except discord.HTTPException:
                    logger.exception(
                        "Alte Ticket-Panels konnten nicht durchsucht werden; "
                        "das neue Panel wird trotzdem erstellt"
                    )
            message_id = None
        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
            except discord.NotFound:
                message = None
        if message is None:
            message = await channel.send(embed=panel_embed, view=self.panel_view)
            store.set_state("panel_message_id", str(message.id))
        else:
            await message.edit(embed=panel_embed, view=self.panel_view)
        self.add_view(self.panel_view, message_id=message.id)
        for old_message in previous_messages.values():
            if old_message.id == message.id:
                continue
            try:
                await old_message.delete()
            except discord.HTTPException:
                logger.exception(
                    "Altes Ticket-Panel %s konnte nicht gelöscht werden. "
                    "Der Bot benötigt im Panel-Kanal die Berechtigung "
                    "'Nachrichten verwalten'.",
                    old_message.id,
                )
        logger.info(
            "Ticket-Dropdown für Panel-Nachricht %s registriert",
            message.id,
        )
        return channel

    def build_team_panel_embed(self, guild: discord.Guild) -> discord.Embed:
        maintenance_note = (
            "\n\n🛠️ **Wartungsarbeiten sind aktuell aktiviert.**"
            if self.maintenance_mode
            else ""
        )
        member_cache_note = (
            ""
            if self.members_intent_enabled
            else "\n\n⚠️ **Unvollständige Mitgliederliste:** Für alle Mitglieder "
            "aktiviere den Server Members Intent im Discord Developer Portal und "
            "setze `DISCORD_MEMBERS_INTENT=true`."
        )
        embed = discord.Embed(
            title="👥 Nerox SMP – Teamliste",
            description=(
                "Aktuelle Mitglieder nach Team-Rolle. Diese Liste wird automatisch "
                f"jede Minute aktualisiert.{maintenance_note}{member_cache_note}"
            ),
            color=discord.Color.from_rgb(32, 32, 32),
            timestamp=discord.utils.utcnow(),
        )
        remaining_characters = 5600 - len(embed.description or "")
        per_role_limit = max(
            64,
            (remaining_characters - 128 * len(TEAM_ROLE_IDS))
            // len(TEAM_ROLE_IDS),
        )

        for role_id in TEAM_ROLE_IDS:
            role = guild.get_role(role_id)
            if role is None:
                embed.add_field(
                    name=f"Rolle nicht gefunden · {role_id}",
                    value="Bitte Rollen-ID und Server prüfen.",
                    inline=False,
                )
                continue

            members = sorted(
                role.members,
                key=lambda member: (member.display_name.casefold(), member.id),
            )
            member_lines = [member.mention for member in members]
            member_text = "\n".join(member_lines) if member_lines else "Keine Mitglieder"
            if len(member_text) > per_role_limit:
                visible_text = member_text[: per_role_limit - 32].rsplit("\n", 1)[0]
                hidden_count = len(member_lines) - visible_text.count("\n") - 1
                member_text = f"{visible_text}\n… und {hidden_count} weitere"

            embed.add_field(
                name=f"{role.name} · {len(members)}",
                value=member_text,
                inline=False,
            )

        embed.set_footer(
            text="Nerox SMP | Live-Teamliste · Aktualisierung jede Minute"
        )
        return embed

    @staticmethod
    def _is_team_panel_message(message: discord.Message) -> bool:
        return any(
            embed.title == "👥 Nerox SMP – Teamliste"
            and embed.footer.text
            == "Nerox SMP | Live-Teamliste · Aktualisierung jede Minute"
            for embed in message.embeds
        )

    async def ensure_team_panel(self, *, recreate: bool = False) -> discord.TextChannel:
        async with self._team_panel_update_lock:
            channel = self.get_channel(TEAM_PANEL_CHANNEL_ID)
            if channel is None:
                channel = await self.fetch_channel(TEAM_PANEL_CHANNEL_ID)
            if not isinstance(channel, discord.TextChannel):
                raise RuntimeError("Der konfigurierte Teamlisten-Kanal ist kein Textkanal.")

            guild = channel.guild
            if self.members_intent_enabled and not guild.chunked:
                await guild.chunk(cache=True)

            embed = self.build_team_panel_embed(guild)
            previous_messages: dict[int, discord.Message] = {}
            message: discord.Message | None = None
            message_id = store.get_state(TEAM_PANEL_STATE_KEY)
            if message_id:
                try:
                    old_message = await channel.fetch_message(int(message_id))
                except discord.NotFound:
                    pass
                else:
                    if self.user and old_message.author.id == self.user.id:
                        previous_messages[old_message.id] = old_message
                        if not recreate:
                            message = old_message

            if recreate and self.user:
                async for old_message in channel.history(limit=100):
                    if (
                        old_message.author.id == self.user.id
                        and self._is_team_panel_message(old_message)
                    ):
                        previous_messages[old_message.id] = old_message

            if message is None:
                message = await channel.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await message.edit(embed=embed)
            store.set_state(TEAM_PANEL_STATE_KEY, str(message.id))

            for old_message in previous_messages.values():
                if old_message.id == message.id:
                    continue
                try:
                    await old_message.delete()
                except discord.HTTPException:
                    logger.exception(
                        "Altes Teamlisten-Panel %s konnte nicht gelöscht werden. "
                        "Der Bot benötigt im Teamlisten-Kanal die Berechtigung "
                        "'Nachrichten verwalten'.",
                        old_message.id,
                    )

            logger.info(
                "Teamliste in Kanal %s aktualisiert (Panel-Nachricht %s, Wartungsmodus=%s)",
                channel.id,
                message.id,
                self.maintenance_mode,
            )
            return channel

    async def _update_team_panel_periodically(self) -> None:
        while not self.is_closed():
            await asyncio.sleep(TEAM_PANEL_UPDATE_INTERVAL)
            try:
                await self.ensure_team_panel()
            except (
                discord.HTTPException,
                RuntimeError,
                sqlite3.Error,
                ValueError,
                asyncio.TimeoutError,
            ):
                logger.exception(
                    "Teamliste konnte nicht aktualisiert werden; nächster Versuch in "
                    "%s Sekunden",
                    TEAM_PANEL_UPDATE_INTERVAL,
                )

    async def _sync_commands_for_guilds(self, *, force: bool = False) -> bool:
        commands = self.tree.get_commands()
        if not commands:
            logger.error("Keine Slash-Befehle registriert; Discord-Sync übersprungen")
            return False
        if not self.guilds:
            logger.error(
                "Der Bot ist mit keinem Discord-Server verbunden; "
                "Slash-Befehle konnten nicht synchronisiert werden"
            )
            return False

        all_synced = True
        for guild in self.guilds:
            if not force and guild.id in self._synced_guild_ids:
                continue
            guild_ref = discord.Object(id=guild.id)
            self.tree.copy_global_to(guild=guild_ref)
            try:
                synced_commands = await self.tree.sync(guild=guild_ref)
            except (
                discord.HTTPException,
                app_commands.CommandSyncFailure,
                aiohttp.ClientError,
                asyncio.TimeoutError,
            ):
                logger.exception(
                    "Slash-Befehle für Server %s (%s) konnten nicht synchronisiert "
                    "werden. Prüfe den applications.commands Invite-Scope und "
                    "die Discord-Berechtigungen.",
                    guild.name,
                    guild.id,
                )
                all_synced = False
            else:
                expected_names = {command.name for command in commands}
                synced_names = {command.name for command in synced_commands}
                missing_names = expected_names - synced_names
                logger.info(
                    "Slash-Befehle für Server %s (%s) synchronisiert (%s): %s",
                    guild.name,
                    guild.id,
                    len(synced_commands),
                    ", ".join(command.name for command in synced_commands),
                )
                if missing_names:
                    logger.error(
                        "Slash-Sync für Server %s (%s) lieferte nicht alle Befehle; "
                        "fehlend: %s. Neuer Versuch folgt.",
                        guild.name,
                        guild.id,
                        ", ".join(sorted(missing_names)),
                    )
                    all_synced = False
                else:
                    self._synced_guild_ids.add(guild.id)
        return all_synced

    async def _initialize_discord_features(self) -> None:
        while not self.is_closed():
            pending = not await self._sync_commands_for_guilds(force=True)

            if not self._ticket_panel_ready:
                try:
                    await self.ensure_panel(recreate=True)
                except (discord.HTTPException, RuntimeError, sqlite3.Error, ValueError):
                    logger.exception(
                        "Ticket-Panel in Kanal %s fehlgeschlagen. Prüfe, ob Kanal-ID "
                        "und Server stimmen und der Bot 'Kanal ansehen', "
                        "'Nachrichten senden' sowie 'Links einbetten' hat.",
                        PANEL_CHANNEL_ID,
                    )
                    pending = True
                else:
                    self._ticket_panel_ready = True
            if not self._application_panel_ready:
                try:
                    await self.ensure_application_panel()
                except (discord.HTTPException, RuntimeError, sqlite3.Error, ValueError):
                    logger.exception(
                        "Bewerbungs-Panel in Kanal %s fehlgeschlagen. Prüfe Kanal-ID, "
                        "Server und Bot-Rechte.",
                        APPLICATION_PANEL_CHANNEL_ID,
                    )
                    pending = True
                else:
                    self._application_panel_ready = True
            if not self._verification_panel_ready:
                try:
                    await self.ensure_verification_panel()
                except (discord.HTTPException, RuntimeError, sqlite3.Error, ValueError):
                    logger.exception(
                        "Verify-Panel in Kanal %s fehlgeschlagen. Prüfe Kanal-ID, "
                        "Server und Bot-Rechte.",
                        VERIFICATION_PANEL_CHANNEL_ID,
                    )
                    pending = True
                else:
                    self._verification_panel_ready = True
            if not self._team_panel_ready:
                try:
                    await self.ensure_team_panel(recreate=True)
                except (
                    discord.HTTPException,
                    RuntimeError,
                    sqlite3.Error,
                    ValueError,
                    asyncio.TimeoutError,
                ):
                    logger.exception(
                        "Teamlisten-Panel in Kanal %s fehlgeschlagen. Prüfe "
                        "Kanal, Bot-Rechte und den aktivierten Server Members Intent.",
                        TEAM_PANEL_CHANNEL_ID,
                    )
                    pending = True
                else:
                    self._team_panel_ready = True
            if (
                self._team_panel_ready
                and (
                    self._team_panel_task is None
                    or self._team_panel_task.done()
                )
            ):
                self._team_panel_task = asyncio.create_task(
                    self._update_team_panel_periodically(),
                    name="team-panel-updater",
                )
            if not self._applications_restored:
                try:
                    await self.restore_applications()
                except (discord.HTTPException, RuntimeError, sqlite3.Error, ValueError):
                    logger.exception("Bewerbungen konnten nicht wiederhergestellt werden")
                    pending = True
                else:
                    self._applications_restored = True

            if not pending:
                logger.info(
                    "Discord-Setup vollständig: %s Server, Ticket-, Bewerbungs- "
                    "und Verify-Panel bereit.",
                    len(self.guilds),
                )
                return

            logger.warning(
                "Discord-Setup unvollständig; erneuter Versuch in %s Sekunden.",
                COMMAND_SYNC_RETRY_INTERVAL,
            )
            await asyncio.sleep(COMMAND_SYNC_RETRY_INTERVAL)

    async def on_ready(self) -> None:
        logger.info(
            "Angemeldet als %s (ID %s)",
            self.user,
            self.user.id if self.user else "unbekannt",
        )
        self._synced_guild_ids.clear()
        if self._discord_setup_task is None or self._discord_setup_task.done():
            self._discord_setup_task = asyncio.create_task(
                self._initialize_discord_features(),
                name="nerox-discord-setup",
            )


bot = NeroxBot()


def _backup_database(source_path: Path, destination_path: Path) -> None:
    source = sqlite3.connect(source_path, timeout=10)
    try:
        destination = sqlite3.connect(destination_path, timeout=10)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()


def _data_database_paths() -> dict[str, Path]:
    paths = {
        "tickets.sqlite3": DATABASE_PATH,
        "verification.sqlite3": bot.verification.database_path,
    }
    if len({path.resolve() for path in paths.values()}) != len(paths):
        raise ValueError("Die Ticket- und Verify-Datenbank müssen getrennte Dateien sein.")
    return paths


def _create_data_backup() -> io.BytesIO:
    database_paths = _data_database_paths()
    with tempfile.TemporaryDirectory() as temporary_directory:
        temporary_path = Path(temporary_directory)
        snapshots: dict[str, Path] = {}
        for filename, source_path in database_paths.items():
            if not source_path.is_file():
                raise FileNotFoundError(f"Datenbank nicht gefunden: {source_path}")
            snapshot_path = temporary_path / filename
            _backup_database(source_path, snapshot_path)
            snapshots[filename] = snapshot_path

        backup = io.BytesIO()
        with zipfile.ZipFile(
            backup, mode="w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            for filename, snapshot_path in snapshots.items():
                archive.write(snapshot_path, arcname=filename)
            archive.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "format_version": 1,
                        "created_at": datetime.now().astimezone().isoformat(),
                    },
                    ensure_ascii=True,
                ),
            )
        backup.seek(0)
        return backup


def _validate_backup_database(path: Path, required_tables: set[str]) -> None:
    connection = sqlite3.connect(path, timeout=10)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or integrity[0] != "ok":
            raise ValueError(f"Die Datenbank {path.name} ist beschädigt.")
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not required_tables.issubset(tables):
            raise ValueError(f"Die Datenbank {path.name} ist unvollständig.")
    finally:
        connection.close()


def _restore_data_backup(backup_data: bytes) -> None:
    database_paths = _data_database_paths()
    maximum_uncompressed_size = 200 * 1024 * 1024
    expected_names = {
        "tickets.sqlite3",
        "verification.sqlite3",
        "manifest.json",
    }
    with zipfile.ZipFile(io.BytesIO(backup_data)) as archive:
        names = archive.namelist()
        if len(names) != len(expected_names) or set(names) != expected_names:
            raise ValueError("Das Backup enthält nicht die erwarteten Dateien.")
        archive_entries = archive.infolist()
        if any(
            item.flag_bits & 1
            or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            for item in archive_entries
        ):
            raise ValueError("Das Backup verwendet ein ungültiges ZIP-Format.")
        if sum(item.file_size for item in archive_entries) > maximum_uncompressed_size:
            raise ValueError("Das Backup ist zu groß.")
        try:
            manifest = json.loads(archive.read("manifest.json"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("Die Backup-Beschreibung ist ungültig.") from error
        if not isinstance(manifest, dict) or manifest.get("format_version") != 1:
            raise ValueError("Dieses Backup-Format wird nicht unterstützt.")

        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            snapshots: dict[str, Path] = {}
            for filename, required_tables in (
                (
                    "tickets.sqlite3",
                    {
                        "app_state",
                        "tickets",
                        "applications",
                        "application_answers",
                        "application_review_posts",
                    },
                ),
                (
                    "verification.sqlite3",
                    {"verified_oauth_users", "verification_state"},
                ),
            ):
                snapshot_path = temporary_path / filename
                snapshot_path.write_bytes(archive.read(filename))
                _validate_backup_database(snapshot_path, required_tables)
                snapshots[filename] = snapshot_path

            for filename, destination_path in database_paths.items():
                destination_path.parent.mkdir(parents=True, exist_ok=True)
                _backup_database(snapshots[filename], destination_path)


@bot.tree.command(
    name="ticket-panel",
    description="Erstellt oder aktualisiert das Nerox-SMP-Ticket-Panel.",
)
async def ticket_panel(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
        await interaction.response.send_message(
            "Nur das Nerox-SMP-Team darf das Ticket-Panel verwalten.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        channel = await bot.ensure_panel()
    except (discord.HTTPException, RuntimeError, sqlite3.Error):
        logger.exception("Ticket-Panel konnte nicht aktualisiert werden")
        await interaction.followup.send(
            "Das Ticket-Panel konnte nicht aktualisiert werden. Bitte prüfe die Bot-Rechte.",
            ephemeral=True,
        )
        return
    await interaction.followup.send(
        f"Das Ticket-Panel ist aktuell in {channel.mention}.", ephemeral=True
    )


@bot.tree.command(
    name="teamlist-panel",
    description="Erstellt das Teamlisten-Panel neu und startet die Aktualisierung.",
)
async def teamlist_panel(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
        await interaction.response.send_message(
            "Nur das Nerox-SMP-Team darf das Teamlisten-Panel verwalten.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        channel = await bot.ensure_team_panel(recreate=True)
    except (
        discord.HTTPException,
        RuntimeError,
        sqlite3.Error,
        ValueError,
        asyncio.TimeoutError,
    ) as error:
        logger.exception("Teamlisten-Panel konnte nicht neu erstellt werden")
        await interaction.followup.send(
            "❌ Das Teamlisten-Panel konnte nicht erstellt werden. "
            f"Prüfe Kanal-ID, Bot-Rechte und Server Members Intent. Fehler: {error}",
            ephemeral=True,
        )
        return

    bot._team_panel_ready = True
    if bot._team_panel_task is None or bot._team_panel_task.done():
        bot._team_panel_task = asyncio.create_task(
            bot._update_team_panel_periodically(),
            name="team-panel-updater",
        )
    await interaction.followup.send(
        f"✅ Teamlisten-Panel wurde in {channel.mention} neu gesendet. "
        "Die alte Nachricht wurde entfernt; Updates erfolgen danach minütlich.",
        ephemeral=True,
    )


@bot.tree.command(
    name="bewerbungs-panel",
    description="Erstellt oder aktualisiert das Bewerbungs-Panel im Bewerbungs-Kanal.",
)
async def application_panel(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
        await interaction.response.send_message(
            "Nur das Nerox-SMP-Team darf das Bewerbungs-Panel verwalten.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        channel = await bot.ensure_application_panel()
    except (discord.HTTPException, RuntimeError, sqlite3.Error):
        logger.exception(
            "Bewerbungs-Panel konnte in Kanal %s nicht eingerichtet werden",
            APPLICATION_PANEL_CHANNEL_ID,
        )
        await interaction.followup.send(
            "Das Bewerbungs-Panel konnte nicht erstellt werden. "
            "Prüfe, ob der Bot den Kanal sehen und Nachrichten mit Embeds senden darf.",
            ephemeral=True,
        )
        return
    await interaction.followup.send(
        f"Das Bewerbungs-Panel ist jetzt in {channel.mention}.", ephemeral=True
    )


@bot.tree.command(
    name="verify-panel",
    description="Erstellt oder aktualisiert das Verify-Panel im Verify-Kanal.",
)
@app_commands.default_permissions(administrator=True)
async def verify_panel(interaction: discord.Interaction) -> None:
    if (
        interaction.guild is None
        or not isinstance(interaction.user, discord.Member)
        or not interaction.user.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "Diesen Befehl dürfen nur Server-Administratoren verwenden.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        channel = await bot.ensure_verification_panel()
    except (discord.HTTPException, RuntimeError, sqlite3.Error, ValueError):
        logger.exception(
            "Verify-Panel konnte in Kanal %s nicht eingerichtet werden",
            VERIFICATION_PANEL_CHANNEL_ID,
        )
        await interaction.followup.send(
            "Das Verify-Panel konnte nicht erstellt werden. "
            "Prüfe Kanal-ID und Bot-Rechte.",
            ephemeral=True,
        )
        return

    bot._verification_panel_ready = True
    await interaction.followup.send(
        f"Das Verify-Panel ist jetzt in {channel.mention}.",
        ephemeral=True,
    )


@bot.tree.command(
    name="bewerbungen-senden",
    description="Stellt gespeicherte, noch nicht zugestellte Bewerbungen erneut zu.",
)
async def retry_applications(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
        await interaction.response.send_message(
            "Nur das Nerox-SMP-Team darf ausstehende Bewerbungen zustellen.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    pending = store.list_submitted_without_review()
    if not pending:
        await interaction.followup.send(
            "Es gibt keine gespeicherten Bewerbungen, die noch zugestellt werden müssen.",
            ephemeral=True,
        )
        return

    delivered: list[int] = []
    failed: list[tuple[int, str]] = []
    for application in pending:
        application_id = int(application["id"])
        try:
            await bot.publish_application(application_id)
        except (discord.HTTPException, RuntimeError, sqlite3.Error) as error:
            logger.exception(
                "Manuelle Zustellung von Bewerbung #%s fehlgeschlagen",
                application_id,
            )
            failed.append((application_id, str(error)[:300]))
        else:
            delivered.append(application_id)

    result = (
        f"✅ Zugestellt: {len(delivered)}"
        + (f" (#{', #'.join(map(str, delivered))})" if delivered else "")
        + f"\n❌ Fehlgeschlagen: {len(failed)}"
        + (
            "\n"
            + "\n".join(
                f"• Bewerbung #{application_id}: {reason or 'Unbekannter Fehler'}"
                for application_id, reason in failed
            )
            if failed
            else ""
        )
    )
    await interaction.followup.send(result, ephemeral=True)


@bot.tree.command(
    name="panels-aktualisieren",
    description="Aktualisiert Ticket-, Bewerbungs-, Verify- und Teamlisten-Panel.",
)
@app_commands.default_permissions(administrator=True)
async def refresh_panels(interaction: discord.Interaction) -> None:
    if (
        interaction.guild is None
        or not isinstance(interaction.user, discord.Member)
        or not interaction.user.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "Diesen Befehl dürfen nur Server-Administratoren verwenden.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    tasks = (
        ("Ticket", PANEL_CHANNEL_ID, bot.ensure_panel),
        ("Bewerbung", APPLICATION_PANEL_CHANNEL_ID, bot.ensure_application_panel),
        ("Verify", VERIFICATION_PANEL_CHANNEL_ID, bot.ensure_verification_panel),
        ("Teamliste", TEAM_PANEL_CHANNEL_ID, bot.ensure_team_panel),
    )
    results: list[str] = []
    for label, channel_id, setup_panel in tasks:
        try:
            channel = await setup_panel()
        except (
            discord.HTTPException,
            RuntimeError,
            sqlite3.Error,
            ValueError,
            asyncio.TimeoutError,
        ) as error:
            logger.exception(
                "%s-Panel konnte durch /panels-aktualisieren nicht aktualisiert "
                "werden (Kanal %s)",
                label,
                channel_id,
            )
            results.append(f"❌ {label} (Kanal `{channel_id}`): {error}")
        else:
            results.append(f"✅ {label}: {channel.mention}")
            if label == "Ticket":
                bot._ticket_panel_ready = True
            elif label == "Bewerbung":
                bot._application_panel_ready = True
            elif label == "Verify":
                bot._verification_panel_ready = True
            else:
                bot._team_panel_ready = True
                if bot._team_panel_task is None or bot._team_panel_task.done():
                    bot._team_panel_task = asyncio.create_task(
                        bot._update_team_panel_periodically(),
                        name="team-panel-updater",
                    )

    await interaction.followup.send("\n".join(results), ephemeral=True)


@bot.tree.command(
    name="clear",
    description="Löscht bis zu 1000 Nachrichten der letzten 14 Tage aus diesem Kanal.",
)
@app_commands.default_permissions(administrator=True)
async def clear_messages(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, CLEAR_MAX_MESSAGES],
) -> None:
    if (
        interaction.guild is None
        or not isinstance(interaction.user, discord.Member)
        or not interaction.user.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "Diesen Befehl dürfen nur Server-Administratoren verwenden.",
            ephemeral=True,
        )
        return
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message(
            "Verwende `/clear` in einem normalen Textkanal.",
            ephemeral=True,
        )
        return

    bot_member = interaction.guild.me
    if bot_member is None or not interaction.channel.permissions_for(
        bot_member
    ).manage_messages:
        await interaction.response.send_message(
            "Dem Bot fehlt in diesem Kanal die Berechtigung „Nachrichten verwalten“.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    logger.info(
        "Administrator %s startete /clear für bis zu %s Nachrichten in Kanal %s",
        interaction.user.id,
        amount,
        interaction.channel.id,
    )
    try:
        deleted = await delete_recent_messages(interaction.channel, amount)
    except discord.Forbidden:
        logger.exception("Keine Berechtigung zum Löschen in Kanal %s", interaction.channel.id)
        await interaction.followup.send(
            "Der Bot darf Nachrichten in diesem Kanal nicht löschen.",
            ephemeral=True,
        )
        return
    except discord.HTTPException:
        logger.exception(
            "Fehler beim Löschen von Nachrichten in Kanal %s",
            interaction.channel.id,
        )
        await interaction.followup.send(
            "Discord hat das Löschen abgelehnt. Bitte prüfe die Bot-Rechte "
            "und versuche es später erneut.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        f"🧹 {deleted} Nachricht(en) gelöscht. "
        "Es werden nur Nachrichten der letzten 14 Tage berücksichtigt.",
        ephemeral=True,
    )


@bot.tree.command(
    name="pull",
    description="Holt ein zuvor verifiziertes Mitglied zurück auf den Server.",
)
@app_commands.describe(user_id="Discord-ID des zuvor verifizierten Mitglieds")
async def pull_member(
    interaction: discord.Interaction,
    user_id: str,
) -> None:
    user_id = user_id.strip()
    if not (user_id.isascii() and user_id.isdigit() and 17 <= len(user_id) <= 20):
        await interaction.response.send_message(
            "Bitte gib eine gültige Discord-ID ein (nur Zahlen).",
            ephemeral=True,
        )
        return
    user_id = int(user_id)
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message(
            "Du darfst diesen Befehl nicht verwenden.",
            ephemeral=True,
        )
        return
    if interaction.guild is None:
        await interaction.response.send_message(
            "Verwende `/pull` direkt auf dem Nerox-SMP-Server.",
            ephemeral=True,
        )
        return
    if interaction.guild.id != bot.verification.guild_id:
        await interaction.response.send_message(
            "Dieser Befehl ist für diesen Server nicht konfiguriert.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        result = await bot.verification.pull_member(interaction.guild.id, user_id)
    except (VerificationError, aiohttp.ClientError, sqlite3.Error) as error:
        logger.exception(
            "Benutzer %s konnte per /pull nicht hinzugefügt werden",
            user_id,
        )
        result = f"Zurückholen fehlgeschlagen: {error}"
        await interaction.followup.send(result[:1900], ephemeral=True)
        return
    await interaction.followup.send(
        f"✅ <@{user_id}>: {result}",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(
    name="data-save",
    description="Erstellt ein privates Backup aller Bot-Datenbanken.",
)
async def data_save(interaction: discord.Interaction) -> None:
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message(
            "Du darfst diesen Befehl nicht verwenden.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        backup = await asyncio.to_thread(_create_data_backup)
    except (OSError, sqlite3.Error, ValueError):
        logger.exception("Datenbank-Backup konnte nicht erstellt werden")
        await interaction.followup.send(
            "❌ Das Backup konnte nicht erstellt werden. Prüfe die Railway-Logs.",
            ephemeral=True,
        )
        return

    filename = f"nerox-data-backup-{datetime.now():%Y%m%d-%H%M%S}.zip"
    try:
        await interaction.followup.send(
            "✅ Dein privates Backup enthält Tickets, Bewerbungen und Verify-/"
            "`/pull`-Daten. Lade die Datei herunter und bewahre sie sicher auf.",
            file=discord.File(backup, filename=filename),
            ephemeral=True,
        )
    except discord.HTTPException:
        logger.exception("Discord konnte das Datenbank-Backup nicht hochladen")
        await interaction.followup.send(
            "❌ Discord konnte die Backup-Datei nicht senden. Sie könnte zu groß "
            "sein; prüfe die Dateigröße und die Railway-Logs.",
            ephemeral=True,
        )


@bot.tree.command(
    name="data-restore",
    description="Stellt Bot-Daten aus einem /data-save-Backup wieder her.",
)
@app_commands.describe(backup="Die ZIP-Datei, die /data-save erstellt hat")
async def data_restore(
    interaction: discord.Interaction,
    backup: discord.Attachment,
) -> None:
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message(
            "Du darfst diesen Befehl nicht verwenden.",
            ephemeral=True,
        )
        return
    if backup.size > 200 * 1024 * 1024:
        await interaction.response.send_message(
            "Das Backup ist zu groß. Erlaubt sind höchstens 200 MB.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        backup_data = await backup.read()
        await asyncio.to_thread(_restore_data_backup, backup_data)
    except (
        discord.HTTPException,
        OSError,
        sqlite3.Error,
        ValueError,
        zipfile.BadZipFile,
        RuntimeError,
        EOFError,
        zlib.error,
    ):
        logger.exception("Datenbank-Backup konnte nicht wiederhergestellt werden")
        await interaction.followup.send(
            "❌ Das Backup konnte nicht wiederhergestellt werden. Die Datei muss "
            "unverändert von `/data-save` stammen. Prüfe die Railway-Logs.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        "✅ Tickets, Bewerbungen und Verify-/`/pull`-Daten wurden aus dem Backup "
        "wiederhergestellt. Für `/pull` muss in Railway derselbe "
        "`DISCORD_OAUTH_ENCRYPTION_KEY` wie beim Erstellen des Backups gesetzt sein.",
        ephemeral=True,
    )


@bot.tree.command(
    name="befehle-sync",
    description="Erzwingt eine erneute Synchronisierung der Server-Befehle.",
)
async def resync_commands(interaction: discord.Interaction) -> None:
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message(
            "Du darfst diesen Befehl nicht verwenden.",
            ephemeral=True,
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    bot._synced_guild_ids.clear()
    success = await bot._sync_commands_for_guilds(force=True)
    if success:
        await interaction.followup.send(
            "✅ Slash-Befehle wurden für alle verbundenen Server erneut "
            "synchronisiert. Starte Discord auf dem Handy einmal neu.",
            ephemeral=True,
        )
        return

    if bot._discord_setup_task is None or bot._discord_setup_task.done():
        bot._discord_setup_task = asyncio.create_task(
            bot._initialize_discord_features(),
            name="nerox-discord-setup",
        )
    await interaction.followup.send(
        "❌ Der Slash-Sync ist fehlgeschlagen. Der Bot versucht es automatisch "
        "alle 30 Sekunden erneut. Prüfe die Railway-Logs auf "
        "`Slash-Befehle ... konnten nicht synchronisiert werden`.",
        ephemeral=True,
    )


maintenance_group = app_commands.Group(
    name="wartungsarbeit",
    description="Schaltet Wartungsarbeiten für Bot-Befehle und Panels ein oder aus.",
)


@maintenance_group.command(name="on", description="Aktiviert den Wartungsmodus.")
async def maintenance_on(interaction: discord.Interaction) -> None:
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message(
            "Nur der Bot-Besitzer darf den Wartungsmodus ändern.",
            ephemeral=True,
        )
        return
    bot.maintenance_mode = True
    store.set_state(MAINTENANCE_STATE_KEY, "on")
    logger.warning("Wartungsmodus von Besitzer %s aktiviert", interaction.user.id)
    try:
        await bot.ensure_verification_panel()
    except (discord.HTTPException, RuntimeError, sqlite3.Error, ValueError):
        logger.exception("Verify-Panel konnte für Wartungsarbeiten nicht deaktiviert werden")
        await interaction.response.send_message(
            "🛠️ Wartungsmodus ist aktiv und Bot-Aktionen sind gesperrt. "
            "Das Verify-Panel konnte nicht aktualisiert werden; prüfe die Bot-Rechte "
            "im Verify-Kanal.",
            ephemeral=True,
        )
        return
    try:
        await bot.ensure_team_panel()
    except (discord.HTTPException, RuntimeError, sqlite3.Error, ValueError):
        logger.exception("Teamliste konnte nicht auf Wartungsmodus aktualisiert werden")
        team_panel_notice = " Die Teamliste aktualisiert ihren Wartungshinweis beim nächsten Versuch."
    else:
        team_panel_notice = " Die Teamliste zeigt den Wartungsstatus."
    await interaction.response.send_message(
        "🛠️ Wartungsmodus ist **aktiv**. Befehle und Panel-Aktionen sind für "
        "alle außer dir gesperrt. Der Website-Button im Verify-Panel ist deaktiviert."
        + team_panel_notice,
        ephemeral=True,
    )


@maintenance_group.command(name="off", description="Deaktiviert den Wartungsmodus.")
async def maintenance_off(interaction: discord.Interaction) -> None:
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message(
            "Nur der Bot-Besitzer darf den Wartungsmodus ändern.",
            ephemeral=True,
        )
        return
    bot.maintenance_mode = False
    store.set_state(MAINTENANCE_STATE_KEY, "off")
    logger.info("Wartungsmodus von Besitzer %s deaktiviert", interaction.user.id)
    try:
        await bot.ensure_verification_panel()
    except (discord.HTTPException, RuntimeError, sqlite3.Error, ValueError):
        logger.exception("Verify-Panel konnte nach der Wartung nicht aktiviert werden")
        await interaction.response.send_message(
            "✅ Wartungsmodus ist aus. Bot-Aktionen sind wieder verfügbar; "
            "das Verify-Panel konnte jedoch nicht aktualisiert werden. "
            "Prüfe die Bot-Rechte im Verify-Kanal.",
            ephemeral=True,
        )
        return
    try:
        await bot.ensure_team_panel()
    except (discord.HTTPException, RuntimeError, sqlite3.Error, ValueError):
        logger.exception("Teamliste konnte nicht nach Wartungsmodus aktualisiert werden")
        team_panel_notice = " Die Teamliste aktualisiert ihren Wartungshinweis beim nächsten Versuch."
    else:
        team_panel_notice = " Die Teamliste zeigt den aktuellen Status."
    await interaction.response.send_message(
        "✅ Wartungsmodus ist **aus**. Befehle, Panel-Aktionen und Verify-Website "
        "sind wieder verfügbar." + team_panel_notice,
        ephemeral=True,
    )


bot.tree.add_command(maintenance_group)


def main() -> None:
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError(
            "DISCORD_TOKEN fehlt. Lokal: in .env neben bot.py eintragen. "
            "Beim Hosting: DISCORD_TOKEN als Umgebungsvariable in den "
            "Service-Einstellungen setzen; .env wird nicht zu GitHub hochgeladen."
        )
    bot.run(token)


if __name__ == "__main__":
    main()
