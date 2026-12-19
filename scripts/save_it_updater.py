#!/usr/bin/env python3
"""Save It digest-pinned transactional updater. No database migrations or backups.

Fail closed: an explicit, signed bootstrap and operator-owned configuration are
required before automatic updates. Only Save It application images are managed.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
from pathlib import Path
from urllib.parse import urlsplit

IMAGE_SERVICES = ("app", "worker", "scheduler", "nginx", "extractor")
RELEASE_SERVICES = ("extractor", "app", "worker", "scheduler", "nginx")
NAMES = {"app": "media-downloader-app", "worker": "media-downloader-worker",
         "scheduler": "media-downloader-scheduler", "nginx": "media-downloader-nginx",
         "extractor": "media-downloader-extractor", "redis": "media-downloader-redis"}
HEALTH_PATHS = ("/", "/health", "/ready", "/admin/login")
LOCAL_HTTP_ORIGIN = "http://127.0.0.1:8099"
SHA = re.compile(r"^[a-f0-9]{40}$")
DIGEST = re.compile(r"^sha256:[a-f0-9]{64}$")
REPO = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}/[a-z0-9][a-z0-9._-]{0,99}$")
MIN_FREE = 4 * 1024 ** 3


class UpdateError(RuntimeError):
    pass


def run(args: list[str], *, check: bool = True, input_bytes: bytes | None = None) -> str:
    result = subprocess.run(args, input=input_bytes, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=False, timeout=900)
    if check and result.returncode:
        raise UpdateError(f"Command failed ({args[0]} {args[1] if len(args)>1 else ''}): "
                          f"exit={result.returncode}")
    return result.stdout.decode("utf-8", errors="replace").strip()


def atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".pending-", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def write_json(path: Path, obj: dict) -> None:
    atomic(path, (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode())


def load_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise UpdateError(f"Cannot load required state/config: {path}") from exc
    if not isinstance(value, dict):
        raise UpdateError(f"Invalid JSON object: {path}")
    return value


def config(path: Path) -> dict:
    if os.geteuid() != 0:
        raise UpdateError("Updater must run as root to protect the Docker transaction")
    if path.is_symlink() or path.stat().st_uid != 0 or (path.stat().st_mode & 0o022):
        raise UpdateError("Updater configuration must be root-owned and not group/world writable")
    c = load_json(path)
    repo = c.get("repository", "")
    if not isinstance(repo, str) or not REPO.fullmatch(repo) or repo != repo.lower():
        raise UpdateError("repository must be a lowercase GitHub owner/repository")
    for key in ("project_dir", "state_dir", "trusted_public_key"):
        if not isinstance(c.get(key), str) or not Path(c[key]).is_absolute():
            raise UpdateError(f"Missing absolute {key}")
    pub = Path(c["trusted_public_key"])
    if not pub.is_file() or pub.is_symlink() or pub.stat().st_uid != 0 or (pub.stat().st_mode & 0o022):
        raise UpdateError("Pinned Ed25519 key must be root-owned and not writable by others")
    if not Path(c["project_dir"], "docker-compose.ghcr.yml").is_file():
        raise UpdateError("GHCR Compose overlay is missing")
    if type(c.get("minimum_free_bytes", MIN_FREE)) is not int or c.get("minimum_free_bytes", MIN_FREE) < MIN_FREE:
        raise UpdateError("minimum_free_bytes must be at least 4 GiB")
    return c


def validate_manifest(raw: bytes, c: dict) -> dict:
    try:
        m = json.loads(raw)
    except ValueError as exc:
        raise UpdateError("Malformed release manifest") from exc
    if not isinstance(m, dict) or m.get("format") != 1 or m.get("repository") != c["repository"]:
        raise UpdateError("Untrusted manifest format or repository")
    if not isinstance(m.get("revision"), str) or not SHA.fullmatch(m["revision"]):
        raise UpdateError("Invalid source revision")
    if type(m.get("sequence")) is not int or m["sequence"] < 1:
        raise UpdateError("Invalid monotonic release sequence")
    if not isinstance(m.get("database_contract"), str) or not re.fullmatch(r"[a-f0-9]{64}", m["database_contract"]):
        raise UpdateError("Invalid database contract")
    images = m.get("images")
    if not isinstance(images, dict) or set(images) != {"app", "nginx", "extractor"}:
        raise UpdateError("Unexpected image set")
    owner = c["repository"].split("/")[0]
    for name, ref in images.items():
        prefix = f"ghcr.io/{owner}/save-it-{name}@"
        if not isinstance(ref, str) or not ref.startswith(prefix) or not DIGEST.fullmatch(ref[len(prefix):]):
            raise UpdateError(f"Untrusted or mutable {name} image reference")
    return m


def verify_signature(raw: bytes, signature: bytes, key: str, state_dir: Path) -> None:
    key_info = run(["openssl", "pkey", "-pubin", "-in", key, "-text_pub", "-noout"])
    if "ED25519" not in key_info.upper():
        raise UpdateError("Pinned verification key must be Ed25519")
    with tempfile.TemporaryDirectory(prefix=".verify-", dir=state_dir) as tmp:
        body, sig = Path(tmp, "manifest"), Path(tmp, "signature")
        body.write_bytes(raw)
        sig.write_bytes(signature)
        run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", key,
             "-rawin", "-in", str(body), "-sigfile", str(sig)])


class SafeGitHubRedirect(urllib.request.HTTPRedirectHandler):
    """No credential-bearing redirects and no offsite or downgrade asset redirects."""

    def __init__(self, authenticated: bool) -> None:
        self.authenticated = authenticated
        super().__init__()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if self.authenticated or parsed.scheme != "https" or parsed.hostname not in {
            "github.com", "release-assets.githubusercontent.com",
            "objects.githubusercontent.com"
        }:
            raise UpdateError("Untrusted GitHub release redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, token: str | None = None, limit: int = 128 * 1024) -> bytes:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in (
        {"api.github.com"} if token else {
            "github.com", "api.github.com",
            "release-assets.githubusercontent.com", "objects.githubusercontent.com"
        }
    ):
        raise UpdateError("Untrusted GitHub release URL")
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "save-it-transactional-updater/1",
        **({"Authorization": "Bearer " + token} if token else {}),
    })
    try:
        opener = urllib.request.build_opener(SafeGitHubRedirect(authenticated=bool(token)))
        with opener.open(req, timeout=15) as response:
            body = response.read(limit + 1)
    except Exception as exc:
        raise UpdateError("Unable to retrieve signed GitHub release") from exc
    if len(body) > limit:
        raise UpdateError("Release metadata exceeds size limit")
    return body


def release(c: dict, state_dir: Path, tag: str | None = None) -> dict:
    repo = c["repository"]
    token = os.environ.get("GITHUB_TOKEN") or None
    suffix = f"tags/{tag}" if tag else "latest"
    info = json.loads(download(f"https://api.github.com/repos/{repo}/releases/{suffix}", token))
    if not isinstance(info, dict):
        raise UpdateError("Unexpected GitHub release metadata")
    actual_tag = info.get("tag_name")
    if not isinstance(actual_tag, str) or not re.fullmatch(r"save-it-[a-f0-9]{40}", actual_tag):
        raise UpdateError("GitHub release does not use a SHA-bound tag")
    if tag and actual_tag != tag:
        raise UpdateError("Unexpected GitHub release tag")
    base = f"https://github.com/{repo}/releases/download/{actual_tag}"
    # Release assets are fetched anonymously: never forward an API token over CDN redirects.
    # Private fork assets are intentionally unsupported until scoped auth is implemented.
    raw = download(base + "/save-it-release.json")
    sig = download(base + "/save-it-release.sig", limit=4096)
    verify_signature(raw, sig, c["trusted_public_key"], state_dir)
    m = validate_manifest(raw, c)
    if actual_tag != "save-it-" + m["revision"]:
        raise UpdateError("Release tag and signed commit disagree")
    return m


def docker_image(ref: str) -> dict:
    result = json.loads(run(["docker", "image", "inspect", ref]))
    if len(result) != 1:
        raise UpdateError("Unexpected Docker image inspection")
    img = result[0]
    if ref not in img.get("RepoDigests", []):
        raise UpdateError("Image has no verified repository digest reference")
    if img.get("Architecture") != "amd64" or img.get("Os") != "linux":
        raise UpdateError("Image architecture does not match linux/amd64")
    return img


def container(name: str) -> dict:
    value = json.loads(run(["docker", "container", "inspect", name]))
    if len(value) != 1:
        raise UpdateError("Unexpected container inspection")
    return value[0]


def image_config_digests(m: dict) -> dict[str, str]:
    return {name: docker_image(ref)["Id"] for name, ref in m["images"].items()}


def running_images(m: dict) -> None:
    for svc in IMAGE_SERVICES:
        image_ref = m["images"]["app" if svc in ("app", "worker", "scheduler") else svc]
        expected_id = docker_image(image_ref)["Id"]
        expected_config = m.get("oci_config_digests", {}).get(
            "app" if svc in ("app", "worker", "scheduler") else svc)
        if expected_config is not None and expected_id != expected_config:
            raise UpdateError("OCI config digest changed for signed release")
        actual = container(NAMES[svc])
        if actual.get("Image") != expected_id or not actual["State"].get("Running"):
            raise UpdateError(f"Live {svc} does not match signed release")


def env_content(m: dict) -> bytes:
    owner = m["repository"].split("/")[0]
    return ("SAVE_IT_REGISTRY_OWNER=" + owner + "\n" + "\n".join(f"SAVE_IT_{svc.upper()}_DIGEST={m['images'][svc].rsplit('@', 1)[-1]}"
                      for svc in ("app", "nginx", "extractor")) + "\n").encode()


def compose(c: dict, env: Path, args: list[str]) -> str:
    p = c["project_dir"]
    return run(["docker", "compose", "--project-directory", p,
                "--env-file", str(Path(p, ".env")), "--env-file", str(env),
                "-f", str(Path(p, "docker-compose.yml")),
                "-f", str(Path(p, "docker-compose.ghcr.yml")), *args])


def inspect_config(c: dict, env: Path, m: dict) -> dict:
    payload = json.loads(compose(c, env, ["config", "--format", "json"]))
    svcs = payload.get("services", {})
    for name in IMAGE_SERVICES:
        expected = m["images"]["app" if name in ("app", "worker", "scheduler") else name]
        if svcs.get(name, {}).get("image") != expected or "build" in svcs[name]:
            raise UpdateError(f"Compose image/build mismatch for {name}")
    return payload


def check_queue() -> None:
    # Inspect each database atomically: SCAN followed by LLEN can miss a job
    # moving from a list to a newly-created reserved sorted set mid-check.
    script = """
local keys = redis.call('KEYS', '*queues:*')
if #keys > 200 then return -2 end
for _, key in ipairs(keys) do
    local kind = redis.call('TYPE', key).ok
    if kind == 'list' then
        if redis.call('LLEN', key) > 0 then return 1 end
    elseif kind == 'zset' then
        if redis.call('ZCARD', key) > 0 then return 1 end
    else
        return -1
    end
end
return 0
"""
    for db in ("0", "1"):
        result = int(run(["docker", "exec", NAMES["redis"], "redis-cli", "--raw",
                          "-n", db, "EVAL", script, "0"]))
        if result != 0:
            raise UpdateError("Queue is busy or cannot be safely inspected")


def check_queue_runtime() -> str:
    # Check the actual bootstrapped Laravel config, not just the Compose defaults.
    code = (
        'require "vendor/autoload.php"; $a = require "bootstrap/app.php"; '
        '$a->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); '
        '$q = config("queue.connections.redis.connection"); '
        '$r = config("database.redis.".$q); '
        'echo json_encode(["driver"=>config("queue.default"),'
        '"redis"=>["host"=>$r["host"]??null,"url_configured"=>!empty($r["url"]),'
        '"database"=>$r["database"]??null,"port"=>$r["port"]??null]]);'
    )
    databases = set()
    for service in ("app", "worker"):
        result = json.loads(run(["docker", "exec", NAMES[service], "php", "-r", code]))
        redis = result.get("redis")
        if (result.get("driver") != "redis" or not isinstance(redis, dict)
                or redis.get("host") != "redis" or redis.get("url_configured")
                or str(redis.get("database")) not in ("0", "1")
                or str(redis.get("port")) != "6379"):
            raise UpdateError("Queue backend cannot be proven safe for this updater")
        databases.add(str(redis["database"]))
    if len(databases) != 1:
        raise UpdateError("Application and worker queue backends differ")
    return databases.pop()


def guard_directory(c: dict) -> Path:
    name = c.get("guard_volume", "media-downloader-update-guard")
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
        raise UpdateError("Invalid guard volume name")
    volumes = json.loads(run(["docker", "volume", "inspect", name]))
    if (len(volumes) != 1 or volumes[0].get("Name") != name
            or volumes[0].get("Driver") != "local"
            or volumes[0].get("Scope") != "local"
            or volumes[0].get("Options") not in (None, {})):
        raise UpdateError("Shared update guard volume is missing")
    directory = Path(volumes[0]["Mountpoint"])
    if (directory.is_symlink() or not directory.is_dir()
            or directory.stat().st_uid != 0 or directory.stat().st_mode & 0o022):
        raise UpdateError("Update guard directory is unsafe")
    return directory


def verify_guard_probe() -> str:
    token = "a" * 48 + "." + "a" * 64
    req = urllib.request.Request(LOCAL_HTTP_ORIGIN + "/api/downloads/" + token)
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5).close()
    except urllib.error.HTTPError as exc:
        db = exc.headers.get("X-Save-It-Queue-DB")
        if (exc.code == 503 and exc.headers.get("X-Save-It-Update-Guard") == "active"
                and db in ("0", "1")):
            return db
        raise UpdateError("Application update guard was not confirmed") from exc
    raise UpdateError("Application accepted traffic while update guard was active")


def check_nginx_status(*, require_idle: bool) -> None:
    result = run(["docker", "exec", NAMES["nginx"], "wget", "-q", "-O", "-",
                  "http://127.0.0.1/_save_it_update_status"])
    match = re.search(r"Reading:[ ]+([0-9]+)[ ]+Writing:[ ]+([0-9]+)[ ]+Waiting:[ ]+([0-9]+)", result)
    if not match:
        raise UpdateError("Nginx activity cannot be verified")
    reading, writing, _waiting = map(int, match.groups())
    # This probe itself accounts for exactly one Writing request. Idle
    # keep-alive connections are safe to close; active requests are not.
    if require_idle and (reading != 0 or writing != 1):
        raise UpdateError("Active Nginx request; update deferred")
    if require_idle:
        # Nginx can finish writing before all TCP bytes are acknowledged.
        # A container restart must not discard a still-pending response tail.
        listening = False
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            lines = run(["docker", "exec", NAMES["nginx"], "cat", table]).splitlines()
            if not lines or "local_address" not in lines[0]:
                raise UpdateError("Nginx TCP state cannot be verified")
            for line in lines[1:]:
                fields = line.split()
                if len(fields) < 5 or ":" not in fields[1] or ":" not in fields[4]:
                    raise UpdateError("Unexpected Nginx TCP state")
                local_port = int(fields[1].rsplit(":", 1)[1], 16)
                queued_bytes = int(fields[4].split(":", 1)[0], 16)
                if local_port == 80 and fields[3] == "0A":
                    listening = True
                if local_port == 80 and queued_bytes:
                    raise UpdateError("Nginx response bytes are pending; update deferred")
        if not listening:
            raise UpdateError("Nginx listening socket cannot be verified")


class TrafficGate:
    def __init__(self, c: dict, *, probe: bool = True) -> None:
        self.directory = guard_directory(c)
        self.marker = self.directory / "active"
        self.lock = self.directory / "traffic.lock"
        self.fd = None
        self.probe = probe

    def verify_app(self) -> None:
        st = os.fstat(self.fd)
        app = container(NAMES["app"])
        matches = [m for m in app.get("Mounts", [])
                   if m.get("Destination") == "/run/save-it-update-guard"
                   and m.get("Type") == "volume"
                   and m.get("Source") == str(self.directory)]
        if len(matches) != 1:
            raise UpdateError("Application does not share the update guard volume")
        identity = run(["docker", "exec", NAMES["app"], "stat", "-Lc", "%d:%i",
                        "/run/save-it-update-guard/traffic.lock"])
        if identity != f"{st.st_dev}:{st.st_ino}":
            raise UpdateError("Application and updater guard locks differ")
        if verify_guard_probe() != check_queue_runtime():
            raise UpdateError("Live application and worker queue backends differ")

    def __enter__(self):
        had_marker = self.marker.exists()
        try:
            self.fd = os.open(self.lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            st = os.fstat(self.fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
                raise UpdateError("Update guard lock is unsafe")
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UpdateError("Active application request; update deferred") from exc
            # A pre-existing marker is retained until transaction recovery succeeds.
            if not had_marker:
                atomic(self.marker, b"update in progress\\n")
            try:
                if self.probe:
                    self.verify_app()
            except Exception:
                if not had_marker:
                    self.disarm()
                raise
            return self
        except Exception:
            self.__exit__()
            raise

    def disarm(self) -> None:
        self.marker.unlink()
        directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def __exit__(self, *_args) -> None:
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def verify_candidate_guard(c: dict, candidate: dict) -> None:
    volume = c.get("guard_volume", "media-downloader-update-guard")
    token = "a" * 48 + "." + "a" * 64
    php = (
        'require "vendor/autoload.php"; $a = require "bootstrap/app.php"; '
        '$k = $a->make(Illuminate\\Contracts\\Http\\Kernel::class); '
        '$r = $k->handle(Illuminate\\Http\\Request::create("/api/downloads/'
        + token + '")); '
        'if ($r->getStatusCode() !== 503 || '
        '$r->headers->get("X-Save-It-Update-Guard") !== "active") { exit(1); }'
    )
    run(["docker", "run", "--rm", "--network", "none", "--read-only",
         "--mount", f"type=volume,src={volume},dst=/run/save-it-update-guard,readonly",
         "--env", "SAVE_IT_UPDATE_GUARD_ENABLED=true", "--env", "APP_ENV=testing",
         "--env", "DB_CONNECTION=sqlite", "--env", "DB_DATABASE=:memory:",
         "--env", "CACHE_STORE=array", "--env", "SESSION_DRIVER=array",
         "--env", "LOG_CHANNEL=stderr", "--entrypoint", "php",
         candidate["images"]["app"], "-r", php])
    # Exercise the candidate middleware's shared lock with the real PHP
    # implementation, including a streamed and a binary response.
    lock_test = (
        'require "vendor/autoload.php"; $a = require "bootstrap/app.php"; '
        '$a->make(Illuminate\\Contracts\\Console\\Kernel::class)->bootstrap(); '
        'mkdir("/tmp/guard", 0700); '
        'file_put_contents("/tmp/guard/traffic.lock", ""); '
        '$g = new App\\Http\\Middleware\\UpdateTrafficGuard; '
        '$q = Illuminate\\Http\\Request::create("/api/downloads/test"); '
        '$r = $g->handle($q, fn() => new Symfony\\Component\\HttpFoundation\\StreamedResponse(fn() => null)); '
        '$p = fopen("/tmp/guard/traffic.lock", "r"); '
        'if (flock($p, LOCK_EX|LOCK_NB)) { exit(2); } '
        '$r->sendContent(); if (!flock($p, LOCK_EX|LOCK_NB)) { exit(3); } '
        'flock($p, LOCK_UN); '
        'file_put_contents("/tmp/guard/media", "x"); '
        '$r = $g->handle($q, fn() => new Symfony\\Component\\HttpFoundation\\BinaryFileResponse("/tmp/guard/media")); '
        '$r->sendContent(); if (flock($p, LOCK_EX|LOCK_NB)) { exit(4); }'
    )
    run(["docker", "run", "--rm", "--network", "none", "--read-only",
         "--tmpfs", "/tmp:rw,noexec,nosuid,size=1m",
         "--env", "SAVE_IT_UPDATE_GUARD_ENABLED=true",
         "--env", "SAVE_IT_UPDATE_GUARD_DIR=/tmp/guard", "--env", "APP_ENV=testing",
         "--env", "DB_CONNECTION=sqlite", "--env", "DB_DATABASE=:memory:",
         "--env", "CACHE_STORE=array", "--env", "SESSION_DRIVER=array",
         "--env", "LOG_CHANNEL=stderr", "--entrypoint", "php",
         candidate["images"]["app"], "-r", lock_test])


def verify_host_contract(old: dict, candidate: dict) -> None:
    # The host updater and Compose files are not replaced by image cutover.
    # Refuse releases requiring a different host-side contract.
    paths = ["/var/www/html/" + name for name in (
        "docker-compose.yml", "docker-compose.ghcr.yml",
        "scripts/save_it_updater.py",
        "ops/save-it-updater.service", "ops/save-it-updater.timer",
        "ops/save-it-updater.config.example.json",
    )]
    def hashes(image: str) -> str:
        return run(["docker", "run", "--rm", "--network", "none", "--read-only",
                    "--entrypoint", "sha256sum", image, *paths])

    if hashes(old["images"]["app"]) != hashes(candidate["images"]["app"]):
        raise UpdateError("Host updater or Compose contract changed; manual review required")


def check_space(c: dict) -> None:
    root = run(["docker", "info", "--format", "{{.DockerRootDir}}"])
    if shutil.disk_usage(root).free < c.get("minimum_free_bytes", MIN_FREE):
        raise UpdateError("Insufficient temporary Docker disk space")


def compatible(old: dict, candidate: dict) -> None:
    if candidate["database_contract"] != old["database_contract"]:
        raise UpdateError("Database migration contract changed: manual review required")
    if candidate["sequence"] <= old["sequence"]:
        raise UpdateError("Candidate is not newer than active signed release")


def health() -> None:
    for name in NAMES:
        item = container(NAMES[name])["State"]
        if not item.get("Running") or item.get("OOMKilled"):
            raise UpdateError(f"{name} stopped or OOM-killed")
        if name in ("app", "nginx", "extractor", "redis"):
            if item.get("Health", {}).get("Status") != "healthy":
                raise UpdateError(f"{name} is not healthy")
    for route in HEALTH_PATHS:
        req = urllib.request.Request(LOCAL_HTTP_ORIGIN + route)
        with urllib.request.urlopen(req, timeout=5) as response:
            if response.status != 200:
                raise UpdateError(f"HTTP health failed: {route}")


def wait_health() -> None:
    last = None
    for _ in range(18):
        try:
            health()
            return
        except (UpdateError, OSError) as exc:
            last = exc
            time.sleep(3)
    raise UpdateError("Health did not recover: " + str(last))


def changed(old: dict, new: dict) -> list[str]:
    return [svc for svc in RELEASE_SERVICES
            if old["images"]["app" if svc in ("app", "worker", "scheduler") else svc]
            != new["images"]["app" if svc in ("app", "worker", "scheduler") else svc]]


def cutover(c: dict, env: Path, old: dict, new: dict) -> None:
    for svc in changed(old, new):
        compose(c, env, ["up", "-d", "--no-deps", "--no-build", svc])
    wait_health()
    running_images(new)


def removal_safe(ref: str, c: dict) -> bool:
    owner = c["repository"].split("/")[0]
    if not re.fullmatch(rf"ghcr\.io/{re.escape(owner)}/save-it-(app|nginx|extractor)@sha256:[a-f0-9]{{64}}", ref):
        return False
    img_id = docker_image(ref)["Id"]
    ids = run(["docker", "ps", "-aq", "--no-trunc"]).splitlines()
    for cid in ids:
        if container(cid).get("Image") == img_id:
            return False
    return True


def cleanup(c: dict, state: dict, state_file: Path, journal: Path) -> None:
    if journal.exists():
        return
    try:
        if (guard_directory(c) / "active").exists():
            return
    except (UpdateError, OSError, ValueError, KeyError):
        # An unavailable guard is not evidence that image cleanup is safe.
        return
    remaining = []
    for ref in state.get("cleanup_pending", []):
        try:
            if not removal_safe(ref, c):
                remaining.append(ref)
            else:
                run(["docker", "image", "rm", ref])
        except (UpdateError, OSError, ValueError):
            remaining.append(ref)
    state["cleanup_pending"] = remaining
    write_json(state_file, state)


def state_files(c: dict) -> tuple[Path, Path, Path, Path]:
    base = Path(c["state_dir"])
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.is_symlink() or base.stat().st_uid != 0 or (base.stat().st_mode & 0o077):
        raise UpdateError("State directory must be private and not a symlink")
    return base / "state.json", base / "journal.json", base / "lock", base / "candidate.env"


def commit_active(c: dict, state: dict, old: dict, new: dict,
                  state_file: Path, journal: Path) -> None:
    state["active"] = new
    state["previous"] = [old] + [
        entry for entry in state.get("previous", [])
        if entry.get("revision") not in (old["revision"], new["revision"])
    ][:9]
    state["cleanup_pending"] = list(dict.fromkeys(
        state.get("cleanup_pending", []) + [
            ref for ref in old["images"].values() if ref not in new["images"].values()
        ]
    ))
    write_json(state_file, state)
    atomic(Path(c["project_dir"], ".env.ghcr"), env_content(new))
    journal.unlink()
    cleanup(c, state, state_file, journal)


def rollback(c: dict, state: dict, old: dict, candidate: dict,
             state_file: Path, journal: Path, reason: str) -> None:
    base = Path(c["state_dir"])
    fallback = base / "rollback.env"
    atomic(fallback, env_content(old))
    try:
        cutover(c, fallback, candidate, old)
        atomic(Path(c["project_dir"], ".env.ghcr"), env_content(old))
        state["active"] = old
        state["previous"] = [
            entry for entry in state.get("previous", [])
            if entry.get("revision") != old["revision"]
        ]
        state.setdefault("rejected", {})[candidate["revision"]] = reason[:180]
        # Never retain a cleanup request for an image restored as active.
        pending = [ref for ref in state.get("cleanup_pending", [])
                   if ref not in old["images"].values()]
        state["cleanup_pending"] = list(dict.fromkeys(
            pending + [ref for ref in candidate["images"].values()
                       if ref not in old["images"].values()]
        ))
        write_json(state_file, state)
        journal.unlink()
        cleanup(c, state, state_file, journal)
    finally:
        fallback.unlink(missing_ok=True)


def recover(c: dict, state: dict, state_file: Path, journal: Path) -> None:
    j = load_json(journal)
    old, candidate = j["old"], j["candidate"]
    try:
        if j.get("phase") == "pulling":
            if state["active"]["revision"] != old["revision"]:
                raise UpdateError("State changed during incomplete image pull")
            running_images(old)
            wait_health()
            state["cleanup_pending"] = list(dict.fromkeys(
                state.get("cleanup_pending", []) + [
                    ref for ref in candidate["images"].values()
                    if ref not in old["images"].values()
                ]
            ))
            write_json(state_file, state)
            journal.unlink()
            cleanup(c, state, state_file, journal)
            return
        if state["active"]["revision"] == candidate["revision"]:
            try:
                running_images(candidate)
                wait_health()
            except Exception:
                rollback(c, state, old, candidate, state_file, journal,
                         "candidate unhealthy after interrupted commit")
                return
            atomic(Path(c["project_dir"], ".env.ghcr"), env_content(candidate))
            journal.unlink()
            cleanup(c, state, state_file, journal)
            return
        rollback(c, state, old, candidate, state_file, journal,
                 "interrupted transaction")
    except Exception as exc:
        raise UpdateError("Recovery failed; journal and transaction images retained") from exc


def bootstrap(c: dict, m: dict, state_file: Path, journal: Path) -> None:
    if journal.exists() or state_file.exists():
        raise UpdateError("Cannot overwrite existing bootstrap state")
    if (guard_directory(c) / "active").exists():
        raise UpdateError("Existing traffic guard marker requires review")
    current = Path(c["project_dir"], ".env.ghcr")
    inspected = inspect_config(c, current, m)
    if not inspected:
        raise UpdateError("Compose inspection failed")
    running_images(m)
    wait_health()
    with TrafficGate(c) as gate:
        try:
            check_queue_runtime()
            check_queue()
            verify_candidate_guard(c, m)
            check_nginx_status(require_idle=True)
        finally:
            # Bootstrap never switches containers; a busy queue must not leave
            # a newly created gate marker behind.
            gate.disarm()
    m["oci_config_digests"] = image_config_digests(m)
    write_json(state_file, {"format": 1, "active": m, "previous": [],
                            "rejected": {}, "cleanup_pending": []})


def recover_guarded(c: dict, state: dict, state_file: Path, journal: Path) -> None:
    # The current app can be absent after interruption; verify after recovery.
    with TrafficGate(c, probe=False) as gate:
        if journal.exists():
            recover(c, state, state_file, journal)
        state = load_json(state_file)
        running_images(state["active"])
        wait_health()
        gate.verify_app()
        verify_candidate_guard(c, state["active"])
        check_nginx_status(require_idle=False)
        gate.disarm()
        cleanup(c, state, state_file, journal)


def apply(c: dict, state: dict, state_file: Path, journal: Path) -> str:
    if journal.exists() or (guard_directory(c) / "active").exists():
        recover_guarded(c, state, state_file, journal)
        return "RECOVERED"
    old = state["active"]
    candidate = release(c, Path(c["state_dir"]))
    if candidate["revision"] == old["revision"]:
        running_images(old)
        wait_health()
        cleanup(c, state, state_file, journal)
        return "NO_UPDATE"
    if candidate["revision"] in state.get("rejected", {}):
        raise UpdateError("Release previously rejected; operator review required")
    compatible(old, candidate)
    running_images(old)
    wait_health()
    check_queue()
    check_space(c)
    # Prepare the release while the active image remains protected.
    stage = Path(c["state_dir"], "candidate.env")
    atomic(stage, env_content(candidate))
    current = inspect_config(c, Path(c["project_dir"], ".env.ghcr"), old)
    future = inspect_config(c, stage, candidate)
    for name in IMAGE_SERVICES:
        current["services"][name].pop("image", None)
        future["services"][name].pop("image", None)
    if current != future:
        raise UpdateError("Unexpected Compose configuration drift")
    try:
        # Journal the pull itself: a crash before cutover must not orphan images.
        write_json(journal, {"old": old, "candidate": candidate, "phase": "pulling"})
        for ref in candidate["images"].values():
            run(["docker", "pull", ref])
            docker_image(ref)
        candidate["oci_config_digests"] = image_config_digests(candidate)
        check_space(c)
        verify_host_contract(old, candidate)
        with TrafficGate(c) as gate:
            try:
                # No new API request can start between these checks and cutover.
                check_queue_runtime()
                check_queue()
                verify_candidate_guard(c, candidate)
                check_nginx_status(require_idle=True)
                write_json(journal, {"old": old, "candidate": candidate, "phase": "cutover"})
                try:
                    cutover(c, stage, old, candidate)
                    gate.verify_app()
                    check_queue_runtime()
                    check_nginx_status(require_idle=False)
                except Exception as exc:
                    try:
                        rollback(c, state, old, candidate, state_file, journal, str(exc))
                    except Exception as rollback_exc:
                        raise UpdateError("Update and rollback failed; journal retained") from rollback_exc
                    result = "ROLLED_BACK"
                else:
                    # Never undo a healthy cutover because of cleanup failure.
                    try:
                        commit_active(c, state, old, candidate, state_file, journal)
                    except Exception as exc:
                        if journal.exists():
                            raise UpdateError("Commit incomplete: journal retained for recovery") from exc
                        result = "UPDATED_CLEANUP_PENDING"
                    else:
                        result = "UPDATED"
                running_images(state["active"])
                wait_health()
                gate.verify_app()
                check_nginx_status(require_idle=False)
                gate.disarm()
                cleanup(c, state, state_file, journal)
                return result
            except Exception:
                # Before cutover the old release remains active. Once cutover
                # begins, retain the marker until durable recovery succeeds.
                if journal.exists() and load_json(journal).get("phase") == "pulling":
                    running_images(old)
                    wait_health()
                    gate.verify_app()
                    gate.disarm()
                raise
    finally:
        stage.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    b = sub.add_parser("bootstrap", help="Adopt an already running signed release")
    b.add_argument("--tag", required=True, help="save-it-<40-character-sha>")
    for action in ("check", "apply", "recover", "status"):
        sub.add_parser(action)
    args = parser.parse_args()
    try:
        c = config(args.config)
        state_file, journal, lockfile, _ = state_files(c)
        with lockfile.open("a+") as lock:
            os.chmod(lockfile, 0o600)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UpdateError("Another Save It update is in progress") from exc
            if args.action == "bootstrap":
                m = release(c, Path(c["state_dir"]), args.tag)
                bootstrap(c, m, state_file, journal)
                result = "BOOTSTRAPPED"
            else:
                state = load_json(state_file)
                if state.get("format") != 1 or state.get("active", {}).get("repository") != c["repository"]:
                    raise UpdateError("Invalid or cross-repository updater state")
                if args.action == "status":
                    result = ("JOURNAL_PENDING" if journal.exists()
                              else "TRAFFIC_GUARD_ACTIVE" if (guard_directory(c) / "active").exists()
                              else "ACTIVE " + state["active"]["revision"])
                elif args.action == "recover":
                    if journal.exists() or (guard_directory(c) / "active").exists():
                        recover_guarded(c, state, state_file, journal)
                        result = "RECOVERED"
                    else:
                        cleanup(c, state, state_file, journal)
                        result = "NO_JOURNAL"
                elif args.action == "check":
                    if journal.exists() or (guard_directory(c) / "active").exists():
                        raise UpdateError("Incomplete transaction: recover first")
                    candidate = release(c, Path(c["state_dir"]))
                    result = "NO_UPDATE" if candidate["revision"] == state["active"]["revision"] else (
                        "AVAILABLE " + candidate["revision"])
                else:
                    result = apply(c, state, state_file, journal)
            print(result)
        return 0
    except (UpdateError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print("BLOCKED: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
