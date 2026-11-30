"""Coverage commands use mapped project context and reply privately without public pings."""

import asyncio
from types import SimpleNamespace

import pytest

from gab_faq.clock import UNAVAILABLE, ClockDesk
from gab_faq.workos import WorkOSError

from .test_workos_clock import Clock, Followup, Response, Tree


class Bridge:
    app_base = "https://app.test"

    def __init__(self):
        self.client = self
        self.row = {"project_name": "Project / Orbit"}
        self.result = {"tier": "L2", "people": [{"name": "Sam @everyone"}]}
        self.error = None
        self.calls = []

    async def refresh_channels_if_due(self):
        pass

    def doubt_channel(self, channel):
        return self.row

    def registered_channel_id(self, channel):
        return "11"

    async def on_duty(self, channel_id, lane):
        self.calls.append((channel_id, lane))
        if self.error:
            raise self.error
        return self.result


def use(bridge, name, **kwargs):
    tree = Tree()
    ClockDesk(None, bridge, Clock()).register(tree)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42),
        guild=object(),
        channel=SimpleNamespace(id=55),
        response=Response(),
        followup=Followup(),
    )
    asyncio.run(tree.commands[name].callback(interaction, **kwargs))
    return interaction


def test_oncall_uses_mapped_parent_and_selected_lane_without_ping():
    bridge = Bridge()
    i = use(bridge, "oncall", lane="payment")
    assert bridge.calls == [("11", "payment")]
    text, kw = i.followup.sent[0]
    assert "L2" in text and "Sam" in text and "@everyone" not in text
    assert kw["ephemeral"] is True and kw["allowed_mentions"].everyone is False


def test_rota_encodes_project_name_and_opens_the_rota_section():
    i = use(Bridge(), "rota")
    _, kw = i.followup.sent[0]
    assert kw["ephemeral"] is True
    assert (
        kw["view"].children[0].url
        == "https://app.test/project-management/project/Project%20%2F%20Orbit?discord=1&discord_section=rota"
    )


@pytest.mark.parametrize("name", ["oncall", "rota"])
def test_unmapped_channel_is_rejected(name):
    bridge = Bridge()
    bridge.row = None
    i = use(bridge, name)
    assert "not mapped" in i.followup.sent[0][0] and bridge.calls == []


def test_no_coverage_and_unavailable_service_are_reported():
    bridge = Bridge()
    bridge.result["people"] = []
    assert "Nobody is available" in use(bridge, "oncall").followup.sent[0][0]
    bridge.error = WorkOSError("down")
    assert use(bridge, "oncall").followup.sent[0][0] == UNAVAILABLE


def test_rota_refuses_an_invalid_app_base():
    bridge = Bridge()
    bridge.app_base = "javascript:alert(1)"
    assert use(bridge, "rota").followup.sent[0][0] == UNAVAILABLE
