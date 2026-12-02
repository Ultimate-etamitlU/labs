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


if __name__ == "__main__":
    unittest.main()
