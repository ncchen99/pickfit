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


# ---------------------------------------------------------------- a refused local model points to the metered key


def test_a_refused_ollama_points_to_the_metered_key_when_the_proxy_is_set(monkeypatch: pytest.MonkeyPatch):
    """E4 (12/16): five of ten agents asked for service ollama on a plain box, were refused, and never asked for
    model_endpoint, which the proxy would have granted. The refusal now says it can be had."""
    monkeypatch.setenv(llm_proxy.URL_ENV, "https://llm.pickfit.example")
    monkeypatch.setenv(llm_proxy.SECRET_ENV, SECRET)
    box = FakeBox()
    desk = Desk(load_policy(), default_providers(), run_id="run-8")  # a plain box: no rerun can add services
    decision = desk.request(box, "service", "ollama")
    assert decision.answer == "refused" and decision.gap == "needs_service"
    assert "which pickfit does not have for this run" in decision.message
    assert "kind model_endpoint and name anthropic" in decision.message
    assert box.ran == [] and desk.grants == []  # the hint grants nothing
    assert desk.requests[0]["message"] == decision.message  # the run's own file says what the agent was told
    # The agent asks as told, and gets the ticket.
    assert desk.request(box, "model_endpoint", "anthropic").answer == "granted"
    # Asking for ollama again gets the same answer as before, word for word.
    assert desk.request(box, "service", "ollama").message == decision.message


def test_no_hint_without_the_proxy_settings_or_after_the_key_was_asked_for(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(llm_proxy.URL_ENV, raising=False)
    monkeypatch.delenv(llm_proxy.SECRET_ENV, raising=False)
    decision = Desk(load_policy(), default_providers()).request(FakeBox(), "service", "ollama")
    assert decision.answer == "refused" and "model_endpoint" not in decision.message

    monkeypatch.setenv(llm_proxy.URL_ENV, "https://llm.pickfit.example")
    monkeypatch.setenv(llm_proxy.SECRET_ENV, SECRET)
    desk = Desk(load_policy(), default_providers())
    assert desk.request(FakeBox(), "model_endpoint", "anthropic").answer == "granted"
    assert "model_endpoint" not in desk.request(FakeBox(), "service", "ollama").message


def test_no_hint_when_the_key_would_take_the_record_over_its_limit(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(llm_proxy.URL_ENV, "https://llm.pickfit.example")
    monkeypatch.setenv(llm_proxy.SECRET_ENV, SECRET)
    policy = load_policy()
    desk = Desk(policy, default_providers(), spent_usd=policy.max_usd_per_record - 0.05)
    decision = desk.request(FakeBox(), "service", "ollama")
    assert decision.answer == "refused" and "model_endpoint" not in decision.message


def test_the_proxy_message_asks_for_a_user_agent(monkeypatch: pytest.MonkeyPatch):
    """Cloudflare answers Python urllib's default User-Agent with 403 error 1010 (E4 smoke test, 12/16)."""
    monkeypatch.setenv(llm_proxy.URL_ENV, "https://llm.pickfit.example")
    monkeypatch.setenv(llm_proxy.SECRET_ENV, SECRET)
    given = llm_proxy.proxy_model(FakeBox(), Ask("model_endpoint", "anthropic", run_id="r1"))
    assert given.granted and "User-Agent" in given.message and "1010" in given.message
    assert llm_proxy.configured()
