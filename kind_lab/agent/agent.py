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


def _validate_create(payload: dict, existing: list[str]) -> tuple[str, int, str, str]:
    name = common.validate_name(str(payload.get("name", "")))
    workers = common.validate_workers(payload.get("workers", 0))
    if workers > MAX_CLUSTER_WORKERS:
        raise ValueError(f"workers must be between 0 and {MAX_CLUSTER_WORKERS}")
    image = common.validate_image(payload.get("image") or DEFAULT_IMAGE)
    ovn_image = common.validate_ovn_image(payload.get("ovn_image"))
    if PREFIX + name in existing:
        raise FileExistsError(f"cluster {name} already exists")
    if len(existing) >= MAX_CLUSTERS:
        raise RuntimeError(f"cluster limit reached ({MAX_CLUSTERS})")
    return name, workers, image, ovn_image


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
            "nodes:",
            *nodes,
            "",
        ]
    )


def _ensure_ovn_repo() -> tuple[Path, str]:
    """Clone or refresh the public ovn-kubernetes checkout used for deploys."""
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    log_path = CACHE_ROOT / "ovn-repo.log"
    if not (OVN_REPO_DIR / ".git").is_dir():
        if OVN_REPO_DIR.exists():
            shutil.rmtree(OVN_REPO_DIR, ignore_errors=True)
        rc = _run_logged(
            [
                GIT_BIN,
                "clone",
                "--depth",
                "1",
                "--branch",
                OVN_REPO_BRANCH,
                OVN_REPO_URL,
                str(OVN_REPO_DIR),
            ],
            log_path,
            timeout=600,
        )
        if rc != 0:
            raise RuntimeError(
                f"ovn-kubernetes clone failed (exit {rc}); see {log_path}"
            )
    else:
        rc = _run_logged(
            [
                GIT_BIN,
                "-C",
                str(OVN_REPO_DIR),
                "fetch",
                "--depth",
                "1",
                "origin",
                OVN_REPO_BRANCH,
            ],
            log_path,
            timeout=600,
        )
        if rc != 0:
            raise RuntimeError(
                f"ovn-kubernetes fetch failed (exit {rc}); see {log_path}"
            )
        rc = _run_logged(
            [GIT_BIN, "-C", str(OVN_REPO_DIR), "reset", "--hard", "FETCH_HEAD"],
            log_path,
            timeout=120,
        )
        if rc != 0:
            raise RuntimeError(
                f"ovn-kubernetes checkout failed (exit {rc}); see {log_path}"
            )
        # Drop untracked leftovers (e.g. .kube caches) so they cannot end up
        # packaged into the helm chart.
        rc = _run_logged(
            [GIT_BIN, "-C", str(OVN_REPO_DIR), "clean", "-fdq"],
            log_path,
            timeout=120,
        )
        if rc != 0:
            raise RuntimeError(
                f"ovn-kubernetes clean failed (exit {rc}); see {log_path}"
            )

    rc, out, err = _run_capture(
        [GIT_BIN, "-C", str(OVN_REPO_DIR), "rev-parse", "HEAD"], timeout=30
    )
    if rc != 0:
        raise RuntimeError(
            (err or out).strip() or "cannot read ovn-kubernetes revision"
        )
    return OVN_REPO_DIR, out.strip()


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


def deploy_ovn(name: str, ovn_image: str, cluster_dir: Path) -> dict:
    """Deploy ovn-kubernetes into an existing kind cluster with the given image."""
    repo, repo_sha = _ensure_ovn_repo()
    script = repo / "contrib" / "kind.sh"
    if not script.is_file():
        raise RuntimeError(f"deploy script missing: {script}")
    kubeconfig = cluster_dir / "kubeconfig.yaml"
    if not kubeconfig.is_file():
        raise FileNotFoundError(f"kubeconfig missing for cluster {name}")

    # kind.sh's install_image() does `podman save` on the local graphroot, so
    # the image must exist there before the deploy runs.
    rc = _run_logged(
        [PODMAN_BIN, "pull", ovn_image],
        cluster_dir / "deploy.log",
        timeout=900,
    )
    if rc != 0:
        raise RuntimeError(
            f"failed to pull {ovn_image} (exit {rc}); see {cluster_dir / 'deploy.log'}"
        )

    rc = _run_logged(
        [
            BASH_BIN,
            str(script),
            "--deploy",
            "-ov",
            ovn_image,
            "-cn",
            PREFIX + name,
            "-kc",
            str(kubeconfig),
        ],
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


def _write_meta(cluster_dir: Path, meta: dict) -> None:
    (cluster_dir / "meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )


def create_cluster(payload: dict) -> dict:
    with MUTATION_LOCK:
        existing = _kind_clusters()
        name, workers, image, ovn_image = _validate_create(payload, existing)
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
            "ovn_image": ovn_image,
            "api_port": api_port,
            "created_at": common.utc_now(),
            "phase": "creating",
        }
        _write_meta(cluster_dir, meta)

        try:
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

            if ovn_image:
                meta["phase"] = "deploying"
                _write_meta(cluster_dir, meta)
                meta["ovn"] = deploy_ovn(name, ovn_image, cluster_dir)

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
    for filename in ("create.log", "deploy.log", "delete.log"):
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

    ovn_repo = None
    if (OVN_REPO_DIR / ".git").is_dir():
        rc, out, _ = _run_capture(
            [GIT_BIN, "-C", str(OVN_REPO_DIR), "rev-parse", "--short", "HEAD"],
            timeout=10,
        )
        if rc == 0:
            ovn_repo = out.strip()

    return {
        "ok": kind_rc == 0 and podman_rc == 0,
        "kind": (kind_out or kind_err).strip(),
        "podman": (podman_out or podman_err).strip(),
        "storage_conf": str(ROOT / "config" / "storage.conf"),
        "clusters": clusters,
        "ovn_repo": ovn_repo,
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
