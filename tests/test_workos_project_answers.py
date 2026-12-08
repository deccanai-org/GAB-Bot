"""Project approval gates answering, independently of the legacy GAB channel configuration."""

import asyncio

import discord
import pytest

from . import test_discord_answers as d
from .test_workos_intake import FakeClient, question, settle, wire


def setup(tmp_path, approval=None, **cfg):
    contact = d.FakeDMUser(111111111)
    brain = d.FakeBrain()
    answerer, guild, channels = d.make(
        tmp_path,
        brain,
        directory=d.FakeDirectory(contact),
        support=d.contacts(payment="<@111111111>"),
        only_in=["ask-the-bot"],
        **cfg,
    )
    guild.id = 1
    client = FakeClient()
    bridge = wire(answerer, client)
    row = {"channel_id": str(channels.general.id), "kind": "doubts", "project_id": "p-other"}
    if approval is not None:
        row["faq_enabled"] = approval
    bridge._channels[str(channels.general.id)] = row
    return answerer, guild, channels, client, bridge, brain, contact


def handle(answerer, bridge, message):
    async def scenario():
        result = await answerer.handle(message)
        await settle(bridge)
        return result

    return asyncio.run(scenario())


@pytest.mark.parametrize("approval", [None, False])
def test_unapproved_project_skips_models_and_gab_contacts(tmp_path, approval):
    answerer, guild, ch, client, bridge, brain, contact = setup(tmp_path, approval)
    message = question(ch.general, guild)
    assert handle(answerer, bridge, message)
    assert brain.calls == [] and contact.sent == []
    assert message.replies == [] and message.thread.name == message.content.splitlines()[0][:100]
    assert [text for text, _ in message.thread.sent] == ["Sent to the project team."]
    assert len(ch.unanswered.sent) == 1
    assert client.doubts[0]["channel_id"] == str(ch.general.id)
    assert "ai_attempt" not in client.doubts[0]
    assert "sk-" not in client.doubts[0]["content"]


def test_small_talk_in_an_unapproved_project_is_not_a_doubt(tmp_path):
    answerer, guild, ch, client, bridge, brain, contact = setup(tmp_path, False)
    message = question(ch.general, guild, "ok")
    assert not handle(answerer, bridge, message)
    assert message.replies == [] and client.doubts == [] and ch.unanswered.sent == []


def test_approved_project_uses_configured_engine_outside_gab_scope(tmp_path):
    answerer, guild, ch, client, bridge, brain, _ = setup(tmp_path, True)
    bridge._channels[str(ch.general.id)]["answer_mode"] = "asker"
    assert handle(answerer, bridge, question(ch.general, guild, "which model?"))
    assert brain.calls == [("which model?", "unknown")]
    assert ch.unanswered.sent == [] and client.doubts == []


def test_approved_project_answers_in_the_question_thread(tmp_path):
    answerer, guild, ch, client, bridge, brain, _ = setup(tmp_path, True)
    bridge._channels[str(ch.general.id)]["answer_mode"] = "asker"
    message = question(ch.general, guild, "which model?")
    assert handle(answerer, bridge, message)
    assert message.replies == []
    assert message.thread.name == "which model?" and len(message.thread.sent) == 1


def test_failed_delivery_does_not_claim_handoff_succeeded(tmp_path):
    answerer, guild, ch, _, bridge, brain, _ = setup(tmp_path, unanswered_channel="missing")
    message = question(ch.general, guild)
    assert handle(answerer, bridge, message)
    assert "couldn't send" in message.replies[0] and brain.calls == []


class Thread(discord.Thread):
    @property
    def parent(self):
        return self._parent

    def typing(self):
        return self._parent.typing()

    async def history(self, **kwargs):
        return
        yield


def test_thread_starter_routes_once_but_replies_do_not_create_new_doubts(tmp_path):
    answerer, guild, ch, client, bridge, brain, _ = setup(tmp_path)
    thread = object.__new__(Thread)
    thread.id, thread.parent_id, thread.name = 55, ch.general.id, "Question"
    thread._parent = ch.general
    starter = question(thread, guild)
    starter.id = thread.id
    assert bridge.doubt_channel(thread)["project_id"] == "p-other"
    assert handle(answerer, bridge, starter)
    reply = question(thread, guild, "More details")
    reply.id = 56
    assert not handle(answerer, bridge, reply)
    assert len(client.doubts) == 1 and brain.calls == []


def test_control_panel_mapping_does_not_enable_question_intake(tmp_path):
    answerer, guild, ch, _, bridge, brain, _ = setup(tmp_path)
    bridge._channels[str(ch.general.id)]["kind"] = "control_panel"
    assert not handle(answerer, bridge, question(ch.general, guild))
    assert brain.calls == []


def test_text_reply_is_left_with_existing_doubt(tmp_path):
    answerer, guild, ch, client, bridge, _, _ = setup(tmp_path)
    message = question(ch.general, guild)
    message.reference = object()
    assert not handle(answerer, bridge, message)
    assert client.doubts == []


def test_mentions_mode_sends_an_unmentioned_question_to_the_team(tmp_path):
    answerer, guild, ch, client, bridge, brain, _ = setup(tmp_path, True)
    message = question(ch.general, guild, "which model?")
    assert handle(answerer, bridge, message)
    assert brain.calls == [] and len(client.doubts) == 1
    assert [text for text, _ in message.thread.sent] == ["Sent to the project team."]


def test_mentions_mode_answers_a_mention(tmp_path):
    answerer, guild, ch, client, bridge, brain, _ = setup(tmp_path, True)
    message = question(ch.general, guild, "which model?")
    message.mentions = [answerer.bot.user]
    assert handle(answerer, bridge, message)
    assert brain.calls == [("which model?", "unknown")]


def _doubt_thread(ch, guild, asker):
    thread = object.__new__(Thread)
    thread.id, thread.parent_id, thread.name = 55, ch.general.id, "Question"
    thread._parent = ch.general
    starter = question(ch.general, guild, "first question")
    starter.id, starter.author = thread.id, asker
    ch.general.messages[starter.id] = starter
    return thread


class _Person:
    def __init__(self, id):
        self.id, self.bot, self.name, self.display_name, self.roles = id, False, f"p{id}", f"p{id}", []


@pytest.mark.parametrize("mode,author_is_asker,answered", [
    ("mentions", True, False),
    ("asker", True, True),
    ("asker", False, False),
])
def test_thread_follow_ups_follow_the_answer_mode(tmp_path, mode, author_is_asker, answered):
    answerer, guild, ch, client, bridge, brain, _ = setup(tmp_path, True)
    bridge._channels[str(ch.general.id)]["answer_mode"] = mode
    asker = _Person(7)
    thread = _doubt_thread(ch, guild, asker)
    follow_up = question(thread, guild, "which model?")
    follow_up.id = 56
    follow_up.author = asker if author_is_asker else _Person(8)
    assert handle(answerer, bridge, follow_up) is answered
    assert (brain.calls == [("which model?", "unknown")]) is answered
