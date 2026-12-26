"""Offline checks of the DNS image and the unexpanded Compose source."""
from itertools import takewhile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _dns_service():
    # Limit checks to active lines of the indented dnsmasq service.
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    _, service = compose.split("\n  dnsmasq:\n", 1)
    lines = []
    for line in service.splitlines():
        line = line.partition("#")[0].rstrip()
        if not line:
            continue
        if not line.startswith("    "):
            break
        lines.append(line[4:])
    return lines


def _items(service, key):
    start = service.index(f"{key}:") + 1
    items = takewhile(lambda line: line.startswith("  - "), service[start:])
    return [line[4:].strip('"') for line in items]


def test_dnsmasq_starts_as_package_user():
    dockerfile = (ROOT / "dnsmasq/Dockerfile").read_text(encoding="utf-8")
    lines = dockerfile.splitlines()
    assert [line for line in lines if line.startswith("USER ")] == ["USER dnsmasq"]
    assert 'ENTRYPOINT ["dnsmasq"]' in lines
    assert not any(line.startswith("user:") for line in _dns_service())


def test_dnsmasq_read_only_with_only_bind_capability():
    service = _dns_service()
    assert "read_only: true" in service
    assert _items(service, "cap_drop") == ["ALL"]
    assert _items(service, "cap_add") == ["NET_BIND_SERVICE"]
    assert not any(line.startswith(("privileged:", "volumes:", "tmpfs:", "ports:")) for line in service)


def test_dnsmasq_foreground_without_pid_file_preserves_dns_options():
    # Check the complete command so debug mode, query logging and port overrides stay off.
    args = _items(_dns_service(), "command")
    assert args == [
        "--keep-in-foreground",
        "--pid-file=",
        "--no-resolv",
        "--server=1.1.1.1",
        "--server=8.8.8.8",
        "--local-ttl=60",
        "--auth-ttl=60",
        "--host-record=measure.lite.smartmat.io,${DNS_TARGET_IP},60",
        "--address=/smartmat.io/${DNS_TARGET_IP}",
        "--address=/smartmat.io/::",
    ]
