"""Follow-ups on a Work OS doubt (contract 1.4): Gigi asks Work OS first, answers only while it may,
reports before posting, and never creates a second doubt."""

import asyncio
from types import SimpleNamespace

import pytest

from gab_faq.contracts import Answer
from gab_faq.workos import WorkOSError

from . import test_support as s
from .test_workos_handoff import NEEDS_PERSON, HandoffClient, Msg, settle, setup

DOUBT = {
    "id": "d-77",
    "ticket": "GAB-1042",
    "status": "OPEN",
    "taken": False,
    "category": "task_qc",
}


def context(may=True, reason="not_taken", category="task_qc"):
    return {"doubt": {**DOUBT, "category": category}, "gigi_may_answer": may, "reason": reason}


def followup(tmp_path, ctx, answer=None, text="and which model for multi-turn?", post=True, **kw):
    env = setup(tmp_path, answer, client=HandoffClient(context=ctx, post=post))
    message = Msg(text, env.ch.general, env.guild, env.client.calls, **kw)
    message.id = 2
    message.reference = SimpleNamespace(message_id=1, resolved=None)
    env.ch.general.messages[1] = Msg("where is my payout?", env.ch.general, env.guild)

    async def scenario():
        result = await env.answerer.handle(message)
        await settle(env.bridge)
        return result

    return env, message, asyncio.run(scenario())


def test_not_allowed_is_silent_without_a_model_call(tmp_path):
    env, message, handled = followup(tmp_path, context(may=False, reason="taken"))
    assert not handled and message.replies == [] and env.brain.calls == []
    assert env.client.doubts == [] and env.client.answers == []
    params = env.client.contexts[0]
    assert params["reply_to_message_id"] == "1" and params["mentions_bot"] == "false"


def test_allowed_answer_is_reported_before_it_is_posted(tmp_path):
    env, message, handled = followup(tmp_path, context())
    assert handled and len(message.replies) == 1
    assert env.client.calls == ["faq_answer", "post", "faq_answer"]
    first, second = env.client.answers
    assert first["kind"] == "followup" and first["doubt_id"] == "d-77"
    assert first["answer_message_id"] is None and second["answer_message_id"] == "5001"
    view = message.reply_kwargs[0]["view"]
    assert [c.custom_id for c in view.children] == ["gab_faq:solved"]
    assert env.client.doubts == []


def test_post_false_stays_silent(tmp_path):
    env, message, handled = followup(tmp_path, context(), post=False)
    assert not handled and message.replies == [] and len(env.client.answers) == 1


def test_no_helpful_answer_is_silent_and_never_a_second_doubt(tmp_path):
    env, message, handled = followup(tmp_path, context(), NEEDS_PERSON)
    assert not handled and message.replies == []
    assert env.client.doubts == [] and env.client.answers == []


def test_staff_mention_is_a_staff_request_without_the_solved_button(tmp_path):
    env, message, handled = followup(tmp_path, context(reason="staff_request"))
    assert handled and env.client.answers[0]["kind"] == "staff_request"
    assert "view" not in message.reply_kwargs[0]


def test_a_follow_up_with_a_new_category_reclassifies_the_doubt(tmp_path):
    env, _, _ = followup(tmp_path, context(), text="actually my batch 14 payment is still pending")
    ((doubt_id, classification),) = env.client.reclassified
    assert doubt_id == "d-77" and classification["category"] == "payment"


def test_only_the_askers_follow_up_reclassifies(tmp_path):
    other = {**context(), "asker_discord_id": "999"}
    env, _, _ = followup(tmp_path, other, text="actually my batch 14 payment is still pending")
    assert env.client.reclassified == []
    mine = {**context(), "asker_discord_id": "42"}
    env, _, _ = followup(tmp_path, mine, text="actually my batch 14 payment is still pending")
    assert [c["category"] for _, c in env.client.reclassified] == ["payment"]


@pytest.mark.parametrize(
    "ctx", [context(may=False, reason="taken"), context(reason="staff_request")]
)
def test_taken_doubts_and_staff_mentions_are_never_reclassified(tmp_path, ctx):
    env, _, _ = followup(tmp_path, ctx, text="actually my batch 14 payment is still pending")
    assert env.client.reclassified == []


def test_same_or_catch_all_category_is_not_resent(tmp_path):
    env, _, _ = followup(tmp_path, context(may=False), text="any update on this?")
    assert env.client.reclassified == []


def press_solved(env, user_id=42):
    reply = SimpleNamespace(
        id=5001, channel=env.ch.general, reference=SimpleNamespace(message_id=2), edits=[]
    )

    async def edit(**kwargs):
        reply.edits.append(kwargs)

    reply.edit = edit
    interaction = SimpleNamespace(
        message=reply,
        user=SimpleNamespace(id=user_id),
        response=s.FakeResponse(),
        followup=s.FakeFollowup(),
    )
    asyncio.run(env.answerer.handoff.on_solved(interaction))
    return interaction, reply


def test_this_solved_it_closes_the_doubt(tmp_path):
    env = setup(tmp_path)
    interaction, reply = press_solved(env)
    assert env.client.feedback == [
        {"channel_id": "10", "message_id": "2", "helpful": True, "actor_discord_id": "42"}
    ]
    assert interaction.followup.sent == [("Great, we've closed it.", True)]
    assert reply.edits[0]["view"].children[0].disabled


def test_this_solved_it_is_for_the_asker_only(tmp_path):
    env = setup(tmp_path)
    env.client.fail.add("faq_feedback")
    env.client.reasons["faq_feedback"] = "not_asker"
    interaction, reply = press_solved(env, user_id=7)
    assert interaction.followup.sent == [("Only the person who asked can use this button.", True)]
    assert reply.edits == []


def test_context_failure_is_silent(tmp_path):
    env = setup(tmp_path, Answer("Use v4.", "answered", ["A1"]))

    async def down(params):
        raise WorkOSError("timed out", None)

    env.client.doubt_context = down
    message = Msg("and v3?", env.ch.general, env.guild)
    message.reference = SimpleNamespace(message_id=1, resolved=None)
    assert not asyncio.run(env.answerer.handle(message))
    assert message.replies == [] and env.brain.calls == []
