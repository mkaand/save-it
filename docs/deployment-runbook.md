# Deployment and rollback runbook

## Safety boundaries

Production deployments must use a clean, merged `main` checkout. Do not deploy a
feature branch, run `docker compose down`, recreate Redis, delete volumes, or run a
global Docker cleanup.

Before changing a container, operators should:

1. record the current Git commit, container IDs, image IDs, health, restart counts,
   OOM state, mount sources, SQLite checksum, and `.env` checksum;
2. confirm that every long-lived bind mount source is under an operator-managed
   persistent path, never `/tmp`;
3. prepare a rollback image or a reproducible checkout of the previous commit;
4. follow their own backup and retention policy before any operation that needs it.

## Laravel runtime directories

The app image contains `/usr/local/bin/media-downloader-runtime-init`. Every app,
worker, and scheduler startup recreates the required writable directory structure
when a bind mount or empty volume hides the image contents:

- `storage/app/private`
- `storage/app/public`
- `storage/framework/cache/data`
- `storage/framework/sessions`
- `storage/framework/testing`
- `storage/framework/views`
- `storage/logs`
- `bootstrap/cache`

Initialization is idempotent, applies `0775` directory permissions and the
`www-data:www-data` owner, preserves existing application data, and does not perform
a recursive startup `chown`. A failure stops the entrypoint before the service can
become healthy.

Validate an image against empty bind mounts before deployment:

```bash
./scripts/validate-runtime-init.sh media-downloader-app:local
```

## Controlled deployment

Build from merged `main`, then recreate only the changed Save It services:

```bash
docker compose build extractor app nginx
docker compose up -d --no-deps extractor
docker compose up -d --no-deps app
docker compose up -d --no-deps worker
docker compose up -d --no-deps scheduler
docker compose up -d --no-deps nginx
```

Wait for health or running state after each command. Confirm that the Redis
container ID did not change.

## Release identity versus runtime health

Verify release identity separately from runtime health. A healthy container can
still run the wrong revision, and matching revisions do not prove that the
application, worker, or scheduler is operating correctly.

For a source-checkout deployment, record the GitHub default-branch SHA and the
production checkout SHA, then require them to match before treating the checkout
as the deployed source revision:

```bash
git ls-remote <repository-url> refs/heads/main
git rev-parse HEAD
```

For each running process that uses the application image, first obtain the
container's image ID, then inspect that local Docker image for its OCI revision
label and repository digests. Do not read either value from container labels.
The application, worker, and scheduler must resolve to the same repository
digest; when an `org.opencontainers.image.revision` label is present, all three
image labels must also match the approved source SHA. A missing label is not
evidence of a matching revision: use the immutable image digest and the
published release record in that case.

```bash
for container in media-downloader-app media-downloader-worker media-downloader-scheduler; do
  image_id="$(docker container inspect --format '{{.Image}}' "$container")"
  printf '%s container-image-id=%s\n' "$container" "$image_id"
  docker image inspect --format 'local-image-id={{.Id}} repo-digests={{json .RepoDigests}} revision={{index .Config.Labels "org.opencontainers.image.revision"}}' "$image_id"
done
```

The local image ID identifies the image present in Docker's local store; it is
not the registry manifest digest. Compare `repo-digests` with the immutable
`sha256:...` digest approved for the deployment, rather than comparing a local
image ID with a registry digest.

For the optional GHCR deployment, the authoritative runtime identity is the
approved immutable digest. Confirm that app, worker, and scheduler use the same
`SAVE_IT_APP_DIGEST`, and compare the Nginx and extractor digests independently
with the three-image manifest from the same successful publish workflow. Do not
infer an extractor or infrastructure image revision from the application source
SHA or label; record each independently versioned image's approved digest or
version separately. See [the GHCR deployment guide](ghcr-deployment.md) for the
digest manifest and overlay-specific checks.

After identity checks pass, perform the health and functional checks below.
Their results are runtime evidence only; they do not replace the source, image,
or digest comparison above.

Run the production validator from the same persistent project or rollback runtime
directory used by Compose, supplying the operator's own project path and public
host:

```bash
./scripts/validate-production-runtime.sh \
  /srv/save-it \
  http://127.0.0.1:8099 \
  https://your-public-host.example
```

The validator requires five consecutive local and public landing-page successes,
both health endpoints, a writable Laravel log directory, matching app/Nginx
manifests, working CSS/JavaScript responses, and no `/tmp` bind mount for app,
worker, or scheduler. A healthy `/health` response never compensates for a failing
landing page.

## Persistent rollback runtime

Rollback checkouts and their bind-mounted `storage` and `database` directories must
remain under an explicit persistent path, for example:

```text
/srv/save-it-runtime-rollback-<release>-<timestamp>
```

Never start a long-lived container from a checkout below `/tmp`. Copy SQLite and
storage only after recording source checksums. Verify the copied SQLite checksum
before recreation, retain the existing Redis volume, initialize Laravel runtime
directories, and save the rollback commit and image inventory in the runtime
directory.

After rollback, run the same production validator and compare `.env` and SQLite
checksums with the pre-deploy record. Keep the failed-release images or source
bundle until the incident is closed.

## Byte-range acceptance

For a direct media download, validate at least:

- one byte request returns `206`;
- `Content-Type` is the expected media type;
- `Content-Length` is `1`;
- `Content-Range` is valid and describes the requested byte;
- `Accept-Ranges` is exactly `bytes`;
- a malformed or multi-range request fails safely.

Do not declare the deployment successful if partial delivery works but the public
response contract is incomplete.
