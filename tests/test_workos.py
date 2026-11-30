"""The Work OS client: auth header, timeouts, retry policy, and that the key is never logged.
Talks to a throwaway local aiohttp server; nothing leaves the machine."""

import asyncio
import logging

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from gab_faq.workos import WorkOSClient, WorkOSError

KEY = "wos_supersecretvalue123"


def run(coro):
    return asyncio.run(coro)


class Api:
    """Scripted responses per path; records every request."""

    def __init__(self, script):
        self.script = {path: list(items) for path, items in script.items()}
        self.seen = []

    async def handle(self, request: web.Request):
        self.seen.append(
            (
                request.method,
                request.path,
                dict(request.query),
                request.headers.get("Authorization"),
            )
        )
        if request.can_read_body:
            self.seen[-1] += (await request.json(),)
        items = self.script[request.path]
        item = items.pop(0) if len(items) > 1 else items[0]
        if item == "hang":
            await asyncio.sleep(30)
        return web.json_response(item[1], status=item[0])


async def with_api(script, scenario, **client_args):
    api = Api(script)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", api.handle)
    async with TestServer(app) as server:
        client = WorkOSClient(str(server.make_url("")), KEY, backoff=0, **client_args)
        try:
            return await scenario(client, api)
        finally:
            await client.close()


def test_sends_bearer_key_and_contract_shapes():
    async def scenario(client, api):
        assert await client.channels() == [{"channel_id": "1"}]
        assert (await client.create_doubt({"message_id": "5"}))["id"] == "d1"
        await client.post_event("d1", "claimed", 77)
        await client.on_duty(11, "task_qc")
        await client.outbox("9")
        await client.ack(["1"], [{"id": "2", "error": "dms closed"}])
        return api.seen

    seen = run(
        with_api(
            {
                "/discord/channels": [(200, [{"channel_id": "1"}])],
                "/discord/doubts": [(200, {"id": "d1"})],
                "/discord/doubts/d1/events": [(200, {})],
                "/discord/on-duty": [(200, {"people": []})],
                "/discord/outbox": [(200, {"items": []})],
                "/discord/outbox/ack": [(200, {})],
            },
            scenario,
        )
    )
    assert {s[3] for s in seen} == {f"Bearer {KEY}"}
    by_path = {s[1]: s for s in seen}
    assert by_path["/discord/doubts"][4] == {"message_id": "5"}
    assert by_path["/discord/doubts/d1/events"][4] == {"kind": "claimed", "actor_discord_id": "77"}
    assert by_path["/discord/on-duty"][2] == {"channel_id": "11", "lane": "task_qc"}
    assert by_path["/discord/outbox"][2] == {"limit": "50", "after": "9"}
    assert by_path["/discord/outbox/ack"][4] == {
        "delivered": ["1"],
        "failed": [{"id": "2", "error": "dms closed"}],
    }


def test_server_errors_are_retried_a_bounded_number_of_times():
    async def scenario(client, api):
        with pytest.raises(WorkOSError):
            await client.channels()
        return len(api.seen)

    assert run(with_api({"/discord/channels": [(503, {})]}, scenario)) == 3  # 1 + 2 retries


def test_a_server_error_then_success_returns_the_data():
    async def scenario(client, api):
        return await client.channels(), len(api.seen)

    data, calls = run(with_api({"/discord/channels": [(502, {}), (200, [])]}, scenario))
    assert data == [] and calls == 2


def test_client_errors_are_not_retried():
    async def scenario(client, api):
        with pytest.raises(WorkOSError) as error:
            await client.create_doubt({})
        return error.value.status, len(api.seen)

    assert run(with_api({"/discord/doubts": [(403, {"detail": KEY})]}, scenario)) == (403, 1)


def test_timeouts_are_retried_then_raise(monkeypatch):
    monkeypatch.setattr("gab_faq.workos.TIMEOUT_SECONDS", 0.05)

    async def scenario(client, api):
        with pytest.raises(WorkOSError, match="timed out after 3"):
            await client._request("GET", "/discord/channels", timeout=0.05)
        return len(api.seen)

    assert run(with_api({"/discord/channels": ["hang"]}, scenario)) == 3


def test_on_duty_makes_one_attempt_then_the_client_reports_down():
    async def scenario(client, api):
        assert not client.down
        with pytest.raises(WorkOSError):
            await client.on_duty(1, "any")
        return len(api.seen), client.down

    assert run(with_api({"/discord/on-duty": [(500, {})]}, scenario)) == (1, True)


def test_the_key_never_reaches_logs_errors_or_repr(caplog):
    caplog.set_level(logging.DEBUG)

    async def scenario(client, api):
        with pytest.raises(WorkOSError) as error:
            await client.create_doubt({"content": "x"})
        return repr(client), str(error.value)

    shown = run(with_api({"/discord/doubts": [(401, {"error": f"bad key {KEY}"})]}, scenario))
    assert all(KEY not in text for text in (*shown, caplog.text))


def test_unreachable_host_raises_workos_error():
    async def scenario():
        client = WorkOSClient("http://127.0.0.1:9", KEY, retries=0)
        try:
            with pytest.raises(WorkOSError, match="ClientConnectorError"):
                await client.channels()
        finally:
            await client.close()

    run(scenario())


def test_error_reason_codes_are_kept_but_arbitrary_bodies_are_not():
    async def scenario(client, api):
        reasons = []
        for path in ("/discord/a", "/discord/b", "/discord/c"):
            with pytest.raises(WorkOSError) as error:
                await client._request("GET", path)
            reasons.append((error.value.status, error.value.reason, str(error.value)))
        return reasons

    reasons = run(
        with_api(
            {
                "/discord/a": [(403, {"reason": "not_registered"})],
                "/discord/b": [(409, {"detail": {"reason": "wrong_bot"}})],
                "/discord/c": [(403, {"reason": f"Bad key {KEY}"})],
            },
            scenario,
        )
    )
    assert reasons[0] == (403, "not_registered", "GET /discord/a -> HTTP 403 (not_registered)")
    assert reasons[1][:2] == (409, "wrong_bot")
    assert reasons[2][1] is None and KEY not in reasons[2][2]


def test_clock_routes_send_the_contract_bodies_and_pause_is_not_retried():
    async def scenario(client, api):
        assert (await client.clock_link(42, "in"))["url"] == "https://w/c"
        with pytest.raises(WorkOSError):
            await client.clock_pause(42)
        return api.seen

    seen = run(
        with_api(
            {
                "/discord/clock-links": [(200, {"url": "https://w/c", "expires_at": "x"})],
                "/discord/clock/pause": [(503, {})],
            },
            scenario,
        )
    )
    assert seen[0][4] == {"discord_user_id": "42", "action": "in"}
    assert [s[1] for s in seen] == ["/discord/clock-links", "/discord/clock/pause"]  # one pause try
    assert seen[1][4] == {"discord_user_id": "42"}
