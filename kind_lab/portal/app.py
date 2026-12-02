"""Web portal for creating short-lived kind clusters."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from urllib import error as urlerror, request as urlrequest
from uuid import uuid4

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

import common

DATA = Path(os.environ.get("PORTAL_DATA", "/data"))
DB_PATH = DATA / "portal.db"
AGENT_URL = os.environ.get("AGENT_URL", "http://127.0.0.1:19090").rstrip("/")
AGENT_TOKEN_FILE = Path(os.environ.get("AGENT_TOKEN_FILE", str(DATA / "agent.token")))
SECRET_KEY = os.environ.get("SECRET_KEY", "")
PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "").strip()
MAX_CLUSTERS = int(os.environ.get("MAX_CLUSTERS", "3"))
MAX_TOTAL_WORKERS = int(os.environ.get("MAX_TOTAL_WORKERS", "8"))
MAX_TTL_HOURS = int(os.environ.get("MAX_TTL_HOURS", "168"))

if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY must be set")

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.permanent_session_lifetime = timedelta(hours=12)
app.config.update(
    MAX_CONTENT_LENGTH=3 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kind-lab")


def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS clusters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                workers INTEGER NOT NULL,
                image TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                api_port INTEGER,
                error TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS clusters_expires_at ON clusters(expires_at)"
        )
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(clusters)").fetchall()
        }
        for column in (
            "ovn_image",
            "source_type",
            "patch_name",
            "patch_sha256",
            "base_sha",
            "git_url",
            "git_ref",
            "repo",
        ):
            if column not in columns:
                conn.execute(f"ALTER TABLE clusters ADD COLUMN {column} TEXT")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS portal_stats (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            )
            """
        )
        existing = conn.execute(
            "SELECT 1 FROM portal_stats WHERE key = 'clusters_created'"
        ).fetchone()
        if existing is None:
            try:
                seq = conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = 'clusters'"
                ).fetchone()
            except sqlite3.OperationalError:
                seq = None
            initial = seq["seq"] if seq else conn.execute(
                "SELECT COUNT(*) AS count FROM clusters"
            ).fetchone()["count"]
            conn.execute(
                "INSERT INTO portal_stats(key, value) VALUES ('clusters_created', ?)",
                (initial,),
            )


def clusters_created() -> int:
    with closing(db()) as conn:
        row = conn.execute(
            "SELECT value FROM portal_stats WHERE key = 'clusters_created'"
        ).fetchone()
    return int(row["value"]) if row else 0


def rows() -> list[sqlite3.Row]:
    with closing(db()) as conn:
        return list(
            conn.execute("SELECT * FROM clusters ORDER BY created_at DESC").fetchall()
        )


def row_by_id(row_id: int) -> sqlite3.Row | None:
    with closing(db()) as conn:
        return conn.execute("SELECT * FROM clusters WHERE id = ?", (row_id,)).fetchone()


def _agent_token() -> str:
    try:
        return AGENT_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def agent_request(method: str, path: str, payload: dict | None = None, timeout: int = 30):
    token = _agent_token()
    if not token:
        return 0, {"error": f"agent token missing at {AGENT_TOKEN_FILE}"}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urlrequest.Request(
        AGENT_URL + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            content_type = resp.headers.get("Content-Type", "")
            if "application/json" in content_type:
                return resp.status, json.loads(body)
            return resp.status, body
    except urlerror.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"error": body or f"HTTP {exc.code}"}
        return exc.code, parsed
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": str(exc)}


def agent_health():
    return agent_request("GET", "/healthz", timeout=5)


def _error_text(payload) -> str:
    if isinstance(payload, dict):
        return str(payload.get("error", payload))
    return str(payload)


def _create_task(row_id: int) -> None:
    row = row_by_id(row_id)
    if row is None:
        return
    status, payload = agent_request(
        "POST",
        "/clusters",
        {
            "name": row["name"],
            "workers": row["workers"],
            "image": row["image"],
            "repo": row["repo"] or "",
            "source": _source_payload(row),
        },
        timeout=3600,
    )
    with closing(db()) as conn, conn:
        if 200 <= status < 300:
            conn.execute(
                "UPDATE clusters SET status = 'running', api_port = ?, error = NULL "
                "WHERE id = ? AND status = 'creating'",
                (payload.get("api_port") if isinstance(payload, dict) else None, row_id),
            )
            conn.execute(
                "UPDATE portal_stats SET value = value + 1 "
                "WHERE key = 'clusters_created'"
            )
        else:
            conn.execute(
                "UPDATE clusters SET status = 'error', error = ? "
                "WHERE id = ? AND status = 'creating'",
                (_error_text(payload), row_id),
            )


def _rebuild_task(row_id: int) -> None:
    row = row_by_id(row_id)
    if row is None:
        return
    status, payload = agent_request(
        "POST",
        f"/clusters/{row['name']}/rebuild",
        {"repo": row["repo"] or "", "source": _source_payload(row)},
        timeout=3600,
    )
    with closing(db()) as conn, conn:
        if 200 <= status < 300:
            conn.execute(
                "UPDATE clusters SET status = 'running', error = NULL "
                "WHERE id = ? AND status = 'creating'",
                (row_id,),
            )
        else:
            conn.execute(
                "UPDATE clusters SET status = 'error', error = ? "
                "WHERE id = ? AND status = 'creating'",
                (_error_text(payload), row_id),
            )


def _delete_task(row_id: int) -> None:
    row = row_by_id(row_id)
    if row is None:
        return
    status, payload = agent_request(
        "DELETE", f"/clusters/{row['name']}", timeout=900
    )
    with closing(db()) as conn, conn:
        if status in (200, 202, 204, 404):
            conn.execute("DELETE FROM clusters WHERE id = ?", (row_id,))
        else:
            conn.execute(
                "UPDATE clusters SET status = 'error', error = ? WHERE id = ?",
                (_error_text(payload), row_id),
            )


def _reaper() -> None:
    while True:
        time.sleep(30)
        try:
            now = common.utc_now()
            with closing(db()) as conn, conn:
                expired = conn.execute(
                    "SELECT id FROM clusters "
                    "WHERE expires_at <= ? AND status IN ('creating', 'running', 'error')",
                    (now,),
                ).fetchall()
                for row in expired:
                    conn.execute(
                        "UPDATE clusters SET status = 'deleting' WHERE id = ?",
                        (row["id"],),
                    )
            for row in expired:
                EXECUTOR.submit(_delete_task, row["id"])
        except Exception as exc:  # noqa: BLE001
            print(f"reaper error: {exc}", flush=True)


def _reconcile() -> None:
    for _ in range(3):
        status, payload = agent_request("GET", "/clusters", timeout=10)
        if status == 200 and isinstance(payload, dict):
            break
        time.sleep(5)
    else:
        print("reconcile skipped: agent unavailable", flush=True)
        return

    if not isinstance(payload, dict):
        print("reconcile skipped: invalid agent response", flush=True)
        return

    existing = {
        cluster.get("name")
        for cluster in payload.get("clusters", [])
        if isinstance(cluster, dict)
    }
    to_delete: list[int] = []
    with closing(db()) as conn, conn:
        for row in conn.execute("SELECT id, name, status FROM clusters").fetchall():
            if row["status"] == "creating":
                if row["name"] in existing:
                    conn.execute(
                        "UPDATE clusters SET status = 'running' WHERE id = ?",
                        (row["id"],),
                    )
                    conn.execute(
                        "UPDATE portal_stats SET value = value + 1 "
                        "WHERE key = 'clusters_created'"
                    )
                else:
                    conn.execute(
                        "UPDATE clusters SET status = 'error', "
                        "error = 'portal restarted during create' WHERE id = ?",
                        (row["id"],),
                    )
            elif row["status"] == "deleting" and row["name"] not in existing:
                conn.execute("DELETE FROM clusters WHERE id = ?", (row["id"],))
            elif row["status"] == "deleting":
                to_delete.append(row["id"])

    for row_id in to_delete:
        EXECUTOR.submit(_delete_task, row_id)


@app.template_filter("expired")
def _expired(value: str) -> bool:
    return bool(value) and value <= common.utc_now()


def agent_repos() -> list[dict]:
    """Repositories the agent is configured to build and deploy."""
    status, payload = agent_request("GET", "/repos", timeout=5)
    if status != 200 or not isinstance(payload, dict):
        return []
    repos = payload.get("repos")
    if not isinstance(repos, list):
        return []
    return [
        repo
        for repo in repos
        if isinstance(repo, dict) and repo.get("id") and repo.get("url")
    ]


def agent_clusters() -> dict[str, dict]:
    """Cluster metadata reported by the agent, keyed by name."""
    status, payload = agent_request("GET", "/clusters", timeout=10)
    if status != 200 or not isinstance(payload, dict):
        return {}
    return {
        cluster.get("name"): cluster
        for cluster in payload.get("clusters", [])
        if isinstance(cluster, dict) and cluster.get("name")
    }


def _source_payload(row) -> dict:
    source_type = row["source_type"] or ("image" if row["ovn_image"] else "")
    if source_type == "image" and row["ovn_image"]:
        return {"type": "image", "image": row["ovn_image"]}
    if source_type == "patch" and row["patch_name"]:
        return {
            "type": "patch",
            "patch_name": row["patch_name"],
            "patch_sha256": row["patch_sha256"] or "",
            "base_sha": row["base_sha"] or "",
        }
    if source_type == "git" and row["git_url"]:
        return {
            "type": "git",
            "url": row["git_url"],
            "ref": row["git_ref"] or "",
        }
    return {}


def _cluster_views(agent_meta: dict[str, dict]) -> list[dict]:
    views: list[dict] = []
    for row in rows():
        meta = agent_meta.get(row["name"], {})
        status = row["status"]
        if status == "creating":
            phase = meta.get("phase")
            if phase in ("creating", "building", "deploying", "running", "failed"):
                status = "error" if phase == "failed" else phase
        ovn = meta.get("ovn") or {}
        repo_sha = ovn.get("repo_sha") or ""
        views.append(
            {
                "id": row["id"],
                "name": row["name"],
                "workers": row["workers"],
                "status": status,
                "api_port": row["api_port"],
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
                "error": row["error"],
                "ovn_image": row["ovn_image"],
                "repo": row["repo"] or "",
                "source_type": row["source_type"] or "",
                "patch_sha": (row["patch_sha256"] or "")[:12],
                "git_commit": ((meta.get("source") or {}).get("commit") or "")[:8],
                "ovn_repo": repo_sha[:7],
                "ovn_warning": ovn.get("warning") or "",
            }
        )
    return views


@app.get("/")
def index():
    health_status, health = agent_health()
    health_ok = health_status == 200 and isinstance(health, dict) and health.get("ok")
    return render_template(
        "index.html",
        clusters=_cluster_views(agent_clusters()),
        repos=agent_repos(),
        total_created=clusters_created(),
        health=health if isinstance(health, dict) else {"error": _error_text(health)},
        health_ok=bool(health_ok),
        limits={
            "clusters": MAX_CLUSTERS,
            "workers": MAX_TOTAL_WORKERS,
            "ttl": MAX_TTL_HOURS,
        },
    )


@app.post("/clusters")
def create_cluster_form():
    try:
        name = common.validate_name(request.form.get("name", ""))
        workers = common.validate_workers(request.form.get("workers", "0"))
        ttl_hours = common.validate_ttl_hours(
            request.form.get("ttl_hours", "24"), MAX_TTL_HOURS
        )
        image = common.validate_image(request.form.get("image"))
        source_type = common.validate_source_type(
            request.form.get("source_type") or "image"
        )
        ovn_image = ""
        patch_name = ""
        patch_sha256 = ""
        base_sha = ""
        git_url = ""
        git_ref = ""
        repo = ""
        if source_type != "image":
            repo_ids = [str(item["id"]) for item in agent_repos()]
            if not repo_ids:
                raise ValueError("agent repository list is unavailable")
            repo = common.validate_repo(request.form.get("repo")) or repo_ids[0]
            if repo not in repo_ids:
                raise ValueError("selected repository is not configured")
        if source_type == "image":
            ovn_image = common.validate_ovn_image(request.form.get("ovn_image"))
        elif source_type == "git":
            ref_input = request.form.get("git_ref", "").strip()
            pr = common.parse_pr_url(ref_input)
            if pr:
                git_url, git_ref = pr
            else:
                git_url = common.validate_git_url(request.form.get("git_url"))
                git_ref = common.validate_git_ref(ref_input)
        elif source_type == "patch":
            base_sha = common.validate_base_sha(request.form.get("base_sha"))
            upload = request.files.get("patch")
            data = upload.read() if upload else b""
            patch_sha256 = common.validate_patch(data)
            uploads = DATA / "uploads"
            uploads.mkdir(parents=True, exist_ok=True)
            patch_name = f"{uuid4().hex}.patch"
            (uploads / patch_name).write_bytes(data)
        else:
            raise ValueError("git source is not available yet")
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("index"))

    with closing(db()) as conn, conn:
        duplicate = conn.execute(
            "SELECT 1 FROM clusters WHERE name = ?", (name,)
        ).fetchone()
        active = conn.execute(
            "SELECT COUNT(*) AS count, COALESCE(SUM(workers), 0) AS workers "
            "FROM clusters WHERE status IN ('creating', 'running', 'deleting')"
        ).fetchone()

    if duplicate:
        flash(f"Cluster {name} already exists in the portal", "error")
        return redirect(url_for("index"))
    if active["count"] >= MAX_CLUSTERS:
        flash(f"Cluster limit reached ({MAX_CLUSTERS})", "error")
        return redirect(url_for("index"))
    if active["workers"] + workers > MAX_TOTAL_WORKERS:
        flash(f"Worker limit reached ({MAX_TOTAL_WORKERS} total)", "error")
        return redirect(url_for("index"))

    status, payload = agent_request("GET", "/clusters", timeout=10)
    if status != 200:
        flash(f"Agent unavailable: {_error_text(payload)}", "error")
        return redirect(url_for("index"))
    agent_names = {
        cluster.get("name")
        for cluster in payload.get("clusters", [])
        if isinstance(cluster, dict)
    }
    if name in agent_names:
        flash(f"Cluster {name} already exists on the host", "error")
        return redirect(url_for("index"))

    with closing(db()) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO clusters "
            "(name, workers, image, ovn_image, source_type, patch_name, "
            "patch_sha256, base_sha, git_url, git_ref, repo, status, created_at, "
            "expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'creating', ?, ?)",
            (
                name,
                workers,
                image,
                ovn_image,
                source_type,
                patch_name,
                patch_sha256,
                base_sha,
                git_url,
                git_ref,
                repo,
                common.utc_now(),
                common.utc_after(ttl_hours),
            ),
        )
        row_id = cursor.lastrowid
    EXECUTOR.submit(_create_task, row_id)
    flash(f"Creating {name} with {workers} worker(s)", "ok")
    return redirect(url_for("index"))


@app.post("/clusters/<int:row_id>/delete")
def delete_cluster_form(row_id: int):
    row = row_by_id(row_id)
    if row is None:
        abort(404)
    if row["status"] == "deleting":
        flash(f"{row['name']} is already being deleted", "error")
        return redirect(url_for("index"))
    with closing(db()) as conn, conn:
        conn.execute(
            "UPDATE clusters SET status = 'deleting' WHERE id = ?", (row_id,)
        )
    EXECUTOR.submit(_delete_task, row_id)
    flash(f"Deleting {row['name']}", "ok")
    return redirect(url_for("index"))


@app.post("/clusters/<int:row_id>/rebuild")
def rebuild_cluster_form(row_id: int):
    row = row_by_id(row_id)
    if row is None:
        abort(404)
    if row["status"] != "running":
        flash(f"{row['name']} is not running", "error")
        return redirect(url_for("index"))
    if not _source_payload(row):
        flash(f"{row['name']} has no source to rebuild from", "error")
        return redirect(url_for("index"))
    with closing(db()) as conn, conn:
        conn.execute(
            "UPDATE clusters SET status = 'creating', error = NULL WHERE id = ?",
            (row_id,),
        )
    EXECUTOR.submit(_rebuild_task, row_id)
    flash(f"Rebuilding {row['name']}", "ok")
    return redirect(url_for("index"))


@app.get("/api/repos")
def api_repos():
    return jsonify(agent_repos())


@app.get("/clusters/<int:row_id>/kubeconfig")
def cluster_kubeconfig(row_id: int):
    row = row_by_id(row_id)
    if row is None:
        abort(404)
    status, payload = agent_request(
        "GET", f"/clusters/{row['name']}/kubeconfig", timeout=30
    )
    if status != 200 or not isinstance(payload, str):
        flash(f"Could not read kubeconfig: {_error_text(payload)}", "error")
        return redirect(url_for("index"))
    text = common.rewrite_kubeconfig(payload, PUBLIC_HOST)
    return Response(
        text,
        mimetype="application/x-yaml",
        headers={
            "Content-Disposition": f"attachment; filename={row['name']}-kubeconfig.yaml"
        },
    )


@app.get("/clusters/<int:row_id>/logs")
def cluster_logs(row_id: int):
    row = row_by_id(row_id)
    if row is None:
        abort(404)
    try:
        lines = max(10, min(int(request.args.get("lines", "500")), 2000))
    except ValueError:
        lines = 500
    status, payload = agent_request(
        "GET", f"/clusters/{row['name']}/logs?lines={lines}", timeout=15
    )
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
    if request.args.get("format") == "text":
        return Response(text, mimetype="text/plain; charset=utf-8")
    return render_template(
        "logs.html", cluster=row, logs=text, ok=status == 200
    )


@app.get("/clusters/<int:row_id>/terminal")
def cluster_terminal(row_id: int):
    row = row_by_id(row_id)
    if row is None:
        abort(404)
    return render_template("terminal.html", cluster=row)


@app.post("/clusters/<int:row_id>/terminal")
def cluster_terminal_command(row_id: int):
    row = row_by_id(row_id)
    if row is None:
        abort(404)
    payload = request.get_json(silent=True) or {}
    command = payload.get("command", "")
    if not isinstance(command, str) or not command.strip():
        return jsonify({"error": "command is required"}), 400
    status, result = agent_request(
        "POST",
        f"/clusters/{row['name']}/exec",
        payload={"command": command},
        timeout=60,
    )
    if status != 200 or not isinstance(result, dict):
        return jsonify({"error": _error_text(result)}), 502
    return jsonify(result)


@app.get("/api/clusters")
def api_clusters():
    return jsonify([dict(row) for row in rows()])


@app.get("/healthz")
def healthz():
    status, payload = agent_health()
    return jsonify({"portal": "ok", "agent": payload}), 200 if status == 200 else 503


@app.errorhandler(404)
def not_found(_):
    return render_template("error.html", message="Not found"), 404


@app.errorhandler(500)
def server_error(_):
    return render_template("error.html", message="Internal server error"), 500


init_db()
if os.environ.get("DISABLE_BACKGROUND") != "1":
    threading.Thread(target=_reconcile, daemon=True, name="reconcile").start()
    threading.Thread(target=_reaper, daemon=True, name="reaper").start()
