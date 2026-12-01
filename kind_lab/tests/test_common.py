import unittest

import common


class ValidationTests(unittest.TestCase):
    def test_valid_names(self):
        self.assertEqual(common.validate_name("Demo-1"), "demo-1")
        self.assertEqual(common.validate_name("abc"), "abc")

    def test_invalid_names(self):
        for value in ("ab", "a" * 31, "-demo", "demo-", "De mo", "demo_x"):
            with self.assertRaises(ValueError):
                common.validate_name(value)

    def test_workers(self):
        self.assertEqual(common.validate_workers("0"), 0)
        self.assertEqual(common.validate_workers(5), 5)
        for value in (-1, 6, "x"):
            with self.assertRaises(ValueError):
                common.validate_workers(value)

    def test_ttl(self):
        self.assertEqual(common.validate_ttl_hours("24", 168), 24)
        for value in (0, 169, "x"):
            with self.assertRaises(ValueError):
                common.validate_ttl_hours(value, 168)


class KubeconfigTests(unittest.TestCase):
    SOURCE = """apiVersion: v1
clusters:
- cluster:
    certificate-authority-data: YWJj
    server: https://127.0.0.1:31001
  name: kind-lab-demo
contexts:
- context:
    cluster: kind-lab-demo
    user: kind-lab-demo
  name: kind-lab-demo
current-context: kind-lab-demo
"""

    def test_rewrite(self):
        result = common.rewrite_kubeconfig(self.SOURCE, "lab.example.com")
        self.assertIn("server: https://lab.example.com:31001", result)
        self.assertIn("tls-server-name: localhost", result)
        self.assertNotIn("https://127.0.0.1", result)

    def test_no_public_host(self):
        self.assertEqual(common.rewrite_kubeconfig(self.SOURCE, ""), self.SOURCE)


if __name__ == "__main__":
    unittest.main()
