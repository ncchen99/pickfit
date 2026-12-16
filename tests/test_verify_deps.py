"""The dependency catalog: the names a README uses for a dependency reach the policy rule pickfit has for it."""

from __future__ import annotations

import pytest

from pickfit.verify import deps
from pickfit.verify.grants import KINDS, Desk, Providers, default_providers, load_policy
from verify_fakes import FakeBox


@pytest.mark.parametrize("asked, routed", [
    (("service", "LM Studio"), ("service", "ollama")),
    (("service", "llama.cpp"), ("service", "ollama")),
    (("service", "PostgreSQL"), ("service", "postgres")),
    (("service", "mariadb"), ("service", "mysql")),
    (("service", "valkey"), ("service", "redis")),
    (("service", "MinIO"), ("service", "aws")),
    (("service", "mailpit"), ("service", "smtp")),
    (("service", "openai"), ("model_endpoint", "openai")),
    (("service", "docker"), ("container_engine", "docker")),
    (("container_engine", "docker-compose"), ("container_engine", "docker")),
    (("root", "systemd"), ("root", "sudo")),
    (("virtual_device", "CUDA"), ("virtual_device", "gpu")),
    (("virtual_device", "keyboard"), ("virtual_device", "display")),
    (("virtual_device", "x11"), ("virtual_device", "display")),
    (("virtual_device", "mic"), ("virtual_device", "microphone")),
    (("system_package", "rust"), ("system_package", "cargo")),
    (("system_package", "go"), ("system_package", "golang")),
])
def test_a_name_reaches_the_rule_pickfit_has_for_it(asked: tuple[str, str], routed: tuple[str, str]):
    assert deps.normalize(*asked) == routed


@pytest.mark.parametrize("asked", [
    ("system_package", "docker.io"),  # a package stays a package: sysdeps refuses it with its own reason
    ("system_package", "sudo"),
    ("system_package", "pulseaudio"),
    ("system_package", "libpq-dev"),
    ("service", "kafka"),  # unknown: the policy answers it as asked
    ("test_identity", "openai"),  # an identity is never moved to another kind
    ("extra_machine", "gpu"),
])
def test_what_the_catalog_does_not_route_goes_to_the_policy_as_asked(asked: tuple[str, str]):
    assert deps.normalize(*asked) == asked


def test_every_route_is_a_kind_the_policy_answers_by_name():
    held = load_policy()
    for route in deps._CATALOG:
        assert route.kind in KINDS, route
        assert held.rule(route.kind, route.name) is not None, route
    # Each alias is listed once, so a name never has two routes.
    names = [alias for aliases in deps._CATALOG.values() for alias in aliases]
    assert len(names) == len(set(names))


class Box(FakeBox):
    services = audio = toolchain = display = gpu = False


@pytest.mark.parametrize("kind, name, routed, box", [
    ("service", "LM Studio", "ollama", "services"),
    ("virtual_device", "nvidia", "gpu", "gpu"),
    ("virtual_device", "mouse", "display", "display"),
    ("system_package", "rustc", "cargo", "toolchain"),
    ("container_engine", "docker.io", "docker", "container_engine"),
])
def test_the_desk_reads_the_name_through_the_catalog_and_asks_for_the_box(kind: str, name: str, routed: str, box: str):
    desk = Desk(load_policy(), default_providers(), raisable=frozenset({box}))
    decision = desk.request(Box(), kind, name)
    assert (decision.answer, decision.name, decision.box) == ("rerun", routed, box), decision


def test_a_camera_or_a_speaker_is_refused_with_what_pickfit_does_simulate():
    desk = Desk(load_policy(), Providers({}))
    for name in ("webcam", "speakers"):
        decision = desk.request(Box(), "virtual_device", name)
        assert (decision.answer, decision.gap) == ("refused", "needs_hardware")
        assert "screen with keyboard and mouse" in decision.message and "camera" in decision.message


def test_the_agent_is_told_to_build_what_it_can_before_it_asks():
    assert "uv python install" in deps.PROMPT and "request_capability" in deps.PROMPT
    assert all(word in deps.PROMPT for word in ("ollama", "postgres", "docker", "display", "gpu", "microphone"))
