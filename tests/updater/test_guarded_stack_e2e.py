"""Real guarded Compose cutover using disposable images and a local registry.

Only release retrieval and GHCR ownership cleanup are mocked. The application,
Nginx, Redis, queue inspection, traffic gate, pull and Compose cutover are real.
"""
from __future__ import annotations

import copy
import os
import re
import socket
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from scripts import save_it_updater as updater


def cli(*args: str, stdin: str | None = None) -> str:
    result = subprocess.run(args, input=stdin, text=True, capture_output=True, timeout=300)
    if result.returncode:
        raise RuntimeError(f"{args[:3]} failed: {result.stderr[-800:]}")
    return result.stdout.strip()


@unittest.skipUnless(os.getenv("RUN_SAVE_IT_GUARDED_E2E") == "1", "isolated Docker runner only")
class GuardedStackE2ETest(unittest.TestCase):
    def test_active_transfer_defers_then_real_guarded_cutover_succeeds(self):
        suffix = uuid.uuid4().hex[:10]
        registry_name = "save-it-guard-registry-" + suffix
        locker_name = "save-it-guard-reader-" + suffix
        volume = "save-it-guard-e2e-" + suffix
        network = "save-it-guard-network-" + suffix
        redis_volume = "save-it-guard-redis-" + suffix
        names = {service: "save-it-guard-" + suffix + "-" + service
                 for service in updater.NAMES}
        registry = "127.0.0.1:15098"
        old_guard = os.environ.get("SAVE_IT_UPDATE_GUARD_VOLUME")
        os.environ["SAVE_IT_UPDATE_GUARD_VOLUME"] = volume
        containers = list(names.values())
        names_patch = patch.object(updater, "NAMES", names)
        names_patch.start()
        with socket.socket() as port_check:
            port_check.bind(("127.0.0.1", 0))
            port = port_check.getsockname()[1]
        origin_patch = patch.object(updater, "LOCAL_HTTP_ORIGIN", f"http://127.0.0.1:{port}")
        origin_patch.start()
        with tempfile.TemporaryDirectory(prefix="save-it-guard-e2e-") as temp:
            project = Path(temp)
            state_dir = project / "state"
            state_dir.mkdir(mode=0o700)
            compose = Path("docker-compose.yml").read_text()
            compose = compose.replace("name: media-downloader\n",
                                      "name: save-it-guard-" + suffix + "\n", 1)
            compose = compose.replace("name: media-downloader-internal", "name: " + network)
            compose = compose.replace("name: media-downloader-redis-data", "name: " + redis_volume)
            compose = compose.replace("127.0.0.1:8099:80", f"127.0.0.1:{port}:80")
            for service, name in names.items():
                compose = compose.replace("container_name: media-downloader-" + service,
                                          "container_name: " + name)
            (project / "docker-compose.yml").write_text(compose)
            (project / ".env").write_text(
                "APP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
            )
            (project / "docker-compose.ghcr.yml").write_text(
                "services:\n" + "".join(
                    f"  {service}:\n"
                    "    build: !reset null\n"
                    f"    image: {registry}/save-it-"
                    f"{'app' if service in ('app', 'worker', 'scheduler') else service}"
                    "@" + chr(36) + "{SAVE_IT_"
                    + ("APP" if service in ("app", "worker", "scheduler") else service.upper())
                    + "_DIGEST}\n"
                    for service in updater.IMAGE_SERVICES
                )
            )
            cfg = {"repository": "example-owner/save-it", "project_dir": str(project),
                   "state_dir": str(state_dir), "guard_volume": volume,
                   "minimum_free_bytes": updater.MIN_FREE}
            state_file = state_dir / "state.json"
            journal = state_dir / "journal.json"
            try:
                cli("docker", "run", "-d", "--name", registry_name,
                    "-p", "127.0.0.1:15098:5000", "registry:2")
                images = {}
                for component in ("app", "nginx", "extractor"):
                    tag = f"{registry}/save-it-{component}:old"
                    cli("docker", "tag", f"media-downloader-{component}:local", tag)
                    output = cli("docker", "push", tag)
                    match = re.search(r"digest: (sha256:[a-f0-9]{64})", output)
                    if not match:
                        raise RuntimeError("Registry did not return an image digest")
                    images[component] = f"{registry}/save-it-{component}@{match.group(1)}"
                    cli("docker", "pull", images[component])
                candidate_tag = f"{registry}/save-it-app:candidate"
                cli("docker", "build", "-t", candidate_tag, "-",
                    stdin="FROM media-downloader-app:local\nRUN echo candidate > /guard-e2e-marker\n")
                output = cli("docker", "push", candidate_tag)
                match = re.search(r"digest: (sha256:[a-f0-9]{64})", output)
                if not match:
                    raise RuntimeError("Registry did not return the candidate digest")
                candidate_ref = f"{registry}/save-it-app@{match.group(1)}"
                cli("docker", "pull", candidate_ref)
                old = {"format": 1, "repository": "example-owner/save-it",
                       "revision": "a" * 40, "sequence": 1,
                       "database_contract": "d" * 64, "images": images}
                candidate = copy.deepcopy(old)
                candidate.update(revision="b" * 40, sequence=2)
                candidate["images"]["app"] = candidate_ref
                incompatible_tag = f"{registry}/save-it-app:incompatible"
                cli("docker", "build", "-t", incompatible_tag, "-",
                    stdin="FROM media-downloader-app:local\nRUN echo '# changed' >> /var/www/html/docker-compose.yml\n")
                incompatible = copy.deepcopy(candidate)
                incompatible["images"]["app"] = incompatible_tag
                with self.assertRaisesRegex(updater.UpdateError, "Host updater or Compose"):
                    updater.verify_host_contract(old, incompatible)
                updater.atomic(project / ".env.ghcr", updater.env_content(old))
                updater.compose(cfg, project / ".env.ghcr",
                                ["up", "-d", "--no-deps", "--no-build"])
                updater.wait_health()
                updater.running_images(old)
                original_app = updater.container(updater.NAMES["app"])["Id"]
                original_redis = updater.container(updater.NAMES["redis"])["Id"]
                state = {"format": 1, "active": old, "previous": [],
                         "rejected": {}, "cleanup_pending": []}
                updater.write_json(state_file, state)

                cli("docker", "run", "-d", "--name", locker_name, "-v",
                    f"{volume}:/run/save-it-update-guard", "--entrypoint", "php",
                    "media-downloader-app:local", "-r",
                    '$h=fopen("/run/save-it-update-guard/traffic.lock","r"); '
                    'flock($h, LOCK_SH); '
                    'file_put_contents("/run/save-it-update-guard/reader-ready","1"); sleep(120);')
                for _ in range(30):
                    if subprocess.run(
                        ["docker", "exec", locker_name, "test", "-f",
                         "/run/save-it-update-guard/reader-ready"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    ).returncode == 0:
                        break
                    time.sleep(1)
                else:
                    raise RuntimeError("Active stream fixture did not acquire its lock")

                with patch.object(updater, "release", return_value=copy.deepcopy(candidate)), \
                     patch.object(updater, "removal_safe", return_value=False):
                    with self.assertRaisesRegex(updater.UpdateError, "Active application request"):
                        updater.apply(cfg, state, state_file, journal)
                    self.assertEqual(updater.container(updater.NAMES["app"])["Id"], original_app)
                    self.assertFalse((updater.guard_directory(cfg) / "active").exists())
                    self.assertTrue(journal.exists())

                    cli("docker", "rm", "-f", locker_name)
                    self.assertEqual(
                        updater.apply(cfg, updater.load_json(state_file), state_file, journal),
                        "RECOVERED",
                    )
                    self.assertFalse(journal.exists())
                    # Background health checks can transiently keep Nginx busy.
                    for attempt in range(5):
                        try:
                            result = updater.apply(
                                cfg, updater.load_json(state_file), state_file, journal
                            )
                            if result == "RECOVERED":
                                continue
                            break
                        except updater.UpdateError as exc:
                            if "Active Nginx request" not in str(exc) or attempt == 4:
                                raise
                            time.sleep(2)
                    else:
                        raise AssertionError("Guarded update did not complete")
                    self.assertEqual(result, "UPDATED")
                    self.assertEqual(updater.load_json(state_file)["active"]["revision"],
                                     candidate["revision"])
                    updater.running_images(candidate)
                    self.assertNotEqual(updater.container(updater.NAMES["app"])["Id"], original_app)
                    self.assertEqual(updater.container(updater.NAMES["redis"])["Id"], original_redis)
                    self.assertFalse((updater.guard_directory(cfg) / "active").exists())
                    self.assertFalse(journal.exists())
            finally:
                subprocess.run(["docker", "rm", "-f", locker_name, *containers, registry_name],
                               capture_output=True, check=False, timeout=90)
                subprocess.run(["docker", "network", "rm", network],
                               capture_output=True, check=False, timeout=30)
                subprocess.run(["docker", "volume", "rm", volume, redis_volume],
                               capture_output=True, check=False, timeout=30)
                names_patch.stop()
                origin_patch.stop()
                if old_guard is None:
                    os.environ.pop("SAVE_IT_UPDATE_GUARD_VOLUME", None)
                else:
                    os.environ["SAVE_IT_UPDATE_GUARD_VOLUME"] = old_guard


if __name__ == "__main__":
    unittest.main()
