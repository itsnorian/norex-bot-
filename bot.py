import asyncio
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

import discord
from discord import app_commands
from dotenv import load_dotenv

PANEL_CHANNEL_ID = 1575942894982922560
TICKET_CATEGORY_ID = 1580254770948743339
STAFF_ROLE_ID = 1580250287354937515
DATABASE_PATH = Path(__file__).with_name("tickets.sqlite3")
BASE_DIR = Path(__file__).resolve().parent
STAFF_CALL_INTERVAL = 60 * 60
INTERACTION_ROUTER_DELAY = 0.25
CLEAR_MAX_MESSAGES = 1000
CLEAR_BATCH_SIZE = 100
CLEAR_BATCH_INTERVAL = 20
DISCORD_BULK_DELETE_MAX_AGE = timedelta(days=14)
CLEAR_LOCK = asyncio.Lock()
CLEAR_LAST_BATCH_AT: float | None = None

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


class TicketStore:
    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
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

    def mark_deleted(self, channel_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE tickets SET status = 'deleted' WHERE channel_id = ?",
                (channel_id,),
            )

    def restore_status(self, channel_id: int, status: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE tickets SET status = ? WHERE channel_id = ?",
                (status, channel_id),
            )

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
                await batch[0].delete(reason="Administrator used /clear")
            else:
                await channel.delete_messages(batch, reason="Administrator used /clear")
            deleted += len(batch)
            CLEAR_LAST_BATCH_AT = time.monotonic()
    return deleted


def is_staff(member: discord.Member) -> bool:
    return any(role.id == STAFF_ROLE_ID for role in member.roles)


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


class TicketPanel(discord.ui.View):
    def __init__(self, bot: "NeroxBot") -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.add_item(TicketCategorySelect(bot))

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[discord.ui.View],
    ) -> None:
        await report_interaction_error(interaction, error)


class LegacyTicketPanel(discord.ui.View):
    def __init__(self, bot: "NeroxBot") -> None:
        super().__init__(timeout=None)
        self.bot = bot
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


class DeleteConfirmView(discord.ui.View):
    def __init__(self, bot: "NeroxBot", channel_id: int) -> None:
        super().__init__(timeout=60)
        self.bot = bot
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

        store.mark_deleted(self.channel_id)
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


class TicketControls(discord.ui.View):
    def __init__(self, bot: "NeroxBot") -> None:
        super().__init__(timeout=None)
        self.bot = bot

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


class NeroxBot(discord.Client):
    def __init__(self) -> None:
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.panel_view = TicketPanel(self)
        self.legacy_panel_view = LegacyTicketPanel(self)
        self.ticket_controls = TicketControls(self)
        self._synced_guild_id: int | None = None

    async def setup_hook(self) -> None:
        store.initialize()
        self.add_view(self.panel_view)
        self.add_view(self.legacy_panel_view)
        self.add_view(self.ticket_controls)

    async def open_ticket(
        self, interaction: discord.Interaction, category_key: str
    ) -> None:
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
            if interaction.type is discord.InteractionType.component:
                asyncio.create_task(
                    self._route_ticket_component(interaction),
                    name=f"ticket-component-router-{interaction.id}",
                )

    async def _route_ticket_component(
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

        if category_key in CATEGORIES:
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
                "Ticket-Callback %s für Interaktion %s ist fehlgeschlagen",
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

    async def ensure_panel(self) -> discord.TextChannel:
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
        logger.info(
            "Ticket-Dropdown für Panel-Nachricht %s registriert",
            message.id,
        )
        return channel

    async def on_ready(self) -> None:
        logger.info("Angemeldet als %s (ID %s)", self.user, self.user.id if self.user else "unbekannt")
        try:
            panel_channel = await self.ensure_panel()
        except (discord.HTTPException, RuntimeError, sqlite3.Error):
            logger.exception("Ticket-Panel konnte nicht eingerichtet werden")
            return

        if self._synced_guild_id != panel_channel.guild.id:
            guild_ref = discord.Object(id=panel_channel.guild.id)
            self.tree.copy_global_to(guild=guild_ref)
            try:
                await self.tree.sync(guild=guild_ref)
            except discord.HTTPException:
                logger.exception("Slash-Befehle konnten nicht synchronisiert werden")
            else:
                self._synced_guild_id = panel_channel.guild.id


bot = NeroxBot()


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
        logger.exception("Fehler beim Löschen von Nachrichten in Kanal %s", interaction.channel.id)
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
