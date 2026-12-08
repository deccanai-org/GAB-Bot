"""This bot's side of the Work OS "Discord doubts" integration (client: workos.py; contract: the
Discord bot integration doc in the Work OS repo's docs/). Work OS serves several bots; each only sees
its own channels and outbox.

Everything here is optional and fail-safe: with gab_faq.workos.enabled false there is no bridge at
all, and with it on every Work OS failure is logged (never the key) and this bot falls back to what it
did before (config contacts, its own reminder). Calls that report things (doubts, button events) run
as background tasks so an answer is never delayed; the one call on the card path, on-duty, is tried
once with a short limit and skipped for a while after a failure.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import datetime

import discord
from discord.ext import tasks

from .chunks import chunks_of
from .classification import Categories
from .classification import build as build_classification
from .config import Settings
from .discord_common import find_text_channel
from .files import MAX_FILE_BYTES, prepare_document
from .handoff_queue import HandoffQueue
from .knowledge_store import StoreError, slugify, validate_document
from .operations import Metrics
from .redact import redact_secrets, scrub_mentions
from .replies import split_message
from .tickets import TicketStore
from .workos import WorkOSClient, WorkOSError

log = logging.getLogger(__name__)

ON_DUTY_TIMEOUT = 2.0  # seconds; shorter than the 5 s default because a card waits for it
TEXT_LIMIT = 4000  # question / AI reply text sent to Work OS
CURSOR_KEY = "workos:outbox"  # in the ticket store's cursors table
OUTBOX_LIMIT = 50
DISCORD_LIMIT = 2000
CARD_FIELD = "Work OS"  # the embed field card_update writes
KNOWN_CHANNELS_MAX = 500
# What Gigi needs in a doubt channel; a missing one is reported to Work OS with a reinstall link.
CHANNEL_PERMISSIONS = (
    "view_channel",
    "read_message_history",
    "send_messages",
    "embed_links",
    "attach_files",
    "create_public_threads",
    "send_messages_in_threads",
)
# The reinstall link asks for these: the channel ones plus Manage Messages (moderation deletes).
INSTALL_PERMISSIONS = discord.Permissions(
    **dict.fromkeys(CHANNEL_PERMISSIONS + ("manage_messages",), True)
).value
KNOWN_CHANNELS_EVERY = 30 * 60  # seconds between reports of the channels this bot can see
KNOWN_CHANNELS_DEBOUNCE = (
    10.0  # a burst of channel changes is reported once, this long after the last
)
FAQ_DOCUMENTS_MAX = 500
FAQ_DOCUMENTS_EVERY = 30 * 60  # seconds between reports of the knowledge documents
SENT_FROM = "-# Sent from WorkOS"  # Discord subtext: a small line
MASS_RE = re.compile(r"@(?:everyone|here)\b", re.IGNORECASE)
ROLE_RE = re.compile(r"<@&\d+>")
USER_RE = re.compile(r"<@!?(\d+)>")


class OutboxFailure(Exception):
    """An outbox item that can't be performed; the message is the reason reported to Work OS."""


class Undeliverable(OutboxFailure):
    """A failure no retry can fix (e.g. DMs closed): reported once, and the cursor moves past it."""


def _user_ids(values) -> list[str]:
    return list(dict.fromkeys(str(v) for v in values or [] if str(v).isdigit()))


def outbox_text(text: str, user_ids: list[str]) -> str:
    """Outbox text made safe to post: @everyone, @here and role mentions are removed, and so is any
    user mention that isn't in `user_ids`; then the people in `user_ids` are mentioned up front if
    the text doesn't already."""
    text = ROLE_RE.sub("", MASS_RE.sub("", text or ""))
    text = USER_RE.sub(lambda m: m.group(0) if m.group(1) in user_ids else "", text).strip()
    missing = [f"<@{i}>" for i in user_ids if not re.search(rf"<@!?{i}>", text)]
    return " ".join(missing + [text]).strip()


def outbox_mentions(user_ids: list[str]) -> discord.AllowedMentions:
    """Pings only the users the payload names: never everyone or any role."""
    return discord.AllowedMentions(
        everyone=False,
        roles=False,
        users=[discord.Object(id=int(i)) for i in user_ids] or False,
        replied_user=False,
    )


def missing_permissions(channel, me, kind: str) -> list[str]:
    """CHANNEL_PERMISSIONS the bot lacks in a channel. In a forum people open the threads."""
    have = channel.permissions_for(me)
    return [
        name
        for name in CHANNEL_PERMISSIONS
        if not getattr(have, name) and not (kind == "forum" and name == "create_public_threads")
    ]


async def doubt_thread(message):
    """The thread on a doubt's question message, opened when missing. None outside a guild text
    channel or when Discord refuses: callers then reply in the channel instead."""
    if message.guild is None or isinstance(message.channel, discord.Thread):
        return None
    if isinstance(getattr(message, "thread", None), discord.Thread):
        return message.thread
    name = (message.content or "").strip().splitlines()[0][:100] if message.content else ""
    try:
        return await message.create_thread(name=scrub_mentions(name).strip() or "Doubt")
    except discord.HTTPException:
        pass
    try:  # a thread already on the message has the message's id
        thread = await message.guild.fetch_channel(message.id)
    except discord.HTTPException:
        return None
    return thread if isinstance(thread, discord.Thread) else None


def staff_reply_text(author_name, text: str) -> str:
    """A reply typed in Work OS as posted in Discord: the staff name in bold, the text (no mentions
    survive), then a small "Sent from WorkOS" line."""
    name = re.sub(r"[*_`~|>\s]+", " ", scrub_mentions(str(author_name or ""))).strip()[:80]
    return f"**{name or 'Staff'}**\n{outbox_text(text, [])}\n{SENT_FROM}"


def _label(value) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or value.get("discord_user_id") or "")
    if isinstance(value, (list, tuple)):
        return ", ".join(filter(None, (_label(v) for v in value)))
    return "" if value is None else str(value)


def card_status_text(payload: dict) -> str:
    parts = [
        f"{name}: {_label(payload.get(key))}"
        for name, key in (
            ("Status", "status"),
            ("Tier", "tier"),
            ("Pinged", "pinged"),
            ("Assignee", "assignee"),
        )
        if _label(payload.get(key))
    ]
    if payload.get("overdue"):
        parts.append("OVERDUE")
    return scrub_mentions(redact_secrets(" | ".join(parts)))[:1024] or "-"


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
    card=None,
    title: str = "",
    handoff_reason: str = "",
    classification: dict | None = None,
    faq_answer_message_id=None,
    attachments=(),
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
    }
    if card is not None:
        body["staff_card_channel_id"] = str(card.channel.id)
        body["staff_card_message_id"] = str(card.id)
    if handoff_reason:
        body["handoff_reason"] = handoff_reason
        body["faq_answer_message_id"] = (
            str(faq_answer_message_id) if faq_answer_message_id else None
        )
    if attachments:
        body["attachments"] = [
            {
                "id": str(a.id),
                "filename": a.filename,
                "size": a.size,
                "content_type": a.content_type,
                "url": a.url,
            }
            for a in attachments
        ]
    if classification:
        body["classification"] = classification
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
        self.support = settings.support
        self.app_base = settings.workos_app_base
        self.control_channel = settings.knowledge_updates.channel
        self.client = client
        self.tickets = tickets
        self.metrics = metrics or Metrics()
        self.clock = clock
        self._channels: dict[str, dict] = {}
        self._next_refresh = 0.0
        self._tasks: set[asyncio.Task] = set()
        self._loop: tasks.Loop | None = None
        self._last_ok = float("-inf")  # when the outbox was last polled successfully
        self._done: OrderedDict = OrderedDict()  # outbox ids already performed (ack may be retried)
        # id -> error: re-acked failed, not retried
        self._undeliverable: OrderedDict = OrderedDict()
        self._unregistered_logged = False
        self._channels_due = 0.0  # when the known channels are next reported (0: at the first tick)
        self._channels_dirty_at: float | None = None  # last guild channel change not yet reported
        self._docs_due = 0.0  # next report of the knowledge documents (0: first tick)
        self._docs_seen = None  # store signature at the last successful report
        self.categories = Categories()  # GET /discord/categories, refreshed with the channel map
        self._queue: HandoffQueue | None = None  # handoffs that must not be lost (see queue)
        self.handoff = None  # handoff.Handoff, set by FaqAnswerer: performs faq_request
        self.docs = None  # knowledge_updates.DocumentOps, set by FaqAnswerer; None: no store

    def _failed(self, what: str, error: WorkOSError) -> None:
        """Count and log a failed call. 403 not_registered (this bot has no Work OS bot record) repeats
        on every poll, so it is only a warning the first time."""
        self.metrics.add("gab_workos_requests_failed_total")
        if error.reason == "not_registered":
            if self._unregistered_logged:
                return
            self._unregistered_logged = True
            log.warning(
                "[WorkOS] %s: this bot is not registered in Work OS (not_registered); ask an admin "
                "to add it. Falling back to the local behaviour until then.",
                what,
            )
        else:
            log.warning("[WorkOS] %s: %s", what, error)

    def _refused(self, kind: str, payload: dict, error: WorkOSError) -> None:
        """A doubt Work OS refused (4xx) is lost: say so loudly and count it."""
        if kind == "doubt":
            self.metrics.add("gab_workos_doubts_refused_total")
            log.error(
                "[WorkOS] Doubt for message %s refused and dropped: %s",
                payload.get("message_id"),
                error,
            )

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
        if self._loop is not None:
            self._loop.cancel()
            task = self._loop.get_task()
            if task and task is not asyncio.current_task():
                await asyncio.gather(task, return_exceptions=True)
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.client.close()

    # --- channel map (GET /discord/channels) ---

    async def refresh_channels(self) -> None:
        try:
            rows = await self.client.channels()
        except WorkOSError as e:
            self._failed("Channel map not refreshed", e)
            return
        self._channels = {
            str(row["channel_id"]): row
            for row in rows or []
            if isinstance(row, dict) and row.get("channel_id")
        }
        try:
            self.categories.load(await self.client.categories())
        except WorkOSError as e:
            self._failed("Category lists not refreshed", e)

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

    def doubt_channel(self, channel) -> dict | None:
        """Cached enabled-project mapping for a doubt channel, including a thread's parent.

        Missing answer approval is false. Control-panel mappings never opt a channel into intake.
        """
        row = self._channels.get(self.registered_channel_id(channel))
        return row if row and row.get("kind") == "doubts" else None

    def is_handoff(self, channel) -> bool:
        """True when Work OS owns the doubts of this channel (`role: handoff`; missing = intake)."""
        row = self.doubt_channel(channel)
        return bool(row) and row.get("role") == "handoff"

    def classification(self, channel, question: str, suggestion: str = "") -> dict:
        row = self.doubt_channel(channel) or {}
        return build_classification(
            question,
            project_id=row.get("project_id"),
            categories=self.categories,
            support=self.support,
            suggestion=suggestion,
        )

    # --- handoff channels: calls that must not be lost ---

    @property
    def queue(self) -> HandoffQueue | None:
        """The retry queue, next to the ticket store (None without one)."""
        if self._queue is None and getattr(self.tickets, "path", None) is not None:
            self._queue = HandoffQueue(self.tickets.path.parent)
        return self._queue

    @staticmethod
    def _transient(error: WorkOSError) -> bool:
        return error.status is None or error.status >= 500

    async def send_doubt(self, payload: dict) -> dict | None:
        """POST /discord/doubts now. A network error or 5xx queues it for retry ({"queued": True});
        None when Work OS refused it."""
        return await self._deliver_call("doubt", payload)

    async def send_faq_answer(self, body: dict, keep: bool = True) -> dict | None:
        """POST /discord/faq-answers. `keep` queues it for retry on a network error or 5xx."""
        return await self._deliver_call("faq_answer", body, keep)

    def _call(self, kind: str):
        return self.client.create_doubt if kind == "doubt" else self.client.faq_answer

    async def _deliver_call(self, kind: str, payload: dict, keep: bool = True) -> dict | None:
        try:
            result = await self._call(kind)(payload)
        except WorkOSError as e:
            if keep and self._transient(e) and self.queue is not None:
                await asyncio.to_thread(self.queue.put, kind, payload)
                log.warning(
                    "[WorkOS] %s for message %s queued for retry: %s",
                    kind,
                    payload.get("message_id"),
                    e,
                )
                return {"queued": True}
            else:
                self._failed(f"{kind} for message {payload.get('message_id')} not sent", e)
                self._refused(kind, payload, e)
            return None
        if kind == "doubt":
            self.metrics.add("gab_workos_doubts_reported_total")
        return result if isinstance(result, dict) else {}

    async def drain_queue(self) -> None:
        if self.queue is None:
            return
        for item in await asyncio.to_thread(self.queue.due):
            try:
                await self._call(item.kind)(item.payload)
            except WorkOSError as e:
                if self._transient(e):
                    await asyncio.to_thread(self.queue.retry, item)
                    return  # Work OS is still unreachable: try the rest later
                self._failed(f"Queued {item.kind} dropped", e)
                self._refused(item.kind, item.payload, e)
            await asyncio.to_thread(self.queue.done, item)

    async def context(self, message, mentions_bot: bool) -> dict | None:
        """GET /discord/doubts/context for a message in a thread or a reply; None when unknown."""
        channel = message.channel
        params = {
            "channel_id": self.registered_channel_id(channel),
            "message_id": str(message.id),
            "author_discord_id": str(message.author.id),
            "mentions_bot": "true" if mentions_bot else "false",
        }
        if isinstance(channel, discord.Thread):
            params["thread_id"] = str(channel.id)
        ref = getattr(message, "reference", None)
        if ref is not None and getattr(ref, "message_id", None):
            params["reply_to_message_id"] = str(ref.message_id)
        try:
            data = await self.client.doubt_context(params)
        except WorkOSError as e:
            self._failed(f"Doubt context for message {message.id} unknown; staying silent", e)
            return None
        return data if isinstance(data, dict) else None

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
        except WorkOSError as e:
            if e.reason == "wrong_bot":  # another bot serves this channel: it reports the doubt
                log.warning(
                    "[WorkOS] Channel %s is served by another bot; message %s not reported",
                    payload["channel_id"],
                    payload["message_id"],
                )
                return
            self._failed(f"Doubt for message {payload['message_id']} not reported", e)
            return
        except (KeyError, TypeError):
            self.metrics.add("gab_workos_requests_failed_total")
            log.warning("[WorkOS] Unreadable answer to the doubt report; not linked")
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
            self._failed("On-duty lookup failed, using the configured contact", e)
            return None
        except (AttributeError, TypeError):
            log.warning("[WorkOS] Unreadable on-duty answer, using the configured contact")
            return None
        return names or None

    # --- events (POST /discord/doubts/{id}/events) ---

    async def send_event(
        self, doubt_id: str, kind: str, actor_id, detail: dict | None = None
    ) -> bool:
        try:
            await self.client.post_event(doubt_id, kind, str(actor_id), detail)
        except WorkOSError as e:
            self.metrics.add("gab_workos_requests_failed_total")
            log.warning("[WorkOS] Event %s on doubt %s not sent: %s", kind, doubt_id, e)
            return False
        return True

    def event(self, doubt_id: str | None, kind: str, actor_id, detail: dict | None = None) -> None:
        """Send an event in the background; nothing happens for a card Work OS doesn't know."""
        if doubt_id:
            self.spawn(self.send_event(doubt_id, kind, actor_id, detail))

    # --- outbox (GET /discord/outbox, POST /discord/outbox/ack) ---

    @property
    def live(self) -> bool:
        """True while the outbox is being polled successfully: Work OS then owns the reminders.
        A few missed polls end it, so this bot's own reminder takes over if Work OS goes away."""
        recent = self.clock() - self._last_ok <= max(60.0, 5 * self.settings.poll_seconds)
        return self.settings.outbox and recent

    async def poll_outbox(self) -> None:
        cursor = await asyncio.to_thread(self.tickets.cursor, CURSOR_KEY)
        try:
            data = await self.client.outbox(cursor, OUTBOX_LIMIT)
            items = [i for i in data.get("items") or [] if isinstance(i, dict) and "id" in i]
        except WorkOSError as e:
            self._failed("Outbox not polled", e)
            return
        except (AttributeError, TypeError):
            self.metrics.add("gab_workos_requests_failed_total")
            log.warning("[WorkOS] Unreadable outbox answer; not polled")
            return
        self._last_ok = self.clock()
        delivered, failed, retry = [], [], False
        for item in items:
            if item["id"] in self._done:  # performed earlier, ack didn't go through: only re-ack
                delivered.append(item["id"])
                continue
            if item["id"] in self._undeliverable:  # offered again behind a held cursor
                failed.append({"id": item["id"], "error": self._undeliverable[item["id"]]})
                continue
            try:
                await self._perform(item)
            except OutboxFailure as e:
                failed.append({"id": item["id"], "error": str(e)})
                if isinstance(e, Undeliverable):
                    self._undeliverable[item["id"]] = str(e)
                    if len(self._undeliverable) > 1024:
                        self._undeliverable.popitem(last=False)
                else:
                    retry = True
                continue
            except Exception:
                log.exception("[WorkOS] Outbox item %s failed", item["id"])
                failed.append({"id": item["id"], "error": "unexpected error"})
                retry = True
                continue
            delivered.append(item["id"])
            self._done[item["id"]] = None
            if len(self._done) > 1024:
                self._done.popitem(last=False)
        if not items:
            return
        try:
            await self.client.ack(delivered, failed)
        except WorkOSError as e:  # the same items come back next poll and are only re-acked
            self.metrics.add("gab_workos_requests_failed_total")
            log.warning("[WorkOS] Outbox ack failed: %s", e)
            return
        self.metrics.add("gab_workos_outbox_delivered_total", len(delivered))
        self.metrics.add("gab_workos_outbox_failed_total", len(failed))
        for entry in failed:
            log.warning("[WorkOS] Outbox item %s not delivered: %s", entry["id"], entry["error"])
        # Retryable failures stay behind the cursor so they are offered again.
        next_after = data.get("next_after")
        if not retry and str(next_after).isdigit():
            await asyncio.to_thread(self.tickets.advance, CURSOR_KEY, int(next_after))

    async def _perform(self, item: dict) -> None:
        handler = {
            "thread_message": self._thread_message,
            "dm": self._dm,
            "card_update": self._card_update,
            "control_panel_post": self._control_panel_post,
            "staff_reply": self._staff_reply,
            "faq_request": self._faq_request,
            "faq_doc_upload": self._faq_doc_upload,
            "faq_doc_publish": self._faq_doc_publish,
            "faq_doc_archive": self._faq_doc_archive,
            "faq_doc_delete": self._faq_doc_delete,
        }.get(item.get("action"))
        if handler is None:
            raise OutboxFailure(f"unsupported action {str(item.get('action'))[:40]!r}")
        try:
            await handler(item.get("payload") or {})
        except discord.Forbidden:
            raise OutboxFailure("Discord refused (missing permission)") from None
        except discord.NotFound:
            raise OutboxFailure("Discord target not found") from None
        except discord.HTTPException as e:
            raise OutboxFailure(f"Discord error {e.status}") from None
        except (KeyError, TypeError, ValueError):
            raise OutboxFailure("malformed payload") from None

    async def _channel(self, channel_id):
        channel = self.bot.get_channel(int(channel_id))
        return channel or await self.bot.fetch_channel(int(channel_id))

    async def _send(self, target, text: str, mentions, reply_to=None) -> None:
        if not text:
            raise OutboxFailure("empty text")
        for i, chunk in enumerate(split_message(text, DISCORD_LIMIT)):
            if reply_to is not None and i == 0:
                await reply_to.reply(chunk, allowed_mentions=mentions)
            else:
                await target.send(chunk, allowed_mentions=mentions)

    async def _faq_request(self, p: dict) -> None:
        if self.handoff is None:
            raise OutboxFailure("FAQ answering is off")
        await self.handoff.faq_request(p)

    async def _thread_message(self, p: dict) -> None:
        ids = _user_ids(p.get("mention_user_ids"))
        await self._post_in_doubt(p, outbox_text(p["text"], ids), outbox_mentions(ids))

    async def _staff_reply(self, p: dict) -> None:
        # The bot's own post is a bot message: the reply scan and on_message both skip bot authors,
        # so it never comes back to Work OS as a replied event.
        text = staff_reply_text(p.get("author_name"), p["text"])
        await self._post_in_doubt(p, text, outbox_mentions([]))

    async def _post_in_doubt(self, p: dict, text: str, mentions) -> None:
        if p.get("thread_id"):
            await self._send(await self._channel(p["thread_id"]), text, mentions)
            return
        channel = await self._channel(p["channel_id"])
        reply_to = (
            await channel.fetch_message(int(p["message_id"])) if p.get("message_id") else None
        )
        if reply_to is not None and (thread := await doubt_thread(reply_to)):
            await self._send(thread, text, mentions)
            return
        await self._send(channel, text, mentions, reply_to)

    async def _dm(self, p: dict) -> None:
        user_id = int(p["discord_user_id"])
        links = p.get("links") or {}
        lines = [outbox_text(p["text"], [])] + [
            f"{name}: {links[key]}"
            for name, key in (("Discord", "discord"), ("Work OS", "workos"))
            if str(links.get(key) or "").startswith("https://")
        ]
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            await user.send("\n".join(lines)[:DISCORD_LIMIT], allowed_mentions=outbox_mentions([]))
        except discord.Forbidden:
            raise Undeliverable("DMs closed") from None

    async def _card_update(self, p: dict) -> None:
        channel = await self._channel(p["staff_card_channel_id"])
        message = await channel.fetch_message(int(p["staff_card_message_id"]))
        if not message.embeds:
            raise OutboxFailure("card has no embed")
        embed = discord.Embed.from_dict(message.embeds[0].to_dict())
        for index, field in enumerate(embed.fields):
            if field.name == CARD_FIELD:
                embed.remove_field(index)
                break
        embed.add_field(name=CARD_FIELD, value=card_status_text(p), inline=False)
        await message.edit(embed=embed)  # no view argument: the buttons stay as they are

    async def _control_panel_post(self, p: dict) -> None:
        channel_id = self.control_panel_channel_id()
        if channel_id:
            channel = await self._channel(channel_id)
        else:
            channel = next(
                (
                    c
                    for c in (
                        find_text_channel(g, self.control_channel)
                        for g in getattr(self.bot, "guilds", [])
                    )
                    if c
                ),
                None,
            )
        if channel is None:
            raise OutboxFailure("control panel channel not found")
        await self._send(channel, outbox_text(p["text"], []), outbox_mentions([]))

    # --- known channels (PUT /discord/known-channels) ---

    def known_channels(self) -> list[dict]:
        """Text and forum channels this bot can see, for the Work OS channel picker. `parent` is the
        category name. Capped at the contract's 500."""
        rows = []
        for guild in getattr(self.bot, "guilds", []):
            me = getattr(guild, "me", None)
            for channel in getattr(guild, "channels", []):
                kind = (
                    "forum"
                    if isinstance(channel, discord.ForumChannel)
                    else "text"
                    if isinstance(channel, discord.TextChannel)
                    else None
                )
                if kind is None or (me and not channel.permissions_for(me).view_channel):
                    continue
                category = getattr(channel, "category", None)
                row = {
                    "id": str(channel.id),
                    "name": str(channel.name)[:100],
                    "kind": kind,
                    "parent": str(category.name)[:100] if category else None,
                }
                if me and (missing := missing_permissions(channel, me, kind)):
                    row["missing_permissions"] = missing
                    if url := self.install_url():
                        row["install_url"] = url
                rows.append(row)
        return rows[:KNOWN_CHANNELS_MAX]

    def install_url(self) -> str | None:
        """Discord's add-to-server link for this bot with every permission it needs."""
        app_id = getattr(self.bot, "application_id", None)
        if not app_id:
            return None
        return (
            f"https://discord.com/oauth2/authorize?client_id={app_id}"
            f"&scope=bot%20applications.commands&permissions={INSTALL_PERMISSIONS}"
        )

    async def channels_changed(self, *_) -> None:  # discord.py listeners must be coroutines
        """A guild channel was created, deleted or changed: report soon (see KNOWN_CHANNELS_DEBOUNCE)."""
        self._channels_dirty_at = self.clock()

    async def report_channels_if_due(self) -> None:
        now = self.clock()
        changed = (
            self._channels_dirty_at is not None
            and now - self._channels_dirty_at >= KNOWN_CHANNELS_DEBOUNCE
        )
        if not (changed or now >= self._channels_due):
            return
        self._channels_dirty_at = None
        self._channels_due = now + KNOWN_CHANNELS_EVERY
        try:
            me = getattr(self.bot, "user", None)
            await self.client.known_channels(self.known_channels(), getattr(me, "id", None))
        except WorkOSError as e:
            self._channels_due = now + self.settings.poll_seconds  # try again at a later tick
            self._failed("Known channels not reported", e)

    # --- knowledge documents (PUT /discord/faq-documents, faq_doc_* actions) ---

    async def _doc_action(self, p: dict, change, filename: str = "") -> None:
        """Run `change(ops, name, actor)` on the knowledge store. A refusal by the store is final:
        its message goes back to Work OS and the item is not retried."""
        if self.docs is None:
            raise Undeliverable("Gigi's knowledge store is not configured")
        name = str(p.get("name") or (filename and slugify(filename)) or "")
        actor = f"workos:{str(p['actor_name'])[:100]}"
        try:
            await asyncio.to_thread(change, self.docs, name, actor)
        except StoreError as e:
            raise Undeliverable(str(e)[:2000]) from None

    async def _faq_doc_upload(self, p: dict) -> None:
        """A markdown/plain text document (`text`) or a file (`content_b64` + `filename`: PDF, DOCX,
        TXT, MD), as a FAQ or a reference document (contract v2)."""
        publish, kind = bool(p.get("publish")), p.get("kind") or None
        filename = str(p.get("filename") or "")[:200]
        text, encoded = p.get("text"), p.get("content_b64")
        if (text is None) == (encoded is None):
            raise Undeliverable("Send exactly one of text or content_b64")
        data = None
        if encoded is not None:
            if len(str(encoded)) > MAX_FILE_BYTES * 4 // 3 + 8:
                raise Undeliverable("The file is larger than 5 MB")
            try:
                data = base64.b64decode(str(encoded), validate=True)
            except (binascii.Error, ValueError):
                raise Undeliverable("The file content is not valid base64") from None

        def upload(ops, name, actor):
            prepared = prepare_document(
                ops.store, name, filename, kind, text=text, data=data, lock=ops.reading
            )
            check = ops.store.validate(
                name, prepared.text
            )  # the admin page's rules, drafts included
            if not check.ok:
                raise StoreError(" ".join(check.problems))
            if ops.store.get_document(name):
                ops.store.save_text(name, prepared.text, actor, note="replaced from Work OS")
            else:
                digest = ops.store.put_pdf(prepared.pdf, filename, actor) if prepared.pdf else ""
                ops.store.create_draft(
                    name, prepared.text, actor, source_sha256=digest, source_filename=filename
                )
            if publish:
                ops.publish(name, actor, None)

        await self._doc_action(p, upload, filename)

    async def _faq_doc_publish(self, p: dict) -> None:
        await self._doc_action(p, lambda ops, name, actor: ops.publish(name, actor, None))

    async def _faq_doc_archive(self, p: dict) -> None:
        await self._doc_action(p, lambda ops, name, actor: ops.archive(name, actor))

    async def _faq_doc_delete(self, p: dict) -> None:
        await self._doc_action(p, lambda ops, name, actor: ops.delete(name, actor))

    def _docs_signature(self) -> tuple:
        """Changes on any edit: the revision only moves for live documents, the newest audit row
        for every change (drafts, deletes)."""
        store = self.docs.store
        return store.revision(), tuple(next(iter(store.audit_log(1)), {}).values())

    def faq_documents(self, revision: int) -> dict:
        rows = []
        for doc in self.docs.store.list_documents()[:FAQ_DOCUMENTS_MAX]:
            entries = len(validate_document(doc.name, doc.text).entry_ids)
            parsed = doc.parsed()
            rows.append(
                {
                    "name": doc.name,
                    "title": doc.title[:200],
                    "status": doc.status,
                    "entries": entries,
                    "kind": parsed.kind if parsed else "faq",
                    "chunks": len(chunks_of(parsed)) if parsed else 0,
                    "source_type": source_type_of(doc, parsed),
                    "updated_at": doc.updated_at,
                    "updated_by": doc.updated_by,
                    "source_filename": doc.source_filename,
                    "sha256": hashlib.sha256(doc.text.encode("utf-8")).hexdigest(),
                }
            )
        return {"revision": revision, "documents": rows}

    async def report_docs_if_due(self) -> None:
        if self.docs is None:
            return
        now = self.clock()
        try:
            signature = await asyncio.to_thread(self._docs_signature)
            if signature == self._docs_seen and now < self._docs_due:
                return
            body = await asyncio.to_thread(self.faq_documents, signature[0])
        except Exception:
            log.exception("[WorkOS] Knowledge documents could not be read; not reported")
            return
        try:
            await self.client.faq_documents(body)
        except WorkOSError as e:
            self._failed("Knowledge documents not reported", e)  # same signature: tried next tick
            self._docs_seen = None
            return
        self._docs_seen = signature
        self._docs_due = now + FAQ_DOCUMENTS_EVERY

    # --- lifecycle ---

    async def tick(self) -> None:
        if hasattr(self.bot, "wait_until_ready"):
            await self.bot.wait_until_ready()
        try:
            await self.refresh_channels_if_due()
            await self.report_channels_if_due()
            await self.drain_queue()
            if self.settings.outbox:
                await self.poll_outbox()
            await self.report_docs_if_due()
        except Exception:
            log.exception("[WorkOS] Poll failed; will try again")

    async def start(self) -> None:
        if self._loop is None:
            self._loop = tasks.loop(seconds=self.settings.poll_seconds)(self.tick)
            self._loop.start()
            # Role changes cover a reinstall that grants the bot's role new permissions.
            for event in (
                "channel_create",
                "channel_delete",
                "channel_update",
                "role_create",
                "role_delete",
                "role_update",
            ):
                if hasattr(self.bot, "add_listener"):
                    self.bot.add_listener(self.channels_changed, f"on_guild_{event}")
        log.info(
            "[WorkOS] Integration ON (%s): doubts %s, on-duty %s, outbox %s every %ds",
            self.client.api_base,
            "on" if self.settings.report_doubts else "off",
            "on" if self.settings.use_on_duty else "off",
            "on" if self.settings.outbox else "off",
            self.settings.poll_seconds,
        )


def source_type_of(doc, parsed) -> str:
    """pdf, docx, txt or md: from the document's own header, else the uploaded file's extension."""
    if parsed is not None and parsed.source_type:
        return parsed.source_type
    extension = doc.source_filename.rsplit(".", 1)[-1].lower() if "." in doc.source_filename else ""
    return extension if extension in {"pdf", "docx", "txt", "md"} else "md"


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
