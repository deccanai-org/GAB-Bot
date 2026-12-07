"""Channels handed to the Work OS Discord app (`role: handoff`, contract 1.4).

Gigi still reads every question first and answers what it can. Everything it cannot resolve becomes
a Work OS doubt (POST /discord/doubts with a handoff_reason and a classification) and Gigi posts
nothing: the app owns the doubt from then on (ticket, thread, staff card, replies, reminders). Gigi
answers a follow-up on a doubt only while Work OS says it may (untaken, or staff asked it), and always
reports an answer before posting it (POST /discord/faq-answers; it posts only on `post: true`).
A message with sensitive information is left alone completely: the app deletes and reports it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from functools import partial

import discord

from .contracts import HELPFUL_OUTCOMES, Answer
from .discord_common import allowed_mentions, calls_bot, channel_keys, strip_bot_call
from .model_limits import answer_as_user
from .operations import Busy
from .redact import redact_secrets
from .replies import REPEAT_VIA, format_reply, split_message
from .search import is_small_talk
from .sensitive import is_sensitive
from .workos import WorkOSError
from .workos_bridge import OutboxFailure, doubt_payload

log = logging.getLogger(__name__)

PLUS_ONE_RE = re.compile(
    r"^\s*(same|same here|same issue|same problem|me too|\+1|\+ 1)\s*[.!]*\s*$", re.IGNORECASE
)
DISCORD_LIMIT = 2000
QUESTION_LIMIT = 4000
ANSWER_LIMIT = 8000
SENT = "Sent to the team. They'll reply here."
SENSITIVE_REFUSAL = (
    "That looked like it had personal or account details. Please email support@deccanexperts.ai "
    "instead; never post these in Discord."
)


def _clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SolvedView(discord.ui.View):
    """ "This solved it" under a follow-up answer (Work OS only lets the asker use it)."""

    def __init__(self, handoff: Handoff, done: bool = False):
        super().__init__(timeout=None)
        self.handoff = handoff
        if done:
            self.solved.disabled = True
            self.solved.label = "Solved"

    @discord.ui.button(
        label="This solved it", style=discord.ButtonStyle.success, custom_id="gab_faq:solved"
    )
    async def solved(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.handoff.on_solved(interaction)


class Handoff:
    def __init__(self, answerer):
        self.a = answerer

    @property
    def bridge(self):
        return self.a.workos

    @property
    def me(self):
        return self.a.bot.user

    def start(self) -> None:
        if hasattr(self.a.bot, "add_view"):
            self.a.bot.add_view(SolvedView(self))

    # --- a message in a handoff channel ---

    async def handle(self, message, mapped: dict) -> bool:
        if message.author.bot or getattr(message, "webhook_id", None):
            return False
        content = message.content or ""
        if PLUS_ONE_RE.match(content) or is_sensitive(content):
            return False  # +1s belong to the doubt; sensitive text is the app's to remove
        channel = message.channel
        is_thread = isinstance(channel, discord.Thread)
        starter = is_thread and message.id == channel.id
        mentioned = calls_bot(message, self.me)
        unresolved = "unanswered"
        if (is_thread and not starter) or message.reference is not None:
            context = await self.bridge.context(message, mentioned)
            if context is None:
                return False  # unknown whether it belongs to a doubt: never risk a double reply
            if context.get("doubt"):
                return await self._followup(message, context, mentioned)
            if is_thread and not starter:
                if not mentioned:
                    last = [m async for m in channel.history(limit=1, before=message)]
                    if not last or last[0].author != self.me:
                        return False  # a person is handling this thread
                unresolved = "followup"
            elif getattr(getattr(message.reference.resolved, "author", None), "id", None) == (
                self.me.id
            ):
                unresolved = "followup"  # a reply to Gigi's own answer
        question = strip_bot_call(content, self.me, message.guild)
        if not question:
            if getattr(message, "attachments", None) and unresolved == "unanswered":
                # A screenshot-only question: a person must see it.
                return await self._hand_off(message, "", self._role(channel), "unanswered")
            from .discord_answers import GREETING

            await message.reply(GREETING, allowed_mentions=allowed_mentions())
            return True
        role = self._role(channel)
        small_talk = unresolved == "unanswered" and is_small_talk(question)  # never a doubt
        if not mapped.get("faq_enabled", False):
            if unresolved == "followup" or small_talk:
                return False
            return await self._hand_off(message, question, role, "not_enabled")
        try:
            answer = await self.a._answer(message, question, role)
        except Busy:
            if small_talk:
                return False
            return await self._hand_off(message, question, role, "faq_limit")
        if answer.outcome == "limited":  # model quota, per-minute cap, too long: post nothing
            if small_talk:
                return False
            return await self._hand_off(message, question, role, "faq_limit")
        if answer.needs_escalation:
            reason = "repeat" if answer.via == REPEAT_VIA else unresolved
            return await self._hand_off(message, question, role, reason, answer)
        return await self._answer_first(message, question, role, answer, mentioned)

    def _role(self, channel) -> str:
        own, parent = channel_keys(channel)
        return self.a.settings.discord.role_for_channel(*own, *parent)

    async def _record(self, message, role: str, question: str, answer: Answer) -> None:
        try:
            await asyncio.to_thread(
                self.a.question_log.record,
                platform="discord",
                channel=str(message.channel.id),
                user=str(message.author.id),
                role=role,
                question=redact_secrets(question),
                answer=answer,
            )
        except OSError:
            log.exception("[FAQ] Could not log question %s", message.id)

    def _faq_body(
        self, message, kind: str, question: str, answer: Answer, classification: dict, **extra
    ) -> dict:
        channel = message.channel
        author = message.author
        body = {
            "kind": kind,
            "doubt_id": None,
            "request_id": None,
            "guild_id": str(message.guild.id),
            "channel_id": str(channel.id),
            "thread_id": str(channel.id) if isinstance(channel, discord.Thread) else None,
            "message_id": str(message.id),
            "jump_url": message.jump_url,
            "asker_discord_id": str(author.id),
            "asker_name": str(getattr(author, "display_name", None) or author)[:100],
            "author_discord_id": str(author.id),
            "mentions_bot": False,
            "question": _clip(redact_secrets(question), QUESTION_LIMIT),
            "answer": _clip(answer.text, ANSWER_LIMIT),
            "answer_message_id": None,
            "outcome": answer.outcome,
            "route": answer.route or None,
            "classification": classification,
            "sources": list(answer.sources),
            "answered_at": _now(),
        }
        body.update(extra)
        return body

    async def _post(self, message, answer: Answer, view=None) -> list:
        from .discord_answers import announcements_link

        text = format_reply(
            answer,
            "",
            self.a.settings.environment,
            support=self.a.settings.support,
            announcements=announcements_link(message.channel),
        )
        chunks = split_message(text, DISCORD_LIMIT)
        posted = []
        for i, chunk in enumerate(chunks):
            extra = {"view": view} if view is not None and i == len(chunks) - 1 else {}
            posted.append(await message.reply(chunk, allowed_mentions=allowed_mentions(), **extra))
        return posted

    async def _answer_first(self, message, question, role, answer: Answer, mentioned) -> bool:
        """A new question Gigi answered (or replied to without needing a person)."""
        if answer.outcome not in HELPFUL_OUTCOMES:
            await self._post(message, answer)  # clarification, small talk...: as today
            await self._record(message, role, question, answer)
            return True
        classification = self.bridge.classification(
            message.channel, question, answer.suggested_route
        )
        body = self._faq_body(
            message, "first", question, answer, classification, mentions_bot=mentioned
        )
        # Report first: a late report (Work OS already took the message in) must not be posted.
        result = await self.bridge.send_faq_answer(body, keep=False)
        if result is not None and result.get("post") is False:
            log.info("[FAQ] Answer to %s logged only: Work OS already has a doubt", message.id)
            await self._record(message, role, question, answer)
            return True
        posted = await self._post(message, answer, self.a.followup.reply_view())
        if posted and posted[0] is not None:
            body["answer_message_id"] = str(posted[0].id)
        await self.bridge.send_faq_answer(body)
        await self._record(message, role, question, answer)
        return True

    async def _hand_off(
        self,
        message,
        question: str,
        role: str,
        reason: str,
        answer: Answer | None = None,
        faq_answer_message_id=None,
    ) -> bool:
        """Give the question to Work OS as a doubt; nothing is posted in Discord."""
        classification = self.bridge.classification(
            message.channel, question, answer.suggested_route if answer else ""
        )
        payload = doubt_payload(
            guild_id=message.guild.id,
            channel=message.channel,
            message_id=message.id,
            jump_url=message.jump_url,
            author=message.author,
            content=question,
            ai_attempt=answer.text if answer else "",
            lane=classification["category"],
            source="gigi_card",
            raised_at=message.created_at,
            handoff_reason=reason,
            classification=classification,
            faq_answer_message_id=faq_answer_message_id,
            attachments=getattr(message, "attachments", ()),
        )
        result = await self.bridge.send_doubt(payload)
        logged = answer or Answer("", "needs_human")
        logged.via = f"handoff: {reason}"
        await self._record(message, role, question, logged)
        return result is not None

    async def ask_person(self, question_message, answer_text: str, answer_message_id) -> bool:
        """ "Didn't help? Ask a person" under a Gigi answer in a handoff channel."""
        question = strip_bot_call(question_message.content, self.me, question_message.guild)
        if is_sensitive(question):
            return False
        answer = Answer(answer_text, "needs_human", escalation_reason="the answer didn't help")
        return await self._hand_off(
            question_message,
            question,
            self._role(question_message.channel),
            "ask_person",
            answer,
            faq_answer_message_id=answer_message_id,
        )

    # --- follow-ups on a doubt (contract 1.4 rule) ---

    async def _followup(self, message, context: dict, mentioned: bool) -> bool:
        doubt = context["doubt"]
        question = strip_bot_call(message.content, self.me, message.guild)
        if not question:
            return False
        if not context.get("gigi_may_answer"):
            return False  # taken, answered or closed: the people handle it
        asker = context.get("asker_discord_id") or doubt.get("asker_discord_id")
        if context.get("reason") != "staff_request" and (  # only the asker's own follow-up
            asker is None or str(asker) == str(message.author.id)
        ):
            await self._reclassify(
                message, doubt, self.bridge.classification(message.channel, question)
            )
        role = self._role(message.channel)
        try:
            answer = await self.a._answer(message, question, role, repeats=False)
        except Busy:
            return False
        if answer.outcome not in HELPFUL_OUTCOMES:
            return False  # already in the doubt's conversation; never a second doubt
        kind = "staff_request" if context.get("reason") == "staff_request" else "followup"
        classification = self.bridge.classification(
            message.channel, question, answer.suggested_route
        )
        body = self._faq_body(
            message,
            kind,
            question,
            answer,
            classification,
            doubt_id=str(doubt["id"]),
            mentions_bot=mentioned,
        )
        result = await self.bridge.send_faq_answer(body, keep=False)
        if not result or not result.get("post"):
            return False  # taken during the model call, or Work OS unreachable
        posted = await self._post(message, answer, SolvedView(self) if kind == "followup" else None)
        if posted and posted[0] is not None:
            body["answer_message_id"] = str(posted[0].id)
        await self.bridge.send_faq_answer(body)
        await self._record(message, role, question, answer)
        return True

    async def _reclassify(self, message, doubt: dict, classification: dict) -> None:
        """Tell Work OS when a follow-up points to a specific, different category."""
        category = classification["category"]
        support = self.a.settings.support
        if category in ("other", support.default_route) or category == doubt.get("category"):
            return
        try:
            await self.bridge.client.classify_doubt(str(doubt["id"]), classification)
        except WorkOSError as e:
            log.warning("[WorkOS] Reclassification of doubt %s failed: %s", doubt.get("id"), e)

    async def on_solved(self, interaction: discord.Interaction) -> None:
        reply = interaction.message
        ref = getattr(reply, "reference", None)
        if reply is None or ref is None or not ref.message_id:
            await interaction.response.send_message(
                "I couldn't find the question this answers.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.bridge.client.faq_feedback(
                {
                    "channel_id": str(reply.channel.id),
                    "message_id": str(ref.message_id),
                    "helpful": True,
                    "actor_discord_id": str(interaction.user.id),
                }
            )
        except WorkOSError as e:
            text = (
                "Only the person who asked can use this button."
                if e.reason == "not_asker" or e.status == 403
                else "I couldn't reach Work OS. Please try the button again."
            )
            await interaction.followup.send(text, ephemeral=True)
            return
        try:
            await reply.edit(view=SolvedView(self, done=True))
        except discord.HTTPException:
            log.warning("[FAQ] Doubt closed, but the button on %s was not updated", reply.id)
        await interaction.followup.send("Great, we've closed it.", ephemeral=True)

    # --- "Ask Gigi" from Work OS (outbox action faq_request) ---

    async def faq_request(self, p: dict) -> None:
        question = str(p.get("question") or "").strip()
        request_id, doubt_id = str(p["request_id"]), str(p["doubt_id"])
        if not question or is_sensitive(question):
            return  # nothing Gigi may send to its model: acked, Work OS's request expires
        target = await self.bridge._channel(p.get("thread_id") or p["channel_id"])
        try:
            answer = await self.a.executor.answer(
                partial(
                    answer_as_user, self.a.brain, f"workos:{request_id}", question, "unknown", []
                ),
                user=f"workos:{doubt_id}",
                conversation=f"workos:{doubt_id}",
            )
        except Busy:
            raise OutboxFailure("busy; try again") from None
        except Exception:
            log.exception("[FAQ] Ask Gigi request %s failed; reported as no answer", request_id)
            answer = None
        helpful = answer is not None and answer.outcome in HELPFUL_OUTCOMES
        body = {
            "kind": "staff_request",
            "doubt_id": doubt_id,
            "request_id": int(request_id),
            "guild_id": str(getattr(getattr(target, "guild", None), "id", "") or "") or None,
            "channel_id": str(p["channel_id"]),
            "thread_id": str(p["thread_id"]) if p.get("thread_id") else None,
            # An Ask Gigi request has no Discord message: the request id keys its log row.
            "message_id": request_id,
            "question": _clip(redact_secrets(question), QUESTION_LIMIT),
            "outcome": answer.outcome if helpful else "handed_off",
            "classification": self.bridge.classification(
                target, question, answer.suggested_route if answer else ""
            ),
            "answered_at": _now(),
        }
        if helpful:
            body.update(answer=_clip(answer.text, ANSWER_LIMIT), sources=list(answer.sources))
            body["route"] = answer.route or None
        try:
            result = await self.bridge.client.faq_answer(body)
        except WorkOSError as e:
            raise OutboxFailure(f"answer report failed ({e.reason or e.status})") from None
        if not helpful or not (isinstance(result, dict) and result.get("post")):
            return
        text = format_reply(
            answer, "", self.a.settings.environment, support=self.a.settings.support
        )
        chunks = split_message(text, DISCORD_LIMIT)
        reply_to = None
        reply_id = p.get("reply_to_message_id") or p.get("message_id")
        if not p.get("thread_id") and reply_id:
            reply_to = await target.fetch_message(int(reply_id))
        first = None
        for i, chunk in enumerate(chunks):
            if reply_to is not None and i == 0:
                sent = await reply_to.reply(chunk, allowed_mentions=allowed_mentions())
            else:
                sent = await target.send(chunk, allowed_mentions=allowed_mentions())
            first = first or sent
        if first is not None:
            body["answer_message_id"] = str(first.id)
            await self.bridge.send_faq_answer(body)

    # --- /throttle-request and /task-issue ---

    async def support_command(
        self, interaction, *, kind: str, title: str, route: str, content: str
    ) -> str | None:
        """Hand a support command to Work OS. Returns the text for the ephemeral confirmation, or
        None when it could not be sent."""
        if is_sensitive(content):
            return SENSITIVE_REFUSAL
        channel = interaction.channel
        guild_id = interaction.guild.id
        classification = self.bridge.classification(
            channel, f"{title}\n{content}", "throttle" if kind == "throttle" else route
        )
        payload = doubt_payload(
            guild_id=guild_id,
            channel=channel,
            message_id=interaction.id,  # a slash command has no message: the interaction id
            jump_url=f"https://discord.com/channels/{guild_id}/{channel.id}",
            author=interaction.user,
            content=content,
            ai_attempt="",
            lane=classification["category"],
            source="throttle_request" if kind == "throttle" else "task_issue",
            raised_at=interaction.created_at,
            title=title,
            handoff_reason="support_command",
            classification=classification,
        )
        result = await self.bridge.send_doubt(payload)
        if result is None:
            return None
        ticket = result.get("ticket")
        return f"Sent to the team as **{ticket}**. They'll reply here." if ticket else SENT
