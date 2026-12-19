# Save It signed auto updater (opt-in, fork-compatible)

**Status:** experimental until PR CI, controlled on-host recovery tests, and
operator approval. **Nothing here automatically installs or enables a timer.**
The updater manages the app/worker/scheduler, Nginx, and extractor release as
one unit. Redis, SQLite, storage, and other Docker projects are out of scope.

## Single Image Retention Policy

A normal, healthy Save It installation retains one active *release set*: one
shared app image (three services), one Nginx image, one extractor image, and the
independently managed Redis infrastructure image. A transaction briefly retains
the former and candidate image sets. Each set is pinned by registry manifest
digest and is recorded in a durable root-only journal before any cutover.

On success, the signed release becomes active, the digest env file and state
are committed, the journal is closed, and only former Save It image references
are eligible for targeted removal. Cleanup failures are saved in
cleanup_pending and retried; they never trigger rollback of a healthy release.
On failure, the locally retained former release is restored and checked before
the failed candidate can be removed. A pending journal blocks all cleanup.
Recovery revalidates container identity and health before closing a journal.

Manual rollback to an earlier release requires pulling its immutable digests
again from GHCR, verifying its signature and database compatibility, and an
operator-controlled deployment. Registry retention and availability are
prerequisites; a state file does not contain the old image bytes.

No automatic backups, data migrations, volume deletions, global Docker prune,
force image removal, local image builds, or Redis recreate occur here. A
changed database migration-file fingerprint **blocks** automatic update. Such
releases require separate reviewed backup/migration procedures.

## Trust model

The GitHub Actions publisher already builds three GHCR images after successful
main CI. In this branch, published images become fork-scoped:

- ghcr.io/<fork-owner>/save-it-app
- ghcr.io/<fork-owner>/save-it-nginx
- ghcr.io/<fork-owner>/save-it-extractor

If the repository has a secret named SAVE_IT_SIGNING_KEY_PEM, the publisher also
creates a GitHub Release tag save-it-<40-character-commit> containing
save-it-release.json and save-it-release.sig. The JSON binds the owner/repo,
source SHA, monotonic CI run sequence, migration-file fingerprint, and all
three immutable manifest digests. The signature covers the exact JSON bytes.
The updater verifies it with an operator-pinned **Ed25519** public key,
rejects cross-fork sources, unsigned/mutable image tags, rollback/downgrade
sequences and changed migration fingerprints.

Signed bootstrap tests verify the publisher's Ed25519 signature using the actual
OpenSSL verification command, including tampered assets, cross-fork manifests,
wrong signing keys, tag/revision mismatch and preexisting state rejection.
GitHub API authentication is not forwarded through redirects. Public release
asset redirects are limited to recognized HTTPS GitHub asset hosts.

**No secret means no signed manifest and no automatic updates.** GHCR publish
can still succeed, but the updater fails closed. An upstream fork cannot
replace an installation's source or key just by publishing a matching tag.
The present implementation supports **public** GitHub Release assets; private
fork release-asset authentication is intentionally not implemented.

## Initial operator setup (manual, outside this PR)

1. Select the exact fork and enable its trusted GitHub Actions publisher.
2. Generate a unique Ed25519 keypair **privately**. For example:
   openssl genpkey -algorithm Ed25519 -out signing-private.pem
   openssl pkey -in signing-private.pem -pubout -out ed25519-public.pem

   Store the private PEM only as the fork's encrypted GitHub Actions secret
   SAVE_IT_SIGNING_KEY_PEM. Never commit or copy that private key to the VPS.
   Install its corresponding public PEM under
   /etc/save-it-updater/ed25519-public.pem as a root-owned trusted file.
3. Verify the fork's GHCR packages and signed GitHub Release assets are
   accessible to the installation. The expected source is set in
   /etc/save-it-updater/config.json; see ops/save-it-updater.config.example.json.
   Keep that config and /var/lib/save-it-updater root-owned and private.
   Set guard_volume to the same name as SAVE_IT_UPDATE_GUARD_VOLUME in Compose.
   The guarded application and host updater must be installed together before
   enabling unattended updates. Existing unguarded installations require a
   separately supervised admission stop and drain for the first transition.
4. Supervise a one-time deployment of a **signed** release. Set the GHCR
   namespace and exact three digests in the untracked .env.ghcr file, verify
   the actual running images and Compose overlay, and confirm health/data
   compatibility. Do **not** bootstrap from a mere Git SHA or unverified
   existing local image. Run:

   sudo python3 scripts/save_it_updater.py \
     --config /etc/save-it-updater/config.json bootstrap \
     --tag save-it-<exact-40-character-commit>

   Bootstrap is intentionally a verification-only action: it records the
   signed, already-running release and does not recreate containers. When
   replacing an older unsigned deployment, first complete a separate,
   operator-approved transition to a signed release.
5. Inspect status/check without mutation:

   sudo python3 scripts/save_it_updater.py \
     --config /etc/save-it-updater/config.json status
   sudo python3 scripts/save_it_updater.py \
     --config /etc/save-it-updater/config.json check

6. Only after an explicit operator acceptance, install the example service
   and timer from ops/ with paths adapted to the installation. Enable with
   systemctl enable --now save-it-updater.timer. Disable unattended updates
   with systemctl disable --now save-it-updater.timer.

The timer runs at a randomized ~15-minute cadence. It never updates from an
unsigned manifest or an incompatible schema. The updater requires a working
Docker CLI, Compose v2 with !reset support, Python 3.12, and OpenSSL with
Ed25519 support. A failed request or missing key causes BLOCKED, not an update.

## Execution and fail-closed boundaries

- The update lock prevents overlapping transactions.
- Candidate image digests and linux/amd64 platform are verified after pull.
- Candidate and active application images must contain identical host updater,
  Compose and systemd-template files. Changes require an operator-reviewed
  host updater transition; image updates alone do not replace host scripts.
- The effective Compose configuration must match the current configuration
  in every field except the five application-service image references.
- The active containers must actually use the pinned image IDs, not merely
  reference stale tags. The current Redis container is never recreated.
- The shared guard defers while an API response is streaming. Once acquired,
  new API requests receive 503 while an atomic Redis queue check confirms no
  pending or reserved work. Unknown queue backends fail closed.
- Before changing containers, a loopback-only Nginx status probe must also
  confirm there are no active reads or writes other than the probe itself and
  no pending Nginx TCP send bytes.
- A persistent marker keeps new API requests blocked after updater interruption
  until recovery validates the active containers and removes the marker.
- The candidate application's guard is probed in an isolated container before
  cutover and the live application is probed again before traffic is reopened.
- Image cleanup is limited to explicit signed, fork-owned Save It image
  references that no running or stopped container is using. Shared image
  IDs, unidentified images, infrastructure/Redis, and other applications
  are not removed.
- Four HTTP endpoints, service health and app/worker/scheduler image IDs
  are checked after cutover. On failure, rollback is attempted while the
  original local images remain present.
- State and journal files use restrictive permissions and atomic replacement.
  Failure during cleanup does not undo a successfully committed release.
- Minimum Docker disk free space defaults to 4 GiB. Operators can require
  more with minimum_free_bytes in their local config.

Production acceptance must test the full downloader queue/worker lifecycle
before enabling the timer on a publicly accessible instance. An updater cannot replace
a data backup: a single SQLite-only checkpoint does not restore Redis, storage
or .env. Review migration and data-loss risks separately before deployment.

## Safety test matrix

CI executes deterministic tests for: fork isolation, manifest/schema
validation, Ed25519 tampering, rejection of mutable image references, no
downgrade, journal-protected cleanup, interrupt recovery, rollback failure
retaining the journal, cleanup safety, and NO_UPDATE behavior. Before enabling
on production, also run controlled end-to-end Docker tests for successful
cutover, failed cutover, power interruption, forced restart during cleanup,
queued jobs, actual registry pull, and non-owned image preservation.

This document does not grant permission to merge, install, enable, remove
legacy images, delete backups, or change production. Those are separate
operator-approved operations.
