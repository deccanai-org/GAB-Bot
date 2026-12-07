"""Staff-card buttons and the events they send to Work OS: Claim, Can't answer, Open in Work OS,
Mark as answered (card only, nothing sent) and human-reply detection (replied)."""

import asyncio
from types import SimpleNamespace

from gab_faq.config import Settings, WorkOSSettings
from gab_faq.followup import CardView, read_card
from gab_faq.tickets import Ticket
from gab_faq.workos_bridge import WorkOSBridge

from . import test_followup as f
from .test_workos_intake import FakeClient, settle

APP = "https://app.test"


def setup(tmp_path, cards=(), question_channel=None, doubt_id="d-9", client=None, app=APP):
    channel = question_channel or f.FakeChannel(11, "support")
    followup, unanswered = f.make(tmp_path, list(cards), channel)
    client = client or FakeClient()
    settings = Settings(workos=WorkOSSettings(enabled=True), workos_app_base=app)
    followup.workos = WorkOSBridge(followup.bot, settings, client, followup.tickets)
    if doubt_id:  # the card was reported earlier; its ticket knows the doubt
        followup.tickets.record(Ticket(11, 100, 42, 13, 5100, 1, "open"))
        followup.tickets.set_doubt_id(11, 100, doubt_id)
    return followup, unanswered, client


class Response:
    def __init__(self):
        self.sent, self.deferred, self.edited = [], False, None

    async def send_message(self, content, ephemeral=False):
        self.sent.append((content, ephemeral))

    async def defer(self, ephemeral=False):
        self.deferred = True

    async def edit_message(self, **kwargs):
        self.edited = kwargs


class Followups:
    def __init__(self):
        self.sent = []

    async def send(self, content, ephemeral=False):
        self.sent.append((content, ephemeral))


def press(followup, card_message, button):
    """Click a card button by its custom_id, as Discord would after a restart."""
    interaction = SimpleNamespace(
        message=card_message, user=f.STAFF, response=Response(), followup=Followups()
    )
    view = CardView(followup, doubt_id="")
    callback = next(c for c in view.children if c.custom_id == f"gab_faq:{button}").callback

    async def scenario():
        await callback(interaction)
        await settle(followup.workos)

    asyncio.run(scenario())
    return interaction


def labels(view):
    return [(c.label, getattr(c, "url", None), c.disabled) for c in view.children]


def test_card_shows_work_os_buttons_only_once_linked(tmp_path):
    followup, _, _ = setup(tmp_path, doubt_id=None)
    assert [c.label for c in followup.card_view().children] == ["Mark as answered"]
    linked = followup.card_view("d 9")
    assert labels(linked) == [
        ("Mark as answered", None, False),
        ("Claim", None, False),
        ("Can't answer", None, False),
        ("Open in Work OS", f"{APP}/discord-doubts?doubt=d%209", False),
    ]
    done = labels(followup.card_view("d-9", answered=True))
    assert done[0] == ("Answered", None, True) and done[1][2] and done[2][2] and not done[3][2]


def test_no_link_without_an_app_base_and_registration_keeps_every_handler(tmp_path):
    followup, _, _ = setup(tmp_path, doubt_id=None, app="")
    assert "Open in Work OS" not in [c.label for c in followup.card_view("d-9").children]
    registered = CardView(followup, doubt_id="")  # what start() registers for restarts
    assert {c.custom_id for c in registered.children} == {
        "gab_faq:mark_answered",
        "gab_faq:claim",
        "gab_faq:cant_answer",
    }


def test_claim_and_cant_answer_post_events_with_the_pressers_id(tmp_path):
    card = f.card(11, 100, 5)
    followup, _, client = setup(tmp_path, [card])
    claimed = press(followup, card, "claim")
    escalated = press(followup, card, "cant_answer")
    assert client.events == [("d-9", "claimed", "7"), ("d-9", "escalated", "7")]
    assert claimed.response.deferred and "picking this up" in claimed.followup.sent[0][0]
    assert escalated.followup.sent[0][1] is True  # private to the presser


def test_pressing_on_an_unlinked_card_or_with_work_os_down_says_so(tmp_path):
    card = f.card(11, 100, 5)
    followup, _, client = setup(tmp_path, [card], doubt_id=None)
    followup.tickets.record(Ticket(11, 100, 42, 13, 5100, 1, "open"))
    unlinked = press(followup, card, "claim")
    assert "isn't linked" in unlinked.response.sent[0][0] and client.events == []

    followup.tickets.set_doubt_id(11, 100, "d-9")
    client.fail.add("post_event")
    down = press(followup, card, "claim")
    assert "couldn't reach Work OS" in down.followup.sent[0][0]


def test_buttons_survive_a_restart_because_the_ticket_store_holds_the_doubt(tmp_path):
    card = f.card(11, 100, 5)
    setup(tmp_path, [card])  # first process: ticket + doubt id written to disk
    followup, _, client = setup(tmp_path, [card], doubt_id=None)  # "restarted" process
    press(followup, card, "claim")
    assert client.events == [("d-9", "claimed", "7")]


def test_mark_as_answered_only_marks_the_card_and_keeps_the_link(tmp_path):
    card = f.card(11, 100, 5)
    followup, _, client = setup(tmp_path, [card])
    interaction = press(followup, card, "mark_answered")
    assert client.events == []  # the button never resolves the Work OS doubt
    view = interaction.response.edited["view"]
    assert [c.label for c in view.children][-1] == "Open in Work OS"
    assert followup.tickets.counts() == {"answered": 1}


def test_mark_as_answered_without_a_doubt_sends_nothing(tmp_path):
    card = f.card(11, 100, 5)
    followup, _, client = setup(tmp_path, [card], doubt_id=None)
    followup.tickets.record(Ticket(11, 100, 42, 13, 5100, 1, "open"))
    press(followup, card, "mark_answered")
    assert client.events == []


def test_human_reply_posts_replied_once_with_the_responders_id(tmp_path):
    question = f.FakeMessage(100, f.ASKER, "q")
    reply = f.FakeMessage(
        101, f.STAFF, "the deadline is Friday", reference=SimpleNamespace(message_id=100)
    )
    asker_again = f.FakeMessage(102, f.ASKER, "thanks", reference=SimpleNamespace(message_id=100))
    followup, unanswered, client = setup(
        tmp_path,
        [f.card(11, 100, 90)],
        f.FakeChannel(11, "support", [question, reply, asker_again]),
    )

    async def scenario():
        await followup.check_once()
        await followup.check_once()  # the card is already answered: nothing more is sent
        await settle(followup.workos)

    asyncio.run(scenario())
    assert client.events == [("d-9", "replied", "7")]
    assert client.details == [{"text": "the deadline is Friday", "from_asker": False}]
    card = unanswered.messages[0]
    assert read_card(card).status == "answered"
    assert [c.label for c in card.edits[-1]["view"].children][-1] == "Open in Work OS"


def test_replied_text_is_capped_and_redacted(tmp_path):
    question = f.FakeMessage(100, f.ASKER, "q")
    long = f.FakeMessage(
        101,
        f.STAFF,
        "x" * 1500 + " sk-abcdefghijklmnopqrstuvwxyz123456",
        reference=SimpleNamespace(message_id=100),
    )
    followup, _, client = setup(
        tmp_path, [f.card(11, 100, 90)], f.FakeChannel(11, "support", [question, long])
    )

    async def scenario():
        await followup.check_once()
        await settle(followup.workos)

    asyncio.run(scenario())
    assert client.details == [{"text": "x" * 1000, "from_asker": False}]


def test_the_bots_own_staff_reply_post_is_never_reported_as_replied(tmp_path):
    question = f.FakeMessage(100, f.ASKER, "q")
    own = f.FakeMessage(
        101,
        f.Person(999, "gigi", bot=True),
        "**priya**\nFriday\n-# Sent from WorkOS",
        reference=SimpleNamespace(message_id=100),
    )
    followup, _, client = setup(
        tmp_path, [f.card(11, 100, 5)], f.FakeChannel(11, "support", [question, own])
    )
    asyncio.run(followup.check_once())
    assert client.events == []


def test_asker_replies_alone_send_no_event(tmp_path):
    question = f.FakeMessage(100, f.ASKER, "q")
    own = f.FakeMessage(101, f.ASKER, "anyone?", reference=SimpleNamespace(message_id=100))
    followup, _, client = setup(
        tmp_path, [f.card(11, 100, 5)], f.FakeChannel(11, "support", [question, own])
    )
    asyncio.run(followup.check_once())
    assert client.events == []


def test_a_freshly_reported_card_gets_its_buttons_unless_already_answered(tmp_path):
    card = f.card(11, 100, 1)
    followup, unanswered, _ = setup(tmp_path, [card], doubt_id=None)
    asyncio.run(followup.link_card(unanswered, 5100, "d-9"))
    assert [c.label for c in card.edits[-1]["view"].children][1:] == [
        "Claim",
        "Can't answer",
        "Open in Work OS",
    ]
    answered = f.card(11, 200, 1, status="answered")
    unanswered.messages.append(answered)
    asyncio.run(followup.link_card(unanswered, answered.id, "d-2"))
    assert answered.edits == []
