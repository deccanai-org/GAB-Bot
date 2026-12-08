"""Channels handed to the Work OS app (role: handoff): Gigi answers what it can, hands everything else
to Work OS as a doubt and posts nothing itself. Stand-in Discord objects and Work OS client."""

import asyncio
import time
from types import SimpleNamespace

import discord
import pytest

from gab_faq.classification import validate
from gab_faq.config import Settings, WorkOSSettings
from gab_faq.contracts import Answer
from gab_faq.handoff import Handoff
from gab_faq.operations import Busy
from gab_faq.replies import REPEAT_VIA
from gab_faq.search import THANKS_REPLY
from gab_faq.workos import WorkOSError
from gab_faq.workos_bridge import WorkOSBridge

from . import test_discord_answers as d
from . import test_support as s
from .test_workos_intake import RAISED, FakeClient, settle, wire

NEEDS_PERSON = Answer("A person has to look.", "needs_human", route="payment")


class HandoffClient(FakeClient):
    """Adds the handoff routes; `calls` keeps the order of every Work OS call and Discord post."""

    def __init__(self, context=None, post=True, down=(), **kw):
        super().__init__(**kw)
        self.context, self.post, self.down = context, post, set(down)
        self.answers, self.contexts, self.feedback, self.reclassified = [], [], [], []
        self.calls = []

    def _maybe_down(self, name):
        if name in self.down:
            raise WorkOSError(f"{name} timed out", None)

    async def create_doubt(self, payload):
        self._maybe_down("create_doubt")
        self.calls.append("doubt")
        result = await super().create_doubt(payload)
        return {**result, "ticket": "GAB-1042"}

    async def faq_answer(self, body):
        self._maybe_down("faq_answer")
        self.calls.append("faq_answer")
        self.answers.append(dict(body))
        return {"id": "a1", "doubt_id": body.get("doubt_id"), "created": True, "post": self.post}

    async def doubt_context(self, params):
        self.contexts.append(params)
        return self.context or {"doubt": None, "gigi_may_answer": True, "reason": "not_taken"}

    async def faq_feedback(self, body):
        self._maybe_fail("faq_feedback")
        self.feedback.append(body)
        return {"doubt_id": "d-77", "resolved": True}

    async def classify_doubt(self, doubt_id, classification):
        self.reclassified.append((doubt_id, classification))
        return {"applied": True}


class Msg(d.FakeMessage):
    """A question whose replies come back with ids, like discord.py's."""

    def __init__(self, content, channel, guild, calls=None, attachments=(), **kw):
        super().__init__(content, channel, guild, **kw)
        self.attachments = list(attachments)
        self.created_at = RAISED
        self.calls = calls

    async def reply(self, content, **kwargs):
        await super().reply(content, **kwargs)
        if self.calls is not None:
            self.calls.append("post")
        return SimpleNamespace(id=5000 + len(self.replies))


def setup(tmp_path, answer=None, role="handoff", faq_enabled=True, client=None):
    brain = d.FakeBrain(answer)
    answerer, guild, ch = d.make(tmp_path, brain)
    guild.id = 1
    client = client or HandoffClient()
    bridge = wire(answerer, client)
    bridge.handoff = answerer.handoff
    row = {"channel_id": str(ch.general.id), "kind": "doubts", "project_id": "p1"}
    row["faq_enabled"] = faq_enabled
    if role:
        row["role"] = role
    bridge._channels[str(ch.general.id)] = row
    observed = []
    answerer.topics.observe = lambda m: _record(observed, m)
    return SimpleNamespace(
        answerer=answerer,
        guild=guild,
        ch=ch,
        client=client,
        bridge=bridge,
        brain=brain,
        observed=observed,
    )


async def _record(seen, message):
    seen.append(message)
    return False


def ask(env, text="where is my payout for batch 14?", **kw):
    message = Msg(text, env.ch.general, env.guild, env.client.calls, **kw)

    async def scenario():
        result = await env.answerer.handle(message)
        await settle(env.bridge)
        return result

    return message, asyncio.run(scenario())


def test_role_is_read_from_the_channel_map(tmp_path):
    env = setup(tmp_path)
    assert env.bridge.is_handoff(env.ch.general)
    env.bridge._channels[str(env.ch.general.id)]["role"] = "intake"
    assert not env.bridge.is_handoff(env.ch.general)
    del env.bridge._channels[str(env.ch.general.id)]["role"]
    assert not env.bridge.is_handoff(env.ch.general)  # missing = intake
    assert not env.bridge.is_handoff(env.ch.ask)  # unmapped


def test_answered_question_is_replied_then_logged_as_first(tmp_path):
    env = setup(tmp_path)
    message, handled = ask(env, "which model do I use?")
    assert handled and len(message.replies) == 1
    assert "view" in message.reply_kwargs[0]  # "Didn't help? Ask a person"
    first, second = env.client.answers
    assert env.client.calls == ["faq_answer", "post", "faq_answer"]  # report before post
    assert first["kind"] == "first" and first["answer_message_id"] is None
    assert second["answer_message_id"] == "5001" and second["outcome"] == "answered"
    assert validate(first["classification"])
    assert env.client.doubts == [] and env.ch.unanswered.sent == []


def test_a_late_first_answer_is_not_posted(tmp_path):
    env = setup(tmp_path, client=HandoffClient(post=False))
    message, handled = ask(env, "which model do I use?")
    assert handled and message.replies == [] and len(env.client.answers) == 1


@pytest.mark.parametrize(
    ("answer", "faq_enabled", "reason"),
    [
        (NEEDS_PERSON, True, "unanswered"),
        (Answer("Model failed.", "error", escalation_reason="timeout"), True, "unanswered"),
        (None, False, "not_enabled"),
        (Answer("Asked again.", "needs_human", via=REPEAT_VIA), True, "repeat"),
    ],
)
def test_unresolved_questions_become_one_doubt_and_post_nothing(
    tmp_path, answer, faq_enabled, reason
):
    env = setup(tmp_path, answer, faq_enabled=faq_enabled)
    message, handled = ask(env)
    assert handled and message.replies == []
    ((payload,),) = [(p,) for p in env.client.doubts]
    assert payload["handoff_reason"] == reason and payload["source"] == "gigi_card"
    assert validate(payload["classification"])
    assert payload["classification"]["category"] == "payment" == payload["lane"]
    assert "staff_card_message_id" not in payload
    assert env.ch.unanswered.sent == [] and env.client.answers == []
    if reason == "not_enabled":
        assert env.brain.calls == [] and "ai_attempt" not in payload


def test_faq_limit_hands_off_without_any_reply_text(tmp_path):
    env = setup(tmp_path)

    async def busy(*args, **kwargs):
        raise Busy("You've asked a lot of questions today. Please contact the team.")

    env.answerer._answer = busy
    message, handled = ask(env)
    assert handled and message.replies == []
    assert env.client.doubts[0]["handoff_reason"] == "faq_limit"


def test_a_refused_doubt_is_logged_as_an_error_and_counted(tmp_path, caplog):
    env = setup(tmp_path, NEEDS_PERSON, client=HandoffClient(fail=["create_doubt"]))
    message, handled = ask(env)
    assert message.replies == [] and env.client.doubts == []
    assert "gab_workos_doubts_refused_total 1" in env.bridge.metrics.render()
    refused = [r for r in caplog.records if "refused and dropped" in r.getMessage()]
    assert refused and refused[0].levelname == "ERROR"


def test_screenshot_only_question_is_handed_off_with_its_attachments(tmp_path):
    env = setup(tmp_path)
    shot = SimpleNamespace(
        id=77, filename="shot.png", size=1234, content_type="image/png", url="https://cdn/x.png"
    )
    message, handled = ask(env, "", attachments=[shot])
    assert handled and message.replies == []
    doubt = env.client.doubts[0]
    assert doubt["handoff_reason"] == "unanswered"
    assert doubt["attachments"] == [
        {
            "id": "77",
            "filename": "shot.png",
            "size": 1234,
            "content_type": "image/png",
            "url": "https://cdn/x.png",
        }
    ]


def test_empty_message_without_attachments_still_gets_the_greeting(tmp_path):
    env = setup(tmp_path)
    message, handled = ask(env, "")
    assert handled and len(message.replies) == 1 and env.client.doubts == []


@pytest.mark.parametrize("limit", ["quota", "per_minute", "too_long"])
def test_limited_answers_from_the_real_guard_hand_off_as_faq_limit(tmp_path, limit):
    from gab_faq.config import SupportSettings
    from gab_faq.guard import GuardedEngine
    from gab_faq.model_limits import ModelLimits, ModelQuota

    env = setup(tmp_path)
    caps = ModelLimits(
        questions_per_day=1 if limit == "quota" else 20,
        questions_per_minute=1 if limit == "per_minute" else 3,
    )
    quota = ModelQuota(tmp_path / "usage.sqlite3", caps)
    if limit != "too_long":
        quota.reserve("discord:42")  # the asker has already used the allowance
    env.answerer.brain = GuardedEngine(env.brain, SupportSettings(), quota=quota, limits=caps)
    text = (
        "which model for product A? " + "x" * 3000
        if limit == "too_long"
        else "which model for product A?"
    )
    message, handled = ask(env, text)
    assert handled and message.replies == []
    assert env.brain.calls == []
    assert env.client.doubts[0]["handoff_reason"] == "faq_limit"


class Thread(discord.Thread):
    @property
    def parent(self):
        return self._parent


def test_unresolved_followup_outside_a_doubt_is_handed_off_as_followup(tmp_path):
    env = setup(tmp_path, NEEDS_PERSON)
    thread = object.__new__(Thread)
    thread.id, thread.parent_id, thread.name, thread._parent = (
        55,
        env.ch.general.id,
        "Q",
        env.ch.general,
    )
    bot_answer = SimpleNamespace(author=d.BOT_USER, content="Batch 14 is paid on Friday.")

    async def history(limit=1, before=None):
        yield bot_answer

    thread.history = history
    thread.typing = env.ch.general.typing
    message = Msg("and for batch 15?", thread, env.guild, env.client.calls)
    message.id = 56

    async def scenario():
        assert await env.answerer.handle(message)
        await settle(env.bridge)

    asyncio.run(scenario())
    assert env.client.contexts[0]["thread_id"] == "55"
    assert env.client.doubts[0]["handoff_reason"] == "followup" and message.replies == []


def test_ask_a_person_hands_off_with_the_answer_id(tmp_path):
    env = setup(tmp_path)
    question = Msg("which model do I use?", env.ch.general, env.guild)
    assert asyncio.run(env.answerer.escalate(question, "Use Flash.", "didn't help", 777))
    payload = env.client.doubts[0]
    assert payload["handoff_reason"] == "ask_person"
    assert payload["faq_answer_message_id"] == "777" and payload["ai_attempt"] == "Use Flash."


def test_ask_a_person_button_confirms_privately(tmp_path):
    env = setup(tmp_path)
    question = Msg("which model do I use?", env.ch.general, env.guild)
    env.ch.general.messages[question.id] = question
    reply = SimpleNamespace(
        id=777,
        content="Use Flash.",
        channel=env.ch.general,
        reference=SimpleNamespace(message_id=question.id, resolved=question),
    )

    async def edit(**kwargs):
        pass

    reply.edit = edit
    interaction = SimpleNamespace(
        message=reply, user=question.author, response=s.FakeResponse(), followup=s.FakeFollowup()
    )
    asyncio.run(env.answerer.followup.on_ask_person(interaction))
    assert interaction.followup.sent == [("Sent to the team. They'll reply here.", True)]
    assert env.client.doubts[0]["handoff_reason"] == "ask_person"


def test_ask_a_person_failure_does_not_point_to_the_team(tmp_path):
    env = setup(tmp_path, client=HandoffClient(fail=["create_doubt"]))
    question = Msg("which model do I use?", env.ch.general, env.guild)
    env.ch.general.messages[question.id] = question
    reply = SimpleNamespace(
        id=777,
        content="Use Flash.",
        channel=env.ch.general,
        reference=SimpleNamespace(message_id=question.id, resolved=question),
    )
    interaction = SimpleNamespace(
        message=reply, user=question.author, response=s.FakeResponse(), followup=s.FakeFollowup()
    )
    asyncio.run(env.answerer.followup.on_ask_person(interaction))
    ((text, _),) = interaction.followup.sent
    assert "team" not in text.lower() and "try this button again" in text


@pytest.mark.parametrize("kind", ["throttle", "task_issue"])
def test_support_commands_become_support_command_doubts(tmp_path, kind):
    desk, guild, ch, _ = s.setup(tmp_path)
    client = HandoffClient()
    bridge = WorkOSBridge(
        desk.bot, Settings(workos=WorkOSSettings(enabled=True)), client, SimpleNamespace()
    )
    bridge.handoff = Handoff(SimpleNamespace(workos=bridge, bot=desk.bot, settings=desk.settings))
    bridge._channels["1"] = {"channel_id": "1", "kind": "doubts", "role": "handoff"}
    desk.workos = bridge
    guild.id = 1
    i = s.interaction(guild, ch["queries"])
    i.id, i.created_at = 9001, RAISED
    if kind == "throttle":
        call = desk.handle_throttle(i, "I run out of work", "4 per hour", None)
    else:
        call = desk.handle_task_issue(i, "TASK-1", "Submit does nothing", None, [])
    asyncio.run(call)
    ((payload,),) = [(p,) for p in client.doubts]
    assert payload["handoff_reason"] == "support_command"
    assert payload["source"] == ("throttle_request" if kind == "throttle" else "task_issue")
    assert payload["message_id"] == "9001" and validate(payload["classification"])
    assert ch["staff"].sent == []  # no staff card
    assert i.followup.sent == [("Sent to the team as **GAB-1042**. They'll reply here.", True)]


def test_work_os_down_queues_the_handoff_and_retries_it(tmp_path):
    env = setup(tmp_path, NEEDS_PERSON, client=HandoffClient(down={"create_doubt"}))
    message, handled = ask(env)
    assert handled and message.replies == [] and env.client.doubts == []
    queue = env.bridge.queue
    assert queue.count() == 1
    queue.clock = lambda: time.time() + 60  # the retry time has come
    env.client.down.clear()
    asyncio.run(env.bridge.drain_queue())
    assert env.client.doubts[0]["handoff_reason"] == "unanswered" and queue.count() == 0


def test_queued_handoffs_wait_while_work_os_stays_down(tmp_path):
    env = setup(tmp_path, NEEDS_PERSON, client=HandoffClient(down={"create_doubt"}))
    ask(env)
    queue = env.bridge.queue
    queue.clock = lambda: time.time() + 60  # due, but not yet older than 24 h
    asyncio.run(env.bridge.drain_queue())
    assert queue.count() == 1 and queue.due() == []  # backed off


@pytest.mark.parametrize("text", ["+1", "same here!", "Me too.", "+ 1"])
def test_plus_ones_are_ignored(tmp_path, text):
    env = setup(tmp_path, NEEDS_PERSON)
    message, handled = ask(env, text)
    assert not handled and env.client.doubts == [] and env.brain.calls == []


def test_small_talk_is_never_handed_off_when_faq_is_off(tmp_path):
    env = setup(tmp_path, NEEDS_PERSON, faq_enabled=False)
    message, handled = ask(env, "ok")
    assert not handled and env.client.doubts == [] and message.replies == []


def test_small_talk_with_faq_on_gets_the_small_talk_reply_not_a_doubt(tmp_path):
    env = setup(tmp_path, Answer(THANKS_REPLY, "small_talk"))
    message, handled = ask(env, "thanks")
    assert handled and env.client.doubts == []
    assert len(message.replies) == 1 and THANKS_REPLY in message.replies[0]


def test_rate_limited_small_talk_is_not_a_doubt(tmp_path):
    env = setup(tmp_path, Answer("", "limited"))
    message, handled = ask(env, "thanks")
    assert not handled and env.client.doubts == [] and message.replies == []


def test_bot_and_webhook_messages_are_ignored(tmp_path):
    env = setup(tmp_path, NEEDS_PERSON)
    message = Msg("payout?", env.ch.general, env.guild)
    message.webhook_id = 123
    assert not asyncio.run(env.answerer.handle(message))
    message = Msg("payout?", env.ch.general, env.guild)
    message.author = SimpleNamespace(bot=True, id=7)
    assert not asyncio.run(env.answerer.handle(message))
    assert env.client.doubts == [] and env.brain.calls == []


def test_sensitive_question_is_left_to_the_app(tmp_path):
    env = setup(tmp_path, NEEDS_PERSON)
    message, handled = ask(env, "my account number is 50100234567890, payment missing")
    assert not handled and message.replies == []
    assert env.client.doubts == [] and env.brain.calls == [] and env.client.answers == []


def test_no_topic_cards_staff_cards_or_reminders_in_handoff_channels(tmp_path):
    env = setup(tmp_path, NEEDS_PERSON)
    ask(env, "when will batch 14 be paid?")
    assert env.observed == [] and env.ch.unanswered.sent == []
    assert env.answerer.followup.tickets.pending(50) == []  # nothing for the reminder to chase


def test_intake_channel_is_unchanged_apart_from_classification(tmp_path):
    env = setup(tmp_path, NEEDS_PERSON, role="intake")
    message, handled = ask(env)
    assert handled and len(env.ch.unanswered.sent) == 1  # staff card as before
    assert message.thread.sent and env.observed  # answer in the doubt thread, topic tracker as before
    payload = env.client.doubts[0]
    assert "handoff_reason" not in payload and validate(payload["classification"])
    assert payload["source"] == "gigi_card" and env.client.contexts == []


def test_a_reply_to_gigis_answer_outside_a_doubt_is_a_followup(tmp_path):
    env = setup(tmp_path, NEEDS_PERSON)
    answer = SimpleNamespace(id=900, author=d.BOT_USER, content="Use Flash.", reference=None)
    message = Msg("and for batch 15?", env.ch.general, env.guild, env.client.calls)
    message.reference = SimpleNamespace(message_id=900, resolved=answer, channel_id=10)
    env.ch.general.messages[900] = answer
    assert asyncio.run(env.answerer.handle(message))
    assert env.client.doubts[0]["handoff_reason"] == "followup"


class HistoryBrain(d.FakeBrain):
    def answer(self, question, role="unknown", history=None):
        self.history = history
        return super().answer(question, role, history)


def test_sensitive_earlier_messages_never_reach_the_model(tmp_path):
    env = setup(tmp_path)
    env.answerer.brain = brain = HistoryBrain()
    earlier = Msg("my OTP is 482913", env.ch.general, env.guild)
    earlier.id, earlier.reference = 900, None
    env.ch.general.messages[900] = earlier
    message = Msg("which model do I use?", env.ch.general, env.guild, env.client.calls)
    message.reference = SimpleNamespace(message_id=900, resolved=earlier, channel_id=10)
    asyncio.run(env.answerer.handle(message))
    assert brain.history == []
