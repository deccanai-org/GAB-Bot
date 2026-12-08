"""The Work OS outbox poller, the channel map, and the local-reminder switch. HTTP and Discord are
stand-ins; nothing is sent anywhere."""

import asyncio
from types import SimpleNamespace

import discord

from gab_faq.config import Settings, WorkOSSettings
from gab_faq.tickets import TicketStore
from gab_faq.workos import WorkOSError
from gab_faq.workos_bridge import (
    CHANNEL_PERMISSIONS,
    CURSOR_KEY,
    INSTALL_PERMISSIONS,
    WorkOSBridge,
    outbox_mentions,
    outbox_text,
)

from . import test_followup as f


def run(coro):
    return asyncio.run(coro)


def forbidden():
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")


class Message:
    def __init__(self, id=1, embeds=(), content="Question?\nmore", can_thread=True):
        self.id, self.embeds, self.replies, self.edits = id, list(embeds), [], []
        self.content, self.can_thread, self.thread = content, can_thread, None
        self.guild = SimpleNamespace(fetch_channel=self._no_thread)
        self.channel = None

    async def _no_thread(self, id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="nf"), "no thread")

    async def create_thread(self, name, **kwargs):
        if not self.can_thread:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="no"), "no threads")
        self.thread = Channel(self.id, name)
        return self.thread

    async def reply(self, text, **kwargs):
        self.replies.append((text, kwargs))

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class Channel:
    def __init__(self, id, name="chan", messages=()):
        self.id, self.name = id, name
        self.sent = []
        self.messages = {m.id: m for m in messages}

    async def send(self, text=None, **kwargs):
        self.sent.append((text, kwargs))

    async def fetch_message(self, id):
        return self.messages[id]


class User:
    def __init__(self, closed=False):
        self.closed, self.sent, self.attempts = closed, [], 0

    async def send(self, text, **kwargs):
        self.attempts += 1
        if self.closed:
            raise forbidden()
        self.sent.append((text, kwargs))


class Bot:
    def __init__(self, channels=(), users=None, guilds=()):
        self.channels = {c.id: c for c in channels}
        self.users = users or {}
        self.guilds = list(guilds)

    def get_channel(self, id):
        return self.channels.get(id)

    async def fetch_channel(self, id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")

    def get_user(self, id):
        return self.users.get(id)


class Api:
    """The outbox side of the Work OS client. `batches` are returned one per poll."""

    api_base = "https://workos.test"
    down = False

    def __init__(self, *batches, ack_fails=False, channels=None):
        self.batches, self.ack_fails, self.channel_rows = list(batches), ack_fails, channels
        self.polls, self.acks = [], []
        self.known, self.known_fails = [], []

    async def outbox(self, after, limit=50):
        self.polls.append(after)
        if not self.batches:
            return {"items": [], "next_after": after}
        batch = self.batches[0] if len(self.batches) == 1 else self.batches.pop(0)
        if isinstance(batch, Exception):
            raise batch
        return batch

    async def ack(self, delivered, failed):
        if self.ack_fails:
            raise WorkOSError("ack failed")
        self.acks.append((delivered, failed))

    async def known_channels(self, channels, bot_user_id=None):
        if self.known_fails:
            raise self.known_fails.pop(0)
        self.known.append(channels)

    async def categories(self):
        return {"projects": []}

    async def channels(self):
        if isinstance(self.channel_rows, Exception):
            raise self.channel_rows
        return self.channel_rows or []

    async def close(self):
        pass


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def item(id, action, payload):
    return {"id": id, "action": action, "payload": payload, "created_at": "2026-11-29T10:00:00Z"}


def batch(*items, next_after=None):
    return {"items": list(items), "next_after": next_after or str(items[-1]["id"])}


def bridge_for(tmp_path, api, bot=None, clock=None, **workos):
    settings = Settings(workos=WorkOSSettings(enabled=True, **workos))
    return WorkOSBridge(bot or Bot(), settings, api, TicketStore(tmp_path), clock=clock or Clock())


def poll(bridge):
    run(bridge.poll_outbox())


# --- text and mention safety ---


def test_outbox_text_removes_mass_role_and_stray_user_mentions():
    text = outbox_text("@everyone @HERE <@&5> <@99> and <@!7> look", ["7", "8"])
    assert "everyone" not in text.lower() and "@here" not in text.lower()
    assert "<@&5>" not in text and "<@99>" not in text
    assert text.startswith("<@8> ") and "<@!7>" in text and "<@7>" not in text
    mentions = outbox_mentions(["7", "8"])
    assert mentions.everyone is False and mentions.roles is False
    assert [u.id for u in mentions.users] == [7, 8] and outbox_mentions([]).users is False


# --- actions ---


def test_thread_message_goes_to_the_thread_pinging_only_the_listed_users(tmp_path):
    thread = Channel(55)
    api = Api(
        batch(
            item(
                1,
                "thread_message",
                {
                    "channel_id": "11",
                    "thread_id": "55",
                    "message_id": "1",
                    "text": "@everyone <@&5> please look",
                    "mention_user_ids": ["7"],
                },
            )
        )
    )
    poll(bridge_for(tmp_path, api, Bot([thread])))
    ((text, kwargs),) = thread.sent
    assert text == "<@7> please look" and kwargs["allowed_mentions"].everyone is False
    assert [u.id for u in kwargs["allowed_mentions"].users] == [7]
    assert api.acks == [([1], [])]


def test_thread_message_without_a_thread_opens_one_on_the_question(tmp_path):
    question = Message(900)
    channel = Channel(11, messages=[question])
    api = Api(
        batch(
            item(
                1,
                "thread_message",
                {"channel_id": "11", "message_id": "900", "text": "hi", "mention_user_ids": []},
            )
        )
    )
    poll(bridge_for(tmp_path, api, Bot([channel])))
    assert question.thread.name == "Question?" and question.thread.sent[0][0] == "hi"
    assert question.replies == [] and channel.sent == []


def test_thread_message_replies_to_the_question_when_discord_refuses_a_thread(tmp_path):
    question = Message(900, can_thread=False)
    channel = Channel(11, messages=[question])
    payload = {"channel_id": "11", "message_id": "900", "text": "hi", "mention_user_ids": []}
    poll(bridge_for(tmp_path, Api(batch(item(1, "thread_message", payload))), Bot([channel])))
    assert question.replies[0][0] == "hi" and channel.sent == []


def test_staff_reply_posts_name_text_and_footer_without_any_mentions(tmp_path):
    thread = Channel(55)
    api = Api(
        batch(
            item(
                1,
                "staff_reply",
                {
                    "channel_id": "11",
                    "thread_id": "55",
                    "message_id": "1",
                    "text": "Friday @everyone <@7> <@&5>",
                    "author_name": "**Priya** <@7>",
                    "event_id": "e1",
                },
            )
        )
    )
    poll(bridge_for(tmp_path, api, Bot([thread])))
    ((text, kwargs),) = thread.sent
    assert text == "**Priya @someone**\nFriday\n-# Sent from WorkOS"
    mentions = kwargs["allowed_mentions"]
    assert mentions.everyone is False and mentions.roles is False and mentions.users is False
    assert api.acks == [([1], [])]


def test_staff_reply_without_a_thread_posts_in_a_thread_on_the_question(tmp_path):
    question = Message(900)
    channel = Channel(11, messages=[question])
    payload = {"channel_id": "11", "thread_id": None, "message_id": "900", "text": "hi"}
    api = Api(batch(item(1, "staff_reply", {**payload, "author_name": "Priya"})))
    poll(bridge_for(tmp_path, api, Bot([channel])))
    assert question.thread.sent[0][0] == "**Priya**\nhi\n-# Sent from WorkOS"
    assert question.replies == [] and channel.sent == []


def test_staff_reply_failures_are_acked_as_failed(tmp_path):
    api = Api(
        batch(
            item(1, "staff_reply", {"channel_id": "11", "thread_id": "55", "text": "x"}),
            item(2, "staff_reply", {"channel_id": "11", "thread_id": "404", "text": "x"}),
        )
    )
    poll(bridge_for(tmp_path, api, Bot([Channel(55)])))
    ((delivered, failed),) = api.acks
    assert delivered == [1] and failed == [{"id": 2, "error": "Discord target not found"}]


def test_dm_is_sent_with_links_and_a_closed_dm_is_reported_as_failed(tmp_path):
    open_user, closed_user = User(), User(closed=True)
    api = Api(
        batch(
            item(
                1,
                "dm",
                {
                    "discord_user_id": "7",
                    "text": "A doubt needs you @everyone",
                    "links": {"discord": "https://d/x", "workos": "https://w/y"},
                },
            ),
            item(2, "dm", {"discord_user_id": "8", "text": "hello"}),
            next_after="2",
        )
    )
    bridge = bridge_for(tmp_path, api, Bot(users={7: open_user, 8: closed_user}))
    poll(bridge)
    ((text, kwargs),) = open_user.sent
    assert (
        "everyone" not in text and "Discord: https://d/x" in text and "Work OS: https://w/y" in text
    )
    assert kwargs["allowed_mentions"].users is False
    assert api.acks == [([1], [{"id": 2, "error": "DMs closed"}])]


def card_embed():
    embed = discord.Embed(title="Unanswered question")
    embed.add_field(name="Question", value="when?")
    embed.set_footer(text=f.card_footer(11, 100, 42))
    return embed


def test_card_update_edits_the_embed_field_and_keeps_the_buttons(tmp_path):
    card = Message(5100, [card_embed()])
    payload = {
        "staff_card_channel_id": "13",
        "staff_card_message_id": "5100",
        "status": "assigned",
        "tier": 2,
        "pinged": [{"name": "Priya"}, {"name": "Sam"}],
        "assignee": {"name": "Priya"},
        "overdue": True,
    }
    api = Api(batch(item(1, "card_update", payload), item(2, "card_update", payload)))
    poll(bridge_for(tmp_path, api, Bot([Channel(13, messages=[card])])))
    assert all(set(e) == {"embed"} for e in card.edits)  # no view argument: buttons untouched
    fields = [(x.name, x.value) for x in card.edits[-1]["embed"].fields]
    assert fields[0] == ("Question", "when?") and len(fields) == 2  # replaced, not duplicated
    assert fields[1] == (
        "Work OS",
        "Status: assigned | Tier: 2 | Pinged: Priya, Sam | Assignee: Priya | OVERDUE",
    )
    assert card.edits[-1]["embed"].footer.text == f.card_footer(11, 100, 42)


def test_control_panel_post_uses_the_registered_channel_else_the_configured_name(tmp_path):
    panel = Channel(77, "elsewhere")
    named = Channel(78, "gigi-updates")  # gab_faq.knowledge_updates.channel (default)
    guild = SimpleNamespace(text_channels=[named])
    post = batch(item(1, "control_panel_post", {"text": "<@5> @here Daily summary"}))

    registered = Api(post, channels=[{"channel_id": "77", "kind": "control_panel"}])
    bridge = bridge_for(tmp_path, registered, Bot([panel, named], guilds=[guild]))
    run(bridge.refresh_channels())
    poll(bridge)
    ((text, kwargs),) = panel.sent
    assert text == "Daily summary" and kwargs["allowed_mentions"].users is False
    assert named.sent == []

    fallback = Api(post)
    poll(bridge_for(tmp_path / "b", fallback, Bot([named], guilds=[guild])))
    assert [t for t, _ in named.sent] == ["Daily summary"]

    nowhere = Api(post)
    poll(bridge_for(tmp_path / "c", nowhere, Bot()))
    assert nowhere.acks[0][1] == [{"id": 1, "error": "control panel channel not found"}]


def test_unknown_malformed_and_refused_items_fail_without_stopping_the_rest(tmp_path):
    ok = Channel(55)
    api = Api(
        batch(
            item(1, "launch_rocket", {}),
            item(2, "thread_message", {"thread_id": "55"}),  # no text
            item(3, "thread_message", {"thread_id": "999", "text": "x"}),  # channel gone
            item(4, "thread_message", {"thread_id": "55", "text": "fine"}),
        )
    )
    poll(bridge_for(tmp_path, api, Bot([ok])))
    delivered, failed = api.acks[0]
    assert delivered == [4] and [e["id"] for e in failed] == [1, 2, 3]
    assert "unsupported action" in failed[0]["error"] and "malformed" in failed[1]["error"]
    assert "not found" in failed[2]["error"] and [t for t, _ in ok.sent] == ["fine"]


# --- cursor, acks, retries ---


def test_cursor_persists_across_restarts_and_is_sent_on_the_next_poll(tmp_path):
    ok = Channel(55)
    first = Api(batch(item(5, "thread_message", {"thread_id": "55", "text": "a"}), next_after="9"))
    poll(bridge_for(tmp_path, first, Bot([ok])))
    assert first.polls == [None] and TicketStore(tmp_path).cursor(CURSOR_KEY) == 9
    second = Api()
    poll(bridge_for(tmp_path, second, Bot([ok])))  # "restarted" bridge, same ticket store
    assert second.polls == [9]


def test_cursor_does_not_move_past_a_failed_item(tmp_path):
    api = Api(batch(item(5, "mystery", {}), next_after="9"))
    poll(bridge_for(tmp_path, api, Bot()))
    assert TicketStore(tmp_path).cursor(CURSOR_KEY) is None


def test_a_closed_dm_is_acked_failed_once_and_not_retried(tmp_path):
    api = Api(batch(item(5, "dm", {"discord_user_id": "7", "text": "x"}), next_after="9"))
    poll(bridge_for(tmp_path, api, Bot(users={7: User(closed=True)})))
    assert api.acks == [([], [{"id": 5, "error": "DMs closed"}])]
    assert TicketStore(tmp_path).cursor(CURSOR_KEY) == 9


def test_a_closed_dm_behind_a_held_cursor_is_re_acked_without_another_send(tmp_path):
    user = User(closed=True)
    dm = item(5, "dm", {"discord_user_id": "7", "text": "x"})
    # the mystery item holds the cursor
    api = Api(batch(dm, item(6, "mystery", {}), next_after="9"))
    bridge = bridge_for(tmp_path, api, Bot(users={7: user}))
    poll(bridge)
    poll(bridge)
    assert user.attempts == 1
    assert [f[0]["id"] for _, f in api.acks] == [5, 5] and all(e[0] == [] for e in api.acks)


def test_a_lost_ack_does_not_post_twice(tmp_path):
    ok = Channel(55)
    items = batch(item(1, "thread_message", {"thread_id": "55", "text": "once"}))
    api = Api(items, ack_fails=True)
    bridge = bridge_for(tmp_path, api, Bot([ok]))
    poll(bridge)
    assert TicketStore(tmp_path).cursor(CURSOR_KEY) is None  # not advanced without an ack
    api.ack_fails = False
    poll(bridge)  # the item comes back: only acknowledged now
    assert [t for t, _ in ok.sent] == ["once"] and api.acks == [([1], [])]
    assert TicketStore(tmp_path).cursor(CURSOR_KEY) == 1


def test_work_os_errors_on_poll_are_swallowed_and_mean_not_live(tmp_path):
    clock = Clock()
    api = Api(WorkOSError("down"))
    bridge = bridge_for(tmp_path, api, clock=clock)
    poll(bridge)
    assert bridge.live is False and api.acks == []
    run(bridge.tick())  # the periodic task never raises either


def test_live_means_recent_successful_polls(tmp_path):
    clock = Clock()
    bridge = bridge_for(tmp_path, Api(), clock=clock)
    assert bridge.live is False  # never polled
    poll(bridge)
    assert bridge.live is True
    clock.now += 76  # five missed 15 s polls
    assert bridge.live is False
    off = bridge_for(tmp_path / "x", Api(), clock=clock, outbox=False)
    run(off.tick())
    assert off.live is False and off.client.polls == []


# --- channel map ---


def test_channel_map_resolves_thread_parents_and_the_control_panel(tmp_path):
    rows = [
        {"channel_id": "11", "kind": "doubts", "project_id": "p1"},
        {"channel_id": "77", "kind": "control_panel"},
    ]
    clock = Clock()
    api = Api(channels=rows)
    bridge = bridge_for(tmp_path, api, clock=clock, channel_refresh_minutes=10)
    thread = object.__new__(discord.Thread)
    thread.id, thread.parent_id = 55, 11
    assert bridge.registered_channel_id(thread) == "11"  # before the map: parent id anyway
    run(bridge.refresh_channels_if_due())
    assert bridge.registered_channel_id(thread) == "11"
    assert bridge.registered_channel_id(SimpleNamespace(id=11)) == "11"
    assert bridge.control_panel_channel_id() == 77

    api.channel_rows = WorkOSError("down")  # a failed refresh keeps what is known
    clock.now += 5 * 60
    run(bridge.refresh_channels_if_due())  # not due yet: nothing happens
    clock.now += 6 * 60
    run(bridge.refresh_channels_if_due())
    assert bridge.control_panel_channel_id() == 77


# --- Gigi's own reminder ---


def overdue(tmp_path, live, flag=True):
    question = f.FakeMessage(100, f.ASKER, "q")
    followup, unanswered = f.make(
        tmp_path, [f.card(11, 100, minutes_ago=75)], f.FakeChannel(11, "support", [question])
    )
    clock = Clock()
    bridge = bridge_for(tmp_path / "wos", Api(), clock=clock, disable_local_reminder_when_live=flag)
    followup.workos = bridge
    if live:
        poll(bridge)

    async def scenario():
        await followup.check_once()

    run(scenario())
    return followup, unanswered


def test_local_reminder_is_skipped_only_while_the_outbox_is_live(tmp_path):
    _, unanswered = overdue(tmp_path / "a", live=True)
    assert unanswered.sent == [] and f.status_of(unanswered.messages[0]) == "open"

    _, unanswered = overdue(tmp_path / "b", live=False)  # never polled: not live
    assert len(unanswered.sent) == 1

    _, unanswered = overdue(tmp_path / "c", live=True, flag=False)  # switched off in config
    assert len(unanswered.sent) == 1


def test_reminder_resumes_when_the_outbox_stops_being_live(tmp_path):
    followup, unanswered = overdue(tmp_path, live=True)
    assert unanswered.sent == []
    followup.workos.clock = lambda: Clock.now + 3600  # Work OS has been silent for an hour
    run(followup.check_once())
    assert len(unanswered.sent) == 1


def test_reply_detection_keeps_working_while_the_outbox_is_live(tmp_path):
    question = f.FakeMessage(100, f.ASKER, "q")
    reply = f.FakeMessage(101, f.STAFF, "Friday", reference=SimpleNamespace(message_id=100))
    followup, unanswered = f.make(
        tmp_path, [f.card(11, 100, 75)], f.FakeChannel(11, "support", [question, reply])
    )
    followup.workos = bridge_for(tmp_path / "wos", Api())
    poll(followup.workos)
    run(followup.check_once())
    assert f.status_of(unanswered.messages[0]) == "answered" and unanswered.sent == []


def test_not_registered_is_a_single_warning_and_never_a_crash(tmp_path, caplog):
    api = Api(WorkOSError("HTTP 403 (not_registered)", 403, "not_registered"))
    bridge = bridge_for(tmp_path, api)
    poll(bridge)
    poll(bridge)
    run(bridge.tick())
    assert bridge.live is False and api.acks == []
    assert caplog.text.count("not registered in Work OS") == 1


# --- known channels (PUT /discord/known-channels) ---


class FakeText:
    def __init__(self, id, name, category=None, visible=True, lacking=()):
        self.id, self.name, self.visible, self.lacking = id, name, visible, set(lacking)
        self.category = SimpleNamespace(name=category) if category else None

    def permissions_for(self, me):
        have = {name: name not in self.lacking for name in CHANNEL_PERMISSIONS}
        return SimpleNamespace(**{**have, "view_channel": self.visible})


class FakeForum(FakeText):
    pass


def known_bridge(tmp_path, api, monkeypatch, *channels):
    monkeypatch.setattr(discord, "TextChannel", FakeText)
    monkeypatch.setattr(discord, "ForumChannel", FakeForum)
    voice = SimpleNamespace(id=9, name="vc")
    guild = SimpleNamespace(me=object(), channels=[*channels, voice])
    clock = Clock()
    clock.now = 1000.0
    return bridge_for(tmp_path, api, Bot(guilds=[guild]), clock=clock), clock


def test_known_channels_list_visible_text_and_forum_channels_only(tmp_path, monkeypatch):
    api = Api()
    bridge, _ = known_bridge(
        tmp_path,
        api,
        monkeypatch,
        FakeText(1, "doubts", "Support"),
        FakeForum(2, "help"),
        FakeText(3, "secret", visible=False),
    )
    run(bridge.report_channels_if_due())
    assert api.known == [
        [
            {"id": "1", "name": "doubts", "kind": "text", "parent": "Support"},
            {"id": "2", "name": "help", "kind": "forum", "parent": None},
        ]
    ]


def test_known_channels_report_missing_permissions_with_a_reinstall_link(tmp_path, monkeypatch):
    api = Api()
    bridge, _ = known_bridge(
        tmp_path,
        api,
        monkeypatch,
        FakeText(1, "doubts", lacking={"create_public_threads", "send_messages_in_threads"}),
        FakeForum(2, "help", lacking={"create_public_threads"}),
    )
    bridge.bot.application_id = 42
    run(bridge.report_channels_if_due())
    doubts, forum = api.known[0]
    assert doubts["missing_permissions"] == ["create_public_threads", "send_messages_in_threads"]
    assert doubts["install_url"] == (
        "https://discord.com/oauth2/authorize?client_id=42"
        f"&scope=bot%20applications.commands&permissions={INSTALL_PERMISSIONS}"
    )
    perms = discord.Permissions(INSTALL_PERMISSIONS)
    assert perms.create_public_threads and perms.manage_messages and not perms.administrator
    assert "missing_permissions" not in forum  # people open forum threads themselves


def test_known_channels_are_capped_at_500(tmp_path, monkeypatch):
    api = Api()
    bridge, _ = known_bridge(
        tmp_path, api, monkeypatch, *[FakeText(i, f"c{i}") for i in range(600)]
    )
    run(bridge.report_channels_if_due())
    assert len(api.known[0]) == 500


def test_known_channels_go_out_on_start_then_every_30_minutes(tmp_path, monkeypatch):
    api = Api()
    bridge, clock = known_bridge(tmp_path, api, monkeypatch, FakeText(1, "a"))
    run(bridge.report_channels_if_due())
    clock.now += 29 * 60
    run(bridge.report_channels_if_due())
    assert len(api.known) == 1
    clock.now += 61
    run(bridge.report_channels_if_due())
    assert len(api.known) == 2


def test_channel_changes_are_debounced_into_one_report(tmp_path, monkeypatch):
    api = Api()
    bridge, clock = known_bridge(tmp_path, api, monkeypatch, FakeText(1, "a"))
    run(bridge.report_channels_if_due())
    for _ in range(3):  # a burst: create, update, update
        clock.now += 2
        run(bridge.channels_changed(object()))
    run(bridge.report_channels_if_due())
    assert len(api.known) == 1  # still inside the debounce window
    clock.now += 10
    run(bridge.report_channels_if_due())
    run(bridge.report_channels_if_due())
    assert len(api.known) == 2


def test_a_failed_known_channels_report_is_retried_and_never_raises(tmp_path, monkeypatch):
    api = Api()
    api.known_fails = [WorkOSError("down", 503)]
    bridge, clock = known_bridge(tmp_path, api, monkeypatch, FakeText(1, "a"))
    run(bridge.report_channels_if_due())
    assert api.known == []
    clock.now += bridge.settings.poll_seconds
    run(bridge.report_channels_if_due())
    assert len(api.known) == 1


def test_listeners_for_channel_and_role_changes_are_registered(tmp_path):
    bot = Bot()
    seen = []
    bot.add_listener = lambda func, name: seen.append(name)
    run(bridge_for(tmp_path, Api(), bot).start())
    assert sorted(seen) == [
        "on_guild_channel_create",
        "on_guild_channel_delete",
        "on_guild_channel_update",
        "on_guild_role_create",
        "on_guild_role_delete",
        "on_guild_role_update",
    ]


def test_channel_change_listener_is_a_coroutine():
    """discord.py's add_listener refuses plain functions, which crashed the bot at start."""
    import inspect

    from gab_faq.workos_bridge import WorkOSBridge

    assert inspect.iscoroutinefunction(WorkOSBridge.channels_changed)
