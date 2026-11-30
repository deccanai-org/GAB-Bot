"""Gigi's side of the Work OS "Discord doubts" integration (client: workos.py; contract: PLMS
docs/discord-gigi-integration.md).

Everything here is optional and fail-safe: with gab_faq.workos.enabled false there is no bridge at
all, and with it on every Work OS failure is logged (never the key) and Gigi falls back to what it
did before (config contacts, its own reminder). Calls that report things (doubts, button events) run
as background tasks so an answer is never delayed; the one call on the card path, on-duty, is tried
once with a short limit and skipped for a while after a failure.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime

import discord

from .config import Settings
from .operations import Metrics
from .redact import redact_secrets, scrub_mentions
from .tickets import TicketStore
from .workos import WorkOSClient, WorkOSError

log = logging.getLogger(__name__)

ON_DUTY_TIMEOUT = 2.0  # seconds; shorter than the 5 s default because a card waits for it
TEXT_LIMIT = 4000  # question / AI reply text sent to Work OS


def _clean(text: str | None) -> str:
    text = redact_secrets((text or "").strip())
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 3] + "..."


def doubt_payload(
    *,
    guild_id,
    channel,
    message_id,
    jump_url: str,
    author,
    content: str,
    ai_attempt: str,
    lane: str,
    source: str,
    raised_at: datetime,
    card,
    title: str = "",
) -> dict:
    """The POST /discord/doubts body. Ids go as strings (Discord ids exceed what JSON numbers hold
    safely); content and the AI attempt are redacted here."""
    body = {
        "guild_id": str(guild_id),
        "channel_id": str(channel.id),
        "message_id": str(message_id),
        "jump_url": jump_url,
        "author_discord_id": str(author.id),
        "author_name": str(getattr(author, "display_name", None) or author),
        "content": _clean(content) or "(empty)",
        "lane": lane or "any",
        "source": source,
        "raised_at": raised_at.isoformat(),
        "staff_card_channel_id": str(card.channel.id),
        "staff_card_message_id": str(card.id),
    }
    if isinstance(channel, discord.Thread):
        body["parent_channel_id"] = str(channel.parent_id)
        body["thread_id"] = str(channel.id)
    if title:
        body["title"] = title
    if ai_attempt and ai_attempt.strip():
        body["ai_attempt"] = _clean(ai_attempt)
    return body


class WorkOSBridge:
    def __init__(
        self,
        bot,
        settings: Settings,
        client: WorkOSClient,
        tickets: TicketStore,
        metrics: Metrics | None = None,
        clock=time.monotonic,
    ):
        self.bot = bot
        self.settings = settings.workos
        self.app_base = settings.workos_app_base
        self.control_channel = settings.knowledge_updates.channel
        self.client = client
        self.tickets = tickets
        self.metrics = metrics or Metrics()
        self.clock = clock
        self._channels: dict[str, dict] = {}
        self._next_refresh = 0.0
        self._tasks: set[asyncio.Task] = set()

    # --- background work ---

    def spawn(self, coro: Awaitable) -> None:
        """Run `coro` without waiting for it; a failure is logged, never raised."""
        task = asyncio.ensure_future(self._guard(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _guard(self, coro: Awaitable) -> None:
        try:
            await coro
        except Exception:
            self.metrics.add("gab_workos_requests_failed_total")
            log.exception("[WorkOS] Background call failed")

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.client.close()

    # --- channel map (GET /discord/channels) ---

    async def refresh_channels(self) -> None:
        try:
            rows = await self.client.channels()
        except WorkOSError as e:
            self.metrics.add("gab_workos_requests_failed_total")
            log.warning("[WorkOS] Channel map not refreshed: %s", e)
            return
        self._channels = {
            str(row["channel_id"]): row
            for row in rows or []
            if isinstance(row, dict) and row.get("channel_id")
        }

    async def refresh_channels_if_due(self) -> None:
        if self.clock() >= self._next_refresh:
            self._next_refresh = self.clock() + self.settings.channel_refresh_minutes * 60
            await self.refresh_channels()

    def registered_channel_id(self, channel) -> str:
        """The channel Work OS knows this place by: the channel itself, else (in a thread) its parent."""
        own = str(channel.id)
        parent = (
            str(getattr(channel, "parent_id", "") or "")
            if isinstance(channel, discord.Thread)
            else ""
        )
        for candidate in (own, parent):
            if candidate in self._channels:
                return candidate
        return parent or own

    def control_panel_channel_id(self) -> int | None:
        for channel_id, row in self._channels.items():
            if row.get("kind") == "control_panel":
                return int(channel_id)
        return None

    # --- doubts (POST /discord/doubts) ---

    def report(
        self,
        ticket: tuple[int, int] | None = None,
        on_linked: Callable[[str], Awaitable] | None = None,
        **fields,
    ) -> None:
        """Report a posted staff card as a doubt, off the reply path (`fields` are doubt_payload's
        arguments). `ticket` is the (channel id, message id) the doubt id is stored under;
        `on_linked(doubt_id)` runs once it is known. Never raises."""
        if not self.settings.report_doubts:
            return
        try:
            payload = doubt_payload(**fields)
        except Exception:
            log.exception("[WorkOS] Could not build the doubt report")
            return
        self.spawn(self._report(payload, ticket, on_linked))

    async def _report(self, payload, ticket, on_linked) -> None:
        try:
            doubt_id = str((await self.client.create_doubt(payload))["id"])
        except (WorkOSError, KeyError, TypeError) as e:
            self.metrics.add("gab_workos_requests_failed_total")
            log.warning("[WorkOS] Doubt for message %s not reported: %s", payload["message_id"], e)
            return
        self.metrics.add("gab_workos_doubts_reported_total")
        if ticket:
            await asyncio.to_thread(self.tickets.set_doubt_id, *ticket, doubt_id)
        if on_linked:
            await on_linked(doubt_id)

    # --- contacts (GET /discord/on-duty) ---

    async def on_duty(self, channel, lane: str) -> list[str] | None:
        """Names of the people Work OS says are on duty, or None to use the config contact."""
        if not self.settings.use_on_duty or self.client.down:
            return None
        try:
            data = await self.client.on_duty(
                self.registered_channel_id(channel), lane or "any", timeout=ON_DUTY_TIMEOUT
            )
            names = [
                scrub_mentions(str(p["name"]).strip())
                for p in data.get("people") or []
                if isinstance(p, dict) and str(p.get("name") or "").strip()
            ]
        except WorkOSError as e:
            self.metrics.add("gab_workos_requests_failed_total")
            log.warning("[WorkOS] On-duty lookup failed, using the configured contact: %s", e)
            return None
        except (AttributeError, TypeError):
            log.warning("[WorkOS] Unreadable on-duty answer, using the configured contact")
            return None
        return names or None

    # --- events (POST /discord/doubts/{id}/events) ---

    async def send_event(self, doubt_id: str, kind: str, actor_id) -> bool:
        try:
            await self.client.post_event(doubt_id, kind, str(actor_id))
        except WorkOSError as e:
            self.metrics.add("gab_workos_requests_failed_total")
            log.warning("[WorkOS] Event %s on doubt %s not sent: %s", kind, doubt_id, e)
            return False
        return True

    def event(self, doubt_id: str | None, kind: str, actor_id) -> None:
        """Send an event in the background; nothing happens for a card Work OS doesn't know."""
        if doubt_id:
            self.spawn(self.send_event(doubt_id, kind, actor_id))

    # --- lifecycle (the outbox poller is added with the outbox) ---

    async def start(self) -> None:
        self.spawn(self.refresh_channels_if_due())
        log.info("[WorkOS] Integration ON (%s)", self.client.api_base)


def build_workos(bot, settings: Settings, tickets: TicketStore, metrics=None):
    """The bridge, or None when gab_faq.workos is off or its environment values are missing."""
    if not settings.workos.enabled:
        return None
    if not (settings.workos_api_key and settings.workos_api_base):
        log.warning(
            "[WorkOS] Integration is OFF: gab_faq.workos.enabled needs WORKOS_API_KEY and "
            "WORKOS_API_BASE (an http(s) address)"
        )
        return None
    client = WorkOSClient(settings.workos_api_base, settings.workos_api_key)
    return WorkOSBridge(bot, settings, client, tickets, metrics)
