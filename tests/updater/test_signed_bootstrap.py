"""Publisher-to-updater Ed25519 release and signed bootstrap acceptance tests.

Runs the real manifest publisher and OpenSSL sign/verify. GitHub HTTP and
already-running Docker identity are mocked; no release or container is changed.
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts import save_it_updater as updater


SHA = "a" * 40
DIGESTS = {name: "sha256:" + letter * 64 for name, letter
           in (("app", "a"), ("nginx", "b"), ("extractor", "c"))}
REPO = "example-owner/save-it"


class SignedBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "database" / "migrations").mkdir(parents=True)
        (self.root / "database" / "migrations" / "0001.php").write_text(
            "<?php // migration baseline\n"
        )
        self.private_key = self.root / "signing.pem"
        self.public_key = self.root / "verify.pem"
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.state_file = self.state_dir / "state.json"
        self.journal_file = self.state_dir / "journal.json"
        self.raw_path = self.root / "save-it-release.json"
        self.signature_path = self.root / "save-it-release.sig"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519",
                        "-out", str(self.private_key)],
                       capture_output=True, check=True)
        subprocess.run(["openssl", "pkey", "-in", str(self.private_key),
                        "-pubout", "-out", str(self.public_key)],
                       capture_output=True, check=True)
        subprocess.run([
            sys.executable, "scripts/create_save_it_manifest.py",
            "--repository", REPO,
            "--revision", SHA,
            "--sequence", "17",
            "--app-digest", DIGESTS["app"],
            "--nginx-digest", DIGESTS["nginx"],
            "--extractor-digest", DIGESTS["extractor"],
            "--root", str(self.root),
            "--output", str(self.raw_path),
        ], capture_output=True, check=True)
        self.sign()
        self.cfg = {
            "repository": REPO,
            "project_dir": str(self.root),
            "state_dir": str(self.state_dir),
            "trusted_public_key": str(self.public_key),
        }

    def sign(self):
        subprocess.run([
            "openssl", "pkeyutl", "-sign", "-inkey", str(self.private_key),
            "-rawin", "-in", str(self.raw_path), "-out", str(self.signature_path),
        ], capture_output=True, check=True)

    def fake_download(self, url, token=None, limit=128 * 1024):
        if "/releases/latest" in url or "/releases/tags/" in url:
            return json.dumps({"tag_name": "save-it-" + SHA}).encode()
        if url.endswith("/save-it-release.json"):
            return self.raw_path.read_bytes()
        if url.endswith("/save-it-release.sig"):
            return self.signature_path.read_bytes()
        raise AssertionError("Unexpected endpoint: " + url)

    def fetch_signed(self):
        with patch.object(updater, "download", side_effect=self.fake_download):
            return updater.release(self.cfg, self.state_dir)

    def test_signed_publisher_manifest_and_bootstrap(self):
        result = self.fetch_signed()
        self.assertEqual(result["revision"], SHA)
        self.assertEqual(result["sequence"], 17)
        self.assertEqual(set(result["images"]), {"app", "nginx", "extractor"})
        (self.root / ".env.ghcr").write_bytes(updater.env_content(result))
        gate = MagicMock()
        gate.__enter__.return_value = gate
        with patch.object(updater, "inspect_config", return_value={"services": {}}) as inspect, \
             patch.object(updater, "running_images") as running, \
             patch.object(updater, "wait_health") as health, \
             patch.object(updater, "guard_directory", return_value=self.root), \
             patch.object(updater, "TrafficGate", return_value=gate), \
             patch.object(updater, "check_queue_runtime"), \
             patch.object(updater, "check_queue"), \
             patch.object(updater, "check_nginx_status"), \
             patch.object(updater, "verify_candidate_guard"), \
             patch.object(updater, "image_config_digests", return_value={
                 "app": DIGESTS["app"], "nginx": DIGESTS["nginx"],
                 "extractor": DIGESTS["extractor"]
             }):
            updater.bootstrap(self.cfg, result, self.state_file, self.journal_file)
            inspect.assert_called_once()
            running.assert_called_once()
            health.assert_called_once()
        state = updater.load_json(self.state_file)
        self.assertEqual(state["active"]["revision"], SHA)
        self.assertEqual(state["active"]["oci_config_digests"]["app"], DIGESTS["app"])
        self.assertEqual(state["cleanup_pending"], [])
        with self.assertRaises(updater.UpdateError):
            updater.bootstrap(self.cfg, result, self.state_file, self.journal_file)

    def test_tampered_manifest_rejected_by_real_ed25519(self):
        raw = json.loads(self.raw_path.read_text())
        raw["sequence"] += 1
        self.raw_path.write_text(json.dumps(raw))
        with self.assertRaises(updater.UpdateError):
            self.fetch_signed()
        self.assertFalse(self.state_file.exists())

    def test_wrong_public_key_rejected(self):
        other = self.root / "other-signing.pem"
        pub = self.root / "other-public.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519",
                        "-out", str(other)], capture_output=True, check=True)
        subprocess.run(["openssl", "pkey", "-in", str(other),
                        "-pubout", "-out", str(pub)], capture_output=True, check=True)
        self.cfg["trusted_public_key"] = str(pub)
        with self.assertRaises(updater.UpdateError):
            self.fetch_signed()

    def test_cross_fork_manifest_rejected_even_with_valid_signature(self):
        raw = json.loads(self.raw_path.read_text())
        raw["repository"] = "untrusted-owner/save-it"
        self.raw_path.write_text(json.dumps(raw, sort_keys=True))
        self.sign()
        with self.assertRaises(updater.UpdateError):
            self.fetch_signed()

    def test_manifest_tag_mismatch_rejected(self):
        raw = json.loads(self.raw_path.read_text())
        raw["revision"] = "b" * 40
        self.raw_path.write_text(json.dumps(raw, sort_keys=True))
        self.sign()
        with self.assertRaises(updater.UpdateError):
            self.fetch_signed()

    def test_unsigned_rejection(self):
        self.signature_path.write_bytes(b"not-an-ed25519-signature")
        with self.assertRaises(updater.UpdateError):
            self.fetch_signed()

    def test_auth_redirect_disallowed(self):
        import urllib.error
        from email.message import Message

        handler = updater.SafeGitHubRedirect(authenticated=True)
        req = updater.urllib.request.Request(
            "https://api.github.com/repos/example-owner/save-it/releases/latest",
            headers={"Authorization": "Bearer dummy"},
        )
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(req, None, 302, "Found", Message(),
                                     "https://attacker.example/token")
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(req, None, 302, "Found", Message(),
                                     "https://github.com/example-owner/save-it")

    def test_anonymous_redirect_downgrade_disallowed(self):
        from email.message import Message
        req = updater.urllib.request.Request(
            "https://github.com/example-owner/save-it/releases/download/save-it-" +
            SHA + "/save-it-release.json")
        handler = updater.SafeGitHubRedirect(authenticated=False)
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(req, None, 302, "Found", Message(),
                                     "http://release-assets.githubusercontent.com/bad")
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(req, None, 302, "Found", Message(),
                                     "https://evil.example.net/asset")


if __name__ == "__main__":
    unittest.main()

