import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path


class AgentModuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        os.environ["KIND_LAB_ROOT"] = cls.temp_dir.name
        agent_dir = Path(__file__).resolve().parent.parent / "agent"
        sys.path.insert(0, str(agent_dir))
        try:
            cls.agent = importlib.import_module("agent")
        finally:
            sys.path.remove(str(agent_dir))

    @classmethod
    def tearDownClass(cls):
        cls.temp_dir.cleanup()

    def test_required_constants_defined(self):
        for name in ("BUILD_ROOT", "CACHE_ROOT", "REGISTRY_HOST_REF", "OVN_REPO_DIR"):
            self.assertTrue(hasattr(self.agent, name), name)

    def test_source_helpers_defined(self):
        for name in (
            "_resolve_source",
            "_ensure_registry",
            "deploy_ovn",
            "_deploy_manifests",
            "_ensure_repo",
            "rebuild_cluster",
            "_prepare_node_image",
        ):
            self.assertTrue(callable(getattr(self.agent, name, None)), name)

    def test_repos_config(self):
        repos = self.agent.list_repos()
        ids = {repo["id"] for repo in repos}
        for expected in (
            "ovn-kubernetes",
            "openshift-ovn-kubernetes",
            "whereabouts",
            "multus-cni",
            "ovs-cni",
        ):
            self.assertIn(expected, ids)
        for repo in repos:
            self.assertTrue(repo["url"].startswith("https://github.com/"))
            self.assertIn(repo["deploy"], {"kind-sh", "manifests"})

    def test_build_context_has_git_metadata(self):
        import subprocess

        repo = Path(self.temp_dir.name) / "ctx-repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        (repo / "file.txt").write_text("hello\n", encoding="utf-8")
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "-C", str(repo), *identity, "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), *identity, "commit", "-qm", "init"], check=True
        )
        worktree = Path(self.temp_dir.name) / "ctx-worktree"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "--detach",
             str(worktree), "HEAD"],
            check=True,
        )

        context = self.agent._build_context(worktree, "ctx-demo")
        result = subprocess.run(
            ["git", "-C", str(context), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip())

    def test_deploy_manifests_renders_image_and_waits(self):
        from unittest.mock import patch

        root = Path(self.temp_dir.name)
        cluster_dir = root / "clusters" / "manifests-demo"
        cluster_dir.mkdir(parents=True)
        (cluster_dir / "kubeconfig.yaml").write_text("apiVersion: v1\n", encoding="utf-8")
        worktree = root / "src"
        worktree.mkdir()
        (worktree / "plugin.yml").write_text(
            "spec:\n  image: ghcr.io/example/plugin:stable\n", encoding="utf-8"
        )
        repo_spec = {
            "manifests": ["plugin.yml"],
            "image_prefixes": ["ghcr.io/example/plugin"],
            "wait_pods": ["kube-system:name=plugin"],
        }
        image = "127.0.0.1:5000/plugin:branch-abc123456789"
        calls = {"get": 0}

        def fake_capture(args, timeout=60):
            if "get" in args:
                calls["get"] += 1
                return (0, "" if calls["get"] == 1 else "plugin-pod\n", "")
            return 0, "", ""

        with patch.object(self.agent, "_run_capture", side_effect=fake_capture):
            with patch.object(self.agent, "_run_logged", return_value=0):
                with patch.object(self.agent.time, "sleep", return_value=None):
                    result = self.agent._deploy_manifests(
                        "manifests-demo", repo_spec, worktree, image, cluster_dir
                    )

        rendered = (cluster_dir / "rendered" / "plugin.yml").read_text(encoding="utf-8")
        self.assertIn(image, rendered)
        self.assertNotIn("ghcr.io/example/plugin", rendered)
        self.assertEqual(calls["get"], 2)
        self.assertEqual(result["image"], image)

    def test_repo_validation(self):
        with self.assertRaises(ValueError):
            self.agent._validate_repo({"id": "Bad", "url": "https://github.com/a/b"})
        with self.assertRaises(ValueError):
            self.agent._validate_repo({"id": "ok-repo", "url": "http://github.com/a/b"})
        entry = self.agent._validate_repo(
            {
                "id": "ok-repo",
                "url": "https://github.com/a/b",
                "deploy": "manifests",
                "manifests": ["deploy/x.yml"],
                "build_cmd": "true",
            }
        )
        self.assertEqual(entry["deploy"], "manifests")

    def test_repo_node_image_validation(self):
        entry = self.agent._validate_repo(
            {
                "id": "node-repo",
                "url": "https://github.com/a/b",
                "deploy": "manifests",
                "build_cmd": "true",
                "manifests": ["m.yaml"],
                "node_image_cmd": "make node",
                "node_image_name": "kind-lab-node-node-repo",
                "post_create": ["/bin/true"],
                "prerequisites": ["https://example.com/p.yaml"],
            }
        )
        self.assertEqual(entry["node_image_name"], "kind-lab-node-node-repo")
        self.assertEqual(entry["post_create"], ["/bin/true"])
        with self.assertRaises(ValueError):
            self.agent._validate_repo(
                {
                    "id": "node-repo",
                    "url": "https://github.com/a/b",
                    "deploy": "manifests",
                    "build_cmd": "true",
                    "manifests": ["m.yaml"],
                    "node_image_cmd": "make node",
                    "prerequisites": ["http://example.com/p.yaml"],
                }
            )


if __name__ == "__main__":
    unittest.main()
