"""The metered model key: a ticket for pickfit's billing proxy (llm-proxy/), never a real provider key.

A tool that needs a model provider's API key gets, in the box, a short-lived ticket that only the proxy accepts. The
proxy (a Cloudflare Worker, llm-proxy/src/index.ts) holds the one real Anthropic key, checks the ticket's signature
and expiry, sends every request to one cheap model with a small max_tokens, and stops a ticket at its allowance and
the whole proxy at its daily cap. So a key in a box can leak and cost at most what one ticket allows.

Ticket: pfk_<run>_<expiry>_<sig>. run is the run's id and the box's role, [A-Za-z0-9-] only; expiry is a Unix time;
sig is the first 32 hex characters of HMAC-SHA256(secret, "<run>.<expiry>"). The Worker computes the same.

Switched on by two settings on the machine that runs pickfit (deploy/watch/watch.env.example): PICKFIT_LLM_PROXY_URL
(the Worker's https address) and PICKFIT_LLM_PROXY_SECRET (the HMAC secret the Worker also holds). Without both the
provider refuses, and the agent falls back to Ollama or the stand-in.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import time

from pickfit.verify.grants import Ask, Box, Provided

URL_ENV = "PICKFIT_LLM_PROXY_URL"
SECRET_ENV = "PICKFIT_LLM_PROXY_SECRET"
MODEL = "claude-haiku-5-5"  # what the proxy forces; the box is told it so the tool asks for the model it gets
TICKET_TTL_S = 3600
TICKET_USD = 0.20  # one ticket's allowance; the Worker enforces it (llm-proxy/src/index.ts TICKET_USD)
ENV_FILE = "$HOME/.pickfit/llm.env"
_URL = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._/-]*)?$")


def _run_part(run_id: str | None, role: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]+", "-", f"{run_id or 'run'}-{role}").strip("-")[:64] or "run"


def sign(secret: str, run: str, expiry: int) -> str:
    return hmac.new(secret.encode(), f"{run}.{expiry}".encode(), hashlib.sha256).hexdigest()[:32]


def mint(secret: str, run_id: str | None, role: str = "agent", *, now: float | None = None,
         ttl_s: int = TICKET_TTL_S) -> str:
    run = _run_part(run_id, role)
    expiry = int(now if now is not None else time.time()) + ttl_s
    return f"pfk_{run}_{expiry}_{sign(secret, run, expiry)}"


def configured() -> bool:
    """Both settings are there, so a model_endpoint request can get a ticket (the Desk tells an agent whose local
    model was refused that it can ask for one)."""
    return bool(os.environ.get(URL_ENV, "").strip() and os.environ.get(SECRET_ENV, ""))


def proxy_model(box: Box, ask: Ask) -> Provided:
    """model_endpoint (any provider name but the stand-in): a ticket for the proxy, written to the box user's
    ~/.pickfit/llm.env and told to the agent. It speaks Anthropic's Messages API only."""
    url, secret = os.environ.get(URL_ENV, "").rstrip("/"), os.environ.get(SECRET_ENV, "")
    if not url or not secret:
        return Provided(False, "pickfit has no metered model key on this machine; use a local model instead "
                               "(request_capability service ollama) or the stand-in (model_endpoint stand-in)")
    if not _URL.match(url):
        return Provided(False, f"{URL_ENV} is not a plain https address; a person fixes the setting")
    ticket = mint(secret, ask.run_id, ask.role)
    lines = [f"ANTHROPIC_BASE_URL={url}", f"ANTHROPIC_API_KEY={ticket}", f"ANTHROPIC_MODEL={MODEL}"]
    body = "\\n".join(lines)
    result = box.exec(f"mkdir -p \"$HOME/.pickfit\" && umask 077 && printf '{body}\\n' > \"{ENV_FILE}\"", 30)
    if not result.ok:
        return Provided(False, "could not write the model key into the box")
    return Provided(
        True, f"A metered Anthropic key works in this box for the next hour, up to US${TICKET_USD:.2f}: "
              f"ANTHROPIC_BASE_URL={url} ANTHROPIC_API_KEY={ticket} (also in {ENV_FILE}; `set -a; . {ENV_FILE}`). "
              f"Every request answers with {MODEL} and at most 1024 tokens, whatever model it names. It speaks "
              "Anthropic's Messages API (/v1/messages) only; a tool that wants OpenAI's API uses Ollama instead. "
              "Send a User-Agent header with every request (any SDK, curl, httpx or Node does): Cloudflare answers "
              "Python urllib's default one with 403 error 1010. Make the few calls a feature's check needs, no more, and say in the note that pickfit's metered "
              "key answered.",
        fidelity="compatible", markers=(url, "ANTHROPIC_BASE_URL"), usd=TICKET_USD)


proxy_model.ready = configured  # type: ignore[attr-defined]  # grants.Desk asks before it suggests a ticket
