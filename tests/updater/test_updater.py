"""Safety and compatibility tests for the standalone Save It updater."""
import hashlib
import fcntl
import json
import os
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import create_save_it_manifest as publisher
from scripts import save_it_updater as updater


REPO = "example-owner/save-it"
DIGEST = "sha256:" + "a" * 64


def manifest(revision="a" * 40, sequence=2, database_contract="b" * 64):
    return {
        "format": 1,
        "repository": REPO,
        "revision": revision,
        "sequence": sequence,
        "database_contract": database_contract,
        "images": {
            name: f"ghcr.io/example-owner/save-it-{name}@{DIGEST}"
            for name in ("app", "nginx", "extractor")
        },
    }


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {"repository": REPO}

    def test_fork_manifest_is_accepted(self):
        raw = json.dumps(manifest()).encode()
        self.assertEqual(updater.validate_manifest(raw, self.cfg)["revision"], "a" * 40)

    def test_wrong_fork_or_mutable_image_is_rejected(self):
        m = manifest()
        m["repository"] = "mkaand/save-it"
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(json.dumps(m).encode(), self.cfg)
        m = manifest()
        m["images"]["app"] = "ghcr.io/example-owner/save-it-app:latest"
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(json.dumps(m).encode(), self.cfg)

    def test_wrong_owner_or_unknown_image_is_rejected(self):
        m = manifest()
        m["images"]["app"] = "ghcr.io/stranger/save-it-app@" + DIGEST
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(json.dumps(m).encode(), self.cfg)
        m = manifest()
        m["images"]["redis"] = "redis:latest"
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(json.dumps(m).encode(), self.cfg)

    def test_no_downgrade_or_schema_migration(self):
        old, newer = manifest(sequence=4), manifest(sequence=3)
        with self.assertRaises(updater.UpdateError):
            updater.compatible(old, newer)
        newer["sequence"] = 5
        newer["database_contract"] = "c" * 64
        with self.assertRaises(updater.UpdateError):
            updater.compatible(old, newer)

    def test_env_contains_fork_owner_and_digest(self):
        result = updater.env_content(manifest()).decode()
        self.assertIn("SAVE_IT_REGISTRY_OWNER=example-owner", result)
        self.assertEqual(result.count("sha256:"), 3)

    def test_builder_is_fork_scoped_and_contract_is_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "database" / "migrations").mkdir(parents=True)
            (root / "database" / "migrations" / "a.php").write_text("create_table")
            image_digests = {name: DIGEST for name in ("app", "nginx", "extractor")}
            result = publisher.build(REPO, "a" * 40, 5, image_digests, root)
            self.assertEqual(result["repository"], REPO)
            self.assertTrue(result["images"]["app"].startswith("ghcr.io/example-owner/"))
            self.assertEqual(result["database_contract"], publisher.database_contract(root))
            before = result["database_contract"]
            (root / "database" / "migrations" / "a.php").write_text("drop_table")
            self.assertNotEqual(before, publisher.database_contract(root))

    def test_ed25519_signature_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as temp:
            private, public = Path(temp, "key.pem"), Path(temp, "pub.pem")
            try:
                subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519",
                                "-out", str(private)], check=True, capture_output=True)
                subprocess.run(["openssl", "pkey", "-in", str(private),
                                "-pubout", "-out", str(public)], check=True, capture_output=True)
            except FileNotFoundError:
                self.skipTest("OpenSSL unavailable")
            raw = json.dumps(manifest()).encode()
            body, signature = Path(temp, "body"), Path(temp, "signature")
            body.write_bytes(raw)
            subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", str(private),
                            "-rawin", "-in", str(body), "-out", str(signature)],
                           check=True, capture_output=True)
            updater.verify_signature(raw, signature.read_bytes(), str(public), Path(temp))
            with self.assertRaises(updater.UpdateError):
                updater.verify_signature(raw + b"x", signature.read_bytes(), str(public), Path(temp))


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.cfg = {"repository": REPO, "state_dir": str(self.dir),
                    "project_dir": str(self.dir)}
        self.state_file = self.dir / "state.json"
        self.journal = self.dir / "journal.json"
        self.old = manifest("a" * 40, 2)
        self.candidate = manifest("c" * 40, 3)
        for name in self.candidate["images"]:
            self.candidate["images"][name] = self.candidate["images"][name].replace("a" * 64, "c" * 64)
        self.state = {"format": 1, "active": self.old,
                      "cleanup_pending": [], "rejected": {}}

    def test_journal_blocks_cleanup(self):
        updater.write_json(self.journal, {"old": self.old, "candidate": self.candidate})
        self.state["cleanup_pending"] = [self.candidate["images"]["app"]]
        with patch.object(updater, "removal_safe") as remove, patch.object(updater, "run"):
            updater.cleanup(self.cfg, self.state, self.state_file, self.journal)
            remove.assert_not_called()

    def test_success_commit_only_cleans_after_journal_closes(self):
        updater.write_json(self.journal, {"old": self.old, "candidate": self.candidate})
        with patch.object(updater, "cleanup") as clean:
            updater.commit_active(self.cfg, self.state, self.old, self.candidate,
                                  self.state_file, self.journal)
            self.assertFalse(self.journal.exists())
            self.assertEqual(updater.load_json(self.state_file)["active"], self.candidate)
            self.assertIn(self.old["images"]["app"], self.state["cleanup_pending"])
            clean.assert_called_once()

    def test_interrupted_transaction_reverts_to_old(self):
        updater.write_json(self.journal, {"old": self.old, "candidate": self.candidate})
        updater.write_json(self.state_file, self.state)
        with patch.object(updater, "cutover"), patch.object(updater, "cleanup"), \
             patch.object(updater, "running_images"):
            updater.recover(self.cfg, self.state, self.state_file, self.journal)
            self.assertFalse(self.journal.exists())
            self.assertEqual(updater.load_json(self.state_file)["active"], self.old)
            self.assertIn(self.candidate["revision"],
                          updater.load_json(self.state_file)["rejected"])

    def test_interrupted_pull_closes_journal_without_touching_runtime(self):
        updater.write_json(self.journal, {
            "old": self.old, "candidate": self.candidate, "phase": "pulling"
        })
        updater.write_json(self.state_file, self.state)
        with patch.object(updater, "running_images"), \
             patch.object(updater, "wait_health"), \
             patch.object(updater, "cutover") as cutover, \
             patch.object(updater, "cleanup"):
            updater.recover(self.cfg, self.state, self.state_file, self.journal)
            cutover.assert_not_called()
            self.assertFalse(self.journal.exists())
            persisted = updater.load_json(self.state_file)
            self.assertEqual(persisted["active"], self.old)
            self.assertIn(self.candidate["images"]["app"], persisted["cleanup_pending"])

    def test_failed_recovery_retains_journal(self):
        updater.write_json(self.journal, {"old": self.old, "candidate": self.candidate})
        with patch.object(updater, "cutover", side_effect=updater.UpdateError("failure")):
            with self.assertRaises(updater.UpdateError):
                updater.recover(self.cfg, self.state, self.state_file, self.journal)
        self.assertTrue(self.journal.exists())

    def test_cleanup_failure_does_not_delete_reference(self):
        self.state["cleanup_pending"] = [self.old["images"]["app"]]
        with patch.object(updater, "guard_directory", return_value=self.dir), \
             patch.object(updater, "removal_safe", return_value=False), \
             patch.object(updater, "run") as run:
            updater.cleanup(self.cfg, self.state, self.state_file, self.journal)
            run.assert_not_called()
            self.assertEqual(updater.load_json(self.state_file)["cleanup_pending"],
                             self.state["cleanup_pending"])

    def test_active_traffic_guard_blocks_image_cleanup(self):
        (self.dir / "active").write_text("update")
        self.state["cleanup_pending"] = [self.old["images"]["app"]]
        with patch.object(updater, "guard_directory", return_value=self.dir), \
             patch.object(updater, "removal_safe") as remove:
            updater.cleanup(self.cfg, self.state, self.state_file, self.journal)
            remove.assert_not_called()

    def test_unhealthy_candidate_after_interrupted_commit_rolls_back(self):
        self.state["active"] = self.candidate
        self.state["cleanup_pending"] = [self.old["images"]["app"]]
        updater.write_json(self.journal, {
            "old": self.old, "candidate": self.candidate, "phase": "cutover"
        })
        updater.write_json(self.state_file, self.state)
        with patch.object(updater, "running_images",
                          side_effect=updater.UpdateError("bad candidate")), \
             patch.object(updater, "cutover"), \
             patch.object(updater, "cleanup"):
            updater.recover(self.cfg, self.state, self.state_file, self.journal)
        self.assertFalse(self.journal.exists())
        after = updater.load_json(self.state_file)
        self.assertEqual(after["active"], self.old)
        self.assertNotIn(self.old["images"]["app"], after["cleanup_pending"])
        self.assertIn(self.candidate["revision"], after["rejected"])

    def test_no_update_does_not_deploy(self):
        with patch.object(updater, "release", return_value=self.old), \
             patch.object(updater, "cutover") as cutover, \
             patch.object(updater, "guard_directory", return_value=self.dir), \
             patch.object(updater, "running_images"), \
             patch.object(updater, "wait_health"), \
             patch.object(updater, "cleanup"):
            result = updater.apply(self.cfg, self.state, self.state_file, self.journal)
            self.assertEqual(result, "NO_UPDATE")
            cutover.assert_not_called()

    def test_bootstrap_busy_queue_clears_new_marker_and_does_not_write_state(self):
        gate = unittest.mock.MagicMock()
        context = unittest.mock.MagicMock()
        context.__enter__.return_value = gate
        with patch.object(updater, "guard_directory", return_value=self.dir), \
             patch.object(updater, "inspect_config", return_value={"services": {}}), \
             patch.object(updater, "running_images"), \
             patch.object(updater, "wait_health"), \
             patch.object(updater, "TrafficGate", return_value=context), \
             patch.object(updater, "check_queue_runtime"), \
             patch.object(updater, "check_queue", side_effect=updater.UpdateError("busy")):
            with self.assertRaises(updater.UpdateError):
                updater.bootstrap(self.cfg, self.old, self.state_file, self.journal)
        gate.disarm.assert_called_once()
        self.assertFalse(self.state_file.exists())


class TrafficGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        (self.path / "traffic.lock").write_text("")
        real_fstat = os.fstat

        def owner_for_fixture(fd):
            actual = real_fstat(fd)
            return SimpleNamespace(st_uid=0, st_mode=actual.st_mode,
                                   st_dev=actual.st_dev, st_ino=actual.st_ino)

        for context in (patch.object(updater, "guard_directory", return_value=self.path),
                        patch.object(updater.os, "fstat", side_effect=owner_for_fixture),
                        patch.object(updater.TrafficGate, "verify_app")):
            context.start()
            self.addCleanup(context.stop)

    def test_active_stream_defers_without_closing_admission(self):
        with (self.path / "traffic.lock").open("r") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            with self.assertRaises(updater.UpdateError):
                with updater.TrafficGate({}):
                    self.fail("must not enter while a stream is active")
        self.assertFalse((self.path / "active").exists())

    def test_marker_survives_failure_and_recovery_can_disarm(self):
        with self.assertRaises(RuntimeError):
            with updater.TrafficGate({}):
                self.assertTrue((self.path / "active").exists())
                raise RuntimeError("simulated interruption")
        self.assertTrue((self.path / "active").exists())
        with updater.TrafficGate({}, probe=False) as gate:
            gate.disarm()
        self.assertFalse((self.path / "active").exists())

    def test_marker_survives_process_kill_and_lock_is_released(self):
        pid = os.fork()
        if pid == 0:
            with updater.TrafficGate({}):
                os.kill(os.getpid(), signal.SIGKILL)
            os._exit(1)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFSIGNALED(status))
        self.assertTrue((self.path / "active").exists())
        with updater.TrafficGate({}, probe=False) as gate:
            gate.disarm()
        self.assertFalse((self.path / "active").exists())

    def test_failed_initial_probe_restores_admission(self):
        with patch.object(updater.TrafficGate, "verify_app", side_effect=updater.UpdateError("not guarded")):
            with self.assertRaises(updater.UpdateError):
                with updater.TrafficGate({}):
                    pass
        self.assertFalse((self.path / "active").exists())

    def test_queue_runtime_rejects_uninspected_backends(self):
        data = {"driver": "redis", "redis": {"host": "redis", "database": "0",
                 "port": "6379", "url_configured": False}}
        with patch.object(updater, "run", return_value=json.dumps(data)):
            updater.check_queue_runtime()
        data["redis"]["database"] = "2"
        with patch.object(updater, "run", return_value=json.dumps(data)):
            with self.assertRaises(updater.UpdateError):
                updater.check_queue_runtime()

    def test_queue_inspection_rejects_nonzero_atomic_result(self):
        with patch.object(updater, "run", side_effect=["0", "1"]):
            with self.assertRaises(updater.UpdateError):
                updater.check_queue()

    def test_host_contract_change_requires_review(self):
        old = manifest("a" * 40, 1)
        candidate = manifest("b" * 40, 2)
        with patch.object(updater, "run", side_effect=["same", "same"]):
            updater.verify_host_contract(old, candidate)
        with patch.object(updater, "run", side_effect=["old", "new"]):
            with self.assertRaises(updater.UpdateError):
                updater.verify_host_contract(old, candidate)

    def test_nginx_must_prove_no_active_requests_before_cutover(self):
        header = "sl local_address rem_address st tx_queue rx_queue"
        listening = header + "\n0: 00000000:0050 00000000:0000 0A 00000000:00000000"
        idle = "Active connections: 3\nReading: 0 Writing: 1 Waiting: 2"
        with patch.object(updater, "run", side_effect=[idle, listening, header]):
            updater.check_nginx_status(require_idle=True)
        with patch.object(updater, "run", return_value="Active connections: 3\nReading: 0 Writing: 2 Waiting: 1"):
            with self.assertRaises(updater.UpdateError):
                updater.check_nginx_status(require_idle=True)
        with patch.object(updater, "run", return_value="unknown"):
            with self.assertRaises(updater.UpdateError):
                updater.check_nginx_status(require_idle=True)
        pending = header + "\n0: 0100007F:0050 0100007F:1234 01 00000001:00000000"
        with patch.object(updater, "run", side_effect=[idle, pending]):
            with self.assertRaises(updater.UpdateError):
                updater.check_nginx_status(require_idle=True)
        with patch.object(updater, "run", side_effect=[idle, header, header]):
            with self.assertRaises(updater.UpdateError):
                updater.check_nginx_status(require_idle=True)


if __name__ == "__main__":
    unittest.main()
