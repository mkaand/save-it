"""Isolated real-Docker lifecycle tests for the Save It updater.

The Docker daemon, pull by immutable digest, compose recreate, container identity,
Redis idleness, state journal, rollback and targeted image removal are REAL.
Only the external signed GitHub release lookup and GHCR hostname ownership check
are replaced by a local test-only registry adapter. The production updater is
never configured with an insecure registry or alternate trust policy.
"""
from __future__ import annotations

import copy
import os
import re
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from scripts import save_it_updater as updater


def cli(*args: str, input_text: str | None = None) -> str:
    process = subprocess.run(args, input=input_text, text=True, capture_output=True,
                             timeout=150, check=False)
    if process.returncode:
        raise RuntimeError(f"{' '.join(args[:3])} failed: {process.stderr[-900:]}")
    return process.stdout.strip()


@unittest.skipUnless(os.getenv("RUN_SAVE_IT_DOCKER_INTEGRATION") == "1",
                     "requires explicit isolated GitHub runner Docker fixture")
class DockerUpdaterIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.unique = uuid.uuid4().hex[:10]
        cls.tmp = tempfile.TemporaryDirectory(prefix="save-it-updater-ci-")
        cls.path = Path(cls.tmp.name)
        cls.project = "save-it-ci-" + cls.unique
        cls.registry_container = "save-it-ci-registry-" + cls.unique
        cls.registry = "127.0.0.1:5098"
        cls.names = {name: f"{cls.project}-{name}"
                     for name in ("app", "worker", "scheduler", "nginx", "extractor", "redis")}
        cls.names_patch = patch.object(updater, "NAMES", cls.names)
        cls.names_patch.start()
        cls.tags = []
        cls.immutable_refs = []
        cls.registry_started = False
        try:
            cli("docker", "run", "-d", "--name", cls.registry_container,
                "-p", "127.0.0.1:5098:5000", "registry:2")
            cls.registry_started = True
            # Minimal images with independent OCI config digests and visible /version.
            # Each app digest is reused by app, worker and scheduler containers.
            releases = {}
            for version in ("old", "new"):
                images = {}
                for component in ("app", "nginx", "extractor"):
                    tag = f"{cls.registry}/save-it-{component}:{version}"
                    dockerfile = ("FROM busybox:1.36\n"
                                  f"RUN echo {version}-{component} > /version\n"
                                  "CMD [\"sh\", \"-c\", \"sleep 3600\"]\n")
                    cli("docker", "build", "-t", tag, "-", input_text=dockerfile)
                    cls.tags.append(tag)
                    output = cli("docker", "push", tag)
                    match = re.search(r"digest: (sha256:[a-f0-9]{64})", output)
                    if not match:
                        raise RuntimeError("Local registry did not return an immutable digest")
                    ref = f"{cls.registry}/save-it-{component}@{match.group(1)}"
                    cli("docker", "pull", ref)
                    cls.immutable_refs.append(ref)
                    # Do not preserve mutable build tags as hidden rollback copies.
                    cli("docker", "image", "rm", tag)
                    images[component] = ref
                releases[version] = {
                    "format": 1,
                    "repository": "example-owner/save-it",
                    "revision": ("a" if version == "old" else "b") * 40,
                    "sequence": 2 if version == "old" else 3,
                    "database_contract": "d" * 64,
                    "images": images,
                }
            cls.old, cls.new = releases["old"], releases["new"]
            cls.compose_base = cls.path / "docker-compose.yml"
            cls.compose_overlay = cls.path / "docker-compose.ghcr.yml"
            cls.compose_base.write_text(
                "name: " + cls.project + "\nservices:\n" +
                "".join(
                    f"  {component}:\n"
                    f"    image: {cls.registry}/save-it-"
                    f"{'app' if component in ('app','worker','scheduler') else component}"
                    f"@${{SAVE_IT_{'APP' if component in ('app','worker','scheduler') else component.upper()}_DIGEST}}\n"
                    f"    container_name: {cls.names[component]}\n"
                    "    command: ['sh', '-c', 'sleep 3600']\n"
                    "    healthcheck:\n"
                    "      test: ['CMD', 'test', '-s', '/version']\n"
                    "      interval: 1s\n"
                    "      timeout: 2s\n"
                    "      retries: 5\n"
                    for component in ("app","worker","scheduler","nginx","extractor")
                ) +
                "  redis:\n"
                "    image: redis:7.4-alpine\n"
                f"    container_name: {cls.names['redis']}\n"
                "    healthcheck:\n"
                "      test: ['CMD','redis-cli','ping']\n"
                "      interval: 1s\n"
                "      retries: 8\n"
            )
            cls.compose_overlay.write_text("services: {}\n")
            (cls.path / ".env").write_text("\n")
            cls.cfg = {"repository": "example-owner/save-it",
                       "project_dir": str(cls.path),
                       "state_dir": str(cls.path / "state"),
                       "minimum_free_bytes": updater.MIN_FREE}
            cls.state_dir = cls.path / "state"
            cls.state_dir.mkdir(mode=0o700)
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            if hasattr(cls, "compose_base") and cls.compose_base.exists():
                try:
                    cli("docker", "compose", "-p", cls.project,
                        "-f", str(cls.compose_base), "-f", str(cls.compose_overlay),
                        "--env-file", str(cls.path / ".env"),
                        "--env-file", str(cls.path / ".env.ghcr"),
                        "down", "--remove-orphans")
                except Exception:
                    # A failed test may have no valid image env file: targeted
                    # fixture containers are safe to remove by unique name.
                    pass
            for name in getattr(cls, "names", {}).values():
                subprocess.run(["docker", "container", "rm", "-f", name],
                               capture_output=True, check=False, timeout=40)
            for ref in getattr(cls, "immutable_refs", []):
                subprocess.run(["docker", "image", "rm", ref],
                               capture_output=True, check=False, timeout=40)
            for ref in getattr(cls, "tags", []):
                subprocess.run(["docker", "image", "rm", ref],
                               capture_output=True, check=False, timeout=40)
            if getattr(cls, "registry_started", False):
                subprocess.run(["docker", "container", "rm", "-f", cls.registry_container],
                               capture_output=True, check=False, timeout=40)
        finally:
            if hasattr(cls, "names_patch"):
                cls.names_patch.stop()
            if hasattr(cls, "tmp"):
                cls.tmp.cleanup()

    def setUp(self):
        self.current_old = copy.deepcopy(self.old)
        self.candidate = copy.deepcopy(self.new)
        self.state_file = self.state_dir / "state.json"
        self.journal = self.state_dir / "journal.json"
        self.env_file = self.path / ".env.ghcr"
        for item in self.state_dir.iterdir():
            if item.is_file():
                item.unlink()
        updater.atomic(self.env_file, updater.env_content(self.current_old))
        self.compose("up", "-d", "--no-deps", "--no-build")
        self.fixture_health()
        self.redis_id = updater.container(self.names["redis"])["Id"]
        self.state = {"format": 1, "active": self.current_old,
                      "previous": [], "rejected": {}, "cleanup_pending": []}
        updater.write_json(self.state_file, self.state)
        # This existing fixture exercises real Compose/Redis transactions with
        # minimal BusyBox images. Guard behavior has separate tests.
        class FixtureGate:
            def __init__(self, *_args, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def verify_app(self):
                pass

            def disarm(self):
                pass

        self.guard_patches = [
            patch.object(updater, "guard_directory", return_value=self.path),
            patch.object(updater, "TrafficGate", FixtureGate),
            patch.object(updater, "check_queue_runtime"),
            patch.object(updater, "verify_candidate_guard"),
            patch.object(updater, "verify_host_contract"),
            patch.object(updater, "check_nginx_status"),
        ]
        for guard_patch in self.guard_patches:
            guard_patch.start()
        self.health_patch = patch.object(updater, "wait_health",
                                         side_effect=self.fixture_health)
        self.health_patch.start()

    def tearDown(self):
        self.health_patch.stop()
        for guard_patch in reversed(self.guard_patches):
            guard_patch.stop()
        # Reset the fixture to the old release, including after a test failure.
        updater.atomic(self.env_file, updater.env_content(self.current_old))
        self.compose("up", "-d", "--no-deps", "--no-build")
        cli("docker", "exec", self.names["redis"], "redis-cli", "FLUSHDB")

    def compose(self, *args):
        return cli("docker", "compose", "-p", self.project,
                   "-f", str(self.compose_base), "-f", str(self.compose_overlay),
                   "--env-file", str(self.path / ".env"),
                   "--env-file", str(self.env_file), *args)

    def fixture_health(self):
        for name in self.names.values():
            c = updater.container(name)
            self.assertTrue(c["State"]["Running"], name)
            self.assertFalse(c["State"].get("OOMKilled"), name)

    def local_removal_safe(self, ref, cfg):
        # Same reference ownership/container-safety logic as the production
        # removal_safe(), but ONLY under the disposable loopback registry.
        if not re.fullmatch(
            rf"{re.escape(self.registry)}/save-it-(app|nginx|extractor)@"
            r"sha256:[a-f0-9]{64}", ref
        ):
            return False
        image_id = updater.docker_image(ref)["Id"]
        for cid in updater.run(["docker", "ps", "-aq", "--no-trunc"]).splitlines():
            if updater.container(cid).get("Image") == image_id:
                return False
        return True

    def apply(self, new=None):
        with patch.object(updater, "release", return_value=copy.deepcopy(new or self.candidate)), \
             patch.object(updater, "removal_safe", side_effect=self.local_removal_safe):
            return updater.apply(self.cfg, self.state, self.state_file, self.journal)

    def test_successful_real_compose_cutover_and_targeted_cleanup(self):
        self.assertEqual(self.apply(), "UPDATED")
        self.assertFalse(self.journal.exists())
        self.assertEqual(updater.load_json(self.state_file)["active"]["revision"],
                         self.candidate["revision"])
        updater.running_images(self.candidate)
        self.assertEqual(self.redis_id, updater.container(self.names["redis"])["Id"])
        self.assertFalse(updater.load_json(self.state_file)["cleanup_pending"])
        for ref in self.current_old["images"].values():
            self.assertNotIn(ref, updater.run(["docker", "image", "ls", "--digests", "--no-trunc"]))
        self.assertEqual(self.apply(self.candidate), "NO_UPDATE")

    def test_failed_cutover_uses_local_old_images_and_rejects_candidate(self):
        original = updater.wait_health

        def fail_new_only():
            active = updater.container(self.names["app"])
            old_id = updater.docker_image(self.current_old["images"]["app"])["Id"]
            if active["Image"] != old_id:
                raise updater.UpdateError("injected candidate health failure")
            self.fixture_health()

        with patch.object(updater, "wait_health", side_effect=fail_new_only):
            self.assertEqual(self.apply(), "ROLLED_BACK")
        updater.running_images(self.current_old)
        self.assertFalse(self.journal.exists())
        stored = updater.load_json(self.state_file)
        self.assertEqual(stored["active"]["revision"], self.current_old["revision"])
        self.assertIn(self.candidate["revision"], stored["rejected"])
        self.assertEqual(self.redis_id, updater.container(self.names["redis"])["Id"])

    def test_interrupted_real_partial_cutover_recovers_original(self):
        for ref in self.candidate["images"].values():
            cli("docker", "pull", ref)
        updater.write_json(self.journal, {"old": self.current_old,
                                          "candidate": self.candidate,
                                          "phase": "cutover"})
        candidate_env = self.state_dir / "candidate.env"
        updater.atomic(candidate_env, updater.env_content(self.candidate))
        # Real partial switch: extractor changes, other services still old.
        updater.compose(self.cfg, candidate_env, [
            "up", "-d", "--no-deps", "--no-build", "extractor"
        ])
        self.assertEqual(updater.container(self.names["extractor"])["Image"],
                         updater.docker_image(self.candidate["images"]["extractor"])["Id"])
        with patch.object(updater, "removal_safe", side_effect=self.local_removal_safe):
            updater.recover(self.cfg, self.state, self.state_file, self.journal)
        updater.running_images(self.current_old)
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.redis_id, updater.container(self.names["redis"])["Id"])

    def test_foreign_stopped_container_prevents_image_cleanup(self):
        old_ref = self.current_old["images"]["app"]
        extra = f"{self.project}-foreign"
        cli("docker", "container", "create", "--name", extra, old_ref,
            "sh", "-c", "sleep 3600")
        try:
            self.assertEqual(self.apply(), "UPDATED")
            state = updater.load_json(self.state_file)
            self.assertIn(old_ref, state["cleanup_pending"])
            self.assertTrue(self.local_removal_safe(self.candidate["images"]["app"], self.cfg) is False)
        finally:
            cli("docker", "container", "rm", "-f", extra)
        state = updater.load_json(self.state_file)
        with patch.object(updater, "removal_safe", side_effect=self.local_removal_safe):
            updater.cleanup(self.cfg, state, self.state_file, self.journal)
        self.assertNotIn(old_ref, updater.load_json(self.state_file)["cleanup_pending"])

    def test_pending_redis_job_blocks_upgrade_without_recreation(self):
        cli("docker", "exec", self.names["redis"], "redis-cli",
            "LPUSH", "queues:default", "queued-test-job")
        before = {name: updater.container(name)["Id"] for name in self.names.values()}
        with self.assertRaises(updater.UpdateError):
            self.apply()
        self.assertFalse(self.journal.exists())
        after = {name: updater.container(name)["Id"] for name in self.names.values()}
        self.assertEqual(before, after)

    def test_interrupted_pull_preserves_old_runtime(self):
        # Only app candidate image exists; journal says downloading.
        updater.write_json(self.journal, {"old": self.current_old,
                                          "candidate": self.candidate,
                                          "phase": "pulling"})
        with patch.object(updater, "removal_safe", side_effect=self.local_removal_safe):
            updater.recover(self.cfg, self.state, self.state_file, self.journal)
        updater.running_images(self.current_old)
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.redis_id, updater.container(self.names["redis"])["Id"])


if __name__ == "__main__":
    unittest.main()
