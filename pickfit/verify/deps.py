"""What the agent does when the tool needs something the box lacks: the dependency catalog.

Most "the box has no X" endings in the records are not a wall. A tool needs Ollama, a PostgreSQL server, Docker, a
newer Python, a Rust build, a screen or a GPU, and pickfit can give most of those: the agent installs what a user
installs without root, and asks for the rest with request_capability (grants.py), which answers from the policy.
The catalog here does two things:

- normalize(kind, name): the many names a README uses for one thing (postgresql, psql, PG; docker.io, docker-ce;
  LM Studio, llama.cpp server; cuda, nvidia) become the one name the policy has a rule for, and a request under the
  wrong kind (service "openai", system_package "docker") goes to the right one. Only a name the catalog lists is
  changed; anything else goes to the policy as it was asked.
- PROMPT: the order the agent tries things in, so it builds the environment before it gives a feature up.

Nothing here grants anything. The policy (grants_policy.json) decides, and a refusal still names the reason code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Route:
    kind: str  # a grants.KINDS kind
    name: str  # the name the policy has a rule for


# alias -> where it goes. Aliases are matched without case, with "_" and " " read as "-".
_CATALOG: dict[Route, tuple[str, ...]] = {
    Route("service", "ollama"): ("ollama", "lm-studio", "lmstudio", "llama.cpp", "llama-cpp", "llama-server",
                                 "local-llm", "local-model", "llamafile", "localai"),
    Route("service", "postgres"): ("postgres", "postgresql", "psql", "pg", "pgvector", "postgresql-server"),
    Route("service", "mysql"): ("mysql", "mariadb", "mysql-server", "mariadb-server"),
    Route("service", "redis"): ("redis", "redis-server", "valkey", "keydb"),
    Route("service", "aws"): ("aws", "s3", "minio", "localstack", "dynamodb", "sqs"),
    Route("service", "smtp"): ("smtp", "mail-server", "mailhog", "mailpit", "sendmail", "postfix"),
    Route("service", "git"): ("git-server", "git-remote", "gitea", "git-daemon"),
    Route("service", "http-mock"): ("http-mock", "mock-server", "webhook", "http-server"),
    Route("model_endpoint", "openai"): ("openai", "openai-api", "chatgpt", "gpt", "openai-compatible"),
    Route("model_endpoint", "anthropic"): ("anthropic", "claude", "anthropic-api"),
    Route("model_endpoint", "stand-in"): ("stand-in", "llm-stub"),
    Route("container_engine", "docker"): ("docker", "docker.io", "docker-ce", "docker-engine", "dockerd",
                                          "docker-compose", "compose", "containerd", "moby"),
    Route("container_engine", "podman"): ("podman",),
    Route("root", "sudo"): ("sudo", "root", "admin", "systemd", "systemctl", "setcap", "cap-net-raw"),
    Route("virtual_device", "gpu"): ("gpu", "cuda", "nvidia", "nvidia-gpu", "cuda-toolkit", "nvidia-driver", "cudnn"),
    Route("virtual_device", "display"): ("display", "screen", "monitor", "x11", "xorg", "xvfb", "keyboard", "mouse",
                                         "pointer", "desktop", "gui", "browser"),
    Route("virtual_device", "microphone"): ("microphone", "mic", "audio-input", "pulseaudio", "pipewire"),
    Route("virtual_device", "speaker"): ("speaker", "speakers", "audio-output", "headphones"),
    Route("virtual_device", "camera"): ("camera", "webcam", "v4l2", "video-input"),
    Route("system_package", "cargo"): ("rust", "rustc", "cargo", "rustup", "rust-toolchain"),
    Route("system_package", "golang"): ("go", "golang", "golang-go", "go-toolchain"),
}
ALIASES: dict[str, Route] = {alias: route for route, names in _CATALOG.items() for alias in names}
# Kinds a name may be moved between: a device, a toolchain or an engine is asked for under many kinds; an identity
# (test_identity) and a second machine never are.
_MOVABLE = frozenset({"system_package", "service", "model_endpoint", "root", "container_engine", "virtual_device"})


def _key(name: str) -> str:
    return re.sub(r"[\s_]+", "-", name.strip().lower())


def normalize(kind: str, name: str) -> tuple[str, str]:
    """The kind and name the policy has a rule for. Unknown names, and kinds outside _MOVABLE, are returned as
    asked. A system package that only shares a word with a catalog name (libpq-dev, python3-redis) is left alone:
    it is a package, and sysdeps installs it."""
    route = ALIASES.get(_key(name))
    if route is None or kind not in _MOVABLE:
        return kind, name
    if kind == "system_package" and route.kind != "system_package":
        # A package request stays a package: sysdeps installs it or refuses it with its own reason (docker.io and
        # sudo need the full machine), and the agent asks for the engine or for root under their own kinds.
        return kind, name
    return route.kind, route.name


PROMPT = """\

Dependencies: build what the tool needs before you give a feature up, in this order. 1. Without root, as a user \
would: a language's own installer for a runtime version (`uv python install 3.12`, `npx -y node@20`, \
`corepack enable`), pip, npm, cargo or go packages into your home, a release binary into ~/.local/bin, a model \
the tool downloads itself. 2. Ask with request_capability for what needs pickfit: kind service with ollama (Ollama \
with a small model already pulled; also for LM Studio or a llama.cpp server), postgres, mysql, redis, aws (S3), \
smtp or git; kind model_endpoint with openai or anthropic (a metered key for a cheap model, when pickfit has one); \
kind system_package with the Debian package (libssl-dev, ffmpeg) or cargo or golang for a build; kind \
container_engine with docker; kind root with sudo; kind virtual_device with display (a screen, keyboard and \
mouse), microphone, gpu, camera or speaker. pickfit answers granted, rerun or refused. 3. Only after a refusal, \
report the features that needed it not_checked with the code the answer names. A tool that says it needs an API \
key for a model provider but also takes a local server (Ollama, an OpenAI-compatible base URL) is checked with the \
local server: say which in the feature's note. When service ollama is refused and the tool also takes an Anthropic \
key or base URL, ask for kind model_endpoint with anthropic before you report its features not_checked."""
