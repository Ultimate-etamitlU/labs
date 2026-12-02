#!/usr/bin/env python3
"""Host-side kind provisioner for the lab portal."""

from __future__ import annotations

import hmac
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import common  # noqa: E402

ROOT = Path(os.environ.get("KIND_LAB_ROOT", "/kvm/kind-lab"))
CLUSTER_ROOT = ROOT / "clusters"
CACHE_ROOT = ROOT / "cache"
TOKEN_FILE = Path(os.environ.get("AGENT_TOKEN_FILE", str(ROOT / "config" / "agent.token")))
KIND_BIN = os.environ.get("KIND_BIN", "/usr/bin/kind")
KUBECTL_BIN = os.environ.get("KUBECTL_BIN", "/usr/local/bin/kubectl")
OC_BIN = os.environ.get("OC_BIN", "/usr/local/bin/oc")
GIT_BIN = os.environ.get("GIT_BIN", "/usr/bin/git")
BASH_BIN = os.environ.get("BASH_BIN", "/usr/bin/bash")
PODMAN_BIN = os.environ.get("PODMAN_BIN", "/usr/bin/podman")
BIND = os.environ.get("AGENT_BIND", "127.0.0.1")
PORT = int(os.environ.get("AGENT_PORT", "19090"))
PREFIX = "lab-"
MAX_CLUSTERS = int(os.environ.get("MAX_CLUSTERS", "3"))
MAX_CLUSTER_WORKERS = int(os.environ.get("MAX_CLUSTER_WORKERS", "5"))
DEFAULT_IMAGE = os.environ.get("DEFAULT_NODE_IMAGE", common.DEFAULT_IMAGE)
API_PORT_BASE = int(os.environ.get("API_PORT_BASE", "31000"))
API_PORT_SPAN = int(os.environ.get("API_PORT_SPAN", "100"))
OVN_REPO_URL = os.environ.get(
    "OVN_REPO_URL", "https://github.com/ovn-kubernetes/ovn-kubernetes.git"
)
OVN_REPO_BRANCH = os.environ.get("OVN_REPO_BRANCH", "master")
OVN_REPO_DIR = CACHE_ROOT / "ovn-kubernetes"
OVN_DEPLOY_TIMEOUT = int(os.environ.get("OVN_DEPLOY_TIMEOUT", "1800"))
OVN_BUILD_TIMEOUT = int(os.environ.get("OVN_BUILD_TIMEOUT", "1800"))
OVN_IMAGE_FAMILY = os.environ.get("OVN_IMAGE_FAMILY", "fedora")
REPO_CONFIG_PATH = Path(
    os.environ.get("KIND_LAB_REPOS", str(ROOT / "config" / "repos.json"))
)
PACKAGE_REPO_CONFIG = Path(__file__).resolve().parent.parent / "config" / "repos.json"
DEFAULT_REPO_ID = os.environ.get("DEFAULT_REPO_ID", "ovn-kubernetes")
REPO_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
REGISTRY_NAME = os.environ.get("REGISTRY_NAME", "kind-lab-registry")
REGISTRY_PORT = int(os.environ.get("REGISTRY_PORT", "5000"))
REGISTRY_IMAGE = os.environ.get("REGISTRY_IMAGE", "docker.io/library/registry:2")
SKOPEO_BIN = os.environ.get("SKOPEO_BIN", "/usr/bin/skopeo")
MAKE_BIN = os.environ.get("MAKE_BIN", "/usr/bin/make")
REGISTRY_HOST_REF = f"127.0.0.1:{REGISTRY_PORT}"
BUILD_ROOT = ROOT / "builds"
UPLOAD_ROOT = ROOT / "data" / "uploads"
MUTATION_LOCK = threading.Lock()


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["KIND_EXPERIMENTAL_PROVIDER"] = "podman"
    env["CONTAINERS_STORAGE_CONF"] = str(ROOT / "config" / "storage.conf")
    env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin"
    # systemd does not set HOME; without it kubectl writes a relative
    # .kube/cache into the working directory (the helm chart) and breaks
    # deploys with oversized release secrets.
    env["HOME"] = os.environ.get("HOME") or "/root"
    # Image builds need several GB of scratch space; the root filesystem is
    # small, so keep temp files on the kind-lab volume.
    tmp_dir = Path(os.environ.get("KIND_LAB_TMP", str(ROOT / "tmp")))
    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(tmp_dir)
    except OSError:
        pass
    return env


def _run_capture(args: list[str], timeout: int = 60) -> tuple[int, str, str]:
    proc = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_env(),
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _run_logged(
    args: list[str],
    log_path: Path,
    timeout: int = 900,
    env_extra: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = _env()
    if env_extra:
        env.update(env_extra)
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"\n$ {' '.join(args)}\n")
        log.flush()
        proc = subprocess.run(
            args,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            cwd=str(cwd) if cwd else None,
            timeout=timeout,
        )
    return proc.returncode


def _kind_clusters() -> list[str]:
    rc, out, err = _run_capture([KIND_BIN, "get", "clusters"], timeout=60)
    if rc != 0:
        raise RuntimeError((err or out).strip() or "kind get clusters failed")
    return [
        line.strip()
        for line in out.splitlines()
        if line.strip().startswith(PREFIX)
    ]


def _parse_source(payload: dict) -> dict:
    source = payload.get("source") or {}
    if not source and payload.get("ovn_image"):
        source = {"type": "image", "image": payload.get("ovn_image")}
    if not source:
        return {}
    source = dict(source)
    source["type"] = common.validate_source_type(source.get("type"))
    if source["type"] == "image":
        image = common.validate_ovn_image(
            source.get("image") or payload.get("ovn_image")
        )
        if not image:
            raise ValueError("image source requires an image reference")
        source["image"] = image
    elif source["type"] == "patch":
        common.validate_base_sha(source.get("base_sha"))
        common.validate_patch_name(source.get("patch_name"))
    elif source["type"] == "git":
        source["url"] = common.validate_git_url(source.get("url"))
        source["ref"] = common.validate_git_ref(source.get("ref"))
    return source


def _validate_create(
    payload: dict, existing: list[str]
) -> tuple[str, int, str, dict]:
    name = common.validate_name(str(payload.get("name", "")))
    workers = common.validate_workers(payload.get("workers", 0))
    if workers > MAX_CLUSTER_WORKERS:
        raise ValueError(f"workers must be between 0 and {MAX_CLUSTER_WORKERS}")
    image = common.validate_image(payload.get("image") or DEFAULT_IMAGE)
    source = _parse_source(payload)
    if PREFIX + name in existing:
        raise FileExistsError(f"cluster {name} already exists")
    if len(existing) >= MAX_CLUSTERS:
        raise RuntimeError(f"cluster limit reached ({MAX_CLUSTERS})")
    return name, workers, image, source


def _api_port(name: str) -> int:
    used: set[int] = set()
    for cfg in CLUSTER_ROOT.glob("*/kind-config.yaml"):
        try:
            match = re.search(
                r"^\s*apiServerPort:\s*(\d+)\s*$", cfg.read_text(), re.MULTILINE
            )
            if match:
                used.add(int(match.group(1)))
        except OSError:
            continue

    start = API_PORT_BASE + (zlib.crc32(name.encode()) % API_PORT_SPAN)
    for offset in range(API_PORT_SPAN):
        port = API_PORT_BASE + ((start - API_PORT_BASE + offset) % API_PORT_SPAN)
        if port in used:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RuntimeError("no free API port in configured range")


def _kind_config(workers: int, api_port: int) -> str:
    nodes = ["  - role: control-plane"] + ["  - role: worker"] * workers
    return "\n".join(
        [
            "kind: Cluster",
            "apiVersion: kind.x-k8s.io/v1alpha4",
            "networking:",
            '  apiServerAddress: "0.0.0.0"',
            f"  apiServerPort: {api_port}",
            # Let containerd honour /etc/containerd/certs.d so nodes can pull
            # from the portal registry over the kind network.
            "containerdConfigPatches:",
            '- |-',
            '  [plugins."io.containerd.cri.v1.images".registry]',
            '    config_path = "/etc/containerd/certs.d"',
            "nodes:",
            *nodes,
            "",
        ]
    )


def _default_repos() -> list[dict]:
    return [
        {
            "id": DEFAULT_REPO_ID,
            "label": "ovn-kubernetes (upstream)",
            "url": OVN_REPO_URL.removesuffix(".git"),
            "default_ref": OVN_REPO_BRANCH,
            "deploy": "kind-sh",
            "image_name": f"ovn-daemonset-{OVN_IMAGE_FAMILY}",
            "build_cmd": (
                "make -C dist/images IMAGE={image} OCI_BIN=podman "
                f"{OVN_IMAGE_FAMILY}-image"
            ),
        }
    ]


def _clean_rel_path(value: str) -> str:
    path = str(value or "").strip()
    if not path or Path(path).is_absolute() or ".." in Path(path).parts:
        raise ValueError(f"invalid repository manifest path: {path!r}")
    return path


def _validate_repo(entry: dict) -> dict:
    if not isinstance(entry, dict):
        raise ValueError("repository entry must be an object")
    repo = dict(entry)
    repo["id"] = common.validate_repo(repo.get("id"))
    if not repo["id"]:
        raise ValueError("repository id is required")
    repo["label"] = str(repo.get("label") or repo["id"])
    repo["url"] = common.validate_git_url(repo.get("url"))
    repo["default_ref"] = common.validate_git_ref(repo.get("default_ref") or "master")
    repo["deploy"] = str(repo.get("deploy") or "kind-sh")
    if repo["deploy"] not in {"kind-sh", "manifests"}:
        raise ValueError(f"unsupported deploy mode: {repo['deploy']}")
    image_name = str(repo.get("image_name") or repo["id"])
    if not REPO_IMAGE_RE.fullmatch(image_name):
        raise ValueError(f"invalid image name: {image_name}")
    repo["image_name"] = image_name
    build_cmd = str(repo.get("build_cmd") or "")
    if not build_cmd:
        if repo["deploy"] != "kind-sh":
            raise ValueError(f"repository {repo['id']} has no build command")
        build_cmd = (
            "make -C dist/images IMAGE={image} OCI_BIN=podman "
            f"{OVN_IMAGE_FAMILY}-image"
        )
    repo["build_cmd"] = build_cmd
    repo["post_create"] = [
        str(command).strip()
        for command in repo.get("post_create") or []
        if str(command).strip()
    ]
    node_image_cmd = str(repo.get("node_image_cmd") or "").strip()
    if node_image_cmd:
        repo["node_image_cmd"] = node_image_cmd
        node_image_name = str(
            repo.get("node_image_name") or f"kind-lab-node-{repo['id']}"
        )
        if not REPO_IMAGE_RE.fullmatch(node_image_name):
            raise ValueError(f"invalid node image name: {node_image_name}")
        repo["node_image_name"] = node_image_name
    prerequisites = [
        str(url).strip() for url in repo.get("prerequisites") or [] if str(url).strip()
    ]
    for url in prerequisites:
        if not url.startswith("https://"):
            raise ValueError(f"prerequisite must be an https URL: {url}")
    repo["prerequisites"] = prerequisites
    if repo["deploy"] == "manifests":
        manifests = [_clean_rel_path(path) for path in repo.get("manifests") or []]
        if not manifests:
            raise ValueError(f"repository {repo['id']} has no manifests")
        repo["manifests"] = manifests
        repo["image_prefixes"] = [
            str(prefix).strip().rstrip(":/")
            for prefix in repo.get("image_prefixes") or []
            if str(prefix).strip()
        ]
        repo["wait_pods"] = [
            str(selector).strip()
            for selector in repo.get("wait_pods") or []
            if str(selector).strip()
        ]
    return repo


def _load_repos() -> list[dict]:
    path = REPO_CONFIG_PATH if REPO_CONFIG_PATH.is_file() else PACKAGE_REPO_CONFIG
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"cannot read repository config {path}: {exc}")
        entries = data.get("repos") if isinstance(data, dict) else data
    else:
        entries = _default_repos()
    repos = [_validate_repo(entry) for entry in entries or []]
    if not repos:
        raise RuntimeError("repository config lists no repositories")
    ids = [repo["id"] for repo in repos]
    if len(ids) != len(set(ids)):
        raise RuntimeError("repository config contains duplicate ids")
    return repos


def list_repos() -> list[dict]:
    return [
        {
            "id": repo["id"],
            "label": repo["label"],
            "url": repo["url"],
            "default_ref": repo["default_ref"],
            "deploy": repo["deploy"],
        }
        for repo in _load_repos()
    ]


def _repo_by_id(repo_id: str) -> dict:
    for repo in _load_repos():
        if repo["id"] == repo_id:
            return repo
    raise ValueError(f"unknown repository: {repo_id}")


def _repo_dir(repo: dict) -> Path:
    return CACHE_ROOT / repo["id"]


def _ensure_repo(repo: dict) -> tuple[Path, str]:
    """Clone or refresh the cached public checkout for a configured repo."""
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    repo_dir = _repo_dir(repo)
    log_path = CACHE_ROOT / f"{repo['id']}-repo.log"
    branch = repo["default_ref"]
    if not (repo_dir / ".git").is_dir():
        if repo_dir.exists():
            shutil.rmtree(repo_dir, ignore_errors=True)
        rc = _run_logged(
            [
                GIT_BIN,
                "clone",
                "--depth",
                "1",
                "--branch",
                branch,
                repo["url"],
                str(repo_dir),
            ],
            log_path,
            timeout=600,
        )
        if rc != 0:
            raise RuntimeError(
                f"{repo['id']} clone failed (exit {rc}); see {log_path}"
            )
    else:
        rc = _run_logged(
            [
                GIT_BIN,
                "-C",
                str(repo_dir),
                "fetch",
                "--depth",
                "1",
                "origin",
                branch,
            ],
            log_path,
            timeout=600,
        )
        if rc != 0:
            raise RuntimeError(
                f"{repo['id']} fetch failed (exit {rc}); see {log_path}"
            )
        rc = _run_logged(
            [GIT_BIN, "-C", str(repo_dir), "reset", "--hard", "FETCH_HEAD"],
            log_path,
            timeout=120,
        )
        if rc != 0:
            raise RuntimeError(
                f"{repo['id']} checkout failed (exit {rc}); see {log_path}"
            )
        # Drop untracked leftovers (e.g. .kube caches) so they cannot end up
        # packaged into the helm chart.
        rc = _run_logged(
            [GIT_BIN, "-C", str(repo_dir), "clean", "-fdq"],
            log_path,
            timeout=120,
        )
        if rc != 0:
            raise RuntimeError(
                f"{repo['id']} clean failed (exit {rc}); see {log_path}"
            )

    rc, out, err = _run_capture(
        [GIT_BIN, "-C", str(repo_dir), "rev-parse", "HEAD"], timeout=30
    )
    if rc != 0:
        raise RuntimeError(
            (err or out).strip() or f"cannot read {repo['id']} revision"
        )
    return repo_dir, out.strip()


def _ovn_pods_ready(kubeconfig: Path) -> bool:
    """Whether every pod in the ovn-kubernetes namespace is Ready."""
    rc, _, _ = _run_capture(
        [
            KUBECTL_BIN,
            "--kubeconfig",
            str(kubeconfig),
            "wait",
            "-n",
            "ovn-kubernetes",
            "--for=condition=ready",
            "pods",
            "--all",
            "--timeout=180s",
        ],
        timeout=240,
    )
    return rc == 0


def deploy_ovn(
    name: str,
    ovn_image: str,
    cluster_dir: Path,
    repo_spec: dict | None = None,
    local_registry: bool = False,
) -> dict:
    """Deploy ovn-kubernetes into an existing kind cluster with the given image."""
    repo_spec = repo_spec or _repo_by_id(DEFAULT_REPO_ID)
    repo, repo_sha = _ensure_repo(repo_spec)
    script = repo / "contrib" / "kind.sh"
    if not script.is_file():
        raise RuntimeError(f"deploy script missing: {script}")
    kubeconfig = cluster_dir / "kubeconfig.yaml"
    if not kubeconfig.is_file():
        raise FileNotFoundError(f"kubeconfig missing for cluster {name}")

    if not local_registry:
        # kind.sh's install_image() does `podman save` on the local graphroot,
        # so a remote image must exist there before the deploy runs.
        rc = _run_logged(
            [PODMAN_BIN, "pull", ovn_image],
            cluster_dir / "deploy.log",
            timeout=900,
        )
        if rc != 0:
            raise RuntimeError(
                f"failed to pull {ovn_image} (exit {rc}); "
                f"see {cluster_dir / 'deploy.log'}"
            )

    args = [
        BASH_BIN,
        str(script),
        "--deploy",
        "-ov",
        ovn_image,
        "-cn",
        PREFIX + name,
        "-kc",
        str(kubeconfig),
    ]
    if local_registry:
        # image lives in the portal registry; skip kind load, nodes pull it.
        args.append("-lr")
    rc = _run_logged(
        args,
        cluster_dir / "deploy.log",
        timeout=OVN_DEPLOY_TIMEOUT,
        env_extra={
            "KUBECONFIG": str(kubeconfig),
            "KIND_CLUSTER_NAME": PREFIX + name,
        },
        cwd=repo,
    )
    warning = None
    if rc != 0:
        # kind.sh's wait loop can underflow and exit non-zero even when the
        # deploy succeeded (e.g. a kube-system pod restarts mid-run), so trust
        # the actual pod state over the exit code.
        if not _ovn_pods_ready(kubeconfig):
            raise RuntimeError(
                "ovn-kubernetes deploy failed "
                f"(exit {rc}); see {cluster_dir / 'deploy.log'}"
            )
        warning = (
            f"kind.sh exited {rc} but ovn-kubernetes pods are ready; "
            f"see {cluster_dir / 'deploy.log'}"
        )
    result = {
        "image": ovn_image,
        "repo_sha": repo_sha,
        "deployed_at": common.utc_now(),
    }
    if warning:
        result["warning"] = warning
    return result


def _kind_nodes(name: str) -> list[str]:
    rc, out, err = _run_capture(
        [KIND_BIN, "get", "nodes", "--name", PREFIX + name], timeout=60
    )
    if rc != 0:
        raise RuntimeError((err or out).strip() or "kind get nodes failed")
    return [line.strip() for line in out.splitlines() if line.strip()]


def _registry_reachable() -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{REGISTRY_PORT}/v2/", timeout=5
        ) as resp:
            return resp.status in (200, 401)
    except OSError:
        return False


def _run_registry(log: Path) -> int:
    data_dir = ROOT / "registry"
    data_dir.mkdir(parents=True, exist_ok=True)
    return _run_logged(
        [
            PODMAN_BIN,
            "run",
            "-d",
            "--restart=always",
            "-p",
            f"127.0.0.1:{REGISTRY_PORT}:5000",
            "-v",
            f"{data_dir}:/var/lib/registry:Z",
            "--name",
            REGISTRY_NAME,
            REGISTRY_IMAGE,
        ],
        log,
        timeout=600,
    )


def _ensure_registry(name: str, cluster_dir: Path) -> None:
    """Run the portal registry and point kind nodes at it over the kind network."""
    log = cluster_dir / "build.log"
    rc, out, _ = _run_capture(
        [PODMAN_BIN, "inspect", "-f", "{{.State.Running}}", REGISTRY_NAME]
    )
    if rc != 0:
        rc = _run_registry(log)
        if rc != 0:
            raise RuntimeError(f"registry start failed (exit {rc}); see {log}")
    elif out.strip() != "true" or not _registry_reachable():
        # Container metadata can outlive its runtime state (for example after a
        # storage runroot wipe), and a "running" container may still have a dead
        # conmon/port mapping. Recreate it instead of failing.
        if out.strip() == "true":
            _run_capture([PODMAN_BIN, "rm", "-f", REGISTRY_NAME], timeout=120)
        rc = _run_logged([PODMAN_BIN, "start", REGISTRY_NAME], log, timeout=120)
        if rc != 0:
            _run_capture([PODMAN_BIN, "rm", "-f", REGISTRY_NAME], timeout=120)
            rc = _run_registry(log)
        if rc != 0:
            raise RuntimeError(f"registry start failed (exit {rc}); see {log}")

    rc, out, _ = _run_capture(
        [
            PODMAN_BIN,
            "inspect",
            "-f",
            "{{json .NetworkSettings.Networks.kind}}",
            REGISTRY_NAME,
        ]
    )
    if rc == 0 and out.strip() in {"", "null"}:
        _run_capture(
            [PODMAN_BIN, "network", "connect", "kind", REGISTRY_NAME], timeout=60
        )

    hosts = f'[host."http://{REGISTRY_NAME}:{REGISTRY_PORT}"]'
    for node in _kind_nodes(name):
        for registry_host in ("127.0.0.1", "localhost"):
            cert_dir = f"/etc/containerd/certs.d/{registry_host}:{REGISTRY_PORT}"
            _run_capture([PODMAN_BIN, "exec", node, "mkdir", "-p", cert_dir])
            rc, out, err = _run_capture(
                [
                    PODMAN_BIN,
                    "exec",
                    node,
                    "sh",
                    "-c",
                    f"printf '%s\\n' '{hosts}' > {cert_dir}/hosts.toml",
                ],
                timeout=60,
            )
            if rc != 0:
                raise RuntimeError(
                    f"registry config failed on {node}: {(err or out).strip()}"
                )


def _image_in_registry(image: str) -> bool:
    rc, _, _ = _run_capture(
        [SKOPEO_BIN, "inspect", "--tls-verify=false", f"docker://{image}"],
        timeout=60,
    )
    return rc == 0


def _push_image(image: str, log: Path) -> None:
    for attempt in range(5):
        rc = _run_logged(
            [PODMAN_BIN, "push", "--tls-verify=false", image], log, timeout=1200
        )
        if rc == 0:
            return
        if attempt < 4:
            time.sleep(3)
    raise RuntimeError(f"image push failed (exit {rc}); see {log}")


def _build_context(worktree: Path, name: str) -> Path:
    """Copy a worktree into a self-contained git repository.

    Plugin build scripts run git inside their build container (for example to
    derive a version), but a worktree's .git is a file pointing at the parent
    repository, whose path does not exist inside the container. Copy the tree
    and initialise a throwaway repository so those scripts succeed; the source
    revision stays recorded in meta.json.
    """
    context = BUILD_ROOT / f"{name}-src"
    shutil.rmtree(context, ignore_errors=True)
    shutil.copytree(
        worktree,
        context,
        symlinks=True,
        ignore=shutil.ignore_patterns(".git"),
    )
    rc, _, err = _run_capture([GIT_BIN, "-C", str(context), "init", "-q"], timeout=60)
    if rc != 0:
        raise RuntimeError(f"cannot prepare build context: {err.strip()}")
    rc, _, err = _run_capture([GIT_BIN, "-C", str(context), "add", "-A"], timeout=900)
    if rc != 0:
        raise RuntimeError(f"cannot prepare build context: {err.strip()}")
    rc, _, err = _run_capture(
        [
            GIT_BIN,
            "-C",
            str(context),
            "-c",
            "user.name=kind-lab",
            "-c",
            "user.email=kind-lab@localhost",
            "commit",
            "-qm",
            "kind-lab build context",
        ],
        timeout=300,
    )
    if rc != 0:
        raise RuntimeError(f"cannot prepare build context: {err.strip()}")
    return context


def _prepare_node_image(
    payload: dict, name: str, cluster_dir: Path, repo_spec: dict
) -> str:
    """Build the repository's custom kind node image for this source revision.

    Repositories such as ovs-cni need a node image with extra packages (OVS)
    before the cluster exists, so this runs ahead of kind create.
    """
    source = payload.get("source") or {}
    source_type = common.validate_source_type(source.get("type"))
    if source_type == "image":
        raise ValueError("prebuilt image sources cannot provide a custom node image")
    repo, repo_sha = _ensure_repo(repo_spec)
    log = cluster_dir / "build.log"
    worktree = BUILD_ROOT / f"{name}-node"
    shutil.rmtree(worktree, ignore_errors=True)
    _run_capture([GIT_BIN, "-C", str(repo), "worktree", "prune"], timeout=60)

    patch_path = None
    if source_type == "patch":
        patch_name = common.validate_patch_name(source.get("patch_name"))
        patch_path = (UPLOAD_ROOT / patch_name).resolve()
        if UPLOAD_ROOT.resolve() not in patch_path.parents or not patch_path.is_file():
            raise ValueError("patch file not found")
        commit = _resolve_commit(
            repo,
            common.validate_base_sha(source.get("base_sha")) or repo_sha,
            log,
        )
    else:
        url = common.validate_git_url(source.get("url"))
        ref = common.validate_git_ref(source.get("ref"))
        rc = _run_logged(
            [GIT_BIN, "-C", str(repo), "fetch", "--depth", "1", url, ref],
            log,
            timeout=900,
        )
        if rc != 0:
            raise RuntimeError(
                f"git fetch of {url} {ref} failed (exit {rc}); see {log}"
            )
        rc, out, err = _run_capture(
            [GIT_BIN, "-C", str(repo), "rev-parse", "FETCH_HEAD"], timeout=30
        )
        if rc != 0:
            raise RuntimeError((err or out).strip() or "cannot resolve fetched commit")
        commit = out.strip()

    rc = _run_logged(
        [
            GIT_BIN,
            "-C",
            str(repo),
            "worktree",
            "add",
            "--detach",
            str(worktree),
            commit,
        ],
        log,
        timeout=300,
    )
    if rc != 0:
        raise RuntimeError(f"worktree create failed (exit {rc}); see {log}")
    if patch_path is not None:
        rc = _run_logged(
            [GIT_BIN, "-C", str(worktree), "apply", str(patch_path)],
            log,
            timeout=120,
        )
        if rc != 0:
            raise RuntimeError(
                f"patch does not apply to {commit} (exit {rc}); see {log}"
            )

    context = _build_context(worktree, f"{name}-node")
    # Unqualified names are normalised to docker.io/library and kind tries to
    # pull them; a localhost/ reference resolves to the local podman store.
    image = f"localhost/{repo_spec['node_image_name']}:{commit[:12]}"
    rc, _, _ = _run_capture([PODMAN_BIN, "image", "exists", image], timeout=60)
    if rc == 0:
        return image
    command = repo_spec["node_image_cmd"].format(
        node_image=image, image=image
    )
    rc = _run_logged(
        [BASH_BIN, "-c", command],
        log,
        timeout=OVN_BUILD_TIMEOUT,
        cwd=context,
    )
    if rc != 0:
        raise RuntimeError(f"node image build failed (exit {rc}); see {log}")
    return image


def _build_dir(worktree: Path, name: str, repo_spec: dict) -> Path:
    if repo_spec["deploy"] == "manifests":
        return _build_context(worktree, name)
    return worktree


def _build_repo_image(
    worktree: Path, repo_spec: dict, image: str, cluster_dir: Path
) -> None:
    log = cluster_dir / "build.log"
    command = repo_spec["build_cmd"].format(image=image)
    rc = _run_logged(
        [BASH_BIN, "-c", command],
        log,
        timeout=OVN_BUILD_TIMEOUT,
        cwd=worktree,
    )
    if rc != 0:
        raise RuntimeError(f"image build failed (exit {rc}); see {log}")


def _deploy_manifests(
    name: str,
    repo_spec: dict,
    worktree: Path,
    image: str,
    cluster_dir: Path,
) -> dict:
    """Apply a plugin repo's manifests with the freshly built image."""
    kubeconfig = cluster_dir / "kubeconfig.yaml"
    if not kubeconfig.is_file():
        raise FileNotFoundError(f"kubeconfig missing for cluster {name}")
    log = cluster_dir / "deploy.log"
    rendered_dir = cluster_dir / "rendered"
    rendered_dir.mkdir(exist_ok=True)
    for index, url in enumerate(repo_spec.get("prerequisites") or []):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                text = response.read().decode("utf-8")
        except OSError as exc:
            raise RuntimeError(f"cannot fetch prerequisite {url}: {exc}")
        rendered = rendered_dir / f"prerequisite-{index}.yaml"
        rendered.write_text(text, encoding="utf-8")
        rc = _run_logged(
            [
                KUBECTL_BIN,
                "--kubeconfig",
                str(kubeconfig),
                "apply",
                "-f",
                str(rendered),
            ],
            log,
            timeout=600,
        )
        if rc != 0:
            raise RuntimeError(f"prerequisite apply failed for {url}; see {log}")

    prefixes = repo_spec.get("image_prefixes") or []
    for rel in repo_spec["manifests"]:
        source = worktree / rel
        if not source.is_file():
            raise RuntimeError(f"manifest missing: {rel}")
        text = source.read_text(encoding="utf-8")
        for prefix in prefixes:
            # Replace the whole image token so a manifest pinned to :latest or
            # :stable resolves to the image built from this source.
            text = re.sub(
                rf"(image:\s*){re.escape(prefix)}(?::\S+)?",
                lambda match: f"{match.group(1)}{image}",
                text,
            )
        rendered = rendered_dir / Path(rel).name
        rendered.write_text(text, encoding="utf-8")
        rc = _run_logged(
            [
                KUBECTL_BIN,
                "--kubeconfig",
                str(kubeconfig),
                "apply",
                "-f",
                str(rendered),
            ],
            log,
            timeout=600,
        )
        if rc != 0:
            raise RuntimeError(f"manifest apply failed for {rel}; see {log}")

    for selector in repo_spec.get("wait_pods") or []:
        namespace, _, labels = selector.partition(":")
        namespace = namespace or "kube-system"
        # Controllers need a moment to create pods, and kubectl wait fails
        # immediately when the selector matches nothing yet.
        deadline = time.time() + 300
        while time.time() < deadline:
            rc, out, _ = _run_capture(
                [
                    KUBECTL_BIN,
                    "--kubeconfig",
                    str(kubeconfig),
                    "-n",
                    namespace,
                    "get",
                    "pods",
                    "-l",
                    labels,
                    "--no-headers",
                ],
                timeout=30,
            )
            if rc == 0 and out.strip():
                break
            time.sleep(5)
        else:
            raise RuntimeError(
                f"no pods matching {labels!r} appeared; see {log}"
            )
        rc = _run_logged(
            [
                KUBECTL_BIN,
                "--kubeconfig",
                str(kubeconfig),
                "-n",
                namespace,
                "wait",
                "--for=condition=ready",
                "pods",
                "-l",
                labels,
                "--timeout=300s",
            ],
            log,
            timeout=360,
        )
        if rc != 0:
            raise RuntimeError(
                f"pods matching {labels!r} did not become ready; see {log}"
            )
    return {"image": image, "deployed_at": common.utc_now()}


def _resolve_commit(repo: Path, rev: str, log: Path) -> str:
    rc, _, _ = _run_capture(
        [GIT_BIN, "-C", str(repo), "cat-file", "-e", f"{rev}^{{commit}}"],
        timeout=30,
    )
    if rc != 0:
        _run_logged(
            [GIT_BIN, "-C", str(repo), "fetch", "--depth", "1", "origin", rev],
            log,
            timeout=600,
        )
    rc, out, err = _run_capture(
        [GIT_BIN, "-C", str(repo), "rev-parse", f"{rev}^{{commit}}"], timeout=30
    )
    if rc != 0:
        raise RuntimeError((err or out).strip() or f"cannot resolve commit {rev}")
    return out.strip()


def _resolve_source(
    payload: dict, name: str, cluster_dir: Path, repo_spec: dict
) -> tuple[str, dict]:
    """Turn a source spec into a deployable image reference plus provenance."""
    source = payload.get("source") or {}
    if not source and payload.get("ovn_image"):
        source = {"type": "image", "image": payload.get("ovn_image")}
    if not source:
        return "", {}

    source_type = common.validate_source_type(source.get("type"))
    if source_type == "image":
        image = common.validate_ovn_image(
            source.get("image") or payload.get("ovn_image")
        )
        if not image:
            raise ValueError("image source requires an image reference")
        return image, {"type": "image", "image": image}

    if source_type == "git":
        url = common.validate_git_url(source.get("url"))
        ref = common.validate_git_ref(source.get("ref"))
        repo, repo_sha = _ensure_repo(repo_spec)
        build_log = cluster_dir / "build.log"
        rc = _run_logged(
            [GIT_BIN, "-C", str(repo), "fetch", "--depth", "1", url, ref],
            build_log,
            timeout=900,
        )
        if rc != 0:
            raise RuntimeError(
                f"git fetch of {url} {ref} failed (exit {rc}); see {build_log}"
            )
        rc, out, err = _run_capture(
            [GIT_BIN, "-C", str(repo), "rev-parse", "FETCH_HEAD"], timeout=30
        )
        if rc != 0:
            raise RuntimeError((err or out).strip() or "cannot resolve fetched commit")
        commit = out.strip()

        worktree = BUILD_ROOT / name
        shutil.rmtree(worktree, ignore_errors=True)
        _run_capture([GIT_BIN, "-C", str(repo), "worktree", "prune"], timeout=60)
        rc = _run_logged(
            [
                GIT_BIN,
                "-C",
                str(repo),
                "worktree",
                "add",
                "--detach",
                str(worktree),
                commit,
            ],
            build_log,
            timeout=300,
        )
        if rc != 0:
            raise RuntimeError(f"worktree create failed (exit {rc}); see {build_log}")

        image = (
            f"{REGISTRY_HOST_REF}/{repo_spec['image_name']}"
            f":branch-{commit[:12]}"
        )
        if not _image_in_registry(image):
            rc, _, _ = _run_capture(
                [PODMAN_BIN, "image", "exists", image], timeout=60
            )
            if rc != 0:
                legacy = image.replace(
                    REGISTRY_HOST_REF, f"localhost:{REGISTRY_PORT}", 1
                )
                rc, _, _ = _run_capture(
                    [PODMAN_BIN, "image", "exists", legacy], timeout=60
                )
                if rc == 0:
                    _run_capture([PODMAN_BIN, "tag", legacy, image], timeout=60)
                else:
                    _build_repo_image(
                        _build_dir(worktree, name, repo_spec),
                        repo_spec,
                        image,
                        cluster_dir,
                    )
            _push_image(image, build_log)

        return image, {
            "type": "git",
            "repo": repo_spec["id"],
            "url": url,
            "ref": ref,
            "commit": commit,
            "image": image,
            "repo_sha": repo_sha,
        }

    # patch
    patch_name = common.validate_patch_name(source.get("patch_name"))
    patch_path = (UPLOAD_ROOT / patch_name).resolve()
    upload_root = UPLOAD_ROOT.resolve()
    if upload_root not in patch_path.parents or not patch_path.is_file():
        raise ValueError("patch file not found")
    patch_sha = common.validate_patch(patch_path.read_bytes())
    expected = str(source.get("patch_sha256") or "").strip().lower()
    if expected and expected != patch_sha:
        raise ValueError("patch checksum mismatch")
    base_sha = common.validate_base_sha(source.get("base_sha"))

    repo, repo_sha = _ensure_repo(repo_spec)
    build_log = cluster_dir / "build.log"
    base = _resolve_commit(repo, base_sha or repo_sha, build_log)

    worktree = BUILD_ROOT / name
    shutil.rmtree(worktree, ignore_errors=True)
    _run_capture([GIT_BIN, "-C", str(repo), "worktree", "prune"], timeout=60)
    rc = _run_logged(
        [
            GIT_BIN,
            "-C",
            str(repo),
            "worktree",
            "add",
            "--detach",
            str(worktree),
            base,
        ],
        build_log,
        timeout=300,
    )
    if rc != 0:
        raise RuntimeError(f"worktree create failed (exit {rc}); see {build_log}")
    rc = _run_logged(
        [GIT_BIN, "-C", str(worktree), "apply", str(patch_path)],
        build_log,
        timeout=120,
    )
    if rc != 0:
        raise RuntimeError(
            f"patch does not apply to {base} (exit {rc}); see {build_log}"
        )

    image = (
        f"{REGISTRY_HOST_REF}/{repo_spec['image_name']}"
        f":patch-{patch_sha[:12]}"
    )
    if not _image_in_registry(image):
        rc, _, _ = _run_capture([PODMAN_BIN, "image", "exists", image], timeout=60)
        if rc != 0:
            legacy = image.replace(REGISTRY_HOST_REF, f"localhost:{REGISTRY_PORT}", 1)
            rc, _, _ = _run_capture(
                [PODMAN_BIN, "image", "exists", legacy], timeout=60
            )
            if rc == 0:
                _run_capture([PODMAN_BIN, "tag", legacy, image], timeout=60)
            else:
                _build_repo_image(
                        _build_dir(worktree, name, repo_spec),
                        repo_spec,
                        image,
                        cluster_dir,
                    )
        _push_image(image, build_log)

    return image, {
        "type": "patch",
        "repo": repo_spec["id"],
        "base_sha": base,
        "patch_sha256": patch_sha,
        "image": image,
        "repo_sha": repo_sha,
    }


def _write_meta(cluster_dir: Path, meta: dict) -> None:
    (cluster_dir / "meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )


def create_cluster(payload: dict) -> dict:
    with MUTATION_LOCK:
        existing = _kind_clusters()
        name, workers, image, source = _validate_create(payload, existing)
        repo_id = common.validate_repo(payload.get("repo")) or DEFAULT_REPO_ID
        repo_spec = _repo_by_id(repo_id) if source else None
        if source and repo_spec["deploy"] != "kind-sh" and source["type"] == "image":
            raise ValueError(
                f"repository {repo_spec['id']} deploys from source, not an image ref"
            )
        cluster_dir = CLUSTER_ROOT / name
        if cluster_dir.exists():
            raise FileExistsError(f"cluster directory already exists: {cluster_dir}")

        cluster_dir.mkdir(parents=True)
        api_port = _api_port(name)
        config_path = cluster_dir / "kind-config.yaml"
        config_path.write_text(_kind_config(workers, api_port), encoding="utf-8")
        meta = {
            "name": name,
            "workers": workers,
            "image": image,
            "ovn_image": source.get("image", "") if source else "",
            "source": {"type": source.get("type", "")} if source else {},
            "api_port": api_port,
            "created_at": common.utc_now(),
            "phase": "creating",
        }
        _write_meta(cluster_dir, meta)

        try:
            if source and repo_spec.get("node_image_cmd"):
                image = _prepare_node_image(payload, name, cluster_dir, repo_spec)
                meta["node_image"] = image
                _write_meta(cluster_dir, meta)
            rc = _run_logged(
                [
                    KIND_BIN,
                    "create",
                    "cluster",
                    "--name",
                    PREFIX + name,
                    "--kubeconfig",
                    str(cluster_dir / "kubeconfig.yaml"),
                    "--config",
                    str(config_path),
                    "--image",
                    image,
                    "--wait",
                    "10m",
                ],
                cluster_dir / "create.log",
                timeout=1200,
            )
            if rc != 0:
                raise RuntimeError(
                    f"kind create failed (exit {rc}); see {cluster_dir / 'create.log'}"
                )

            if source and repo_spec.get("post_create"):
                for node in _kind_nodes(name):
                    for command in repo_spec["post_create"]:
                        rc = _run_logged(
                            [
                                PODMAN_BIN,
                                "exec",
                                node,
                                "sh",
                                "-c",
                                command,
                            ],
                            cluster_dir / "create.log",
                            timeout=300,
                        )
                        if rc != 0:
                            raise RuntimeError(
                                f"post-create command failed on {node}: {command}"
                            )

            if source:
                local_registry = source.get("type") != "image"
                meta["phase"] = "building" if local_registry else "deploying"
                meta["repo"] = repo_spec["id"]
                _write_meta(cluster_dir, meta)
                if local_registry:
                    _ensure_registry(name, cluster_dir)
                ovn_image, source_meta = _resolve_source(
                    payload, name, cluster_dir, repo_spec
                )
                meta["phase"] = "deploying"
                _write_meta(cluster_dir, meta)
                if repo_spec["deploy"] == "kind-sh":
                    deploy_meta = deploy_ovn(
                        name,
                        ovn_image,
                        cluster_dir,
                        repo_spec,
                        local_registry=local_registry,
                    )
                else:
                    context = BUILD_ROOT / f"{name}-src"
                    deploy_meta = _deploy_manifests(
                        name,
                        repo_spec,
                        context if context.is_dir() else BUILD_ROOT / name,
                        ovn_image,
                        cluster_dir,
                    )
                    deploy_meta["repo_sha"] = source_meta.get("commit") or source_meta.get(
                        "base_sha", ""
                    )
                meta["ovn"] = deploy_meta
                meta["ovn_image"] = ovn_image
                meta["source"] = source_meta
                _write_meta(cluster_dir, meta)

            meta["phase"] = "running"
            _write_meta(cluster_dir, meta)
        except Exception as exc:
            meta["phase"] = "failed"
            meta["error"] = str(exc)
            try:
                _write_meta(cluster_dir, meta)
            except OSError:
                pass
            raise
        return meta


def rebuild_cluster(name: str, payload: dict) -> dict:
    """Rebuild an existing cluster from the stored source and redeploy it."""
    with MUTATION_LOCK:
        name = common.validate_name(name)
        cluster_dir = CLUSTER_ROOT / name
        meta_path = cluster_dir / "meta.json"
        if not meta_path.is_file() or PREFIX + name not in _kind_clusters():
            raise FileNotFoundError(f"cluster {name} not found")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        source = _parse_source(payload)
        if not source:
            raise ValueError("rebuild requires a source")
        repo_id = (
            common.validate_repo(payload.get("repo"))
            or str(meta.get("repo") or "")
            or DEFAULT_REPO_ID
        )
        repo_spec = _repo_by_id(repo_id)
        if repo_spec["deploy"] != "kind-sh" and source["type"] == "image":
            raise ValueError(
                f"repository {repo_spec['id']} deploys from source, not an image ref"
            )

        meta["phase"] = "building" if source["type"] != "image" else "deploying"
        meta["repo"] = repo_spec["id"]
        meta.pop("error", None)
        _write_meta(cluster_dir, meta)
        try:
            local_registry = source["type"] != "image"
            if local_registry:
                _ensure_registry(name, cluster_dir)
            ovn_image, source_meta = _resolve_source(
                payload, name, cluster_dir, repo_spec
            )
            meta["phase"] = "deploying"
            _write_meta(cluster_dir, meta)
            if repo_spec["deploy"] == "kind-sh":
                deploy_meta = deploy_ovn(
                    name,
                    ovn_image,
                    cluster_dir,
                    repo_spec,
                    local_registry=local_registry,
                )
            else:
                context = BUILD_ROOT / f"{name}-src"
                deploy_meta = _deploy_manifests(
                    name,
                    repo_spec,
                    context if context.is_dir() else BUILD_ROOT / name,
                    ovn_image,
                    cluster_dir,
                )
                deploy_meta["repo_sha"] = source_meta.get("commit") or source_meta.get(
                    "base_sha", ""
                )
            meta["ovn"] = deploy_meta
            meta["ovn_image"] = ovn_image
            meta["source"] = source_meta
            meta["phase"] = "running"
            _write_meta(cluster_dir, meta)
        except Exception as exc:
            meta["phase"] = "failed"
            meta["error"] = str(exc)
            try:
                _write_meta(cluster_dir, meta)
            except OSError:
                pass
            raise
        return meta


def delete_cluster(name: str) -> dict:
    with MUTATION_LOCK:
        name = common.validate_name(name)
        full_name = PREFIX + name
        cluster_dir = CLUSTER_ROOT / name
        existing = _kind_clusters()
        if full_name in existing:
            rc = _run_logged(
                [
                    KIND_BIN,
                    "delete",
                    "cluster",
                    "--name",
                    full_name,
                    "--kubeconfig",
                    str(cluster_dir / "kubeconfig.yaml"),
                ],
                cluster_dir / "delete.log",
                timeout=600,
            )
            if rc != 0:
                raise RuntimeError(
                    f"kind delete failed (exit {rc}); see {cluster_dir / 'delete.log'}"
                )
        worktree = BUILD_ROOT / name
        if worktree.exists():
            shutil.rmtree(worktree, ignore_errors=True)
            repo_dir = OVN_REPO_DIR
            meta_path = cluster_dir / "meta.json"
            if meta_path.exists():
                try:
                    repo_id = json.loads(
                        meta_path.read_text(encoding="utf-8")
                    ).get("repo")
                    if repo_id:
                        repo_dir = _repo_dir(_repo_by_id(repo_id))
                except (OSError, json.JSONDecodeError, ValueError):
                    pass
            _run_capture(
                [GIT_BIN, "-C", str(repo_dir), "worktree", "prune"], timeout=60
            )
        for suffix in ("-src", "-node", "-node-src"):
            shutil.rmtree(BUILD_ROOT / f"{name}{suffix}", ignore_errors=True)
        shutil.rmtree(cluster_dir, ignore_errors=True)
        return {"name": name, "deleted": True}


def get_kubeconfig(name: str) -> str:
    name = common.validate_name(name)
    rc, out, err = _run_capture(
        [KIND_BIN, "get", "kubeconfig", "--name", PREFIX + name], timeout=60
    )
    if rc != 0:
        raise FileNotFoundError((err or out).strip() or f"cluster {name} not found")
    return out


def get_logs(name: str, lines: int) -> str:
    name = common.validate_name(name)
    cluster_dir = CLUSTER_ROOT / name
    chunks: list[str] = []
    for filename in ("create.log", "build.log", "deploy.log", "delete.log"):
        path = cluster_dir / filename
        if not path.exists():
            continue
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
        chunks.append(f"==> {filename} <==")
        chunks.extend(content[-lines:])
    if not chunks:
        raise FileNotFoundError(f"no logs for cluster {name}")
    return "\n".join(chunks) + "\n"


def exec_cluster_command(name: str, command: str) -> dict:
    """Run a kubectl/oc command against one cluster's kubeconfig."""
    name = common.validate_name(name)
    args = shlex.split(command)
    if not args:
        raise ValueError("empty command")
    if args[0] not in {"kubectl", "oc"}:
        raise ValueError("only kubectl and oc commands are supported")

    kubeconfig = CLUSTER_ROOT / name / "kubeconfig.yaml"
    if not kubeconfig.is_file():
        raise FileNotFoundError(f"kubeconfig not found for cluster {name}")

    binary = KUBECTL_BIN if args[0] == "kubectl" else OC_BIN
    env = _env()
    env["KUBECONFIG"] = str(kubeconfig)
    proc = subprocess.run(
        [binary, *args[1:]],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        timeout=60,
    )
    return {"output": proc.stdout, "returncode": proc.returncode}


def list_clusters() -> list[dict]:
    clusters: list[dict] = []
    for full_name in _kind_clusters():
        name = full_name[len(PREFIX) :]
        meta: dict = {"name": name}
        meta_path = CLUSTER_ROOT / name / "meta.json"
        if meta_path.exists():
            try:
                meta.update(json.loads(meta_path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                pass
        clusters.append(meta)
    return clusters


def health() -> dict:
    try:
        kind_rc, kind_out, kind_err = _run_capture([KIND_BIN, "version"], timeout=10)
        podman_rc, podman_out, podman_err = _run_capture(
            ["/usr/bin/podman", "--version"], timeout=10
        )
        clusters = len(_kind_clusters())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}

    registry = False
    rc, out, _ = _run_capture(
        [PODMAN_BIN, "inspect", "-f", "{{.State.Running}}", REGISTRY_NAME],
        timeout=10,
    )
    if rc == 0 and out.strip() == "true":
        registry = True

    ovn_repo = None
    if (OVN_REPO_DIR / ".git").is_dir():
        rc, out, _ = _run_capture(
            [GIT_BIN, "-C", str(OVN_REPO_DIR), "rev-parse", "--short", "HEAD"],
            timeout=10,
        )
        if rc == 0:
            ovn_repo = out.strip()

    repo_cache = []
    for repo in _load_repos():
        repo_dir = _repo_dir(repo)
        sha = None
        if (repo_dir / ".git").is_dir():
            rc, out, _ = _run_capture(
                [GIT_BIN, "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
                timeout=10,
            )
            if rc == 0:
                sha = out.strip()
        repo_cache.append({"id": repo["id"], "sha": sha})

    return {
        "ok": kind_rc == 0 and podman_rc == 0,
        "kind": (kind_out or kind_err).strip(),
        "podman": (podman_out or podman_err).strip(),
        "storage_conf": str(ROOT / "config" / "storage.conf"),
        "clusters": clusters,
        "ovn_repo": ovn_repo,
        "repos": repo_cache,
        "registry": registry,
    }


def _json_error(status: int, message: str) -> tuple[int, dict]:
    return status, {"error": message}


class Handler(BaseHTTPRequestHandler):
    server_version = "KindLabAgent/1.0"

    def _send(self, status: int, body, content_type: str = "application/json") -> None:
        if isinstance(body, (dict, list)):
            payload = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            payload = body.encode("utf-8")
        else:
            payload = bytes(body)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        try:
            expected = TOKEN_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            return False
        header = self.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else self.headers.get("X-Agent-Token", "")
        return bool(expected) and hmac.compare_digest(supplied, expected)

    def _parts(self) -> list[str]:
        return [part for part in urlparse(self.path).path.split("/") if part]

    def _handle(self, method: str) -> None:
        if not self._authorized():
            self._send(*_json_error(401, "unauthorized"))
            return
        parts = self._parts()
        try:
            if method == "GET" and parts == ["healthz"]:
                payload = health()
                self._send(200 if payload.get("ok") else 503, payload)
                return
            if method == "GET" and parts == ["clusters"]:
                self._send(200, {"clusters": list_clusters()})
                return
            if method == "GET" and parts == ["repos"]:
                self._send(200, {"repos": list_repos()})
                return
            if method == "GET" and len(parts) == 3 and parts[0] == "clusters" and parts[2] == "kubeconfig":
                self._send(200, get_kubeconfig(parts[1]), "application/x-yaml")
                return
            if method == "GET" and len(parts) == 3 and parts[0] == "clusters" and parts[2] == "logs":
                query = parse_qs(urlparse(self.path).query)
                try:
                    lines = int(query.get("lines", ["500"])[0])
                except ValueError:
                    lines = 500
                lines = max(10, min(lines, 2000))
                self._send(200, get_logs(parts[1], lines), "text/plain; charset=utf-8")
                return
            if method == "POST" and len(parts) == 3 and parts[0] == "clusters" and parts[2] == "rebuild":
                length = int(self.headers.get("Content-Length", "0"))
                if length > 1024 * 1024:
                    self._send(*_json_error(413, "request too large"))
                    return
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self._send(*_json_error(400, "invalid JSON"))
                    return
                self._send(200, rebuild_cluster(parts[1], payload))
                return
            if method == "POST" and len(parts) == 3 and parts[0] == "clusters" and parts[2] == "exec":
                length = int(self.headers.get("Content-Length", "0"))
                if length > 64 * 1024:
                    self._send(*_json_error(413, "request too large"))
                    return
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self._send(*_json_error(400, "invalid JSON"))
                    return
                command = payload.get("command", "")
                if not isinstance(command, str):
                    self._send(*_json_error(400, "command must be a string"))
                    return
                self._send(200, exec_cluster_command(parts[1], command))
                return
            if method == "POST" and parts == ["clusters"]:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 1024 * 1024:
                    self._send(*_json_error(413, "request too large"))
                    return
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self._send(*_json_error(400, "invalid JSON"))
                    return
                self._send(201, create_cluster(payload))
                return
            if method == "DELETE" and len(parts) == 2 and parts[0] == "clusters":
                self._send(200, delete_cluster(parts[1]))
                return
            self._send(*_json_error(404, "not found"))
        except ValueError as exc:
            self._send(*_json_error(400, str(exc)))
        except FileExistsError as exc:
            self._send(*_json_error(409, str(exc)))
        except FileNotFoundError as exc:
            self._send(*_json_error(404, str(exc)))
        except subprocess.TimeoutExpired as exc:
            self._send(*_json_error(504, f"command timed out: {exc.cmd}"))
        except Exception as exc:  # noqa: BLE001
            self._send(*_json_error(500, str(exc)))

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    def do_PUT(self) -> None:  # noqa: N802
        self._send(*_json_error(405, "method not allowed"))

    def log_message(self, fmt: str, *args) -> None:
        print(f"{self.address_string()} {fmt % args}", flush=True)


def main() -> int:
    if not TOKEN_FILE.exists():
        print(f"missing token file: {TOKEN_FILE}", file=sys.stderr, flush=True)
        return 1
    for path in (ROOT, ROOT / "config", ROOT / "storage", CLUSTER_ROOT, Path("/run/kind-lab/storage")):
        path.mkdir(parents=True, exist_ok=True)
    os.umask(0o077)
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"kind-lab-agent listening on {BIND}:{PORT}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
