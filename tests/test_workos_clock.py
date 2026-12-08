"""/clockin, /resume, /clockout and /break with a mocked Work OS: success, each 403 reason, timeout."""

import asyncio
from types import SimpleNamespace

import discord
import pytest

from gab_faq.clock import UNAVAILABLE, ClockDesk
from gab_faq.workos import WorkOSError

URL = "https://app.test/discord/clock?t=abc"


class Client:
    def __init__(self, link=None, pause=None, error=None):
        self.link = link or {"url": URL, "expires_at": "2026-12-01T10:05:00Z"}
        self.pause, self.error, self.calls = pause, error, []

    async def clock_link(self, user_id, action):
        self.calls.append(("link", user_id, action))
        if self.error:
            raise self.error
        return self.link

    async def clock_pause(self, user_id):
        self.calls.append(("pause", user_id))
        if self.error:
            raise self.error
        return self.pause


class Response:
    def __init__(self):
        self.sent, self.deferred = [], None

    async def send_message(self, content, ephemeral=False):
        self.sent.append((content, ephemeral))

    async def defer(self, ephemeral=False, thinking=False):
        self.deferred = (ephemeral, thinking)


class Followup:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


class Tree:
    def __init__(self):
        self.commands = {}

    def add_command(self, command):
        self.commands[command.name] = command


def setup(client):
    desk = ClockDesk(None, SimpleNamespace(client=client), clock=Clock())
    tree = Tree()
    desk.register(tree)
    return desk, tree


def use(tree, name):
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42), response=Response(), followup=Followup()
    )
    asyncio.run(tree.commands[name].callback(interaction))
    return interaction


def test_every_command_is_registered():
    _, tree = setup(Client())
    assert set(tree.commands) == {"clockin", "resume", "clockout", "break", "oncall", "rota"}


@pytest.mark.parametrize(
    "name, action, title",
    [
        ("clockin", "in", "Clock in to Work OS"),
        ("resume", "resume", "Resume work in Work OS"),
        ("clockout", "out", "Clock out of Work OS"),
    ],
)
def test_link_commands_reply_privately_with_a_link_button(name, action, title):
    client = Client()
    _, tree = setup(client)
    i = use(tree, name)
    assert client.calls == [("link", 42, action)]
    assert i.response.deferred == (True, True)
    ((_, kwargs),) = i.followup.sent
    assert kwargs["ephemeral"] is True and kwargs["embed"].title == title
    assert "Google" in kwargs["embed"].description and "5 minutes" in kwargs["embed"].description
    (button,) = kwargs["view"].children
    assert isinstance(button, discord.ui.Button) and button.url == URL


@pytest.mark.parametrize(
    "reason, words",
    [
        ("not_linked", "Link your Discord in Work OS first"),
        ("not_eligible", "isn't turned on for any of your projects"),
        ("not_registered", "contact an admin"),
    ],
)
@pytest.mark.parametrize("name", ["clockin", "resume", "clockout", "break"])
def test_each_403_reason_gets_a_clear_private_message(name, reason, words):
    _, tree = setup(Client(error=WorkOSError(f"HTTP 403 ({reason})", 403, reason)))
    i = use(tree, name)
    ((text, kwargs),) = i.followup.sent
    assert words in text and kwargs["ephemeral"] is True and "view" not in kwargs


@pytest.mark.parametrize("name", ["clockin", "resume", "clockout", "break"])
def test_timeouts_and_server_errors_give_a_generic_message(name):
    _, tree = setup(Client(error=WorkOSError("timed out after 3 attempt(s)")))
    ((text, kwargs),) = use(tree, name).followup.sent
    assert text == UNAVAILABLE and kwargs["ephemeral"] is True


def test_other_client_errors_name_the_reason_and_unreadable_answers_are_generic():
    _, tree = setup(Client(error=WorkOSError("HTTP 409", 409, "not_clocked_in")))
    assert "not clocked in" in use(tree, "break").followup.sent[0][0]
    _, tree = setup(Client(link={"url": "javascript:alert(1)"}))
    assert use(tree, "clockin").followup.sent[0][0] == UNAVAILABLE  # only https links are shown
    _, tree = setup(Client(link={"nope": 1}))
    assert use(tree, "clockin").followup.sent[0][0] == UNAVAILABLE


def test_break_replies_with_the_outcome_or_a_default():
    client = Client(pause={"message": "Break started at 3:05 PM <@5> @everyone"})
    _, tree = setup(client)
    i = use(tree, "break")
    assert client.calls == [("pause", 42)]
    text = i.followup.sent[0][0]
    assert text.startswith("Break started at 3:05 PM") and "<@5>" not in text
    assert i.followup.sent[0][1]["ephemeral"] is True
    _, tree = setup(Client(pause=None))
    assert "/resume" in use(tree, "break").followup.sent[0][0]


def test_per_user_cooldown_per_command():
    client = Client()
    desk, tree = setup(client)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42), response=Response(), followup=Followup()
    )
    run = asyncio.run
    run(tree.commands["clockin"].callback(interaction))
    again = SimpleNamespace(user=SimpleNamespace(id=42), response=Response(), followup=Followup())
    run(tree.commands["clockin"].callback(again))
    assert len(client.calls) == 1
    assert again.response.sent[0][1] is True and "wait" in again.response.sent[0][0]
    other_command = SimpleNamespace(
        user=SimpleNamespace(id=42), response=Response(), followup=Followup()
    )
    run(tree.commands["clockout"].callback(other_command))
    assert len(client.calls) == 2
    desk.clock.now += 11
    run(
        tree.commands["clockin"].callback(
            SimpleNamespace(user=SimpleNamespace(id=42), response=Response(), followup=Followup())
        )
    )
    assert len(client.calls) == 3


def test_end_to_end_with_the_real_client_against_a_local_work_os():
    from .test_workos import with_api

    async def scenario(client, api):
        desk = ClockDesk(None, SimpleNamespace(client=client))
        tree = Tree()
        desk.register(tree)
        results = []
        for name in ("clockin", "break"):
            i = SimpleNamespace(
                user=SimpleNamespace(id=42), response=Response(), followup=Followup()
            )
            await tree.commands[name].callback(i)
            results.append(i.followup.sent[0])
        return results, api.seen

    results, seen = asyncio.run(
        with_api(
            {
                "/discord/clock-links": [(403, {"reason": "not_linked"})],
                "/discord/clock/pause": [(200, {"message": "Break started."})],
            },
            scenario,
        )
    )
    assert "Link your Discord" in results[0][0] and results[1][0] == "Break started."
    assert seen[0][4] == {"discord_user_id": "42", "action": "in"}
