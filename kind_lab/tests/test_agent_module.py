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
        for name in ("_resolve_source", "_ensure_registry", "deploy_ovn"):
            self.assertTrue(callable(getattr(self.agent, name, None)), name)


if __name__ == "__main__":
    unittest.main()
