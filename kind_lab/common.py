"""Shared validation and kubeconfig helpers for the kind lab portal."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,28}[a-z0-9])?$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
DEFAULT_IMAGE = "kindest/node:v1.34.0"


def validate_name(value: str) -> str:
    name = (value or "").strip().lower()
    if not 3 <= len(name) <= 30:
        raise ValueError("name must be 3-30 characters")
    if not NAME_RE.fullmatch(name):
        raise ValueError(
            "name must use lowercase letters, digits, and hyphens, "
            "and start/end with a letter or digit"
        )
    if name in {"default", "kind", "kube-system"}:
        raise ValueError("name is reserved")
    return name


def validate_workers(value) -> int:
    try:
        workers = int(value)
    except (TypeError, ValueError):
        raise ValueError("workers must be an integer") from None
    if not 0 <= workers <= 5:
        raise ValueError("workers must be between 0 and 5")
    return workers


def validate_ttl_hours(value, max_hours: int = 168) -> int:
    try:
        hours = int(value)
    except (TypeError, ValueError):
        raise ValueError("lifetime must be an integer number of hours") from None
    if not 1 <= hours <= max_hours:
        raise ValueError(f"lifetime must be between 1 and {max_hours} hours")
    return hours


def validate_image(value: str | None) -> str:
    image = (value or DEFAULT_IMAGE).strip()
    if not IMAGE_RE.fullmatch(image):
        raise ValueError("image must be a valid container image reference")
    return image


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def utc_after(hours: int) -> str:
    return (
        datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=hours)
    ).isoformat()


def rewrite_kubeconfig(text: str, public_host: str | None) -> str:
    """Point a kind kubeconfig at public_host while keeping localhost cert SANs."""
    host = (public_host or "").strip()
    if not host:
        return text

    lines = text.splitlines()
    has_tls_server_name = any(
        line.strip().startswith("tls-server-name:") for line in lines
    )
    out: list[str] = []
    replaced = False

    for line in lines:
        match = re.match(r"^(\s*)server:\s*https://[^:/\s]+(:\d+)\s*$", line)
        if match and not replaced:
            indent, port = match.group(1), match.group(2)
            out.append(f"{indent}server: https://{host}{port}")
            if not has_tls_server_name and host not in {"127.0.0.1", "localhost"}:
                out.append(f"{indent}tls-server-name: localhost")
            replaced = True
            continue
        out.append(line)

    return "\n".join(out) + ("\n" if text.endswith("\n") else "")
