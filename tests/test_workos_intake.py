"""Reporting staff cards to Work OS, and naming on-duty people on them. The Work OS client is a
stand-in that records calls; Discord objects are the ones the other tests use."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import discord
import pytest

from gab_faq.config import Settings, WorkOSSettings
from gab_faq.contracts import Answer
from gab_faq.routing import SupportSettings, parse_contacts
from gab_faq.workos import WorkOSError
from gab_faq.workos_bridge import WorkOSBridge, build_workos, doubt_payload

from . import test_discord_answers as d
from . import test_support as s

RAISED = datetime(2026, 11, 29, 10, 30, tzinfo=timezone.utc)
SECRET = "sk-abcdefghijklmnopqrstuvwxyz123456"


class FakeClient:
    """Records every call; `fail` makes the named calls raise WorkOSError."""

    api_base = "https://workos.test"
    down = False

    def __init__(self, fail=(), people=None, doubt_id="d-77", reasons=None):
        self.fail, self.people, self.doubt_id = set(fail), people, doubt_id
        self.reasons = reasons or {}
        self.doubts, self.events, self.duty_calls = [], [], []
        self.details, self.known = [], []

    def _maybe_fail(self, name):
        if name in self.fail:
            raise WorkOSError(f"{name} failed", 403, self.reasons.get(name))

    async def create_doubt(self, payload):
        self._maybe_fail("create_doubt")
        self.doubts.append(payload)
        return {"id": self.doubt_id, "status": "open", "created": True}

    async def on_duty(self, channel_id, lane, timeout=5):
        self._maybe_fail("on_duty")
        self.duty_calls.append((channel_id, lane))
        return {"people": self.people if self.people is not None else []}

    async def post_event(self, doubt_id, kind, actor, detail=None):
        self._maybe_fail("post_event")
        self.events.append((doubt_id, kind, actor))
        self.details.append(detail)

    async def known_channels(self, channels, bot_user_id=None):
        self._maybe_fail("known_channels")
        self.known.append(channels)

    async def categories(self):
        return {"projects": []}

    async def channels(self):
        self._maybe_fail("channels")
        return [{"channel_id": "11", "kind": "doubts"}]

    async def close(self):
        pass


def wire(answerer, client, **workos):
    settings = Settings(workos=WorkOSSettings(enabled=True, **workos))
    bridge = WorkOSBridge(answerer.bot, settings, client, answerer.followup.tickets)
    answerer.workos = answerer.followup.workos = bridge
    return bridge


async def settle(bridge):
    await asyncio.gather(*bridge._tasks)


def question(channel, guild, text="where is my payout? " + SECRET):
    message = d.FakeMessage(text, channel, guild)
    message.created_at = RAISED
    return message


def handle(tmp_path, client, directory=None, **workos):
    brain = d.FakeBrain(Answer("A person has to look.", "needs_human", route="payment"))
    answerer, guild, ch = d.make(
        tmp_path,
        brain,
        directory=directory,
        support=SupportSettings(
            contacts=parse_contacts({"payment": {"name": "Amtul", "user_ids": ["111111111"]}})
        ),
    )
    bridge = wire(answerer, client, **workos)
    guild.id = 1
    message = question(ch.ask, guild)

    async def scenario():
        await answerer.handle(message)
        await settle(bridge)

    asyncio.run(scenario())
    return answerer, bridge, ch, message


def test_staff_card_is_reported_with_contract_fields_and_the_id_is_stored(tmp_path):
    client = FakeClient()
    answerer, _, ch, message = handle(tmp_path, client)
    ((payload,),) = [(p,) for p in client.doubts]
    card = ch.unanswered.messages[next(iter(ch.unanswered.messages))]
    assert payload["guild_id"] == "1"
    assert (payload["channel_id"], payload["message_id"]) == ("11", "1")
    assert payload["author_discord_id"] == "42" and payload["author_name"] == "sam"
    assert payload["lane"] == "payment" and payload["source"] == "gigi_card"
    assert payload["raised_at"] == RAISED.isoformat()
    assert payload["jump_url"] == message.jump_url
    assert payload["staff_card_channel_id"] == "13"
    assert payload["staff_card_message_id"] == str(card.id)
    assert payload["ai_attempt"] == "A person has to look."
    assert SECRET not in payload["content"] and "where is my payout?" in payload["content"]
    assert "thread_id" not in payload and "parent_channel_id" not in payload
    assert answerer.followup.tickets.doubt_id(11, 1) == "d-77"


def test_ai_attempt_is_redacted_and_omitted_when_empty():
    card = SimpleNamespace(id=5, channel=SimpleNamespace(id=13))
    channel = SimpleNamespace(id=11)
    args = dict(
        guild_id=1,
        channel=channel,
        message_id=2,
        jump_url="https://x",
        author=SimpleNamespace(id=3, display_name="Sam"),
        content="q",
        lane="",
        source="gigi_card",
        raised_at=RAISED,
        card=card,
    )
    payload = doubt_payload(**args, ai_attempt=f"your key {SECRET}")
    assert SECRET not in payload["ai_attempt"] and payload["lane"] == "any"
    assert payload["author_name"] == "Sam"
    assert "ai_attempt" not in doubt_payload(**args, ai_attempt="  ")


def test_a_thread_question_carries_thread_and_parent_ids():
    thread = object.__new__(discord.Thread)
    thread.id, thread.parent_id = 55, 11
    card = SimpleNamespace(id=5, channel=SimpleNamespace(id=13))
    payload = doubt_payload(
        guild_id=1,
        channel=thread,
        message_id=2,
        jump_url="https://x",
        author=SimpleNamespace(id=3),
        content="q",
        ai_attempt="",
        lane="task_qc",
        source="gigi_card",
        raised_at=RAISED,
        card=card,
    )
    assert (payload["channel_id"], payload["thread_id"], payload["parent_channel_id"]) == (
        "55",
        "55",
        "11",
    )


def test_work_os_failure_never_breaks_the_card_or_the_answer(tmp_path):
    amtul = d.FakeDMUser(111111111)
    client = FakeClient(fail={"create_doubt", "on_duty"})
    answerer, bridge, ch, message = handle(tmp_path, client, d.FakeDirectory(amtul))
    assert len(ch.unanswered.sent) == 1 and message.replies  # card posted, user answered
    assert len(amtul.sent) == 1  # fell back to the config contact's DM
    assert answerer.followup.tickets.doubt_id(11, 1) is None
    assert bridge.metrics.render().count("gab_workos_requests_failed_total 2") == 1


def test_on_duty_people_are_named_on_the_card_and_not_dmed_by_gigi(tmp_path):
    amtul = d.FakeDMUser(111111111)
    client = FakeClient(people=[{"user_id": "u1", "name": "Priya", "discord_user_id": "7"}])
    _, _, ch, _ = handle(tmp_path, client, d.FakeDirectory(amtul))
    ((_, kwargs),) = ch.unanswered.sent
    fields = {f.name: f.value for f in kwargs["embed"].fields}
    assert fields["Route to"] == "Priya (payment queries)"
    assert amtul.sent == []  # Work OS pings through its outbox
    assert client.duty_calls == [("11", "payment")]


def test_empty_on_duty_result_falls_back_to_the_config_contact(tmp_path):
    amtul = d.FakeDMUser(111111111)
    _, _, ch, _ = handle(tmp_path, FakeClient(people=[]), d.FakeDirectory(amtul))
    ((_, kwargs),) = ch.unanswered.sent
    assert {f.name: f.value for f in kwargs["embed"].fields}["Route to"].startswith("Amtul")
    assert len(amtul.sent) == 1


def test_switches_turn_reporting_and_on_duty_off_independently(tmp_path):
    client = FakeClient(people=[{"name": "Priya"}])
    handle(tmp_path, client, report_doubts=False, use_on_duty=False)
    assert client.doubts == [] and client.duty_calls == []


def test_integration_is_off_without_the_flag_or_the_key():
    assert build_workos(None, Settings(), None) is None
    on = Settings(workos=WorkOSSettings(enabled=True))
    assert build_workos(None, on, None) is None  # no key or base
    keyed = Settings(
        workos=WorkOSSettings(enabled=True),
        workos_api_key="wos_x",
        workos_api_base="https://api.test",
    )
    assert isinstance(build_workos(None, keyed, None), WorkOSBridge)


def support_run(tmp_path, client, call):
    desk, guild, ch, _ = s.setup(tmp_path)
    bridge = WorkOSBridge(
        desk.bot, Settings(workos=WorkOSSettings(enabled=True)), client, SimpleNamespace()
    )
    desk.workos = bridge
    guild.id = 1
    i = s.interaction(guild, ch["queries"])
    i.id, i.created_at = 9001, RAISED

    async def scenario():
        await call(desk, i)
        await settle(bridge)

    asyncio.run(scenario())
    return ch, i


@pytest.mark.parametrize("kind", ["throttle", "task_issue"], ids=["throttle_request", "task_issue"])
def test_support_requests_are_reported_with_their_source_and_lane(tmp_path, kind):
    client = FakeClient()
    if kind == "throttle":

        def call(desk, i):
            return desk.handle_throttle(i, "I run out of work " + SECRET, "4 per hour", None)

    else:

        def call(desk, i):
            return desk.handle_task_issue(i, "TASK-1", "Submit does nothing", None, [])

    ch, i = support_run(tmp_path, client, call)
    ((payload,),) = [(p,) for p in client.doubts]
    assert payload["source"] == ("throttle_request" if kind == "throttle" else "task_issue")
    assert payload["lane"] == "task_qc" and payload["message_id"] == "9001"
    assert payload["author_discord_id"] == "42" and SECRET not in payload["content"]
    assert payload["staff_card_channel_id"] == "6"
    assert payload["title"] in ("Throttle increase request", "Task issue report")
    assert i.followup.sent  # the asker still got the confirmation


def test_support_request_still_delivers_when_work_os_is_down(tmp_path):
    client = FakeClient(fail={"create_doubt", "on_duty"})
    ch, i = support_run(
        tmp_path, client, lambda desk, i: desk.handle_throttle(i, "need more tasks", None, None)
    )
    assert len(ch["staff"].sent) == 1 and i.followup.sent


def test_wrong_bot_on_intake_is_logged_and_never_breaks_the_card(tmp_path, caplog):
    client = FakeClient(fail={"create_doubt"}, reasons={"create_doubt": "wrong_bot"})
    answerer, bridge, ch, message = handle(
        tmp_path, client, d.FakeDirectory(d.FakeDMUser(111111111))
    )
    assert len(ch.unanswered.sent) == 1 and message.replies
    assert answerer.followup.tickets.doubt_id(11, 1) is None
    assert "served by another bot" in caplog.text
    assert "gab_workos_requests_failed_total 0" in bridge.metrics.render()


def test_not_registered_falls_back_to_the_config_contact(tmp_path):
    amtul = d.FakeDMUser(111111111)
    client = FakeClient(
        fail={"create_doubt", "on_duty"},
        reasons={"create_doubt": "not_registered", "on_duty": "not_registered"},
    )
    answerer, bridge, ch, _ = handle(tmp_path, client, d.FakeDirectory(amtul))
    assert len(amtul.sent) == 1 and len(ch.unanswered.sent) == 1
    assert bridge._unregistered_logged is True
