"""The metered model key: tickets for the billing proxy, and the provider that puts one in a box."""

from __future__ import annotations

import pytest

from pickfit.verify import llm_proxy
from pickfit.verify.grants import Ask, Desk, default_providers, load_policy
from verify_fakes import FakeBox

SECRET = "test-secret"


def test_a_ticket_is_signed_over_its_run_and_its_expiry():
    ticket = llm_proxy.mint(SECRET, "run_42/x", "replay", now=1_800_000_000)
    prefix, run, expiry, sig = ticket.split("_")
    assert (prefix, run, expiry) == ("pfk", "run-42-x-replay", "1800003600")
    assert sig == llm_proxy.sign(SECRET, run, 1800003600) and len(sig) == 32
    # The same vector is checked by the Worker's tests (llm-proxy/test/proxy.test.ts), so both sides agree.
    assert ticket == "pfk_run-42-x-replay_1800003600_" + llm_proxy.sign(SECRET, "run-42-x-replay", 1800003600)


def test_without_the_proxy_settings_the_provider_refuses_and_points_to_ollama(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(llm_proxy.URL_ENV, raising=False)
    monkeypatch.delenv(llm_proxy.SECRET_ENV, raising=False)
    given = llm_proxy.proxy_model(FakeBox(), Ask("model_endpoint", "anthropic", run_id="r1"))
    assert not given.granted and "service ollama" in given.message


def test_a_url_that_is_not_plain_https_is_refused(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(llm_proxy.URL_ENV, "http://proxy.example'; rm -rf /")
    monkeypatch.setenv(llm_proxy.SECRET_ENV, SECRET)
    assert not llm_proxy.proxy_model(FakeBox(), Ask("model_endpoint", "anthropic")).granted


def test_the_box_gets_a_ticket_never_the_secret(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(llm_proxy.URL_ENV, "https://llm.pickfit.example/")
    monkeypatch.setenv(llm_proxy.SECRET_ENV, SECRET)
    box = FakeBox()
    desk = Desk(load_policy(), default_providers(), run_id="run-7")
    decision = desk.request(box, "model_endpoint", "OpenAI")  # the catalog reads it as openai
    assert decision.answer == "granted" and decision.grant.fidelity == "compatible"
    (command, _), = box.ran
    assert "ANTHROPIC_BASE_URL=https://llm.pickfit.example" in command and "pfk_run-7-agent_" in command
    assert SECRET not in command and SECRET not in decision.message
    assert "claude-haiku-5-5" in decision.message and "US$0.20" in decision.message
    assert desk.granted_usd == pytest.approx(0.20)
