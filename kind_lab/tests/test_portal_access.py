import io
import os
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch


class PortalAccessTests(unittest.TestCase):
    REPOS = [
        {
            "id": "ovn-kubernetes",
            "label": "ovn-kubernetes (upstream)",
            "url": "https://github.com/ovn-kubernetes/ovn-kubernetes",
            "default_ref": "master",
            "deploy": "kind-sh",
        },
        {
            "id": "whereabouts",
            "label": "whereabouts",
            "url": "https://github.com/k8snetworkplumbingwg/whereabouts",
            "default_ref": "master",
            "deploy": "manifests",
        },
    ]

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        os.environ["PORTAL_DATA"] = cls.temp_dir.name
        os.environ["SECRET_KEY"] = "test-secret"
        os.environ["DISABLE_BACKGROUND"] = "1"

        import portal.app as app_module

        cls.app_module = app_module
        app_module.init_db()

    @classmethod
    def tearDownClass(cls):
        cls.temp_dir.cleanup()

    def setUp(self):
        self.client = self.app_module.app.test_client()

    def test_dashboard_is_open(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Clusters", response.data)
        self.assertIn(b"Total created on this portal", response.data)
        self.assertIn(b"status-dot", response.data)
        self.assertIn(b"New cluster", response.data)
        self.assertIn(b"Terminal", response.data)
        self.assertNotIn(b"View only", response.data)

    def test_create_without_login(self):
        def fake_agent(method, path, payload=None, timeout=30):
            if path == "/clusters":
                return 200, {"clusters": []}
            return 0, {}

        with patch.object(self.app_module, "agent_request", side_effect=fake_agent):
            with patch.object(self.app_module.EXECUTOR, "submit", return_value=None):
                response = self.client.post(
                    "/clusters",
                    data={
                        "name": "public-create",
                        "workers": "1",
                        "ttl_hours": "24",
                        "image": "kindest/node:v1.34.0",
                    },
                )

        self.assertEqual(response.status_code, 302)
        with closing(self.app_module.db()) as conn:
            row = conn.execute(
                "SELECT status FROM clusters WHERE name = 'public-create'"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "creating")

    def test_create_patch_without_login(self):
        def fake_agent(method, path, payload=None, timeout=30):
            if path == "/clusters":
                return 200, {"clusters": []}
            if path == "/repos":
                return 200, {"repos": self.REPOS}
            return 0, {}

        patch_data = b"diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
        data = {
            "name": "patch-create",
            "workers": "0",
            "ttl_hours": "24",
            "image": "kindest/node:v1.34.0",
            "source_type": "patch",
            "base_sha": "",
            "patch": (io.BytesIO(patch_data), "fix.patch"),
        }
        with patch.object(self.app_module, "agent_request", side_effect=fake_agent):
            with patch.object(self.app_module.EXECUTOR, "submit", return_value=None):
                response = self.client.post(
                    "/clusters", data=data, content_type="multipart/form-data"
                )

        self.assertEqual(response.status_code, 302)
        with closing(self.app_module.db()) as conn:
            row = conn.execute(
                "SELECT source_type, patch_name, patch_sha256, base_sha, ovn_image, "
                "repo FROM clusters WHERE name = 'patch-create'"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["source_type"], "patch")
        self.assertEqual(row["repo"], "ovn-kubernetes")
        self.assertRegex(row["patch_name"], r"^[a-f0-9]{32}\.patch$")
        self.assertEqual(len(row["patch_sha256"]), 64)
        self.assertEqual(row["base_sha"], "")
        self.assertEqual(row["ovn_image"], "")
        self.assertTrue((self.app_module.DATA / "uploads" / row["patch_name"]).is_file())

    def test_create_git_pr_without_login(self):
        def fake_agent(method, path, payload=None, timeout=30):
            if path == "/clusters":
                return 200, {"clusters": []}
            if path == "/repos":
                return 200, {"repos": self.REPOS}
            return 0, {}

        data = {
            "name": "git-create",
            "workers": "0",
            "ttl_hours": "24",
            "image": "kindest/node:v1.34.0",
            "source_type": "git",
            "git_url": "",
            "git_ref": "https://github.com/example/ovn-kubernetes/pull/321",
        }
        with patch.object(self.app_module, "agent_request", side_effect=fake_agent):
            with patch.object(self.app_module.EXECUTOR, "submit", return_value=None):
                response = self.client.post(
                    "/clusters", data=data, content_type="multipart/form-data"
                )

        self.assertEqual(response.status_code, 302)
        with closing(self.app_module.db()) as conn:
            row = conn.execute(
                "SELECT source_type, git_url, git_ref FROM clusters "
                "WHERE name = 'git-create'"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["source_type"], "git")
        self.assertEqual(row["git_url"], "https://github.com/example/ovn-kubernetes")
        self.assertEqual(row["git_ref"], "pull/321/head")

    def test_create_plugin_repo_without_login(self):
        def fake_agent(method, path, payload=None, timeout=30):
            if path == "/clusters":
                return 200, {"clusters": []}
            if path == "/repos":
                return 200, {"repos": self.REPOS}
            return 0, {}

        data = {
            "name": "plugin-create",
            "workers": "0",
            "ttl_hours": "24",
            "image": "kindest/node:v1.34.0",
            "source_type": "git",
            "repo": "whereabouts",
            "git_url": "https://github.com/k8snetworkplumbingwg/whereabouts",
            "git_ref": "master",
        }
        with patch.object(self.app_module, "agent_request", side_effect=fake_agent):
            with patch.object(self.app_module.EXECUTOR, "submit", return_value=None):
                response = self.client.post(
                    "/clusters", data=data, content_type="multipart/form-data"
                )

        self.assertEqual(response.status_code, 302)
        with closing(self.app_module.db()) as conn:
            row = conn.execute(
                "SELECT repo, source_type FROM clusters WHERE name = 'plugin-create'"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["repo"], "whereabouts")
        with closing(self.app_module.db()) as conn, conn:
            conn.execute("DELETE FROM clusters WHERE name = 'plugin-create'")

    def test_create_rejects_unknown_repo(self):
        def fake_agent(method, path, payload=None, timeout=30):
            if path == "/clusters":
                return 200, {"clusters": []}
            if path == "/repos":
                return 200, {"repos": self.REPOS}
            return 0, {}

        data = {
            "name": "bad-repo-create",
            "workers": "0",
            "ttl_hours": "24",
            "image": "kindest/node:v1.34.0",
            "source_type": "git",
            "repo": "not-configured",
            "git_url": "https://github.com/example/ovn-kubernetes",
            "git_ref": "master",
        }
        with patch.object(self.app_module, "agent_request", side_effect=fake_agent):
            response = self.client.post(
                "/clusters", data=data, content_type="multipart/form-data"
            )

        self.assertEqual(response.status_code, 302)
        with closing(self.app_module.db()) as conn:
            row = conn.execute(
                "SELECT 1 FROM clusters WHERE name = 'bad-repo-create'"
            ).fetchone()
        self.assertIsNone(row)

    def test_dashboard_shows_ovn_image(self):
        with closing(self.app_module.db()) as conn, conn:
            conn.execute(
                "INSERT INTO clusters "
                "(name, workers, image, ovn_image, status, created_at, expires_at) "
                "VALUES ('ovn-image-test', 1, 'kindest/node:v1.34.0', "
                "'quay.io/example/ovn-kubernetes:test', 'running', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )

        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"quay.io/example/ovn-kubernetes:test", response.data)

    def test_dashboard_shows_deploy_phase_and_provenance(self):
        with closing(self.app_module.db()) as conn, conn:
            conn.execute(
                "INSERT INTO clusters "
                "(name, workers, image, ovn_image, status, created_at, expires_at) "
                "VALUES ('phase-test', 1, 'kindest/node:v1.34.0', "
                "'quay.io/example/ovn-kubernetes:test', 'creating', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )

        def fake_agent(method, path, payload=None, timeout=30):
            if path == "/healthz":
                return 200, {"ok": True}
            if path == "/clusters":
                return 200, {
                    "clusters": [
                        {
                            "name": "phase-test",
                            "phase": "deploying",
                            "ovn": {
                                "repo_sha": "abcdef1234567890",
                                "warning": "pods ready after nonzero exit",
                            },
                        }
                    ]
                }
            return 0, {}

        with patch.object(self.app_module, "agent_request", side_effect=fake_agent):
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"deploying", response.data)
        self.assertIn(b"abcdef1", response.data)
        self.assertIn(b"pods ready after nonzero exit", response.data)

    def test_rebuild_running_cluster(self):
        with closing(self.app_module.db()) as conn, conn:
            conn.execute(
                "INSERT INTO clusters "
                "(name, workers, image, status, source_type, git_url, git_ref, repo, "
                "created_at, expires_at) "
                "VALUES ('rebuild-test', 1, 'kindest/node:v1.34.0', 'running', "
                "'git', 'https://github.com/example/ovn-kubernetes', 'master', "
                "'ovn-kubernetes', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )
            row_id = conn.execute(
                "SELECT id FROM clusters WHERE name = 'rebuild-test'"
            ).fetchone()["id"]

        submitted = {}

        def fake_submit(fn, row_id_arg):
            submitted["fn"] = fn.__name__
            submitted["row_id"] = row_id_arg

        with patch.object(self.app_module.EXECUTOR, "submit", side_effect=fake_submit):
            response = self.client.post(f"/clusters/{row_id}/rebuild")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(submitted["fn"], "_rebuild_task")
        with closing(self.app_module.db()) as conn:
            row = conn.execute(
                "SELECT status FROM clusters WHERE id = ?", (row_id,)
            ).fetchone()
        self.assertEqual(row["status"], "creating")
        with closing(self.app_module.db()) as conn, conn:
            conn.execute("DELETE FROM clusters WHERE id = ?", (row_id,))

    def test_rebuild_rejects_cluster_without_source(self):
        with closing(self.app_module.db()) as conn, conn:
            conn.execute(
                "INSERT INTO clusters "
                "(name, workers, image, status, created_at, expires_at) "
                "VALUES ('rebuild-nosource', 1, 'kindest/node:v1.34.0', 'running', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )
            row_id = conn.execute(
                "SELECT id FROM clusters WHERE name = 'rebuild-nosource'"
            ).fetchone()["id"]

        response = self.client.post(f"/clusters/{row_id}/rebuild")
        self.assertEqual(response.status_code, 302)
        with closing(self.app_module.db()) as conn, conn:
            conn.execute("DELETE FROM clusters WHERE id = ?", (row_id,))

    def test_logs_text_format(self):
        with closing(self.app_module.db()) as conn, conn:
            conn.execute(
                "INSERT INTO clusters "
                "(name, workers, image, status, created_at, expires_at) "
                "VALUES ('logs-text-test', 1, 'kindest/node:v1.34.0', 'running', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )
            row_id = conn.execute(
                "SELECT id FROM clusters WHERE name = 'logs-text-test'"
            ).fetchone()["id"]

        with patch.object(
            self.app_module, "agent_request", return_value=(200, "line one\n")
        ):
            response = self.client.get(f"/clusters/{row_id}/logs?format=text&lines=20")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.mimetype.startswith("text/plain"))
        self.assertIn(b"line one", response.data)
        with closing(self.app_module.db()) as conn, conn:
            conn.execute("DELETE FROM clusters WHERE id = ?", (row_id,))

    def test_terminal_page_loads_without_login(self):
        with closing(self.app_module.db()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO clusters "
                "(name, workers, image, status, created_at, expires_at) "
                "VALUES ('terminal-test', 1, 'kindest/node:v1.34.0', 'running', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )
            row_id = cursor.lastrowid

        response = self.client.get(f"/clusters/{row_id}/terminal")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"terminal-test", response.data)
        self.assertIn(b"KUBECONFIG is set automatically", response.data)

    def test_terminal_command_returns_agent_output(self):
        with closing(self.app_module.db()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO clusters "
                "(name, workers, image, status, created_at, expires_at) "
                "VALUES ('terminal-command-test', 1, 'kindest/node:v1.34.0', 'running', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )
            row_id = cursor.lastrowid

        with patch.object(
            self.app_module,
            "agent_request",
            return_value=(200, {"output": "NODES", "returncode": 0}),
        ):
            response = self.client.post(
                f"/clusters/{row_id}/terminal",
                json={"command": "kubectl get nodes"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"output": "NODES", "returncode": 0})

    def test_successful_create_task_increments_lifetime_counter(self):
        before = self.app_module.clusters_created()
        with closing(self.app_module.db()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO clusters "
                "(name, workers, image, status, created_at, expires_at) "
                "VALUES ('counter-test', 1, 'kindest/node:v1.34.0', 'creating', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )
            row_id = cursor.lastrowid

        with patch.object(
            self.app_module,
            "agent_request",
            return_value=(201, {"api_port": 31000}),
        ):
            self.app_module._create_task(row_id)

        with closing(self.app_module.db()) as conn:
            row = conn.execute(
                "SELECT status, api_port FROM clusters WHERE id = ?", (row_id,)
            ).fetchone()
        self.assertEqual(self.app_module.clusters_created(), before + 1)
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["api_port"], 31000)

    def test_api_is_open(self):
        response = self.client.get("/api/clusters")
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.get_json(), list)


if __name__ == "__main__":
    unittest.main()
