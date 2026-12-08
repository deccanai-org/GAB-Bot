"""Clock commands on Discord: /clockin, /resume, /clockout and /break (Work OS integration only).

    /clockin /resume /clockout   a private embed with a link button; the link is one-use and lasts
                                 5 minutes, and opens the Work OS clock page (Google sign-in as usual)
    /break                       pauses the person's clock in Work OS and says what happened

The commands exist only while gab_faq.workos is on. Work OS decides who may clock in; this bot only
passes on the person's Discord id and explains Work OS's refusal in plain words. Every reply is
ephemeral, nothing here touches an answering engine, and a Work OS failure never raises.
"""

from __future__ import annotations

import logging
import time
from typing import Literal
from urllib.parse import quote, urlsplit

import discord
from discord import app_commands

from .redact import scrub_mentions
from .workos import WorkOSError

log = logging.getLogger(__name__)

COOLDOWN_SECONDS = 10  # per person, per command
LINKS = {
    "in": ("Clock in to Work OS", "Clock in", "clockin"),
    "resume": ("Resume work in Work OS", "Resume", "resume"),
    "out": ("Clock out of Work OS", "Clock out", "clockout"),
}
REASONS = {
    "not_linked": "Link your Discord in Work OS first (the Discord button in the top bar).",
    "not_eligible": "Discord isn't turned on for any of your projects.",
    "not_registered": "This bot isn't registered in Work OS yet. Please contact an admin.",
}
UNAVAILABLE = "Work OS isn't reachable right now. Please try again in a minute."


def explain(error: WorkOSError) -> str:
    """A clear message for a failed Work OS call."""
    if error.reason in REASONS:
        return REASONS[error.reason]
    if error.status and 400 <= error.status < 500 and error.reason:
        return f"Work OS couldn't do that ({error.reason.replace('_', ' ')})."
    return UNAVAILABLE


class ClockDesk:
    def __init__(self, bot, workos, clock=time.monotonic):
        self.bot = bot
        self.workos = workos  # the WorkOSBridge; its client makes the calls
        self.clock = clock
        self._last: dict[tuple[str, int], float] = {}

    def register(self, tree: app_commands.CommandTree) -> None:
        desk = self

        def link_command(action: str, description: str):
            @app_commands.command(name=LINKS[action][2], description=description)
            async def command(interaction: discord.Interaction):
                await desk.handle_link(interaction, action)

            return command

        @app_commands.command(name="break", description="Pause your clock in Work OS.")
        async def pause(interaction: discord.Interaction):
            await desk.handle_break(interaction)

        tree.add_command(link_command("in", "Clock in to Work OS (opens a one-time link)."))
        tree.add_command(
            link_command("resume", "Resume work after a break (opens a one-time link).")
        )
        tree.add_command(link_command("out", "Clock out of Work OS (opens a one-time link)."))
        tree.add_command(pause)

        @app_commands.command(
            name="oncall", description="See who is available for this project's doubts."
        )
        async def oncall(
            interaction: discord.Interaction,
            lane: Literal["any", "task_qc", "playground", "payment", "environment_reset"] = "any",
        ):
            await desk.handle_duty(interaction, "oncall", lane)

        @app_commands.command(name="rota", description="Open this project's rota in Work OS.")
        async def rota(interaction: discord.Interaction):
            await desk.handle_duty(interaction, "rota")

        tree.add_command(oncall)
        tree.add_command(rota)
        log.info(
            "[WorkOS] Commands registered: /clockin, /break, /resume, /clockout, /oncall, /rota"
        )

    async def handle_duty(self, interaction, name: str, lane: str = "any") -> None:
        """Privately show mapped-channel coverage or its authenticated Work OS rota link."""
        if not await self._ready(interaction, name):
            return
        if getattr(interaction, "guild", None) is None or interaction.channel is None:
            await interaction.followup.send(
                "Use this in a project's mapped doubt channel.", ephemeral=True
            )
            return
        try:
            await self.workos.refresh_channels_if_due()
            row = self.workos.doubt_channel(interaction.channel)
            if not row:
                await interaction.followup.send(
                    "This channel is not mapped to an enabled Discord project.", ephemeral=True
                )
                return
            if name == "oncall":
                data = await self.workos.client.on_duty(
                    self.workos.registered_channel_id(interaction.channel),
                    lane,
                )
                people = data["people"]
                names = ", ".join(scrub_mentions(str(p["name"])) for p in people)
                text = (
                    f"{data['tier']} · {lane.replace('_', ' ')}: {names}"
                    if names
                    else f"Nobody is available for {lane.replace('_', ' ')} right now."
                )
                await interaction.followup.send(
                    text[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
                )
                return
            base = self.workos.app_base.rstrip("/")
            parsed = urlsplit(base)
            if parsed.scheme != "https" or not parsed.netloc or not row.get("project_name"):
                raise ValueError("app URL or project name missing")
            url = f"{base}/project-management/project/{quote(row['project_name'], safe='')}?discord=1&discord_section=rota"
            view = discord.ui.View(timeout=None)
            view.add_item(discord.ui.Button(label="Open rota", url=url))
            await interaction.followup.send(
                "Open the project rota in Work OS. Your normal project access applies.",
                view=view,
                ephemeral=True,
            )
        except WorkOSError as error:
            await interaction.followup.send(explain(error), ephemeral=True)
        except (KeyError, TypeError, ValueError):
            log.warning("[WorkOS] /%s: unreadable project coverage", name)
            await interaction.followup.send(UNAVAILABLE, ephemeral=True)

    async def _ready(self, interaction, name: str) -> bool:
        """Defer privately, unless this person used the command a moment ago."""
        key, now = (name, interaction.user.id), self.clock()
        last = self._last.get(key)
        if last is not None and now - last < COOLDOWN_SECONDS:
            await interaction.response.send_message(
                f"Please wait {int(COOLDOWN_SECONDS - (now - last)) + 1} seconds before using "
                f"/{name} again.",
                ephemeral=True,
            )
            return False
        self._last[key] = now
        await interaction.response.defer(ephemeral=True, thinking=True)
        return True

    async def handle_link(self, interaction, action: str) -> None:
        title, label, name = LINKS[action]
        if not await self._ready(interaction, name):
            return
        try:
            data = await self.workos.client.clock_link(interaction.user.id, action)
            url = str(data["url"])
            if not url.startswith("https://"):
                raise KeyError("url")
        except WorkOSError as e:
            log.warning("[WorkOS] /%s for user %s failed: %s", name, interaction.user.id, e)
            await interaction.followup.send(explain(e), ephemeral=True)
            return
        except (KeyError, TypeError):
            log.warning("[WorkOS] /%s: unreadable clock link answer", name)
            await interaction.followup.send(UNAVAILABLE, ephemeral=True)
            return
        embed = discord.Embed(
            title=title,
            description=(
                "This opens Work OS. You sign in with Google as usual.\n"
                "The link works once and expires in 5 minutes."
            ),
            color=discord.Color.green(),
        )
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label=label, url=url))
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    async def handle_break(self, interaction) -> None:
        if not await self._ready(interaction, "break"):
            return
        try:
            data = await self.workos.client.clock_pause(interaction.user.id)
        except WorkOSError as e:
            log.warning("[WorkOS] /break for user %s failed: %s", interaction.user.id, e)
            await interaction.followup.send(explain(e), ephemeral=True)
            return
        said = data.get("message") if isinstance(data, dict) else None
        text = scrub_mentions(said.strip())[:500] if isinstance(said, str) and said.strip() else ""
        await interaction.followup.send(
            text or "Your break has started. Use /resume when you're back.", ephemeral=True
        )
