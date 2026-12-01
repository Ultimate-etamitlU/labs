#!/usr/bin/env python3
"""
Lab Portal — lightweight web app for managing OCP lab access requests.
"""
import fcntl
import glob
import hashlib
import hmac
import json
import os
import pty
import re
import secrets
import select
import shutil
import signal
import sqlite3
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, session, abort, jsonify, send_file
)
from flask_socketio import SocketIO, emit, disconnect

from deployment_queue import (
    ACTIVE_DEPLOYMENT_STATUSES,
    DEPLOYING_STATUS,
    QUEUED_STATUS,
    RUNNING_DEPLOYMENT_STATUSES,
    STARTING_STATUS,
    claim_job,
    running_statuses_sql,
    sql_statuses,
)
from terminal_fds import close_inherited_fds as _close_inherited_fds

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

import config
from db import get_db_ctx, init_db

_ph = PasswordHasher()

app = Flask(__name__)
app.secret_key = config.SECRET_KEY

# --- Session cookie hardening ---
# Secure defaults; opt out only for local http dev via LABPORTAL_INSECURE_COOKIES=1.
_insecure_cookies = os.environ.get("LABPORTAL_INSECURE_COOKIES") == "1"
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=not _insecure_cookies,
    SESSION_COOKIE_SAMESITE="Strict",
)


@app.context_processor
def inject_globals():
    return {
        "hostname": config.lab_hostname(),
        "maintenance_message": config.get_site("maintenance_message") or "",
    }


class PrefixMiddleware:
    """Make Flask aware it's served under /labs via reverse proxy."""
    def __init__(self, wsgi_app, prefix="/labs"):
        self.wsgi_app = wsgi_app
        self.prefix = prefix

    def __call__(self, environ, start_response):
        environ["SCRIPT_NAME"] = self.prefix
        path = environ.get("PATH_INFO", "")
        if path.startswith(self.prefix):
            environ["PATH_INFO"] = path[len(self.prefix):]
        return self.wsgi_app(environ, start_response)


app.wsgi_app = PrefixMiddleware(app.wsgi_app, prefix="/labs")

socketio = SocketIO(app, path="socket.io",
                    cors_allowed_origins=config.cors_origins(),
                    async_mode="threading")

# Auto-reap child processes (prevents zombie terminals)
signal.signal(signal.SIGCHLD, signal.SIG_IGN)

# Active terminal sessions: sid -> {fd, pid, last_activity}
terminal_sessions = {}
_terminal_lock = threading.RLock()
TERMINAL_TIMEOUT = 3600       # 1 hour inactivity timeout (seconds)
TERMINAL_WARN_BEFORE = 300    # warn 5 minutes before timeout

# Deployment subprocesses started by this process.  The database remains the
# source of truth so a portal restart can reconcile processes it did not spawn.
_deployment_processes = {}
_deployment_process_lock = threading.RLock()
_deployment_scheduler_started = False
DEPLOYMENT_QUEUE_INTERVAL_SECS = int(
    os.environ.get("LABPORTAL_QUEUE_INTERVAL", "10")
)
DEPLOYMENT_WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
DEPLOYMENT_EXIT_SUFFIX = ".exit"
# Migration switch for older hosts that still use the legacy shared IPI
# provisioning bridge. New deployments use a slot-scoped provisioning
# network, so the production default is parallel IPI admission. Operators can
# set this to 1 while migrating an older host; even then only a live bootstrap
# context blocks another IPI request, not a completed cluster reservation.
IPI_SERIALIZED = os.environ.get("LABPORTAL_IPI_SERIALIZED", "0").strip().lower() in {
    "1", "true", "yes", "on"
}
IPI_CLEANUP_BUFFER_SECS = int(
    os.environ.get("LABPORTAL_IPI_CLEANUP_BUFFER_SECS", "900")
)


# --- Helpers ---

def hash_password(password, salt=None):
    """Hash password with argon2id. Legacy salt param ignored."""
    return _ph.hash(password)


def verify_password(password, stored):
    """Verify password; transparently rehash legacy SHA-256 entries."""
    if stored.startswith("$argon2"):
        try:
            return _ph.verify(stored, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False
    # Legacy SHA-256 migration path
    salt, expected = stored.split(":", 1)
    legacy_hash = hashlib.sha256(f"{salt}:{password}".encode()).hexdigest()
    if not hmac.compare_digest(f"{salt}:{legacy_hash}", stored):
        return False
    return True


def get_admin_password_hash():
    return config.get_site("admin_password")


def set_admin_password(password):
    config.set_site("admin_password", hash_password(password))


def validate_email(email):
    """Validate email against the configured allowed domains."""
    email = email.strip().lower()
    if "@" not in email:
        return False, "Invalid email address."
    local, domain = email.rsplit("@", 1)
    if not local:
        return False, "Invalid email address."
    allowed = config.allowed_email_domains()
    if not allowed:
        return True, email  # no restriction configured
    if domain not in allowed:
        domains_str = ", ".join(f"@{d}" for d in sorted(allowed))
        return False, f"Only {domains_str} email addresses are accepted."
    return True, email


# --- Input validation ---
# Allowlist patterns applied at request boundaries before any value reaches a
# subprocess, file path, or shell string. Reject-by-default.
_RE_CLUSTER_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,19}$")
_RE_OCP_VERSION = re.compile(
    r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?$"
)


def valid_cluster_name(name):
    return bool(name) and _RE_CLUSTER_NAME.match(name) is not None


def valid_ocp_version(version):
    return bool(version) and _RE_OCP_VERSION.match(version) is not None


def login_required(admin_only=False):
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if not session.get("user_email"):
                return redirect(url_for("user_login"))
            if session.get("force_password_change"):
                return redirect(url_for("change_password"))
            if admin_only and not session.get("admin"):
                abort(403)
            return f(*args, **kwargs)
        return decorated
    if callable(admin_only):
        fn = admin_only
        admin_only = False
        return decorator(fn)
    return decorator


def log_activity(event, details=None):
    """Record an event in the activity_log table."""
    client_ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT INTO activity_log (event, user_email, ip_address, details) VALUES (?, ?, ?, ?)",
            (event,
             session.get("user_email") or session.get("admin_user", ""),
             client_ip,
             details)
        )
        conn.commit()


def setup_required(f):
    """Redirect to setup wizard if first-run hasn't been completed."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not config.is_setup_complete():
            return redirect(url_for("setup"))
        return f(*args, **kwargs)
    return decorated


def generate_password(length=12):
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


CLUSTER_IP_RANGES = {
    "upi1": ("192.168.122.110", "192.168.122.130"),
    "upi2": ("192.168.122.131", "192.168.122.150"),
    "upi3": ("192.168.122.151", "192.168.122.170"),
    "ipi1": ("192.168.122.200", "192.168.122.214"),
    "ipi2": ("192.168.122.215", "192.168.122.229"),
    "ipi3": ("192.168.122.230", "192.168.122.244"),
    "sno1": ("192.168.200.10", "192.168.200.10"),
    "sno2": ("192.168.200.20", "192.168.200.20"),
}

# Keep the lifecycle choices in one place so deployment and extension flows
# present and validate the same options.
CLUSTER_LIFETIME_OPTIONS = [
    {"value": "3", "label": "3 hours"},
    {"value": "4", "label": "4 hours"},
    {"value": "8", "label": "8 hours"},
    {"value": "24", "label": "1 day"},
    {"value": "48", "label": "2 days"},
    {"value": "72", "label": "3 days"},
    {"value": "168", "label": "1 week"},
    {"value": "extend", "label": "More than a week (needs approval)"},
]
CLUSTER_LIFETIME_HOURS = {
    option["value"]: int(option["value"])
    for option in CLUSTER_LIFETIME_OPTIONS
    if option["value"].isdigit()
}


def parse_lifetime_selection(value):
    """Return (hours, needs_admin_approval) for a lifecycle choice."""
    if value == "extend":
        return 168, True
    if value not in CLUSTER_LIFETIME_HOURS:
        raise ValueError
    return CLUSTER_LIFETIME_HOURS[value], False

_ACTIVE_DEPLOYMENT_SQL = sql_statuses(ACTIVE_DEPLOYMENT_STATUSES)
_RUNNING_DEPLOYMENT_SQL = running_statuses_sql()


def get_dhcp_host_map():
    """Map VM names to IPs: local virsh DHCP for UPI/IPI, static config for SNO."""
    mapping = {}
    try:
        import xml.etree.ElementTree as ET
        result = subprocess.run(
            ["virsh", "net-dumpxml", "default"],
            capture_output=True, text=True, timeout=5
        )
        root = ET.fromstring(result.stdout)
        for host in root.findall(".//dhcp/host"):
            name = host.get("name", "")
            ip = host.get("ip", "")
            if not name or not ip:
                continue
            # "master-0.upi1.example.com" -> "vm-upi1-master-0"
            parts = name.split(".")
            if len(parts) >= 2:
                mapping[f"vm-{parts[1]}-{parts[0]}"] = ip
    except Exception:
        pass

    # IPI bootstrap VMs get dynamic IPs — query ARP for any running bootstrap VM
    try:
        result = subprocess.run(["virsh", "list", "--name", "--state-running"],
                                capture_output=True, text=True, timeout=5)
        for vm_name in result.stdout.splitlines():
            vm_name = vm_name.strip()
            if not vm_name or "-bootstrap" not in vm_name:
                continue
            arp = subprocess.run(
                ["virsh", "domifaddr", vm_name, "--source", "arp"],
                capture_output=True, text=True, timeout=5
            )
            for line in arp.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 4 and parts[2] == "ipv4":
                    mapping[vm_name] = parts[3].split("/")[0]
                    break
    except Exception:
        pass

    # SNO VMs use static IPs from config — no virsh query needed
    try:
        with get_db_ctx() as conn:
            sno_deps = conn.execute(
                f"SELECT cluster_name FROM deployments WHERE install_type='sno' AND status IN ({_ACTIVE_DEPLOYMENT_SQL})"
            ).fetchall()
        for dep in sno_deps:
            slot = config.SNO_SLOTS.get(dep["cluster_name"])
            if slot:
                mapping[f"vm-{dep['cluster_name']}-master-0"] = slot["ip"]
    except Exception:
        pass

    return mapping


def get_cluster_info(clusters):
    """Get deployment metadata (creator, description, install_type) per cluster from DB."""
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT cluster_name, started_by, description, install_type, finished_at, started_at "
            f"FROM deployments WHERE status IN ({_ACTIVE_DEPLOYMENT_SQL})"
        ).fetchall()
    info = {}
    for row in rows:
        info[row["cluster_name"]] = {
            "started_by": row["started_by"] or "",
            "description": row["description"] or "",
            "install_type": row["install_type"] or "upi",
            "alive_since": row["finished_at"] or row["started_at"] or "",
        }
    return info


def _console_activation_marker(cluster_name):
    return os.path.join(config.CONSOLE_ACTIVATION_DIR, f"{cluster_name}.enabled")


def _set_console_activation_marker(cluster_name, enabled):
    """Make the Apache-side console gate match the persisted DB state."""
    marker = _console_activation_marker(cluster_name)
    try:
        os.makedirs(config.CONSOLE_ACTIVATION_DIR, mode=0o755, exist_ok=True)
        if enabled:
            with open(marker, "a", encoding="utf-8"):
                pass
            os.chmod(marker, 0o644)
        else:
            try:
                os.unlink(marker)
            except FileNotFoundError:
                pass
        return True
    except OSError as exc:
        app.logger.error("Unable to update console activation for %s: %s", cluster_name, exc)
        return False


def _sync_console_activation_markers():
    """Restore active console gates after a portal restart and remove stale ones."""
    try:
        with get_db_ctx() as conn:
            rows = conn.execute(
                "SELECT cluster_name FROM cluster_reservations "
                "WHERE console_enabled=1 AND reserved_until >= datetime('now')"
            ).fetchall()
        active = {row["cluster_name"] for row in rows}
        os.makedirs(config.CONSOLE_ACTIVATION_DIR, mode=0o755, exist_ok=True)
        for cluster_name in active:
            _set_console_activation_marker(cluster_name, True)
        for filename in os.listdir(config.CONSOLE_ACTIVATION_DIR):
            if not filename.endswith(".enabled"):
                continue
            cluster_name = filename[:-len(".enabled")]
            if cluster_name not in active:
                _set_console_activation_marker(cluster_name, False)
    except OSError as exc:
        app.logger.error("Unable to synchronize console activation markers: %s", exc)


def get_cluster_reservations():
    """Get active (non-expired) cluster reservations."""
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT cluster_name, reserved_by, purpose, reserved_until, console_enabled "
            "FROM cluster_reservations "
            "WHERE reserved_until >= datetime('now') "
            "AND NOT EXISTS (SELECT 1 FROM deployments d "
            "WHERE d.cluster_name=cluster_reservations.cluster_name AND d.status='queued')"
        ).fetchall()
    return {
        row["cluster_name"]: {
            "reserved_by": row["reserved_by"],
            "purpose": row["purpose"],
            "reserved_until": row["reserved_until"],
            "console_enabled": bool(row["console_enabled"]),
        }
        for row in rows
    }


def _parse_queue_timestamp(value):
    """Parse a SQLite UTC timestamp, treating sentinel dates as unknown."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo:
        parsed = parsed.replace(tzinfo=None)
    if parsed.year >= 9999:
        return None
    return parsed


def _ipi_queue_eta(reserved_until):
    """Return a conservative IPI start estimate after expiry and cleanup."""
    expiry = _parse_queue_timestamp(reserved_until)
    if not expiry:
        return None
    return (expiry + timedelta(seconds=IPI_CLEANUP_BUFFER_SECS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def get_deployment_queue():
    """Return visible queue jobs with safe position/blocking metadata.

    Completed/stale deployment rows remain in the database for audit, but are
    intentionally not shown here. Queue admission is resource-aware rather
    than globally FIFO: independent UPI jobs may run together, and isolated
    IPI jobs may run together. During migration, ``IPI_SERIALIZED`` only
    blocks while another IPI bootstrap VM is actually running.
    """
    statuses = sql_statuses((QUEUED_STATUS, STARTING_STATUS, DEPLOYING_STATUS))
    with get_db_ctx() as conn:
        rows = conn.execute(
            f"SELECT d.id, d.cluster_name, d.ocp_version, d.install_type, d.status, "
            f"d.started_by, d.queued_at, d.started_at, d.claimed_at, d.failure_reason "
            f"FROM deployments d "
            f"WHERE d.status IN ({statuses}) "
            "ORDER BY COALESCE(d.queued_at, d.started_at), d.id"
        ).fetchall()
        active_ipi = None
        if IPI_SERIALIZED:
            active_ipi = _running_ipi_bootstrap()

    queue = []
    queued_position = 0
    for row in rows:
        job = dict(row)
        job["queue_position"] = None
        job["eta_at"] = None
        job["blocking_reason"] = ""
        job["admin_review_required"] = False

        if job["status"] == QUEUED_STATUS:
            queued_position += 1
            job["queue_position"] = queued_position
            if job["install_type"] == "ipi" and active_ipi:
                if queued_position == 1:
                    job["eta_at"] = _ipi_queue_eta(active_ipi["reserved_until"])
                if job["eta_at"]:
                    job["blocking_reason"] = (
                        f"Waiting for active IPI bootstrap {active_ipi['cluster_name']} "
                        "to finish."
                    )
                elif queued_position > 1:
                    job["blocking_reason"] = (
                        "Waiting for an active IPI bootstrap and available capacity."
                    )
                else:
                    job["blocking_reason"] = (
                        "Waiting for active IPI bootstrap capacity; completion time is unknown."
                    )
            else:
                job["blocking_reason"] = "Waiting for available CPU/RAM capacity."

            job["admin_review_required"] = bool(
                job["install_type"] == "ipi" and active_ipi and not job["eta_at"]
            )
        elif job["status"] in (STARTING_STATUS, DEPLOYING_STATUS):
            job["blocking_reason"] = "Installer is running."

        queue.append(job)
    return queue


def _write_reservation_file():
    """Write active reservations to JSON for MOTD script consumption."""
    reservations = get_cluster_reservations()
    try:
        with open("/var/run/cluster-reservations.json", "w") as f:
            json.dump(reservations, f)
    except PermissionError:
        pass


def get_cluster_versions(clusters):
    with get_db_ctx() as conn:
        rows = conn.execute(
            f"SELECT cluster_name, ocp_version FROM deployments WHERE status IN ({_ACTIVE_DEPLOYMENT_SQL})"
        ).fetchall()
    versions = {row["cluster_name"]: row["ocp_version"] for row in rows}
    # Fill in missing versions by scanning disk (most recently modified first)
    for name in clusters:
        if name not in versions:
            matches = glob.glob(f"{config.storage_dir()}/clusters/{name}-*/auth/kubeconfig")
            if matches:
                # Pick the most recently modified directory
                latest = max(matches, key=os.path.getmtime)
                dir_name = latest.split("/")[3]       # e.g. "upi1-4.19.22"
                version = dir_name[len(name) + 1:]   # strip "<name>-"
                if version:
                    versions[name] = version
    return versions


def _find_cluster_auth_file(cluster_name, filename):
    """Find an auth artifact for the newest active cluster installation."""
    if not valid_cluster_name(cluster_name):
        return None

    candidates = []
    with get_db_ctx() as conn:
        deployment = conn.execute(
            f"SELECT cluster_name, ocp_version FROM deployments "
            f"WHERE cluster_name=? AND status IN ({_ACTIVE_DEPLOYMENT_SQL}) "
            "LIMIT 1",
            (cluster_name,),
        ).fetchone()
    if deployment:
        active_path = os.path.join(
            config.storage_dir(),
            "clusters",
            f"{deployment['cluster_name']}-{deployment['ocp_version']}",
            "auth",
            filename,
        )
        if os.path.isfile(active_path):
            return active_path
        candidates.append(active_path)

    candidates.extend(
        glob.glob(
            os.path.join(
                config.storage_dir(), "clusters", f"{cluster_name}-*", "auth", filename
            )
        )
    )
    existing = [path for path in candidates if os.path.isfile(path)]
    return max(existing, key=os.path.getmtime) if existing else None


def get_lab_status():
    """Query libvirt for VM list and system resources."""
    vms = []
    try:
        result = subprocess.run(
            ["virsh", "list", "--all"],
            capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.strip().split("\n")[2:]:
            parts = line.split()
            if len(parts) >= 3:
                vm_id = parts[0] if parts[0] != "-" else "-"
                name = parts[1]
                state = " ".join(parts[2:])
                vms.append({"id": vm_id, "name": name, "state": state})
            elif len(parts) == 2:
                vms.append({"id": "-", "name": parts[0], "state": parts[1]})
    except Exception:
        pass

    # Group VMs into clusters by name convention: vm-<cluster>-<role>
    clusters = {}
    for vm in vms:
        name = vm["name"]
        cluster = name  # fallback
        if name.startswith("vm-"):
            stripped = name[3:]
            for suffix in ("-bootstrap", "-master-0", "-master-1", "-master-2", "-worker-0", "-worker-1"):
                if stripped.endswith(suffix):
                    cluster = stripped[: -len(suffix)]
                    break
            else:
                cluster = stripped
        else:
            for suffix in ("-boot", "-m0", "-m1", "-m2", "-w0", "-w1"):
                if name.endswith(suffix):
                    cluster = name[: -len(suffix)]
                    break
        if cluster not in clusters:
            clusters[cluster] = []
        clusters[cluster].append(vm)

    # System resources
    resources = {}
    try:
        result = subprocess.run(
            ["free", "-g"], capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.split("\n"):
            if line.startswith("Mem:"):
                parts = line.split()
                resources["ram_total"] = parts[1]
                resources["ram_used"] = parts[2]
                resources["ram_free"] = parts[3]
    except Exception:
        pass

    try:
        result = subprocess.run(
            ["nproc"], capture_output=True, text=True, timeout=5
        )
        resources["cpus"] = result.stdout.strip()
    except Exception:
        pass

    # Count vCPUs allocated to running VMs
    cpus_used = 0
    for vm in vms:
        if vm["state"] != "running":
            continue
        try:
            result = subprocess.run(
                ["virsh", "vcpucount", vm["name"], "--current"],
                capture_output=True, text=True, timeout=5
            )
            cpus_used += int(result.stdout.strip())
        except Exception:
            pass
    resources["cpus_used"] = str(cpus_used)

    try:
        sdir = config.storage_dir()
        disk_path = sdir if os.path.ismount(sdir) else "/"
        result = subprocess.run(
            ["df", "-h", disk_path],
            capture_output=True, text=True, timeout=5
        )
        lines = result.stdout.strip().split("\n")
        if len(lines) > 1:
            parts = lines[1].split()
            resources["disk_total"] = parts[1]
            resources["disk_used"] = parts[2]
            resources["disk_avail"] = parts[3]
            resources["disk_pct"] = parts[4]
    except Exception:
        pass

    # Merge remote (SNO) clusters from cache
    for machine_name, remote_vms in _remote_vm_cache.items():
        for vm in remote_vms:
            vms.append(vm)
            name = vm["name"]
            cluster = name
            if name.startswith("vm-"):
                stripped = name[3:]
                for suffix in ("-master-0", "-bootstrap"):
                    if stripped.endswith(suffix):
                        cluster = stripped[: -len(suffix)]
                        break
                else:
                    cluster = stripped
            if cluster not in clusters:
                clusters[cluster] = []
            clusters[cluster].append(vm)

    return vms, clusters, resources


# --- Remote VM status cache (polled every 30s) ---
_remote_vm_cache = {}
_remote_poll_lock = threading.Lock()


def _poll_remote_machines():
    while True:
        try:
            with get_db_ctx() as conn:
                machines = conn.execute(
                    "SELECT id, name, hostname, ssh_user, ssh_port FROM lab_machines WHERE role IN ('peer','boss') AND status='ready'"
                ).fetchall()
            for m in machines:
                uri = f"qemu+ssh://{m['ssh_user']}@{m['hostname']}/system"
                try:
                    result = subprocess.run(
                        ["virsh", "-c", uri, "list", "--all"],
                        capture_output=True, text=True, timeout=15
                    )
                    remote_vms = []
                    for line in result.stdout.strip().split("\n")[2:]:
                        parts = line.split()
                        if len(parts) >= 3:
                            remote_vms.append({
                                "id": parts[0] if parts[0] != "-" else "-",
                                "name": parts[1],
                                "state": " ".join(parts[2:]),
                                "machine": m["name"]
                            })
                        elif len(parts) == 2:
                            remote_vms.append({"id": "-", "name": parts[0], "state": parts[1], "machine": m["name"]})
                    with _remote_poll_lock:
                        _remote_vm_cache[m["name"]] = remote_vms
                except Exception:
                    pass
        except Exception as e:
            app.logger.error("remote machine poll error: %s", e)
        time.sleep(30)


_remote_poller_started = False


def _start_remote_poller():
    global _remote_poller_started
    if _remote_poller_started:
        return
    _remote_poller_started = True
    t = threading.Thread(target=_poll_remote_machines, daemon=True)
    t.start()


def generate_infra_config():
    """Write /etc/ocp-lab.conf for shell scripts to source."""
    slots = config.cluster_slots()
    ipi_slots = config.ipi_slots()
    domain = config.base_domain()
    # Format: name:offset pairs space-separated
    slots_str = " ".join(f"{k}:{v}" for k, v in sorted(slots.items(), key=lambda x: x[1]))
    ipi_slots_str = " ".join(
        f"{k}:{v}" for k, v in sorted(ipi_slots.items(), key=lambda x: x[1])
    )
    ipi_provisioning_str = " ".join(
        ":".join((name, details["network"], details["bridge"], details["cidr"], details["gateway"]))
        for name, details in sorted(config.ipi_provisioning_networks().items())
    )
    sdir = config.storage_dir()
    conf = f"""# Generated by OCP Lab Portal — do not edit manually
BASE_DOMAIN="{domain}"
CLUSTER_SLOTS="{slots_str}"
IPI_SLOTS="{ipi_slots_str}"
IPI_PROVISIONING_NETWORKS="{ipi_provisioning_str}"
STORAGE_DIR="{sdir}"
"""
    try:
        with open("/etc/ocp-lab.conf", "w") as f:
            f.write(conf)
    except PermissionError:
        print("[config] Warning: Could not write /etc/ocp-lab.conf (permission denied)")


# --- First-run Setup Wizard ---

@app.route("/setup", methods=["GET", "POST"])
def setup():
    if config.is_setup_complete():
        return redirect(url_for("index"))

    if request.method == "POST":
        # Collect form data
        admin_username = request.form.get("admin_user", "admin").strip()
        admin_password = request.form.get("admin_password", "").strip()
        admin_password2 = request.form.get("admin_password2", "").strip()
        admin_email_addr = request.form.get("admin_email", "").strip()

        email_domains = request.form.get("email_domains", "").strip()

        domain = request.form.get("base_domain", "example.com").strip()
        hostname = request.form.get("lab_hostname", "").strip()
        storage = request.form.get("storage_dir", "/kvm").strip().rstrip("/")

        # Cluster slots — dynamic rows: slot_name_1, slot_offset_1, ...
        slots = {}
        i = 1
        while True:
            sname = request.form.get(f"slot_name_{i}", "").strip().lower()
            soffset = request.form.get(f"slot_offset_{i}", "").strip()
            if not sname and not soffset:
                break
            if sname and soffset:
                try:
                    slots[sname] = int(soffset)
                except ValueError:
                    pass
            i += 1

        # Validation
        errors = []
        if not admin_password or len(admin_password) < 8:
            errors.append("Admin password must be at least 8 characters.")
        if admin_password != admin_password2:
            errors.append("Passwords do not match.")
        if not domain:
            errors.append("Base domain is required.")
        if not slots:
            errors.append("At least one cluster slot is required.")
        if not os.path.isdir(storage):
            errors.append(f"Storage directory '{storage}' does not exist.")
        elif not os.access(storage, os.W_OK):
            errors.append(f"Storage directory '{storage}' is not writable.")

        # Check for duplicate offsets
        offsets = list(slots.values())
        if len(offsets) != len(set(offsets)):
            errors.append("Cluster slot IP offsets must be unique.")

        if errors:
            return render_template("setup.html", errors=errors,
                                   admin_user=admin_username,
                                   admin_email=admin_email_addr,
                                   email_domains=email_domains,
                                   base_domain=domain,
                                   lab_hostname=hostname,
                                   storage_dir=storage,
                                   slots=slots)

        config.set_site_bulk({
            "admin_user": admin_username,
            "admin_password": hash_password(admin_password),
            "admin_email": admin_email_addr,
            "allowed_email_domains": email_domains,
            "base_domain": domain,
            "lab_hostname": hostname or domain,
            "cluster_slots": json.dumps(slots),
            "storage_dir": storage,
            "setup_complete": "true",
        })

        for subdir in ("clusters", "client_tools", "kvm_images", "libvirt-images"):
            os.makedirs(os.path.join(storage, subdir), exist_ok=True)

        # Generate config file for shell scripts
        config.reload_site_config()
        generate_infra_config()

        with get_db_ctx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO users (email, first_name, last_name, password_hash, is_active, is_admin) VALUES (?, ?, ?, ?, 1, 1)",
                (admin_email_addr, admin_username, "", hash_password(admin_password))
            )
            conn.commit()

        flash("Setup complete! You can now log in as admin.", "success")
        return redirect(url_for("user_login"))

    # GET — show setup form with defaults
    return render_template("setup.html", errors=[],
                           admin_user="admin", admin_email="",
                           email_domains="",
                           base_domain="example.com", lab_hostname="",
                           storage_dir="/kvm",
                           slots={"upi1": 110, "upi2": 131, "upi3": 151})


# --- Routes ---

@app.route("/api/status")
def api_status():
    """JSON endpoint for live dashboard updates.

    Intentionally public: mirrors the anonymous landing dashboard (index), which
    already server-renders the same VM/cluster status. See the email-exposure
    follow-up before adding auth here — gating this alone breaks the public page
    without closing anything.
    """
    vms, clusters, resources = get_lab_status()
    clusters_data = {}
    for name, cvms in clusters.items():
        clusters_data[name] = cvms
    cluster_versions = get_cluster_versions(clusters)
    cluster_info = get_cluster_info(clusters)
    cluster_reservations = get_cluster_reservations()
    deployment_queue = get_deployment_queue()
    public_host = request.host.rsplit(":", 1)[0]
    console_urls = {
        name: config.console_url(name, config.base_domain(), public_host)
        for name in clusters
    }
    with get_db_ctx() as conn:
        total_deployments = conn.execute(
            "SELECT COUNT(*) FROM activity_log WHERE event='cluster_deploy'"
        ).fetchone()[0]
    dhcp_map = get_dhcp_host_map()
    return jsonify(vms=vms, clusters=clusters_data, resources=resources,
                   cluster_versions=cluster_versions, cluster_info=cluster_info,
                   cluster_reservations=cluster_reservations,
                   console_urls=console_urls,
                   console_activations={
                       name: bool(details.get("console_enabled"))
                       for name, details in cluster_reservations.items()
                   },
                   deployment_queue=deployment_queue,
                   total_deployments=total_deployments,
                   dhcp_map=dhcp_map, cluster_ranges=CLUSTER_IP_RANGES)


@app.route("/")
@setup_required
def index():
    if session.get("user_email"):
        return redirect(url_for("user_dashboard"))
    vms, clusters, resources = get_lab_status()
    cluster_versions = get_cluster_versions(clusters)
    cluster_info = get_cluster_info(clusters)
    ssh_user = ""
    if session.get("user_email"):
        ssh_user = derive_linux_username(session["user_email"])
    return render_template("index.html",
                           vms=vms, clusters=clusters, resources=resources,
                           ssh_user=ssh_user, base_domain=config.base_domain(),
                           cluster_versions=cluster_versions,
                           cluster_info=cluster_info)



@app.route("/admin/maintenance", methods=["POST"])
@login_required(admin_only=True)
def admin_set_maintenance():
    msg = request.form.get("message", "").strip()
    if msg:
        config.set_site("maintenance_message", msg)
    else:
        with get_db_ctx() as conn:
            conn.execute("DELETE FROM admin_config WHERE key='maintenance_message'")
            conn.commit()
        config._site_cache.pop("maintenance_message", None)
    return redirect(url_for("admin_panel"))



@app.route("/admin")
@login_required(admin_only=True)
def admin_panel():
    with get_db_ctx() as conn:
        users = conn.execute("SELECT * FROM users ORDER BY created_at DESC").fetchall()
        reset_requests = conn.execute(
            "SELECT r.*, u.id as user_id, u.first_name, u.last_name "
            "FROM password_reset_requests r "
            "LEFT JOIN users u ON r.email = u.email "
            "WHERE r.status='pending' ORDER BY r.requested_at DESC"
        ).fetchall()
        extension_requests = conn.execute(
            "SELECT * FROM cluster_extension_requests WHERE status='pending' ORDER BY requested_at DESC"
        ).fetchall()
        lab_machines_raw = conn.execute("SELECT * FROM lab_machines ORDER BY added_at DESC").fetchall()
        unread_feedback = conn.execute(
            "SELECT COUNT(*) FROM feedback WHERE is_read=0"
        ).fetchone()[0]
    lab_machines = []
    for m in lab_machines_raw:
        md = dict(m)
        try:
            md["specs"] = json.loads(m["specs_json"]) if m["specs_json"] else {}
        except (json.JSONDecodeError, TypeError):
            md["specs"] = {}
        lab_machines.append(md)
    return render_template("admin.html", users=users, reset_requests=reset_requests,
                           extension_requests=extension_requests, lab_machines=lab_machines,
                           unread_feedback=unread_feedback,
                           maintenance_message=config.get_site("maintenance_message") or "")


@app.route("/admin/activity")
@login_required(admin_only=True)
def admin_activity():
    event_filter = request.args.get("event", "")
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 50

    with get_db_ctx() as conn:
        event_types = [r[0] for r in conn.execute(
            "SELECT DISTINCT event FROM activity_log ORDER BY event"
        ).fetchall()]

        if event_filter:
            total = conn.execute(
                "SELECT COUNT(*) FROM activity_log WHERE event=?", (event_filter,)
            ).fetchone()[0]
            logs = conn.execute(
                "SELECT * FROM activity_log WHERE event=? ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                (event_filter, per_page, (page - 1) * per_page)
            ).fetchall()
        else:
            total = conn.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0]
            logs = conn.execute(
                "SELECT * FROM activity_log ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                (per_page, (page - 1) * per_page)
            ).fetchall()

    total_pages = max(1, (total + per_page - 1) // per_page)
    return render_template("activity_log.html", logs=logs, total=total,
                           event_types=event_types, event_filter=event_filter,
                           page=page, total_pages=total_pages)


@app.route("/admin/user/<int:user_id>/toggle", methods=["POST"])
@login_required(admin_only=True)
def admin_toggle_user(user_id):
    with get_db_ctx() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            abort(404)
        new_status = 0 if user["is_active"] else 1
        conn.execute("UPDATE users SET is_active=? WHERE id=?", (new_status, user_id))
        conn.commit()
    action = "activated" if new_status else "deactivated"
    flash(f"User {user['first_name']} {user['last_name']} ({user['email']}) {action}.", "success")
    return redirect(url_for("admin_panel", status="all"))


@app.route("/admin/user/<int:user_id>/reset-password", methods=["POST"])
@login_required(admin_only=True)
def admin_reset_password(user_id):
    with get_db_ctx() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            abort(404)
        password = generate_password()
        conn.execute("UPDATE users SET password_hash=?, must_change_password=1 WHERE id=?",
                     (hash_password(password), user_id))
        conn.execute("UPDATE password_reset_requests SET status='completed' WHERE email=? AND status='pending'",
                     (user["email"],))
        conn.commit()
    full_name = f"{user['first_name']} {user['last_name']}"
    flash(f"Password reset for {full_name}. New password: {password}", "success")
    log_activity("admin_password_reset", f"Reset password for {user['email']}")
    return redirect(url_for("admin_panel", status="all"))


@app.route("/admin/user/add", methods=["POST"])
@login_required(admin_only=True)
def admin_add_user():
    email = request.form.get("email", "").strip().lower()
    first_name = request.form.get("first_name", "").strip()
    last_name = request.form.get("last_name", "").strip()
    make_admin = request.form.get("is_admin") == "1"

    if not email or not first_name:
        flash("Email and first name are required.", "danger")
        return redirect(url_for("admin_panel"))

    valid, result = validate_email(email)
    if not valid:
        flash(result, "danger")
        return redirect(url_for("admin_panel"))
    email = result

    with get_db_ctx() as conn:
        existing = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if existing:
            flash(f"User with email {email} already exists.", "danger")
            return redirect(url_for("admin_panel"))

        password = generate_password()
        linux_user = derive_linux_username(email)

        # Check linux_username collision (different email, same local part)
        dup = conn.execute("SELECT email FROM users WHERE linux_username=?", (linux_user,)).fetchone()
        if dup:
            flash(f"Linux username '{linux_user}' already taken by {dup['email']}.", "danger")
            return redirect(url_for("admin_panel"))

        try:
            conn.execute(
                "INSERT INTO users (email, first_name, last_name, linux_username, password_hash, is_active, is_admin, must_change_password) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, 1)",
                (email, first_name, last_name, linux_user, hash_password(password), 1 if make_admin else 0)
            )
            conn.commit()
        except sqlite3.IntegrityError as e:
            app.logger.error("User insert failed for %s: %s", email, e)
            flash(f"Could not create user: duplicate entry.", "danger")
            return redirect(url_for("admin_panel"))

    ok, msg = create_linux_user(linux_user, first_name, last_name)
    if not ok:
        app.logger.warning("Linux user creation failed for %s: %s", linux_user, msg)

    log_activity("user_created", f"{first_name} {last_name} ({email})")
    flash(f"User {first_name} {last_name} created. Temporary password: {password}", "success")
    return redirect(url_for("admin_panel"))


@app.route("/admin/extension/<int:req_id>/approve", methods=["POST"])
@login_required(admin_only=True)
def admin_approve_extension(req_id):
    extra_days = request.form.get("extra_days", "7").strip()
    try:
        days = int(extra_days)
        if days < 1 or days > 30:
            raise ValueError
    except ValueError:
        flash("Extension must be 1-30 days.", "danger")
        return redirect(url_for("admin_panel"))

    with get_db_ctx() as conn:
        req = conn.execute("SELECT * FROM cluster_extension_requests WHERE id=? AND status='pending'", (req_id,)).fetchone()
        if not req:
            flash("Extension request not found or already handled.", "warning")
            return redirect(url_for("admin_panel"))

        conn.execute(
            "UPDATE cluster_reservations SET reserved_until = datetime(reserved_until, '+' || ? || ' days') "
            "WHERE cluster_name=?",
            (str(days), req["cluster_name"])
        )
        conn.execute("UPDATE cluster_extension_requests SET status='approved' WHERE id=?", (req_id,))
        conn.commit()
    _write_reservation_file()
    log_activity("extension_approved", f"{req['cluster_name']} +{days}d (requested by {req['requested_by']})")
    flash(f"Extended '{req['cluster_name']}' by {days} days.", "success")
    return redirect(url_for("admin_panel"))


@app.route("/admin/extension/<int:req_id>/deny", methods=["POST"])
@login_required(admin_only=True)
def admin_deny_extension(req_id):
    with get_db_ctx() as conn:
        req = conn.execute("SELECT * FROM cluster_extension_requests WHERE id=? AND status='pending'", (req_id,)).fetchone()
        if not req:
            flash("Extension request not found or already handled.", "warning")
            return redirect(url_for("admin_panel"))
        conn.execute("UPDATE cluster_extension_requests SET status='denied' WHERE id=?", (req_id,))
        conn.commit()
    log_activity("extension_denied", f"{req['cluster_name']} (requested by {req['requested_by']})")
    flash(f"Extension request for '{req['cluster_name']}' denied.", "info")
    return redirect(url_for("admin_panel"))


def _verify_machine(machine_id):
    """SSH to a remote machine, check KVM/libvirt, collect specs, update DB."""
    with get_db_ctx() as conn:
        machine = conn.execute("SELECT * FROM lab_machines WHERE id=?", (machine_id,)).fetchone()
    if not machine:
        return

    hostname = machine["hostname"]
    ssh_user = machine["ssh_user"]
    ssh_port = machine["ssh_port"]
    ssh_base = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=10",
                "-p", str(ssh_port), f"{ssh_user}@{hostname}"]

    with get_db_ctx() as conn:
        conn.execute("UPDATE lab_machines SET status='verifying', status_detail='Connecting...' WHERE id=?", (machine_id,))
        conn.commit()

    try:
        result = subprocess.run(ssh_base + ["echo SSH_OK"], capture_output=True, text=True, timeout=15)
        if "SSH_OK" not in result.stdout:
            raise Exception(f"SSH failed: {result.stderr.strip()}")

        check_script = (
            "echo CPUS=$(nproc) && "
            "echo RAM=$(free -g | awk '/Mem:/{print $2}') && "
            "echo KVM=$(test -e /dev/kvm && echo yes || echo no) && "
            "echo LIBVIRT=$(virsh version >/dev/null 2>&1 && echo yes || echo no) && "
            "echo STORAGE=$(df -BG --output=avail / | tail -1 | tr -d ' G')"
        )
        result = subprocess.run(ssh_base + [check_script], capture_output=True, text=True, timeout=30)
        specs = {}
        for line in result.stdout.strip().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                specs[k.strip()] = v.strip()

        if specs.get("KVM") != "yes":
            with get_db_ctx() as conn:
                conn.execute("UPDATE lab_machines SET status='error', status_detail='No KVM support (/dev/kvm missing)' WHERE id=?", (machine_id,))
                conn.commit()
            return

        if specs.get("LIBVIRT") != "yes":
            with get_db_ctx() as conn:
                conn.execute("UPDATE lab_machines SET status='verifying', status_detail='Installing libvirt...' WHERE id=?", (machine_id,))
                conn.commit()
            install_result = subprocess.run(
                ssh_base + ["dnf install -y libvirt qemu-kvm virt-install && systemctl enable --now libvirtd"],
                capture_output=True, text=True, timeout=300
            )
            if install_result.returncode != 0:
                with get_db_ctx() as conn:
                    conn.execute("UPDATE lab_machines SET status='error', status_detail=? WHERE id=?",
                                 (f"libvirt install failed: {install_result.stderr.strip()[:200]}", machine_id))
                    conn.commit()
                return
            specs["LIBVIRT"] = "yes"

        specs_json = json.dumps({
            "cpus": int(specs.get("CPUS", 0)),
            "ram_gb": int(specs.get("RAM", 0)),
            "storage_gb": int(specs.get("STORAGE", 0)),
            "kvm": True,
            "libvirt": True,
        })

        # Fetch and store the peer's SSH public key for later use in cluster deploys
        pubkey = ""
        try:
            pk_result = subprocess.run(
                ssh_base + ["cat ~/.ssh/id_ed25519.pub 2>/dev/null || cat ~/.ssh/id_rsa.pub 2>/dev/null || true"],
                capture_output=True, text=True, timeout=10
            )
            pubkey = pk_result.stdout.strip()
        except Exception:
            pass

        with get_db_ctx() as conn:
            conn.execute(
                "UPDATE lab_machines SET status='ready', status_detail='', specs_json=?, ssh_pubkey=? WHERE id=?",
                (specs_json, pubkey, machine_id)
            )
            conn.commit()

    except Exception as e:
        with get_db_ctx() as conn:
            conn.execute("UPDATE lab_machines SET status='error', status_detail=? WHERE id=?",
                         (str(e)[:200], machine_id))
            conn.commit()


@app.route("/admin/machine/add", methods=["POST"])
@login_required(admin_only=True)
def admin_add_machine():
    name = request.form.get("machine_name", "").strip()
    hostname = request.form.get("machine_hostname", "").strip()
    ssh_user = request.form.get("machine_ssh_user", "root").strip()
    ssh_port = request.form.get("machine_ssh_port", "22").strip()

    if not name or not hostname:
        flash("Machine name and hostname are required.", "danger")
        return redirect(url_for("admin_panel"))

    if not re.match(r'^[a-zA-Z0-9][a-zA-Z0-9\-_.]{0,30}$', name):
        flash("Invalid machine name (alphanumeric, hyphens, dots, underscores).", "danger")
        return redirect(url_for("admin_panel"))

    try:
        port = int(ssh_port)
        if port < 1 or port > 65535:
            raise ValueError
    except ValueError:
        flash("Invalid SSH port.", "danger")
        return redirect(url_for("admin_panel"))

    with get_db_ctx() as conn:
        try:
            conn.execute(
                "INSERT INTO lab_machines (name, hostname, ssh_user, ssh_port, added_by) VALUES (?, ?, ?, ?, ?)",
                (name, hostname, ssh_user, port, session.get("user_email"))
            )
            conn.commit()
            machine_id = conn.execute("SELECT id FROM lab_machines WHERE name=?", (name,)).fetchone()["id"]
        except sqlite3.IntegrityError:
            flash(f"Machine '{name}' already exists.", "warning")
            return redirect(url_for("admin_panel"))

    log_activity("machine_added", f"{name} ({hostname})")
    threading.Thread(target=_verify_machine, args=(machine_id,), daemon=True).start()
    flash(f"Machine '{name}' added. Verification in progress...", "success")
    return redirect(url_for("admin_panel"))


@app.route("/admin/machine/<int:machine_id>/verify", methods=["POST"])
@login_required(admin_only=True)
def admin_verify_machine(machine_id):
    with get_db_ctx() as conn:
        machine = conn.execute("SELECT name FROM lab_machines WHERE id=?", (machine_id,)).fetchone()
    if not machine:
        flash("Machine not found.", "danger")
        return redirect(url_for("admin_panel"))

    threading.Thread(target=_verify_machine, args=(machine_id,), daemon=True).start()
    flash(f"Re-verifying '{machine['name']}'...", "info")
    return redirect(url_for("admin_panel"))


@app.route("/admin/machine/<int:machine_id>/remove", methods=["POST"])
@login_required(admin_only=True)
def admin_remove_machine(machine_id):
    with get_db_ctx() as conn:
        machine = conn.execute("SELECT name FROM lab_machines WHERE id=?", (machine_id,)).fetchone()
        if not machine:
            flash("Machine not found.", "danger")
            return redirect(url_for("admin_panel"))

        active = conn.execute(
            f"SELECT COUNT(*) FROM deployments WHERE machine_id=? AND status IN ({_ACTIVE_DEPLOYMENT_SQL})",
            (machine_id,)
        ).fetchone()[0]
        if active > 0:
            flash(f"Cannot remove '{machine['name']}' — {active} active cluster(s) deployed on it.", "danger")
            return redirect(url_for("admin_panel"))

        conn.execute("DELETE FROM lab_machines WHERE id=?", (machine_id,))
        conn.commit()
    log_activity("machine_removed", machine["name"])
    flash(f"Machine '{machine['name']}' removed.", "success")
    return redirect(url_for("admin_panel"))


@app.route("/feedback/submit", methods=["POST"])
@login_required
def feedback_submit():
    message = request.form.get("message", "").strip()
    if not message:
        flash("Feedback message cannot be empty.", "danger")
        return redirect(url_for("user_dashboard"))
    if len(message) > 2000:
        flash("Feedback must be 2000 characters or fewer.", "danger")
        return redirect(url_for("user_dashboard"))
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT INTO feedback (submitted_by, message) VALUES (?, ?)",
            (session["user_email"], message)
        )
        conn.commit()
    flash("Feedback submitted. Thank you!", "success")
    return redirect(url_for("user_dashboard"))


@app.route("/admin/feedback")
@login_required(admin_only=True)
def admin_feedback():
    with get_db_ctx() as conn:
        feedback_rows = conn.execute(
            "SELECT * FROM feedback ORDER BY submitted_at DESC"
        ).fetchall()
        unread_count = conn.execute(
            "SELECT COUNT(*) FROM feedback WHERE is_read=0"
        ).fetchone()[0]
    return render_template("admin_feedback.html", feedback_rows=feedback_rows,
                           unread_count=unread_count)


@app.route("/admin/feedback/<int:feedback_id>/read", methods=["POST"])
@login_required(admin_only=True)
def admin_feedback_mark_read(feedback_id):
    with get_db_ctx() as conn:
        conn.execute("UPDATE feedback SET is_read=1 WHERE id=?", (feedback_id,))
        conn.commit()
    return redirect(url_for("admin_feedback"))


def derive_linux_username(email):
    """Derive Linux username from email: part before @, lowercase."""
    local = email.split("@")[0].lower()
    # Sanitize: only allow alphanumeric, dots, hyphens, underscores
    clean = "".join(c for c in local if c.isalnum() or c in ".-_")
    return clean[:32]  # Linux username max 32 chars


def create_linux_user(username, first_name, last_name):
    """Create a Linux user account with password policies.

    - Force password change on first login (chage -d 0)
    - Password expires after 180 days (chage -M 180)
    - Account locks after 30 days of inactivity (chage -I 30)
    - User added to 'labusers' group (restricted from /kvm)
    """
    errors = []

    # Ensure labusers group exists
    try:
        subprocess.run(["groupadd", "-f", "labusers"],
                       capture_output=True, timeout=5)
    except Exception:
        pass

    # Check if user already exists
    result = subprocess.run(["id", username], capture_output=True, timeout=5)
    if result.returncode == 0:
        return True, f"Linux user '{username}' already exists"

    # Create user with comment (full name), home dir, labusers group
    full_name = f"{first_name} {last_name}"
    result = subprocess.run(
        ["useradd", "-m", "-c", full_name, "-G", "labusers,libvirt", "-s", "/bin/bash", username],
        capture_output=True, text=True, timeout=10
    )
    if result.returncode != 0:
        return False, f"useradd failed: {result.stderr.strip()}"

    # Generate temporary password
    temp_password = generate_password(16)
    proc = subprocess.run(
        ["chpasswd"],
        input=f"{username}:{temp_password}",
        capture_output=True, text=True, timeout=10
    )
    if proc.returncode != 0:
        errors.append(f"chpasswd failed: {proc.stderr.strip()}")

    # Password expires after 180 days
    subprocess.run(["chage", "-M", "180", username],
                   capture_output=True, timeout=5)
    # Account locks after 30 days of inactivity
    subprocess.run(["chage", "-I", "30", username],
                   capture_output=True, timeout=5)

    sdir = config.storage_dir()
    if os.path.isdir(sdir):
        subprocess.run(
            ["setfacl", "-m", f"u:{username}:r-x", sdir],
            capture_output=True, timeout=5
        )
        subprocess.run(
            ["setfacl", "-R", "-m", f"u:{username}:r-X", sdir],
            capture_output=True, timeout=5
        )

    # Copy labusers shared key so user can ssh core@<node> — same key baked into all clusters
    ssh_key_file = os.environ.get("SSH_KEY_FILE", "/etc/labusers/id_ed25519")
    user_ssh_dir = f"/home/{username}/.ssh"
    if os.path.isfile(ssh_key_file):
        try:
            os.makedirs(user_ssh_dir, mode=0o700, exist_ok=True)
            user_key = os.path.join(user_ssh_dir, os.path.basename(ssh_key_file))
            with open(ssh_key_file, "r") as src:
                key_data = src.read()
            with open(user_key, "w") as dst:
                dst.write(key_data)
            os.chmod(user_key, 0o600)
            pub_file = ssh_key_file + ".pub"
            if os.path.isfile(pub_file):
                user_pub = user_key + ".pub"
                with open(pub_file, "r") as src:
                    pub_data = src.read()
                with open(user_pub, "w") as dst:
                    dst.write(pub_data)
                os.chmod(user_pub, 0o644)
            subprocess.run(["chown", "-R", f"{username}:{username}", user_ssh_dir],
                           capture_output=True, timeout=5)
            # Write SSH config so cluster node access works without flags
            ssh_config = os.path.join(user_ssh_dir, "config")
            key_name = os.path.basename(ssh_key_file)
            config_content = (
                f"Host 192.168.122.*\n"
                f"    IdentityFile ~/.ssh/{key_name}\n"
                f"    User core\n"
                f"    StrictHostKeyChecking no\n"
            )
            with open(ssh_config, "w") as f:
                f.write(config_content)
            os.chmod(ssh_config, 0o644)
            subprocess.run(["chown", "root:root", ssh_config],
                           capture_output=True, timeout=5)
        except Exception as e:
            errors.append(f"SSH key copy: {e}")

    if errors:
        return True, f"User created with warnings: {'; '.join(errors)}"
    return True, temp_password




# --- User Auth ---



@app.route("/user/login", methods=["GET", "POST"])
@setup_required
def user_login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        with get_db_ctx() as conn:
            user = conn.execute(
                "SELECT * FROM users WHERE email=? AND is_active=1", (email,)
            ).fetchone()

        if user and verify_password(password, user["password_hash"]):
            if not user["password_hash"].startswith("$argon2"):
                with get_db_ctx() as rehash_conn:
                    rehash_conn.execute(
                        "UPDATE users SET password_hash=? WHERE id=?",
                        (hash_password(password), user["id"])
                    )
                    rehash_conn.commit()
            # Prevent session fixation: drop any pre-login session contents,
            # then issue a fresh session for the authenticated identity.
            session.clear()
            session["user_email"] = user["email"]
            session["user_name"] = f"{user['first_name']} {user['last_name']}"
            if user["is_admin"]:
                session["admin"] = True
            log_activity("login", f"{user['first_name']} {user['last_name']}")
            if user["must_change_password"]:
                session["force_password_change"] = True
                return redirect(url_for("change_password"))
            return redirect(url_for("user_dashboard"))
        else:
            flash("Invalid email or password.", "danger")

    return render_template("user_login.html")


@app.route("/user/logout")
def user_logout():
    log_activity("logout")
    session.pop("user_email", None)
    session.pop("user_name", None)
    session.pop("admin", None)
    session.pop("force_password_change", None)
    return redirect(url_for("index"))


@app.route("/user/forgot-password", methods=["GET", "POST"])
@setup_required
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        with get_db_ctx() as conn:
            user = conn.execute("SELECT id FROM users WHERE email=? AND is_active=1", (email,)).fetchone()
            if user:
                conn.execute(
                    "INSERT INTO password_reset_requests (email) VALUES (?)",
                    (email,)
                )
                conn.commit()
        flash("Password reset request submitted. An admin will reset your password shortly.", "success")
        return redirect(url_for("user_login"))
    return render_template("forgot_password.html")


@app.route("/user/change-password", methods=["GET", "POST"])
def change_password():
    if not session.get("user_email") or not session.get("force_password_change"):
        return redirect(url_for("user_login"))

    if request.method == "POST":
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")

        if len(password) < 8:
            flash("Password must be at least 8 characters.", "danger")
            return render_template("reset_password.html", force_change=True)
        if password != password2:
            flash("Passwords do not match.", "danger")
            return render_template("reset_password.html", force_change=True)

        with get_db_ctx() as conn:
            conn.execute(
                "UPDATE users SET password_hash=?, must_change_password=0 WHERE email=?",
                (hash_password(password), session["user_email"])
            )
            conn.commit()
        # Rotate the session after a credential change: preserve identity but
        # reissue the cookie so the pre-change session contents are replaced.
        # (Sessions are signed client-side cookies — there is no server-side
        # store to revoke, so this rotates rather than remotely invalidates.)
        email = session.get("user_email")
        name = session.get("user_name")
        is_admin = session.get("admin")
        session.clear()
        session["user_email"] = email
        session["user_name"] = name
        if is_admin:
            session["admin"] = True
        log_activity("password_changed", "User set own password")
        flash("Password updated successfully.", "success")
        return redirect(url_for("user_dashboard"))

    return render_template("reset_password.html", force_change=True)



def _resource_cost(install_type):
    itype = config.INSTALL_TYPES.get(install_type, {})
    return int(itype.get("vcpus", 0)), int(itype.get("ram_gb", 0))


def _check_resource_capacity(install_type):
    """Reject only requests that can never fit on this lab host."""
    _, _, resources = get_lab_status()
    cpus_total = int(resources.get("cpus", 0))
    ram_total = int(resources.get("ram_total", 0))
    required_cpus, required_ram = _resource_cost(install_type)

    if required_cpus > cpus_total:
        return False, f"Host has {cpus_total} CPUs, but this deployment needs {required_cpus}"
    if required_ram > ram_total:
        return False, f"Host has {ram_total}G RAM, but this deployment needs {required_ram}G"
    return True, "OK"


def _check_resources(install_type):
    """Check current capacity without double-counting active VM resources.

    Running VMs are already reflected in the host counters, while a queued
    job is represented by its durable peak reservation. Subtracting both
    would reject valid concurrent installs, so only whichever view is larger
    is used for each resource dimension.
    """
    capacity = _resource_capacity_snapshot()
    required_cpus, required_ram = _resource_cost(install_type)
    if capacity["available_cpus"] < required_cpus:
        return False, (f"Not enough CPUs: {capacity['available_cpus']} available, "
                       f"need {required_cpus}")
    if capacity["available_ram"] < required_ram:
        return False, (f"Not enough RAM: {capacity['available_ram']}G available, "
                       f"need {required_ram}G")
    return True, "OK"


def _resource_capacity_snapshot():
    """Return an admission budget that accounts for VMs and queued claims."""
    _, _, resources = get_lab_status()
    cpus_total = int(resources.get("cpus", 0))
    cpus_used = int(resources.get("cpus_used", 0))
    ram_total = int(resources.get("ram_total", 0))
    ram_used = int(resources.get("ram_used", 0))

    reserved_cpus = 0
    reserved_ram = 0
    with get_db_ctx() as conn:
        active_jobs = conn.execute(
            f"SELECT install_type, resource_vcpus, resource_ram_gb "
            f"FROM deployments WHERE status IN ({_RUNNING_DEPLOYMENT_SQL})"
        ).fetchall()
    for job in active_jobs:
        fallback_cpus, fallback_ram = _resource_cost(job["install_type"])
        reserved_cpus += int(job["resource_vcpus"] or fallback_cpus)
        reserved_ram += int(job["resource_ram_gb"] or fallback_ram)

    # Account for unrelated host load, but do not count an active deployment
    # twice: its VMs appear in cpus_used/ram_used and its peak is in the DB.
    host_cpu_overhead = max(0, cpus_used - reserved_cpus)
    host_ram_overhead = max(0, ram_used - reserved_ram)
    effective_cpus = max(0, cpus_total - host_cpu_overhead)
    effective_ram = max(0, ram_total - host_ram_overhead)
    return {
        "max_cpus": effective_cpus,
        "max_ram": effective_ram,
        "reserved_cpus": reserved_cpus,
        "reserved_ram": reserved_ram,
        "available_cpus": max(0, effective_cpus - reserved_cpus),
        "available_ram": max(0, effective_ram - reserved_ram),
    }


def _check_ipi_capacity(deployment_id):
    """Optionally gate legacy IPI admission on a live bootstrap VM."""
    if not IPI_SERIALIZED:
        return True, "OK"
    occupied_ipi = _running_ipi_bootstrap()
    if occupied_ipi and occupied_ipi["id"] != deployment_id:
        expiry = occupied_ipi["reserved_until"] or "unknown"
        return False, (
            f"IPI bootstrap capacity is occupied by {occupied_ipi['cluster_name']} "
            f"({occupied_ipi['status']}, reservation ends {expiry})"
        )
    return True, "OK"


def _running_ipi_bootstrap():
    """Return a running IPI deployment that owns a bootstrap VM, if any."""
    with get_db_ctx() as conn:
        active_ipis = conn.execute(
            f"SELECT d.id, d.cluster_name, d.status, r.reserved_until "
            f"FROM deployments d LEFT JOIN cluster_reservations r "
            f"ON r.cluster_name=d.cluster_name "
            f"WHERE d.install_type='ipi' AND d.status IN ({_RUNNING_DEPLOYMENT_SQL}) "
            "ORDER BY COALESCE(d.started_at, d.claimed_at), d.id"
        ).fetchall()
    if not active_ipis:
        return None

    try:
        result = subprocess.run(
            ["virsh", "list", "--name", "--state-running"],
            capture_output=True, text=True, timeout=10,
        )
        running_vms = {
            line.strip() for line in result.stdout.splitlines() if line.strip()
        }
    except (OSError, subprocess.SubprocessError):
        running_vms = set()

    # The installer names the bootstrap domain from its infraID, which starts
    # with the cluster name in this lab. Do not fall back to an arbitrary
    # ``*-bootstrap`` VM: a concurrent UPI bootstrap must not block IPI work.
    bootstrap_vms = [name for name in running_vms if name.endswith("-bootstrap")]
    for row in active_ipis:
        if any(row["cluster_name"] in name for name in bootstrap_vms):
            return row
    return None


@app.route("/user/dashboard")
@login_required
def user_dashboard():
    vms, clusters, resources = get_lab_status()
    slots = config.cluster_slots()
    cluster_reservations = get_cluster_reservations()
    deployment_queue = get_deployment_queue()
    reserved_names = (set(cluster_reservations) |
                      {job["cluster_name"] for job in deployment_queue})
    available_slots = sorted(name for name in slots
                             if name not in clusters and name not in reserved_names)
    ipi_slots = config.ipi_slots()
    available_ipi_slots = sorted(name for name in ipi_slots
                                 if name not in clusters and name not in reserved_names)
    ssh_user = derive_linux_username(session.get("user_email", ""))
    domain = config.base_domain()
    public_host = request.host.rsplit(":", 1)[0]
    cluster_versions = get_cluster_versions(clusters)
    cluster_info = get_cluster_info(clusters)
    console_activations = {
        cluster_name: bool(cluster_reservations.get(cluster_name, {}).get("console_enabled"))
        for cluster_name in clusters
    }
    console_urls = {
        cluster_name: config.console_url(cluster_name, domain, public_host)
        for cluster_name in clusters
    }
    with get_db_ctx() as conn:
        total_deployments = conn.execute(
            "SELECT COUNT(*) FROM activity_log WHERE event='cluster_deploy'"
        ).fetchone()[0]
    sno_enabled = config.sno_deployments_enabled()
    target_roles = config.sno_target_roles()
    if target_roles:
        role_placeholders = ", ".join("?" for _ in target_roles)
        with get_db_ctx() as conn:
            lab_machines = conn.execute(
                f"SELECT id, name, status, specs_json FROM lab_machines "
                f"WHERE role IN ({role_placeholders}) AND status='ready'",
                target_roles,
            ).fetchall()
    else:
        lab_machines = []
    lab_machines_list = []
    for m in lab_machines:
        specs = json.loads(m["specs_json"]) if m["specs_json"] else {}
        lab_machines_list.append({"id": m["id"], "name": m["name"],
                                  "cpus": specs.get("cpus", "?"), "ram_gb": specs.get("ram_gb", "?")})

    dhcp_map = get_dhcp_host_map()
    return render_template("user_dashboard.html",
                           vms=vms, clusters=clusters, resources=resources,
                           cluster_slots=sorted(slots.keys()),
                           available_slots=available_slots,
                           lifetime_options=CLUSTER_LIFETIME_OPTIONS,
                           install_types={
                               name: install_type
                               for name, install_type in config.INSTALL_TYPES.items()
                               if name != "sno" or sno_enabled
                           },
                           sno_deployments_enabled=sno_enabled,
                           ocp_releases=config.OCP_RELEASES,
                           ssh_user=ssh_user, base_domain=domain,
                           cluster_versions=cluster_versions,
                           cluster_info=cluster_info,
                           console_urls=console_urls,
                           console_activations=console_activations,
                           cluster_reservations=cluster_reservations,
                           deployment_queue=deployment_queue,
                           total_deployments=total_deployments,
                           lab_machines=lab_machines_list,
                           available_ipi_slots=available_ipi_slots,
                           sno_slots=sorted(config.SNO_SLOTS.keys()),
                           sno_install_methods=config.SNO_INSTALL_METHODS,
                           dhcp_map=dhcp_map,
                           cluster_ranges=CLUSTER_IP_RANGES)


@app.route("/cluster/console/activate", methods=["POST"])
@login_required
def activate_console():
    """Enable BigB console forwarding for the cluster's remaining lifetime."""
    cluster_name = request.form.get("cluster_name", "").strip()
    if not valid_cluster_name(cluster_name):
        abort(400)

    _, clusters, _ = get_lab_status()
    if cluster_name not in clusters:
        return jsonify(error="Cluster is not active"), 404
    public_host = request.host.rsplit(":", 1)[0]
    console_url = config.console_url(
        cluster_name, config.base_domain(), public_host
    )
    if not console_url:
        return jsonify(error="Console forwarding is not configured for this cluster"), 404

    with get_db_ctx() as conn:
        reservation = conn.execute(
            "SELECT reserved_until FROM cluster_reservations "
            "WHERE cluster_name=? AND reserved_until >= datetime('now')",
            (cluster_name,),
        ).fetchone()
        if not reservation:
            return jsonify(error="Cluster lifetime has expired"), 410
        conn.execute(
            "UPDATE cluster_reservations SET console_enabled=1 WHERE cluster_name=?",
            (cluster_name,),
        )
        conn.commit()

    if not _set_console_activation_marker(cluster_name, True):
        with get_db_ctx() as conn:
            conn.execute(
                "UPDATE cluster_reservations SET console_enabled=0 WHERE cluster_name=?",
                (cluster_name,),
            )
            conn.commit()
        return jsonify(error="BigB console forwarding could not be enabled"), 503

    log_activity("console_activate", cluster_name)
    return jsonify(
        active=True,
        url=console_url,
    )


@app.route("/cluster/extend", methods=["POST"])
@login_required
def extend_cluster_lifecycle():
    """Extend an active cluster by a self-service lifecycle option."""
    cluster_name = request.form.get("cluster_name", "").strip()
    lifetime_raw = request.form.get("extension_hours", "").strip()
    if not valid_cluster_name(cluster_name):
        abort(400)

    try:
        extension_hours, needs_approval = parse_lifetime_selection(lifetime_raw)
    except ValueError:
        flash("Choose a valid cluster lifetime.", "danger")
        return redirect(url_for("user_dashboard"))

    _, clusters, _ = get_lab_status()
    try:
        with get_db_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            deployment = conn.execute(
                f"SELECT started_by, install_type FROM deployments "
                f"WHERE cluster_name=? AND status IN ({_ACTIVE_DEPLOYMENT_SQL}) "
                "ORDER BY id DESC LIMIT 1",
                (cluster_name,),
            ).fetchone()
            reservation = conn.execute(
                "SELECT reserved_until, reserved_by FROM cluster_reservations "
                "WHERE cluster_name=? AND reserved_until >= datetime('now')",
                (cluster_name,),
            ).fetchone()

            is_remote = deployment and deployment["install_type"] == "sno"
            if not deployment or (cluster_name not in clusters and not is_remote) or not reservation:
                conn.rollback()
                flash(f"Cluster '{cluster_name}' is not active.", "warning")
                return redirect(url_for("user_dashboard"))

            owner = reservation["reserved_by"] or deployment["started_by"]
            if not session.get("admin") and owner != session.get("user_email"):
                conn.rollback()
                flash("You can only extend clusters you created.", "danger")
                return redirect(url_for("user_dashboard"))

            if needs_approval:
                pending = conn.execute(
                    "SELECT id FROM cluster_extension_requests "
                    "WHERE cluster_name=? AND status='pending' LIMIT 1",
                    (cluster_name,),
                ).fetchone()
                if pending:
                    conn.rollback()
                    flash("An extension request for this cluster is already pending admin approval.", "warning")
                    return redirect(url_for("user_dashboard"))
                conn.execute(
                    "INSERT INTO cluster_extension_requests (cluster_name, requested_by, reason) "
                    "VALUES (?, ?, ?)",
                    (cluster_name, session.get("user_email"), "More than a week requested from dashboard"),
                )
                conn.commit()
            else:
                updated = conn.execute(
                    "UPDATE cluster_reservations SET reserved_until="
                    "datetime(reserved_until, '+' || ? || ' hours') "
                    "WHERE cluster_name=? AND reserved_until >= datetime('now')",
                    (str(extension_hours), cluster_name),
                )
                if updated.rowcount != 1:
                    conn.rollback()
                    flash(f"Cluster '{cluster_name}' lifetime has expired.", "warning")
                    return redirect(url_for("user_dashboard"))
                conn.commit()
    except sqlite3.Error:
        app.logger.exception("Failed to extend lifecycle for %s", cluster_name)
        flash("Could not update the cluster lifetime. Please try again.", "danger")
        return redirect(url_for("user_dashboard"))

    if needs_approval:
        log_activity("extension_requested", f"{cluster_name} more than a week")
        flash(f"Extension request for '{cluster_name}' was sent to an administrator.", "success")
    else:
        _write_reservation_file()
        log_activity("cluster_lifecycle_extended", f"{cluster_name} +{extension_hours}h")
        flash(f"Extended '{cluster_name}' by {extension_hours} hours.", "success")
    return redirect(url_for("user_dashboard"))


# --- Cluster Management ---

@app.route("/cluster/kubeconfig/<cluster_name>")
@login_required
def cluster_kubeconfig(cluster_name):
    """Serve kubeconfig file for download."""
    if not re.match(r'^[a-zA-Z0-9_-]+$', cluster_name):
        abort(400)
    kubeconfig_path = None
    # Try DB first for the exact path
    with get_db_ctx() as conn:
        dep = conn.execute(
            f"SELECT cluster_name, ocp_version FROM deployments WHERE cluster_name=? AND status IN ({_ACTIVE_DEPLOYMENT_SQL}) LIMIT 1",
            (cluster_name,)
        ).fetchone()
    if dep:
        kubeconfig_path = f"{config.storage_dir()}/clusters/{dep['cluster_name']}-{dep['ocp_version']}/auth/kubeconfig"
    if not kubeconfig_path or not os.path.isfile(kubeconfig_path):
        matches = glob.glob(f"{config.storage_dir()}/clusters/{cluster_name}-*/auth/kubeconfig")
        kubeconfig_path = max(matches, key=os.path.getmtime) if matches else None
    if not kubeconfig_path or not os.path.isfile(kubeconfig_path):
        flash(f"Kubeconfig not found for cluster '{cluster_name}'. Deployment may still be in progress.", "warning")
        return redirect(url_for("user_dashboard"))
    return send_file(kubeconfig_path, as_attachment=True,
                     download_name=f"kubeconfig-{cluster_name}")


@app.route("/cluster/credentials/<cluster_name>")
@login_required
def cluster_credentials(cluster_name):
    """Return the kubeadmin console credentials for an active cluster."""
    if not valid_cluster_name(cluster_name):
        abort(400)

    _, clusters, _ = get_lab_status()
    if cluster_name not in clusters:
        return jsonify(error="Cluster is not active"), 404

    password_path = _find_cluster_auth_file(cluster_name, "kubeadmin-password")
    if not password_path:
        return jsonify(error="Cluster credentials are not available yet"), 404

    try:
        with open(password_path, "r", encoding="utf-8") as password_file:
            password = password_file.read().strip()
    except OSError:
        return jsonify(error="Cluster credentials could not be read"), 503

    if not password:
        return jsonify(error="Cluster credentials are not available yet"), 404

    log_activity("console_credentials_view", cluster_name)
    response = jsonify(username="kubeadmin", password=password)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/cluster/create", methods=["POST"])
@login_required
def cluster_create():
    cluster_name = request.form.get("cluster_name", "").strip()
    ocp_version = request.form.get("ocp_version", "").strip()
    ocp_release = request.form.get("ocp_release", "ocp4").strip()
    install_type = request.form.get("install_type", "upi").strip()
    description = request.form.get("description", "").strip()[:80]
    reservation_hours_raw = request.form.get("reservation_hours", "").strip()

    if not cluster_name or not ocp_version:
        flash("Cluster name and OCP version are required.", "danger")
        return redirect(url_for("user_dashboard"))

    if not valid_ocp_version(ocp_version):
        flash("OCP version must look like X.Y.Z or X.Y.Z-pre (e.g. 4.19.22 or 5.0.0-rc.4).", "danger")
        return redirect(url_for("user_dashboard"))

    release = config.OCP_RELEASES.get(ocp_release)
    if not release:
        flash(f"Invalid OCP release '{ocp_release}'.", "danger")
        return redirect(url_for("user_dashboard"))
    if release["version"] and ocp_version != release["version"]:
        flash(f"{release['label']} is pinned to OCP {release['version']}.", "danger")
        return redirect(url_for("user_dashboard"))

    try:
        reservation_hours, needs_extension = parse_lifetime_selection(reservation_hours_raw)
    except ValueError:
        flash("Cluster lifetime is required (3 hours to 1 week).", "danger")
        return redirect(url_for("user_dashboard"))

    if install_type not in config.INSTALL_TYPES:
        flash(f"Invalid install type '{install_type}'.", "danger")
        return redirect(url_for("user_dashboard"))

    itype = config.INSTALL_TYPES[install_type]
    _, clusters, _ = get_lab_status()

    machine_id = None
    install_method = None

    if install_type == "sno":
        if not config.sno_deployments_enabled():
            flash(
                "New SNO deployments are temporarily paused. "
                "Existing SNO clusters, access, and cleanup are unaffected.",
                "warning",
            )
            return redirect(url_for("user_dashboard"))
        # SNO: validate slot, target machine, install method
        if cluster_name not in config.SNO_SLOTS:
            flash(f"Invalid SNO slot '{cluster_name}'. Choose from: {', '.join(sorted(config.SNO_SLOTS))}.", "danger")
            return redirect(url_for("user_dashboard"))
        ip_offset = config.SNO_SLOTS[cluster_name]["ip_suffix"]
        install_method = request.form.get("install_method", "agent-none").strip()
        if install_method not in config.SNO_INSTALL_METHODS:
            flash(f"Invalid install method '{install_method}'.", "danger")
            return redirect(url_for("user_dashboard"))
        target_machine = request.form.get("target_machine", "").strip()
        if not target_machine:
            flash("Target machine is required for SNO deployment.", "danger")
            return redirect(url_for("user_dashboard"))
        with get_db_ctx() as conn:
            machine = conn.execute(
                "SELECT id, hostname, ssh_user, ssh_port, status, role "
                "FROM lab_machines WHERE id=? AND role IN ('peer','boss')",
                (target_machine,)
            ).fetchone()
        if not machine:
            flash("Selected target machine not found.", "danger")
            return redirect(url_for("user_dashboard"))
        if machine["role"] not in config.sno_target_roles():
            flash(
                "The selected machine role is not enabled for new SNO deployments.",
                "warning",
            )
            return redirect(url_for("user_dashboard"))
        if machine["status"] != "ready":
            flash(f"Target machine is not ready (status: {machine['status']}).", "danger")
            return redirect(url_for("user_dashboard"))
        machine_id = machine["id"]

    elif install_type == "upi":
        # UPI: validate cluster_name is a configured slot
        slots = config.cluster_slots()
        if cluster_name not in slots:
            flash(f"Invalid cluster slot '{cluster_name}'. Choose from: {', '.join(sorted(slots))}.", "danger")
            return redirect(url_for("user_dashboard"))
        ip_offset = slots[cluster_name]
    elif install_type == "ipi":
        ipi_slot_map = config.ipi_slots()
        if cluster_name not in ipi_slot_map:
            flash(f"Invalid IPI slot '{cluster_name}'. Choose from: {', '.join(sorted(ipi_slot_map))}.", "danger")
            return redirect(url_for("user_dashboard"))
        ip_offset = ipi_slot_map[cluster_name]
    else:
        flash(f"Unknown install type '{install_type}'.", "danger")
        return redirect(url_for("user_dashboard"))

    # Check if cluster already exists (VMs running)
    if cluster_name in clusters:
        flash(f"Cluster '{cluster_name}' already exists.", "warning")
        return redirect(url_for("user_dashboard"))

    # Only reject deployments that can never fit on the host.  Current free
    # capacity is handled by the scheduler, so another running deployment
    # causes this request to wait in the durable queue instead of being lost.
    ok, msg = _check_resource_capacity(install_type)
    if not ok:
        flash(f"Cannot queue {itype['label']}: {msg}", "danger")
        return redirect(url_for("user_dashboard"))

    # Validate OCP version exists on the mirror
    try:
        mirror_url = config.ocp_mirror_url(ocp_version)
    except ValueError:
        flash("Only OCP 4.x and OCP 5.x releases are supported by this lab.", "danger")
        return redirect(url_for("user_dashboard"))
    try:
        req = urllib.request.Request(mirror_url, method="HEAD")
        resp = urllib.request.urlopen(req, timeout=10)
        if resp.status != 200:
            flash(f"OCP version {ocp_version} not found on the mirror.", "danger")
            return redirect(url_for("user_dashboard"))
    except urllib.error.HTTPError:
        mirror_channel = config.ocp_mirror_channel(ocp_version)
        flash(f"OCP version {ocp_version} is not available. Check https://mirror.openshift.com/pub/{mirror_channel}/clients/ocp/ for valid versions.", "danger")
        return redirect(url_for("user_dashboard"))
    except Exception:
        pass  # Network issue — let the deploy script handle it

    # Reserve the cluster name/IP slot and enqueue the request atomically.
    # The scheduler will claim the row and start the subprocess when resources
    # are available.  Failed rows are retained for audit instead of deleted.
    log_file = f"/tmp/deploy-{cluster_name}-{ocp_version}.log"
    user_email = session.get("user_email")
    resource_vcpus, resource_ram_gb = _resource_cost(install_type)
    try:
        with get_db_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE")
            duplicate = conn.execute(
                f"SELECT 1 FROM deployments WHERE "
                f"(cluster_name=? OR ip_offset=?) AND status IN ({_ACTIVE_DEPLOYMENT_SQL}) LIMIT 1",
                (cluster_name, ip_offset)
            ).fetchone()
            if duplicate:
                conn.rollback()
                flash(f"Cluster '{cluster_name}' is already reserved or deployed.", "warning")
                return redirect(url_for("user_dashboard"))
            conn.execute(
                "INSERT INTO deployments ("
                "cluster_name, ocp_version, status, started_by, started_at, pid, log_file, "
                "ip_offset, install_type, description, machine_id, install_method, "
                "reservation_hours, resource_vcpus, resource_ram_gb, queued_at"
                ") VALUES (?, ?, 'queued', ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
                (cluster_name, ocp_version, user_email, log_file, ip_offset, install_type,
                 description, machine_id, install_method or "", reservation_hours,
                 resource_vcpus, resource_ram_gb)
            )
            conn.execute("DELETE FROM cluster_reservations WHERE cluster_name=?", (cluster_name,))
            conn.execute(
                "INSERT INTO cluster_reservations (cluster_name, reserved_by, purpose, reserved_until) "
                "VALUES (?, ?, ?, datetime('9999-12-31'))",
                (cluster_name, user_email, description)
            )
            if needs_extension:
                conn.execute(
                    "INSERT INTO cluster_extension_requests (cluster_name, requested_by, reason) "
                    "VALUES (?, ?, ?)",
                    (cluster_name, user_email, description)
                )
            conn.commit()
        _set_console_activation_marker(cluster_name, False)
        log_activity("cluster_queued", f"{cluster_name} {install_type.upper()} OCP {ocp_version} life {reservation_hours}h")
        _write_reservation_file()
        life_msg = f"reserved for {reservation_hours}h"
        if needs_extension:
            life_msg += " (extension request sent to admin)"
        flash(f"Cluster '{cluster_name}' ({itype['label']}) was queued (OCP {ocp_version}), {life_msg}.", "success")
    except Exception as e:
        app.logger.error("Failed to queue deployment for %s: %s", cluster_name, e)
        flash("Failed to queue deployment. Please try again.", "danger")

    return redirect(url_for("user_dashboard"))


@app.route("/cluster/request-review", methods=["POST"])
@login_required
def request_deployment_review():
    """Ask an administrator to review a queued deployment.

    This records a normal admin feedback item.  It never changes queue state,
    bypasses the scheduler, or releases an occupied cluster/slot.
    """
    cluster_name = request.form.get("cluster_name", "").strip()
    if not valid_cluster_name(cluster_name):
        abort(400)

    with get_db_ctx() as conn:
        deployment = conn.execute(
            "SELECT cluster_name, install_type, ocp_version, status, started_by "
            "FROM deployments WHERE cluster_name=? AND status=? "
            "ORDER BY id DESC LIMIT 1",
            (cluster_name, QUEUED_STATUS),
        ).fetchone()
    if not deployment:
        flash(f"Queued deployment '{cluster_name}' is no longer pending.", "warning")
        return redirect(url_for("user_dashboard"))
    if not session.get("admin") and deployment["started_by"] != session.get("user_email"):
        abort(403)

    queue_job = next(
        (job for job in get_deployment_queue() if job["cluster_name"] == cluster_name),
        None,
    )
    position = queue_job.get("queue_position") if queue_job else None
    eta = queue_job.get("eta_at") if queue_job else None
    eta_text = eta or "unavailable; admin review is required"
    position_text = str(position) if position else "unknown"
    message = (
        f"Deployment review requested for queued {deployment['install_type'].upper()} "
        f"cluster '{cluster_name}' (OCP {deployment['ocp_version']}). "
        f"Queue position: {position_text}. Estimated start: {eta_text}. "
        "Please review whether the request can be scheduled sooner; do not "
        "bypass the deployment guard or release an active cluster."
    )

    with get_db_ctx() as conn:
        duplicate = conn.execute(
            "SELECT 1 FROM feedback WHERE submitted_by=? AND is_read=0 "
            "AND message LIKE ? LIMIT 1",
            (session["user_email"], f"Deployment review requested%'{cluster_name}'%"),
        ).fetchone()
        if duplicate:
            flash("An admin review request is already pending for this deployment.", "info")
            return redirect(url_for("user_dashboard"))
        conn.execute(
            "INSERT INTO feedback (submitted_by, message) VALUES (?, ?)",
            (session["user_email"], message),
        )
        conn.commit()
    log_activity("deployment_review_requested", f"{cluster_name} queue review requested")
    flash("Admin review requested. The deployment remains in the normal queue.", "success")
    return redirect(url_for("user_dashboard"))


def _record_system_activity(event, details):
    """Record a background-worker event without requiring a Flask request."""
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT INTO activity_log (event, user_email, ip_address, details) "
            "VALUES (?, ?, ?, ?)",
            (event, "system", "127.0.0.1", details),
        )
        conn.commit()


def _deployment_has_live_state(cluster_name, clusters=None):
    """Return whether VMs or install artifacts still exist for a deployment."""
    if clusters is None:
        _, clusters, _ = get_lab_status()
    if cluster_name in clusters and clusters[cluster_name]:
        return True
    try:
        return bool(glob.glob(
            f"{config.storage_dir()}/clusters/{cluster_name}-*"
        ))
    except (OSError, TypeError):
        return False


def _deployment_process_alive(row):
    """Check a recorded process/group without sending it a signal."""
    process_group = row["process_group"]
    pid = row["pid"]
    try:
        if process_group:
            os.killpg(int(process_group), 0)
            return True
        if not pid:
            return False
        os.kill(int(pid), 0)
    except (OSError, ProcessLookupError, TypeError, ValueError):
        return False

    # Old rows only have a PID.  Avoid treating an unrelated reused PID as a
    # live installer when the proc command line is available.
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as cmdline:
            command = cmdline.read().replace(b"\0", b" ").decode(errors="replace")
        if command and row["cluster_name"] not in command and "ocp-" not in command:
            return False
    except (OSError, ValueError):
        pass
    return True


def _deployment_exit_code(row):
    """Read the installer exit code recorded by the deployment wrapper."""
    log_file = row["log_file"]
    if not log_file:
        return None
    exit_file = f"{log_file}{DEPLOYMENT_EXIT_SUFFIX}"
    try:
        with open(exit_file, "r") as status_fd:
            value = status_fd.read().strip()
        if not value:
            return None
        return int(value)
    except (OSError, TypeError, ValueError):
        return None


def _update_deployment_heartbeat(deployment_id):
    with get_db_ctx() as conn:
        conn.execute(
            "UPDATE deployments SET heartbeat_at=CURRENT_TIMESTAMP, "
            "last_reconciled_at=CURRENT_TIMESTAMP WHERE id=?",
            (deployment_id,),
        )
        conn.commit()


def _mark_deployment_finished(deployment_id, status, reason="", exit_code=None,
                              preserve_reservation=False):
    """Complete a job while retaining its deployment row for audit."""
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT cluster_name FROM deployments WHERE id=?", (deployment_id,)
        ).fetchone()
        if not row:
            return
        conn.execute(
            "UPDATE deployments SET status=?, finished_at=CURRENT_TIMESTAMP, "
            "failure_reason=?, exit_code=?, heartbeat_at=CURRENT_TIMESTAMP, "
            "last_reconciled_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, reason, exit_code, deployment_id),
        )
        if not preserve_reservation:
            conn.execute(
                "DELETE FROM cluster_reservations WHERE cluster_name=?",
                (row["cluster_name"],),
            )
        conn.commit()
    if not preserve_reservation:
        _set_console_activation_marker(row["cluster_name"], False)
    _write_reservation_file()


def _finalize_deployment_process(deployment_id, return_code, clusters=None):
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT * FROM deployments WHERE id=?", (deployment_id,)
        ).fetchone()
    if not row or row["status"] not in RUNNING_DEPLOYMENT_STATUSES:
        return

    has_state = _deployment_has_live_state(row["cluster_name"], clusters)
    if return_code == 0:
        _mark_deployment_finished(deployment_id, "completed", exit_code=0,
                                  preserve_reservation=True)
        _record_system_activity(
            "cluster_deploy_complete",
            f"{row['cluster_name']} deployment process completed successfully",
        )
    elif has_state:
        _mark_deployment_finished(
            deployment_id,
            "stale",
            reason=(f"Installer exited with code {return_code}; VM or install "
                    "artifacts remain and require manual reconciliation"),
            exit_code=return_code,
            preserve_reservation=True,
        )
        _record_system_activity(
            "cluster_deploy_stale",
            f"{row['cluster_name']} installer exited with code {return_code}; state preserved",
        )
    else:
        _mark_deployment_finished(
            deployment_id,
            "failed",
            reason=f"Installer exited with code {return_code}",
            exit_code=return_code,
        )
        _record_system_activity(
            "cluster_deploy_failed",
            f"{row['cluster_name']} installer exited with code {return_code}",
        )


def _poll_deployment_processes(clusters=None):
    with _deployment_process_lock:
        processes = list(_deployment_processes.items())
    for deployment_id, proc in processes:
        try:
            poll_result = proc.poll()
        except (ChildProcessError, OSError):
            poll_result = 1
        if poll_result is None:
            continue
        with get_db_ctx() as conn:
            row = conn.execute(
                "SELECT * FROM deployments WHERE id=?", (deployment_id,)
            ).fetchone()
        if not row:
            with _deployment_process_lock:
                _deployment_processes.pop(deployment_id, None)
            continue
        # SIGCHLD is intentionally ignored by the terminal subsystem.  In
        # that mode Python cannot recover the real wait status, so use the
        # wrapper's sidecar and fail closed if it is unavailable.
        return_code = _deployment_exit_code(row)
        if return_code is None:
            return_code = 1
        _finalize_deployment_process(deployment_id, return_code, clusters)
        with _deployment_process_lock:
            _deployment_processes.pop(deployment_id, None)


def _reconcile_orphan_reservations(clusters):
    """Release failed-job reservations without deleting deployment history."""
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT r.cluster_name, d.id, d.status "
            "FROM cluster_reservations r "
            "LEFT JOIN deployments d ON d.id=("
            "SELECT MAX(id) FROM deployments WHERE cluster_name=r.cluster_name)"
        ).fetchall()
    for row in rows:
        if row["cluster_name"] in clusters:
            continue
        if row["status"] not in ("failed", "cancelled"):
            continue
        if _deployment_has_live_state(row["cluster_name"], clusters):
            continue
        with get_db_ctx() as conn:
            conn.execute(
                "DELETE FROM cluster_reservations WHERE cluster_name=?",
                (row["cluster_name"],),
            )
            conn.commit()
        _set_console_activation_marker(row["cluster_name"], False)
        _record_system_activity(
            "reservation_reconciled",
            f"released reservation for {row['cluster_name']} after {row['status']} deployment",
        )
    _write_reservation_file()


def _reconcile_deployments():
    """Reconcile DB state with processes/VMs without destroying anything."""
    _, clusters, _ = get_lab_status()
    with get_db_ctx() as conn:
        rows = conn.execute(
            f"SELECT * FROM deployments WHERE status IN ({_RUNNING_DEPLOYMENT_SQL})"
        ).fetchall()

    for row in rows:
        if _deployment_process_alive(row):
            _update_deployment_heartbeat(row["id"])
            continue
        recorded_exit_code = _deployment_exit_code(row)
        if recorded_exit_code is not None:
            _finalize_deployment_process(row["id"], recorded_exit_code, clusters)
            continue
        if _deployment_has_live_state(row["cluster_name"], clusters):
            _mark_deployment_finished(
                row["id"],
                "stale",
                reason=("Installer process is no longer present; VM or install "
                        "artifacts remain and require manual reconciliation"),
                preserve_reservation=True,
            )
            _record_system_activity(
                "cluster_deploy_stale",
                f"{row['cluster_name']} process disappeared; state preserved",
            )
        else:
            _mark_deployment_finished(
                row["id"],
                "failed",
                reason="Installer process is no longer present and no state was found",
            )
            _record_system_activity(
                "cluster_deploy_failed",
                f"{row['cluster_name']} process disappeared without cluster state",
            )

    _reconcile_orphan_reservations(clusters)


def _launch_deployment_job(row):
    """Start a claimed queue row and persist its process identity."""
    install_type = row["install_type"]
    itype = config.INSTALL_TYPES.get(install_type)
    if not itype:
        _mark_deployment_finished(
            row["id"], "failed", "Unknown install type in queued deployment"
        )
        return

    deploy_script = itype["script"]
    env = os.environ.copy()
    env["BASE_DOMAIN"] = config.base_domain()
    if install_type == "sno":
        with get_db_ctx() as conn:
            machine = conn.execute(
                "SELECT hostname, ssh_user, ssh_port, status FROM lab_machines WHERE id=?",
                (row["machine_id"],),
            ).fetchone()
        if not machine or machine["status"] != "ready":
            _mark_deployment_finished(
                row["id"], "failed", "SNO target machine is no longer ready"
            )
            return
        deploy_args = [
            deploy_script,
            row["ocp_version"],
            row["cluster_name"],
            machine["hostname"],
            row["install_method"] or "agent-none",
        ]
        env["SSH_USER"] = machine["ssh_user"]
        env["SSH_PORT"] = str(machine["ssh_port"])
    else:
        deploy_args = [
            deploy_script,
            row["ocp_version"],
            row["cluster_name"],
            str(row["ip_offset"]),
            "OVNKubernetes",
        ]

    log_file = row["log_file"] or (
        f"/tmp/deploy-{row['cluster_name']}-{row['ocp_version']}.log"
    )
    exit_file = f"{log_file}{DEPLOYMENT_EXIT_SUFFIX}"
    try:
        os.remove(exit_file)
    except FileNotFoundError:
        pass
    except OSError as exc:
        _mark_deployment_finished(
            row["id"], "failed", f"Unable to prepare installer status file: {exc}"
        )
        return
    env["LABPORTAL_EXIT_CODE_FILE"] = exit_file
    wrapper = (
        "set +e\n"
        '"$@"\n'
        "rc=$?\n"
        'printf "%s\\n" "$rc" > "$LABPORTAL_EXIT_CODE_FILE"\n'
        'exit "$rc"\n'
    )
    proc = None
    try:
        with open(log_file, "w") as log_fd:
            proc = subprocess.Popen(
                ["/bin/bash", "-c", wrapper, "deployment-wrapper", *deploy_args],
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                cwd="/root",
                start_new_session=True,
                env=env,
            )
        process_group = os.getpgid(proc.pid)
        with get_db_ctx() as conn:
            conn.execute(
                "UPDATE deployments SET status=?, started_at=CURRENT_TIMESTAMP, "
                "pid=?, process_group=?, log_file=?, heartbeat_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status=?",
                (DEPLOYING_STATUS, proc.pid, process_group, log_file,
                 row["id"], STARTING_STATUS),
            )
            conn.execute(
                "UPDATE cluster_reservations SET reserved_until="
                "datetime('now', '+' || ? || ' hours') WHERE cluster_name=?",
                (str(row["reservation_hours"] or 8), row["cluster_name"]),
            )
            conn.commit()
        with _deployment_process_lock:
            _deployment_processes[row["id"]] = proc
        _record_system_activity(
            "cluster_deploy",
            f"{row['cluster_name']} {install_type.upper()} OCP {row['ocp_version']} "
            f"life {row['reservation_hours']}h",
        )
        _write_reservation_file()
    except Exception as exc:
        if proc is not None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass
        _mark_deployment_finished(
            row["id"], "failed", f"Unable to start installer: {exc}"
        )
        _record_system_activity(
            "cluster_deploy_failed",
            f"{row['cluster_name']} could not start: {exc}",
        )


def _start_queued_deployments():
    """Start every queued job that fits the current resource budget.

    A request blocked by resources or the temporary legacy IPI bootstrap gate
    is skipped so an independent UPI request can still make progress. The
    transactional claim repeats the resource check inside SQLite.
    """
    queue_status = sql_statuses((QUEUED_STATUS,))
    with get_db_ctx() as conn:
        queued = conn.execute(
            f"SELECT * FROM deployments WHERE status IN ({queue_status}) "
            "ORDER BY queued_at, id"
        ).fetchall()

    for row in queued:
        if row["install_type"] == "ipi":
            ok, _ = _check_ipi_capacity(row["id"])
            if not ok:
                continue

        ok, _ = _check_resources(row["install_type"])
        if not ok:
            continue
        capacity = _resource_capacity_snapshot()
        with get_db_ctx() as conn:
            claimed = claim_job(
                conn,
                row["id"],
                DEPLOYMENT_WORKER_ID,
                capacity=(capacity["max_cpus"], capacity["max_ram"]),
            )
        if claimed:
            _launch_deployment_job(claimed)


def _deployment_scheduler():
    while True:
        try:
            _poll_deployment_processes()
            _reconcile_deployments()
            _start_queued_deployments()
        except Exception:
            app.logger.exception("deployment scheduler error")
        time.sleep(DEPLOYMENT_QUEUE_INTERVAL_SECS)


def _start_deployment_scheduler():
    global _deployment_scheduler_started
    if _deployment_scheduler_started:
        return
    _deployment_scheduler_started = True
    threading.Thread(target=_deployment_scheduler,
                     name="deployment-scheduler", daemon=True).start()


def _destroy_ipi_bootstrap(infra_id, errors=None):
    """Destroy and undefine any VMs created by the IPI installer for a given infra ID."""
    if errors is None:
        errors = []
    try:
        result = subprocess.run(["virsh", "list", "--all", "--name"],
                                capture_output=True, text=True, timeout=10)
        for vm_name in result.stdout.strip().splitlines():
            vm_name = vm_name.strip()
            if vm_name and vm_name.startswith(f"{infra_id}-"):
                subprocess.run(["virsh", "destroy", vm_name],
                               capture_output=True, timeout=10)
                result2 = subprocess.run(
                    ["virsh", "undefine", vm_name, "--remove-all-storage", "--nvram"],
                    capture_output=True, text=True, timeout=10
                )
                if result2.returncode != 0:
                    subprocess.run(
                        ["virsh", "undefine", vm_name, "--remove-all-storage"],
                        capture_output=True, timeout=10
                    )
    except Exception as e:
        errors.append(f"IPI bootstrap cleanup ({infra_id}): {e}")
    return errors


def _get_machine_ssh_base(machine_id):
    """Build SSH base command for a remote machine."""
    with get_db_ctx() as conn:
        machine = conn.execute("SELECT hostname, ssh_user, ssh_port FROM lab_machines WHERE id=?", (machine_id,)).fetchone()
    if not machine:
        return None
    return ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=10",
            "-p", str(machine["ssh_port"]), f"{machine['ssh_user']}@{machine['hostname']}"]


def _delete_cluster_internal(cluster_name, cluster_vms):
    """Delete a cluster's VMs, storage, and DB records. Returns list of errors."""
    with get_db_ctx() as conn:
        dep = conn.execute(
            f"SELECT install_type, ip_offset, machine_id FROM deployments "
            f"WHERE cluster_name=? AND status IN ({_ACTIVE_DEPLOYMENT_SQL}) "
            "ORDER BY id DESC LIMIT 1",
            (cluster_name,)
        ).fetchone()
    dep_install_type = dep["install_type"] if dep and dep["install_type"] else "upi"
    dep_ip_offset = dep["ip_offset"] if dep else None
    dep_machine_id = dep["machine_id"] if dep else None

    errors = []

    # SNO: remote cleanup via SSH
    if dep_install_type == "sno" and dep_machine_id:
        ssh_base = _get_machine_ssh_base(dep_machine_id)
        if not ssh_base:
            errors.append("Remote machine not found in DB")
        else:
            vm_name = f"vm-{cluster_name}-master-0"
            domain = config.base_domain()
            try:
                subprocess.run(ssh_base + [f"virsh destroy {vm_name}"],
                               capture_output=True, timeout=15)
                subprocess.run(ssh_base + [f"virsh undefine {vm_name} --remove-all-storage"],
                               capture_output=True, timeout=15)
            except Exception as e:
                errors.append(f"Remote VM cleanup: {e}")

            try:
                node_ip = config.SNO_SLOTS.get(cluster_name, {}).get("ip", "")
                subprocess.run(ssh_base + [f"/root/labs/ocp_labs/sno-infra-update.sh remove {cluster_name} {node_ip} {domain}"],
                               capture_output=True, timeout=15)
            except Exception as e:
                errors.append(f"Remote infra cleanup: {e}")

            try:
                subprocess.run(ssh_base + [f"rm -rf /kvm/clusters/{cluster_name}-* /kvm/images/{cluster_name}.iso"],
                               capture_output=True, timeout=15)
            except Exception as e:
                errors.append(f"Remote file cleanup: {e}")

        # Skip local VM cleanup for SNO
        cluster_vms = []

    for vm in cluster_vms:
        try:
            subprocess.run(["virsh", "destroy", vm["name"]],
                           capture_output=True, timeout=10)
        except Exception:
            pass
        try:
            result = subprocess.run(
                ["virsh", "undefine", vm["name"], "--remove-all-storage"],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0:
                errors.append(f"{vm['name']}: {result.stderr.strip()}")
        except Exception as e:
            errors.append(f"{vm['name']}: {e}")

    if dep_install_type == "ipi" and dep_ip_offset is not None:
        vm_prefix = f"vm-{cluster_name}"
        mac_base = f"{dep_ip_offset:02x}"
        num_masters = 3
        num_workers = 2

        # Read IPI infra ID from install dir metadata and destroy bootstrap/pools
        infra_id = None
        for install_dir in glob.glob(f"{config.storage_dir()}/clusters/{cluster_name}-*"):
            meta_file = os.path.join(install_dir, "metadata.json")
            if os.path.isfile(meta_file):
                try:
                    with open(meta_file) as mf:
                        infra_id = json.loads(mf.read()).get("infraID")
                except Exception:
                    pass
                if infra_id:
                    break

        if infra_id:
            _destroy_ipi_bootstrap(infra_id, errors)

        for role, count, port_offset in [("master", num_masters, 0), ("worker", num_workers, num_masters)]:
            for i in range(count):
                vm_name = f"{vm_prefix}-{role}-{i}"
                try:
                    subprocess.run(["vbmc", "stop", vm_name],
                                   capture_output=True, timeout=10)
                except Exception:
                    pass
                try:
                    subprocess.run(["vbmc", "delete", vm_name],
                                   capture_output=True, timeout=10)
                except Exception:
                    pass

        for base_byte, count in [(0x11, num_masters), (0x21, num_workers)]:
            for i in range(count):
                bm_mac = f"52:54:00:{mac_base}:01:{base_byte + i:02x}"
                try:
                    subprocess.run(
                        ["virsh", "net-update", "default", "delete", "ip-dhcp-host",
                         f"<host mac='{bm_mac}'/>", "--live", "--config"],
                        capture_output=True, timeout=10
                    )
                except Exception:
                    pass

        try:
            result = subprocess.run(["virsh", "pool-list", "--all", "--name"],
                                    capture_output=True, text=True, timeout=10)
            for pool_name in result.stdout.strip().splitlines():
                pool_name = pool_name.strip()
                if not pool_name or pool_name in ("default", "images"):
                    continue
                if cluster_name in pool_name or (infra_id and infra_id in pool_name):
                    subprocess.run(["virsh", "pool-destroy", pool_name],
                                   capture_output=True, timeout=10)
                    subprocess.run(["virsh", "pool-undefine", pool_name],
                                   capture_output=True, timeout=10)
        except Exception as e:
            errors.append(f"pool cleanup: {e}")

        for pattern in (f"{cluster_name}-*", f"{infra_id}-*" if infra_id else None):
            if not pattern:
                continue
            for img_dir in glob.glob(f"{config.storage_dir()}/libvirt-images/{pattern}"):
                if os.path.isdir(img_dir):
                    try:
                        shutil.rmtree(img_dir)
                    except Exception as e:
                        errors.append(f"bootstrap image cleanup: {e}")

        try:
            subprocess.run(["systemctl", "reload", "named"],
                           capture_output=True, timeout=10)
        except Exception:
            pass

    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT log_file FROM deployments WHERE cluster_name=?", (cluster_name,)
        ).fetchall()
        for row in rows:
            if row["log_file"]:
                try:
                    os.remove(row["log_file"])
                except OSError:
                    pass
        conn.execute("DELETE FROM deployments WHERE cluster_name=?", (cluster_name,))
        conn.execute("DELETE FROM cluster_reservations WHERE cluster_name=?", (cluster_name,))
        conn.commit()

    _set_console_activation_marker(cluster_name, False)

    for cluster_dir in glob.glob(f"{config.storage_dir()}/clusters/{cluster_name}-*"):
        if os.path.isdir(cluster_dir):
            try:
                shutil.rmtree(cluster_dir)
            except Exception as e:
                errors.append(f"cleanup {cluster_dir}: {e}")

    _write_reservation_file()
    subprocess.Popen(["/root/labs/ocp_labs/update-motd.sh"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return errors


@app.route("/cluster/delete", methods=["POST"])
@login_required
def cluster_delete():
    cluster_name = request.form.get("cluster_name", "").strip()
    if not cluster_name:
        flash("Cluster name is required.", "danger")
        return redirect(url_for("user_dashboard"))
    if not valid_cluster_name(cluster_name):
        abort(400)

    vms, clusters, _ = get_lab_status()

    # For SNO (remote) clusters, check DB since they won't appear in local virsh
    with get_db_ctx() as conn:
        dep_check = conn.execute(
            f"SELECT started_by, install_type, status FROM deployments "
            f"WHERE cluster_name=? AND status IN ({_ACTIVE_DEPLOYMENT_SQL}) "
            "ORDER BY id DESC LIMIT 1",
            (cluster_name,)
        ).fetchone()

    # Queued jobs have not created any VMs, so cancellation only releases the
    # reservation and retains the deployment row as an audit record.
    if dep_check and dep_check["status"] == QUEUED_STATUS and cluster_name not in clusters:
        if not session.get("admin") and dep_check["started_by"] != session.get("user_email"):
            flash("You can only cancel deployments you created.", "danger")
            return redirect(url_for("user_dashboard"))
        with get_db_ctx() as conn:
            conn.execute(
                "UPDATE deployments SET status='cancelled', finished_at=CURRENT_TIMESTAMP, "
                "failure_reason='Cancelled before installer start', "
                "last_reconciled_at=CURRENT_TIMESTAMP WHERE cluster_name=? AND status=?",
                (cluster_name, QUEUED_STATUS),
            )
            conn.execute("DELETE FROM cluster_reservations WHERE cluster_name=?", (cluster_name,))
            conn.commit()
        _set_console_activation_marker(cluster_name, False)
        _record_system_activity("cluster_deploy_cancelled", f"{cluster_name} cancelled while queued")
        _write_reservation_file()
        flash(f"Queued deployment '{cluster_name}' cancelled.", "success")
        return redirect(url_for("user_dashboard"))

    is_remote = dep_check and dep_check["install_type"] == "sno"
    if cluster_name not in clusters and not is_remote:
        flash(f"Cluster '{cluster_name}' not found.", "warning")
        return redirect(url_for("user_dashboard"))

    # Non-admin users can only delete clusters they created
    if not session.get("admin"):
        if dep_check and dep_check["started_by"] != session.get("user_email"):
            flash("You can only delete clusters you created.", "danger")
            return redirect(url_for("user_dashboard"))

    errors = _delete_cluster_internal(cluster_name, clusters.get(cluster_name, []))
    log_activity("cluster_delete", cluster_name)
    if errors:
        flash(f"Cluster '{cluster_name}' partially deleted. Errors: {'; '.join(errors)}", "warning")
    else:
        flash(f"Cluster '{cluster_name}' deleted successfully.", "success")

    return redirect(url_for("user_dashboard"))




@app.route("/cluster/logs/<cluster_name>")
@login_required
def cluster_logs(cluster_name):
    if not valid_cluster_name(cluster_name):
        abort(400)
    with get_db_ctx() as conn:
        dep = conn.execute(
            "SELECT * FROM deployments WHERE cluster_name=? ORDER BY started_at DESC LIMIT 1",
            (cluster_name,)
        ).fetchone()

    if not dep or not dep["log_file"]:
        flash(f"No logs found for cluster '{cluster_name}'.", "warning")
        if session.get("user_email"):
            return redirect(url_for("user_dashboard"))
        return redirect(url_for("index"))

    try:
        with open(dep["log_file"], "r") as f:
            lines = f.readlines()
            tail = lines[-200:] if len(lines) > 200 else lines
        log_content = "".join(tail)
    except FileNotFoundError:
        log_content = "Log file not found."

    return render_template("cluster_logs.html", deployment=dep, log_content=log_content)


# --- Web Terminal ---

@app.route("/user/terminal")
@login_required
def user_terminal():
    cluster = request.args.get("cluster", "")
    return render_template("terminal.html", cluster=cluster)


def _set_terminal_size(fd, rows, cols):
    try:
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
    except OSError:
        pass


def _read_pty_output(sid, fd):
    """Background thread: read from PTY fd and emit to WebSocket."""
    while True:
        try:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if ready:
                data = os.read(fd, 4096)
                if data:
                    # Output counts as activity (watch/top/tail -f keep session alive)
                    with _terminal_lock:
                        sess = terminal_sessions.get(sid)
                    if sess:
                        sess["last_activity"] = time.time()
                    socketio.emit("pty_output",
                                  {"output": data.decode("utf-8", errors="replace")},
                                  namespace="/terminal", to=sid)
                else:
                    break
        except OSError:
            break
    socketio.emit("pty_output", {"output": "\r\n[Session ended]\r\n"},
                  namespace="/terminal", to=sid)


def _cleanup_terminal(sid):
    # Idempotent — safe to call from reader thread, disconnect, and reaper.
    with _terminal_lock:
        sess = terminal_sessions.pop(sid, None)
    if sess:
        try:
            os.kill(sess["pid"], signal.SIGHUP)
        except OSError:
            pass
        try:
            os.close(sess["fd"])
        except OSError:
            pass


def _find_kubeconfig(cluster_name):
    """Find kubeconfig path for a cluster."""
    if not re.match(r'^[a-zA-Z0-9_-]+$', cluster_name):
        return None
    matches = glob.glob(f"{config.storage_dir()}/clusters/{cluster_name}-*/auth/kubeconfig")
    if matches:
        # Sort by mtime, newest first
        matches.sort(key=os.path.getmtime, reverse=True)
        return matches[0]
    return None


@socketio.on("connect", namespace="/terminal")
def terminal_connect(auth=None):
    user_email = session.get("user_email")
    if not user_email:
        disconnect()
        return

    linux_user = "ocpterm"
    cluster = (auth or {}).get("cluster", "") if auth else ""

    # Check if cluster lives on a remote machine
    remote_machine = None
    if cluster:
        with get_db_ctx() as conn:
            dep = conn.execute(
                "SELECT machine_id FROM deployments "
                f"WHERE cluster_name=? AND status IN ({_ACTIVE_DEPLOYMENT_SQL}) LIMIT 1",
                (cluster,)
            ).fetchone()
            if dep and dep["machine_id"]:
                remote_machine = conn.execute(
                    "SELECT hostname, ssh_user, ssh_port FROM lab_machines WHERE id=?",
                    (dep["machine_id"],)
                ).fetchone()

    pid, fd = pty.fork()
    if pid == 0:
        _close_inherited_fds()
        os.environ["TERM"] = "xterm-256color"
        try:
            if remote_machine:
                os.execlp("ssh", "ssh", "-t",
                          "-o", "StrictHostKeyChecking=no",
                          "-o", "ConnectTimeout=10",
                          "-p", str(remote_machine["ssh_port"]),
                          f"{remote_machine['ssh_user']}@{remote_machine['hostname']}")
            else:
                os.execlp("su", "su", "-", linux_user, "-w", "TERM")
        except Exception as e:
            os.write(2, f"exec failed: {e}\n".encode())
            os._exit(1)
    else:
        try:
            with _terminal_lock:
                terminal_sessions[request.sid] = {
                    "fd": fd, "pid": pid,
                    "last_activity": time.time(), "warned": False
                }
            _set_terminal_size(fd, 24, 80)
            socketio.start_background_task(_read_pty_output, request.sid, fd)

            if cluster:
                if remote_machine:
                    time.sleep(1)
                    kc_cmd = f"export KUBECONFIG=$(ls /kvm/clusters/{cluster}-*/auth/kubeconfig 2>/dev/null | head -1)\n"
                    try:
                        os.write(fd, kc_cmd.encode())
                    except OSError:
                        pass
                else:
                    kc_path = _find_kubeconfig(cluster)
                    if kc_path:
                        try:
                            os.write(fd, f"export KUBECONFIG={kc_path}\n".encode())
                        except OSError:
                            pass

            log_activity("terminal_open", f"{user_email} cluster={cluster}" if cluster else user_email)
        except Exception:
            _cleanup_terminal(request.sid)


@socketio.on("pty_input", namespace="/terminal")
def terminal_input(data):
    with _terminal_lock:
        sess = terminal_sessions.get(request.sid)
    if sess:
        sess["last_activity"] = time.time()
        sess["warned"] = False
        try:
            os.write(sess["fd"], data["input"].encode("utf-8"))
        except OSError:
            pass


@socketio.on("resize", namespace="/terminal")
def terminal_resize(data):
    with _terminal_lock:
        sess = terminal_sessions.get(request.sid)
    if sess:
        try:
            _set_terminal_size(sess["fd"], data["rows"], data["cols"])
        except OSError:
            pass


@socketio.on("disconnect", namespace="/terminal")
def terminal_disconnect():
    _cleanup_terminal(request.sid)


def _terminal_reaper():
    """Background thread: warn idle sessions and kill timed-out ones."""
    import time as _time
    while True:
        _time.sleep(60)  # check every minute
        now = time.time()
        with _terminal_lock:
            sessions_snapshot = list(terminal_sessions.items())
        for sid, sess in sessions_snapshot:
            idle = now - sess["last_activity"]

            # Kill sessions idle beyond timeout
            if idle >= TERMINAL_TIMEOUT:
                socketio.emit("pty_output",
                              {"output": "\r\n\033[1;31m[Session timed out after 1 hour of inactivity]\033[0m\r\n"},
                              namespace="/terminal", to=sid)
                _cleanup_terminal(sid)
                socketio.emit("pty_output",
                              {"output": "\r\n[Disconnected]\r\n"},
                              namespace="/terminal", to=sid)
                continue

            # Warn 5 minutes before timeout
            if idle >= (TERMINAL_TIMEOUT - TERMINAL_WARN_BEFORE) and not sess.get("warned"):
                mins_left = max(1, int((TERMINAL_TIMEOUT - idle) / 60))
                socketio.emit("pty_output",
                              {"output": f"\r\n\033[1;33m[Warning: session will timeout in ~{mins_left} min due to inactivity]\033[0m\r\n"},
                              namespace="/terminal", to=sid)
                sess["warned"] = True


def _cluster_lifetime_reaper():
    """Expire selected cluster lifetimes while preserving DB audit history."""
    while True:
        time.sleep(300)
        try:
            with get_db_ctx() as conn:
                expired = conn.execute(
                    "SELECT cluster_name FROM cluster_reservations WHERE reserved_until < datetime('now')"
                ).fetchall()
            if not expired:
                continue
            _, clusters, _ = get_lab_status()
            for row in expired:
                name = row["cluster_name"]
                if name in clusters:
                    _delete_cluster_internal(name, clusters[name])
                    with get_db_ctx() as conn2:
                        conn2.execute(
                            "INSERT INTO activity_log (event, user_email, ip_address, details) VALUES (?, ?, ?, ?)",
                            ("cluster_auto_delete", "system", "127.0.0.1", f"{name} (lifetime expired)")
                        )
                        conn2.commit()
                else:
                    with get_db_ctx() as conn:
                        pending = conn.execute(
                            f"SELECT id, status FROM deployments WHERE cluster_name=? "
                            f"AND status IN ({_RUNNING_DEPLOYMENT_SQL}) "
                            "ORDER BY id DESC LIMIT 1",
                            (name,),
                        ).fetchone()
                        if pending:
                            conn.execute(
                                "UPDATE deployments SET status='failed', "
                                "finished_at=CURRENT_TIMESTAMP, "
                                "failure_reason='Reservation expired before installer state was found', "
                                "last_reconciled_at=CURRENT_TIMESTAMP WHERE id=?",
                                (pending["id"],),
                            )
                        conn.execute("DELETE FROM cluster_reservations WHERE cluster_name=?", (name,))
                        conn.commit()
                    _record_system_activity(
                        "reservation_expired",
                        f"{name} reservation expired; deployment history retained",
                    )
        except Exception as e:
            app.logger.error("lifetime_reaper error: %s", e)


def _orphan_bootstrap_reaper():
    """Catch any IPI bootstrap VMs left behind after cluster deletion or failed installs.

    Any VM with '-bootstrap' in its name that has been running for over 2 hours
    and is not associated with an active 'deploying' cluster gets destroyed.
    """
    BOOTSTRAP_MAX_AGE_SECS = 7200  # 2 hours
    while True:
        time.sleep(600)  # check every 10 minutes
        try:
            # Protect bootstrap VMs belonging to active or stale jobs.  A stale
            # job is intentionally left for manual reconciliation, not reaped.
            with get_db_ctx() as conn:
                protected = conn.execute(
                    f"SELECT cluster_name FROM deployments WHERE status IN "
                    f"({sql_statuses((STARTING_STATUS, DEPLOYING_STATUS, 'stale'))})"
                ).fetchall()
            protected_names = {row["cluster_name"] for row in protected}

            result = subprocess.run(["virsh", "list", "--name"],
                                    capture_output=True, text=True, timeout=10)
            for vm_name in result.stdout.strip().splitlines():
                vm_name = vm_name.strip()
                if not vm_name or "-bootstrap" not in vm_name:
                    continue
                # Skip a bootstrap tied to a deployment that is still running
                # or needs manual reconciliation.
                if any(name in vm_name for name in protected_names):
                    continue
                # Check how long this VM has been running (process uptime)
                try:
                    pid_result = subprocess.run(
                        ["pgrep", "-f", vm_name],
                        capture_output=True, text=True, timeout=5
                    )
                    pids = pid_result.stdout.strip().splitlines()
                    if not pids:
                        continue
                    stat_result = subprocess.run(
                        ["ps", "-o", "etimes=", "-p", pids[0]],
                        capture_output=True, text=True, timeout=5
                    )
                    elapsed = int(stat_result.stdout.strip())
                    if elapsed < BOOTSTRAP_MAX_AGE_SECS:
                        continue
                except Exception:
                    continue

                subprocess.run(["virsh", "destroy", vm_name],
                               capture_output=True, timeout=10)
                subprocess.run(
                    ["virsh", "undefine", vm_name, "--remove-all-storage", "--nvram"],
                    capture_output=True, timeout=10
                )
                # Clean up associated storage pools
                try:
                    infra_id = vm_name.rsplit("-bootstrap", 1)[0]
                    pool_result = subprocess.run(["virsh", "pool-list", "--all", "--name"],
                                                 capture_output=True, text=True, timeout=10)
                    for pool_name in pool_result.stdout.strip().splitlines():
                        pool_name = pool_name.strip()
                        if pool_name and infra_id in pool_name:
                            subprocess.run(["virsh", "pool-destroy", pool_name],
                                           capture_output=True, timeout=10)
                            subprocess.run(["virsh", "pool-undefine", pool_name],
                                           capture_output=True, timeout=10)
                except Exception:
                    pass

                with get_db_ctx() as conn2:
                    conn2.execute(
                        "INSERT INTO activity_log (event, user_email, ip_address, details) VALUES (?, ?, ?, ?)",
                        ("bootstrap_auto_cleanup", "system", "127.0.0.1", f"orphan {vm_name} destroyed (running >{BOOTSTRAP_MAX_AGE_SECS // 3600}h)")
                    )
                    conn2.commit()
        except Exception as e:
            app.logger.error("orphan_bootstrap_reaper error: %s", e)


DEPLOY_MAX_AGE_SECS = int(os.environ.get("LABPORTAL_DEPLOY_MAX_AGE", "28800"))  # 8 hours


def _deploy_watchdog():
    """Kill deploy scripts that run past the max duration and destroy their VMs.

    Guards against a deploy that hangs mid-way, which would otherwise leave the
    row stuck in 'deploying' and the slot occupied until its reservation expires.
    Only kills if the cluster's bootstrap VM is still running — if bootstrap is
    gone the install either completed or died on its own, so leave it alone.
    """
    while True:
        time.sleep(300)
        try:
            with get_db_ctx() as conn:
                stuck = conn.execute(
                    "SELECT cluster_name, pid FROM deployments "
                    f"WHERE status IN ({_RUNNING_DEPLOYMENT_SQL}) "
                    "AND started_at < datetime('now', '-' || ? || ' seconds')",
                    (str(DEPLOY_MAX_AGE_SECS),)
                ).fetchall()
            if not stuck:
                continue
            # Only kill if bootstrap VM still running — if gone, install completed or died on its own.
            try:
                _vr = subprocess.run(
                    ["virsh", "list", "--name"], capture_output=True, text=True, timeout=10
                )
                _running_vms = _vr.stdout.strip().splitlines()
            except Exception:
                _running_vms = []
            _, clusters, _ = get_lab_status()
            for row in stuck:
                name = row["cluster_name"]
                pid = row["pid"]
                bootstrap_running = any(
                    name in vm and "-bootstrap" in vm for vm in _running_vms
                )
                if not bootstrap_running:
                    app.logger.info(
                        "deploy_watchdog: %s past %dh but no bootstrap VM — skipping",
                        name, DEPLOY_MAX_AGE_SECS // 3600)
                    continue
                if pid:
                    # Deploy runs in its own session (start_new_session=True);
                    # signal the whole process group.
                    try:
                        os.killpg(os.getpgid(pid), signal.SIGTERM)
                    except (OSError, ProcessLookupError):
                        pass
                _delete_cluster_internal(name, clusters.get(name, []))
                with get_db_ctx() as conn:
                    conn.execute(
                        "INSERT INTO activity_log (event, user_email, ip_address, details) "
                        "VALUES (?, ?, ?, ?)",
                        ("deploy_timeout", "system", "127.0.0.1",
                         f"{name} killed after >{DEPLOY_MAX_AGE_SECS // 3600}h (bootstrap still running)"))
                    conn.commit()
        except Exception as e:
            app.logger.error("deploy_watchdog error: %s", e)


# Start the reaper threads
threading.Thread(target=_terminal_reaper, daemon=True).start()
threading.Thread(target=_cluster_lifetime_reaper, daemon=True).start()
threading.Thread(target=_orphan_bootstrap_reaper, daemon=True).start()
threading.Thread(target=_deploy_watchdog, daemon=True).start()


# --- CLI ---

def cli_set_password():
    import getpass
    init_db()
    pw = getpass.getpass("Set admin password: ")
    pw2 = getpass.getpass("Confirm: ")
    if pw != pw2:
        print("Passwords don't match.")
        sys.exit(1)
    if len(pw) < 8:
        print("Password must be at least 8 characters.")
        sys.exit(1)
    set_admin_password(pw)
    print(f"Admin password set for user '{config.admin_user()}'.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "set-password":
        cli_set_password()
    else:
        init_db()
        _sync_console_activation_markers()
        _start_deployment_scheduler()
        _start_remote_poller()
        if not config.is_setup_complete():
            print("First-run setup not completed. Visit /labs/setup in the browser.")
        socketio.run(app, host="127.0.0.1", port=5000, debug=False,
                     allow_unsafe_werkzeug=True)
