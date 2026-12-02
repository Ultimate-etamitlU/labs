"""Shared validation and kubeconfig helpers for the kind lab portal."""

from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timedelta, timezone

NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,28}[a-z0-9])?$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
DEFAULT_IMAGE = "kindest/node:v1.34.0"
OVN_IMAGE_RE = re.compile(
    r"^[a-z0-9][a-z0-9._/-]{0,199}(?::[A-Za-z0-9._-]{1,128})?"
    r"(?:@sha256:[a-f0-9]{64})?$"
)
DEFAULT_OVN_IMAGE_REGISTRIES = (
    "docker.io",
    "gcr.io",
    "ghcr.io",
    "public.ecr.aws",
    "quay.io",
    "registry.k8s.io",
)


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


def ovn_image_registries() -> tuple[str, ...]:
    """Allowed registries for ovn-kubernetes images (comma list env override)."""
    raw = os.environ.get("OVN_IMAGE_REGISTRIES", "")
    if not raw.strip():
        return DEFAULT_OVN_IMAGE_REGISTRIES
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


def validate_ovn_image(value: str | None) -> str:
    """Validate an optional ovn-kubernetes image reference to deploy."""
    image = (value or "").strip()
    if not image:
        return ""
    if not OVN_IMAGE_RE.fullmatch(image):
        raise ValueError("ovn image must be a valid container image reference")
    if "/" in image:
        first = image.split("/", 1)[0]
        if "." in first or ":" in first:
            allowed = ovn_image_registries()
            if first.lower() not in allowed:
                raise ValueError(
                    "ovn image registry must be one of: " + ", ".join(allowed)
                )
    return image


SOURCE_TYPES = ("image", "patch", "git")
GIT_URL_RE = re.compile(r"^https://(github\.com|gitlab\.com)/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
PR_REF_RE = re.compile(r"^(pull|merge-requests)/[0-9]{1,7}/head$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
MAX_PATCH_BYTES = 2 * 1024 * 1024


def validate_source_type(value: str | None) -> str:
    source_type = (value or "image").strip().lower()
    if source_type not in SOURCE_TYPES:
        raise ValueError("source must be one of: " + ", ".join(SOURCE_TYPES))
    return source_type


PR_URL_RE = re.compile(
    r"^https://(github\.com|gitlab\.com)/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)"
    r"/(pull|merge_requests)/([0-9]{1,7})/?$"
)


def parse_pr_url(value: str | None) -> tuple[str, str] | None:
    """Convert a GitHub/GitLab PR or MR URL into (repo url, fetch ref)."""
    match = PR_URL_RE.fullmatch((value or "").strip())
    if not match:
        return None
    host, owner, repo, kind, number = match.groups()
    repo_url = f"https://{host}/{owner}/{repo}"
    if host == "github.com":
        return repo_url, f"pull/{number}/head"
    return repo_url, f"merge-requests/{number}/head"


def validate_git_url(value: str | None) -> str:
    url = (value or "").strip().rstrip("/")
    if url.endswith(".git"):
        url = url[: -len(".git")]
    if not GIT_URL_RE.fullmatch(url):
        raise ValueError(
            "git source must be a public https://github.com or https://gitlab.com repo"
        )
    return url


def validate_git_ref(value: str | None) -> str:
    ref = (value or "").strip()
    if not ref:
        raise ValueError("branch or tag is required for a git source")
    if PR_REF_RE.fullmatch(ref):
        return ref
    if not GIT_REF_RE.fullmatch(ref) or ".." in ref:
        raise ValueError("branch or tag contains invalid characters")
    return ref


REPO_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$")


def validate_repo(value: str | None) -> str:
    """Validate a configured repository id (see config/repos.json)."""
    repo = (value or "").strip()
    if not repo:
        return ""
    if not REPO_ID_RE.fullmatch(repo):
        raise ValueError("repository id is invalid")
    return repo


def validate_base_sha(value: str | None) -> str:
    sha = (value or "").strip().lower()
    if not sha:
        return ""
    if not SHA_RE.fullmatch(sha):
        raise ValueError("base commit must be a 7-40 character git SHA")
    return sha


PATCH_NAME_RE = re.compile(r"^[a-f0-9]{32}\.patch$")


def validate_patch_name(value: str | None) -> str:
    name = (value or "").strip()
    if not PATCH_NAME_RE.fullmatch(name):
        raise ValueError("patch file name is invalid")
    return name


def validate_patch(data: bytes, max_bytes: int = MAX_PATCH_BYTES) -> str:
    """Validate an uploaded patch and return its sha256."""
    if not data:
        raise ValueError("patch file is empty")
    if len(data) > max_bytes:
        raise ValueError(f"patch file exceeds {max_bytes // (1024 * 1024)} MiB")
    text = data.decode("utf-8", errors="replace")
    if "diff --git" not in text and not text.lstrip().startswith("--- "):
        raise ValueError("file does not look like a git patch")
    return hashlib.sha256(data).hexdigest()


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
