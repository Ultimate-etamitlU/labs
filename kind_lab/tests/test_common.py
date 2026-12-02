import os
import unittest
from unittest.mock import patch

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


class OvnImageTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(common.validate_ovn_image(None), "")
        self.assertEqual(common.validate_ovn_image("  "), "")

    def test_valid_refs(self):
        for value in (
            "quay.io/rhn_support_example/ovn-kubernetes:fix-123",
            "ghcr.io/example/ovn-kubernetes@sha256:" + "a" * 64,
            "ovn-kubernetes:dev",
            "docker.io/library/ovn-kubernetes:latest",
        ):
            self.assertEqual(common.validate_ovn_image(value), value)

    def test_registry_allowlist(self):
        with self.assertRaises(ValueError):
            common.validate_ovn_image("example.com/team/ovn-kubernetes:tag")
        with self.assertRaises(ValueError):
            common.validate_ovn_image("10.0.0.1:5000/ovn-kubernetes:tag")

    def test_registry_override(self):
        with patch.dict(os.environ, {"OVN_IMAGE_REGISTRIES": "lab.example.com"}):
            self.assertEqual(
                common.validate_ovn_image("lab.example.com/ovn-kubernetes:dev"),
                "lab.example.com/ovn-kubernetes:dev",
            )
            with self.assertRaises(ValueError):
                common.validate_ovn_image("quay.io/example/ovn-kubernetes:dev")

    def test_invalid_refs(self):
        for value in ("/ovn:tag", "Quay.io/x:tag", "quay.io/x:bad tag", "-bad:tag"):
            with self.assertRaises(ValueError):
                common.validate_ovn_image(value)


class SourceTests(unittest.TestCase):
    def test_source_type(self):
        self.assertEqual(common.validate_source_type("image"), "image")
        self.assertEqual(common.validate_source_type("PATCH"), "patch")
        self.assertEqual(common.validate_source_type(None), "image")
        with self.assertRaises(ValueError):
            common.validate_source_type("tarball")

    def test_git_url(self):
        for value in (
            "https://github.com/example/ovn-kubernetes",
            "https://github.com/example/ovn-kubernetes.git",
            "https://gitlab.com/example/ovn-kubernetes",
        ):
            self.assertTrue(common.validate_git_url(value).startswith("https://"))
        for value in (
            "http://github.com/example/ovn-kubernetes",
            "https://example.com/example/ovn-kubernetes",
            "git@github.com:example/ovn-kubernetes.git",
        ):
            with self.assertRaises(ValueError):
                common.validate_git_url(value)

    def test_git_ref(self):
        self.assertEqual(common.validate_git_ref("fix/thing"), "fix/thing")
        for value in ("", "a..b", "bad ref", "-bad"):
            with self.assertRaises(ValueError):
                common.validate_git_ref(value)

    def test_pr_url(self):
        self.assertEqual(
            common.parse_pr_url("https://github.com/example/ovn-kubernetes/pull/123"),
            ("https://github.com/example/ovn-kubernetes", "pull/123/head"),
        )
        self.assertEqual(
            common.parse_pr_url(
                "https://gitlab.com/example/ovn-kubernetes/merge_requests/7"
            ),
            ("https://gitlab.com/example/ovn-kubernetes", "merge-requests/7/head"),
        )
        self.assertIsNone(common.parse_pr_url("fix/branch"))
        self.assertIsNone(common.parse_pr_url("https://example.com/x/pull/1"))

    def test_pr_ref(self):
        self.assertEqual(common.validate_git_ref("pull/12/head"), "pull/12/head")
        self.assertEqual(
            common.validate_git_ref("merge-requests/3/head"), "merge-requests/3/head"
        )

    def test_repo(self):
        self.assertEqual(common.validate_repo("ovn-kubernetes"), "ovn-kubernetes")
        self.assertEqual(common.validate_repo(""), "")
        for value in ("x", "Bad", "-repo", "a" * 41, "../etc"):
            with self.assertRaises(ValueError):
                common.validate_repo(value)

    def test_base_sha(self):
        self.assertEqual(common.validate_base_sha(""), "")
        self.assertEqual(common.validate_base_sha("ABC1234"), "abc1234")
        with self.assertRaises(ValueError):
            common.validate_base_sha("xyz")

    def test_patch(self):
        patch = b"diff --git a/x b/x\n--- a/x\n+++ b/x\n"
        self.assertEqual(len(common.validate_patch(patch)), 64)
        with self.assertRaises(ValueError):
            common.validate_patch(b"")
        with self.assertRaises(ValueError):
            common.validate_patch(b"not a patch")
        with self.assertRaises(ValueError):
            common.validate_patch(patch, max_bytes=4)

    def test_patch_name(self):
        self.assertEqual(
            common.validate_patch_name("a" * 32 + ".patch"), "a" * 32 + ".patch"
        )
        for value in ("../x.patch", "a.patch", "A" * 32 + ".patch"):
            with self.assertRaises(ValueError):
                common.validate_patch_name(value)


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
