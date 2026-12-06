"""config.dev.yaml is for a test server: it must never carry prod people, mailboxes or deletes."""

import re

import yaml

from gab_faq.config import load_settings
from gab_faq.discord_bot.settings import BotSettings

from .conftest import ROOT

DEV = ROOT / "config.dev.yaml"


def test_dev_config_loads_for_the_bot_and_for_gigi():
    BotSettings.load(DEV)
    settings = load_settings(DEV)
    assert settings.workos.enabled and settings.workos.clock_commands
    assert settings.engine == "qwen" and settings.external_questions_approved
    assert settings.environment == "staging"
    assert not settings.knowledge_updates.enabled


def test_dev_config_has_no_prod_staff_ids_or_mailbox():
    prod = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))["gab_faq"]["support"]
    prod_ids = {i for c in prod["contacts"].values() for i in c.get("user_ids", [])}
    assert prod_ids  # the check below means something
    text = DEV.read_text(encoding="utf-8")
    assert not [i for i in prod_ids if i in text]
    assert prod["payment_email"] not in text
    dev = yaml.safe_load(text)
    assert dev["gab_faq"]["support"]["payment_email"].endswith("@example.com")
    assert dev["moderation"]["auto_delete"]["enabled"] is False


def test_dev_config_differs_from_prod_only_where_documented():
    def flat(value, prefix=""):
        if isinstance(value, dict):
            for key, inner in value.items():
                yield from flat(inner, f"{prefix}{key}.")
        else:
            yield prefix.rstrip("."), value

    load = lambda p: dict(flat(yaml.safe_load(p.read_text(encoding="utf-8"))))  # noqa: E731
    prod, dev = load(ROOT / "config.yaml"), load(DEV)
    changed = {k for k in prod.keys() | dev.keys() if prod.get(k) != dev.get(k)}
    header = DEV.read_text(encoding="utf-8").split("\n\n", 1)[0]
    assert changed
    for key in changed:
        name = re.sub(r"\.(user_ids|name)$", "", key)
        assert name.rsplit(".", 1)[0] in header or name in header, key
