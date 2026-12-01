"""gab_faq.workos.clock_commands: off once the Work OS app owns the clock and duty commands."""

from types import SimpleNamespace

import pytest

from gab_faq.config import Settings, WorkOSSettings, _workos
from gab_faq.discord_answers import register_commands

from .test_workos_clock import Tree

CLOCK = {"clockin", "break", "resume", "clockout", "oncall", "rota"}


def commands(clock_commands):
    settings = Settings(workos=WorkOSSettings(enabled=True, clock_commands=clock_commands))
    bot = SimpleNamespace(tree=Tree())
    answerer = SimpleNamespace(workos=SimpleNamespace(), question_log=None)
    register_commands(bot, settings, answerer)
    return set(bot.tree.commands)


def test_commands_registered_by_default():
    assert WorkOSSettings().clock_commands is True
    assert CLOCK <= commands(True)


def test_commands_absent_when_switched_off():
    names = commands(False)
    assert not names & CLOCK
    assert {"throttle-request", "task-issue"} <= names  # support commands stay


def test_flag_must_be_a_boolean():
    assert _workos({"clock_commands": False}).clock_commands is False
    with pytest.raises(ValueError):
        _workos({"clock_commands": "no"})
