import os
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch


class PortalAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        os.environ["PORTAL_DATA"] = cls.temp_dir.name
        os.environ["PORTAL_TOKEN"] = "test-portal-token"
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

    def test_dashboard_is_public_and_read_only(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Clusters", response.data)
        self.assertIn(b"Total created on this portal", response.data)
        self.assertIn(b"status-dot", response.data)
        self.assertNotIn(b"New cluster", response.data)
        self.assertNotIn(b"Kubeconfig", response.data)
        self.assertNotIn(b"Terminal", response.data)
        self.assertNotIn(b"Delete", response.data)

    def test_management_actions_require_login(self):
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
        self.assertIn("/login", response.headers["Location"])

    def test_authenticated_dashboard_shows_management_controls(self):
        with closing(self.app_module.db()) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO clusters "
                "(name, workers, image, status, created_at, expires_at) "
                "VALUES ('dashboard-test', 1, 'kindest/node:v1.34.0', 'running', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )

        with self.client.session_transaction() as flask_session:
            flask_session["auth"] = True

        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"New cluster", response.data)
        self.assertIn(b"Terminal", response.data)
        self.assertNotIn(b"View only", response.data)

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

    def test_terminal_requires_login(self):
        response = self.client.get("/clusters/1/terminal")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_terminal_page_loads_for_authenticated_user(self):
        with closing(self.app_module.db()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO clusters "
                "(name, workers, image, status, created_at, expires_at) "
                "VALUES ('terminal-test', 1, 'kindest/node:v1.34.0', 'running', ?, ?)",
                (self.app_module.common.utc_now(), self.app_module.common.utc_after(1)),
            )
            row_id = cursor.lastrowid

        with self.client.session_transaction() as flask_session:
            flask_session["auth"] = True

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

        with self.client.session_transaction() as flask_session:
            flask_session["auth"] = True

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

    def test_api_requires_token(self):
        self.assertEqual(self.client.get("/api/clusters").status_code, 401)

        response = self.client.get(
            "/api/clusters",
            headers={"Authorization": "Bearer test-portal-token"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [])


if __name__ == "__main__":
    unittest.main()
