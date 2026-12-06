"""The model provider is chosen by environment (GIGI_LLM_*); unset means the DashScope defaults."""

import json

import pytest

from gab_faq.__main__ import qwen_status
from gab_faq.config import (
    DASHSCOPE_ENDPOINT,
    QWEN_MODEL,
    is_commandcode,
    is_dashscope,
    load_settings,
)
from gab_faq.engine import describe

from .test_qwen import ENDPOINT, MODEL, Qwen, fake_client

COMMANDCODE = "https://api.commandcode.ai/provider/v1/chat/completions"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("GIGI_LLM_ENDPOINT", "GIGI_LLM_API_KEY", "GIGI_LLM_MODEL", "GIGI_LLM_ZDR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "SYNTHETIC_ALIBABA_KEY")


def ask(knowledge, **kwargs):
    client, requests = fake_client()
    with client:
        answer = Qwen(knowledge, client=client, **kwargs).answer("Which model is Product A?")
    assert answer.outcome == "answered"
    return requests[0]


def test_defaults_are_unchanged(knowledge):
    settings = load_settings()
    assert settings.llm_endpoint == DASHSCOPE_ENDPOINT == ENDPOINT
    assert settings.model == QWEN_MODEL == MODEL and settings.model_pinned
    request = ask(knowledge)
    payload = json.loads(request.content)
    assert str(request.url) == DASHSCOPE_ENDPOINT
    assert request.headers["authorization"] == "Bearer SYNTHETIC_ALIBABA_KEY"
    assert payload["enable_thinking"] is False and payload["modalities"] == ["text"]
    assert describe(settings) == "Alibaba Qwen3-Omni-Flash (Singapore, text only)"


def test_env_overrides_endpoint_model_and_key(knowledge, monkeypatch):
    monkeypatch.setenv("GIGI_LLM_ENDPOINT", COMMANDCODE)
    monkeypatch.setenv("GIGI_LLM_MODEL", "Vendor/Some-Model")
    monkeypatch.setenv("GIGI_LLM_API_KEY", "SYNTHETIC_COMMANDCODE_KEY")
    settings = load_settings()
    assert settings.llm_endpoint == COMMANDCODE
    assert settings.model == "Vendor/Some-Model" and not settings.model_pinned
    request = ask(knowledge, model=settings.model, endpoint=settings.llm_endpoint)
    assert str(request.url) == COMMANDCODE
    assert request.headers["authorization"] == "Bearer SYNTHETIC_COMMANDCODE_KEY"
    assert json.loads(request.content)["model"] == "Vendor/Some-Model"
    assert describe(settings) == "Vendor/Some-Model via api.commandcode.ai"


def test_dashscope_only_fields_are_omitted_for_other_hosts(knowledge, monkeypatch):
    monkeypatch.setenv("GIGI_LLM_ENDPOINT", COMMANDCODE)
    payload = json.loads(ask(knowledge, enable_thinking=True).content)
    assert "enable_thinking" not in payload and "modalities" not in payload
    assert payload["stream"] is True and payload["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (DASHSCOPE_ENDPOINT, True),
        ("https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions", True),
        (COMMANDCODE, False),
        ("https://example.com/dashscope/v1/chat/completions", False),
    ],
)
def test_is_dashscope_looks_at_the_host_only(url, expected):
    assert is_dashscope(url) is expected


def test_gigi_key_wins_over_dashscope_key(knowledge, monkeypatch):
    monkeypatch.setenv("GIGI_LLM_API_KEY", "SYNTHETIC_COMMANDCODE_KEY")
    request = ask(knowledge)
    assert request.headers["authorization"] == "Bearer SYNTHETIC_COMMANDCODE_KEY"


def test_gigi_key_alone_counts_as_set(monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY")
    assert not load_settings().dashscope_api_key_set
    monkeypatch.setenv("GIGI_LLM_API_KEY", "SYNTHETIC_COMMANDCODE_KEY")
    assert load_settings().dashscope_api_key_set


def test_gigi_key_alone_lets_qwen_send(knowledge, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY")
    monkeypatch.setenv("GIGI_LLM_API_KEY", "SYNTHETIC_COMMANDCODE_KEY")
    assert ask(knowledge).headers["authorization"] == "Bearer SYNTHETIC_COMMANDCODE_KEY"


@pytest.mark.parametrize("url", ["http://api.example.com/v1/chat/completions", "api.example.com"])
def test_endpoint_must_be_https(monkeypatch, url):
    monkeypatch.setenv("GIGI_LLM_ENDPOINT", url)
    with pytest.raises(ValueError, match="GIGI_LLM_ENDPOINT"):
        load_settings()


def test_wrong_yaml_model_is_still_rejected_without_the_override(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text('gab_faq:\n  model: "gpt-4o"\n')
    with pytest.raises(ValueError, match="gab_faq.model must be"):
        load_settings(config)
    monkeypatch.setenv("GIGI_LLM_MODEL", "gpt-4o")
    assert load_settings(config).model == "gpt-4o"


def test_check_reports_host_and_model_but_never_the_key(monkeypatch):
    monkeypatch.setenv("GIGI_LLM_ENDPOINT", COMMANDCODE)
    monkeypatch.setenv("GIGI_LLM_MODEL", "Vendor/Some-Model")
    monkeypatch.setenv("GIGI_LLM_API_KEY", "SYNTHETIC_COMMANDCODE_KEY")
    text = "\n".join(qwen_status(load_settings()))
    assert "api.commandcode.ai" in text and "Vendor/Some-Model" in text
    assert "SYNTHETIC_COMMANDCODE_KEY" not in text and "SYNTHETIC_ALIBABA_KEY" not in text
    assert "/provider/v1" not in text  # host only, no path


def test_commandcode_requests_ask_for_zero_data_retention(knowledge, monkeypatch):
    monkeypatch.setenv("GIGI_LLM_ENDPOINT", COMMANDCODE)
    monkeypatch.setenv("GIGI_LLM_MODEL", "some-provider/some-model")
    monkeypatch.setenv("GIGI_LLM_API_KEY", "SYNTHETIC_COMMANDCODE_KEY")
    load_settings()
    assert ask(knowledge).headers["x-cmd-zdr"] == "1"


def test_dashscope_requests_carry_no_commandcode_header(knowledge):
    assert "x-cmd-zdr" not in ask(knowledge).headers


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (COMMANDCODE, True),
        ("https://commandcode.ai/provider/v1/chat/completions", True),
        ("https://api.commandcode.ai.example.com/v1/chat/completions", False),
        ("https://example.com/commandcode.ai/v1/chat/completions", False),
        (DASHSCOPE_ENDPOINT, False),
    ],
)
def test_is_commandcode_looks_at_the_host_only(url, expected):
    assert is_commandcode(url) is expected


def test_check_reports_zero_data_retention(monkeypatch):
    monkeypatch.setenv("GIGI_LLM_ENDPOINT", COMMANDCODE)
    monkeypatch.setenv("GIGI_LLM_MODEL", "some-provider/some-model")
    assert "  zero data retention:        on (x-cmd-zdr: 1)" in qwen_status(load_settings())
    monkeypatch.delenv("GIGI_LLM_ENDPOINT")
    monkeypatch.delenv("GIGI_LLM_MODEL")
    assert "  zero data retention:        provider default" in qwen_status(load_settings())


def commandcode_env(monkeypatch, zdr=None):
    monkeypatch.setenv("GIGI_LLM_ENDPOINT", COMMANDCODE)
    monkeypatch.setenv("GIGI_LLM_MODEL", "some-provider/some-model")
    monkeypatch.setenv("GIGI_LLM_API_KEY", "SYNTHETIC_COMMANDCODE_KEY")
    if zdr is not None:
        monkeypatch.setenv("GIGI_LLM_ZDR", zdr)


@pytest.mark.parametrize("value", ["0", "false", "OFF", " no "])
def test_zdr_can_be_turned_off(knowledge, monkeypatch, value):
    commandcode_env(monkeypatch, value)
    settings = load_settings()
    assert settings.llm_zdr is False
    assert "x-cmd-zdr" not in ask(knowledge).headers
    assert any("OFF (GIGI_LLM_ZDR)" in line for line in qwen_status(settings))


@pytest.mark.parametrize("value", ["", "1", "true", "On", "yes"])
def test_zdr_stays_on_for_on_values_and_unset(knowledge, monkeypatch, value):
    commandcode_env(monkeypatch, value)
    assert load_settings().llm_zdr is True
    assert ask(knowledge).headers["x-cmd-zdr"] == "1"


def test_unknown_zdr_value_stops_start(monkeypatch):
    commandcode_env(monkeypatch, "maybe")
    with pytest.raises(ValueError, match="GIGI_LLM_ZDR"):
        load_settings()


def test_zdr_switch_never_adds_the_header_for_other_providers(knowledge, monkeypatch):
    monkeypatch.setenv("GIGI_LLM_ZDR", "1")
    assert "x-cmd-zdr" not in ask(knowledge).headers
