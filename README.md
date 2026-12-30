<p align="center">
  <img src="docs/assets/save-it-banner.svg" alt="Save It — Save what matters" width="100%">
</p>

<p align="center">
  <strong>Analyze public media links. Choose a format. Save what matters.</strong><br>
  An open-source, self-hosted media companion built with Laravel and FastAPI.
</p>

<p align="center">
  <a href="https://github.com/mkaand/save-it/releases/latest"><img src="https://img.shields.io/github/v/release/mkaand/save-it?display_name=release&amp;style=flat-square&amp;color=c8ff3d" alt="Latest release"></a>
  <a href="https://github.com/mkaand/save-it/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/mkaand/save-it/ci.yml?branch=main&amp;style=flat-square&amp;label=CI" alt="CI status"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-c8ff3d?style=flat-square" alt="MIT license"></a>
  <a href="https://save.allmy.win"><img src="https://img.shields.io/badge/try-Save%20It-c8ff3d?style=flat-square" alt="Open Save It"></a>
</p>

<p align="center">
  <a href="https://save.allmy.win">Live application</a> ·
  <a href="docs/installation.md">Installation</a> ·
  <a href="https://github.com/mkaand/save-it/releases">Releases</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

## Meet Save It

Paste a supported public link to inspect its available media, choose an output, and
save it through a responsive web interface. Save It is designed for people who want
control of their own deployment without maintaining accounts in the application.
Available formats depend on the source and the public data it exposes.

- **Media choices:** inspect available images, video variants, audio formats, and
  thumbnails; supported collections can be prepared as ZIP files.
- **YouTube preparation:** merge compatible video and audio tracks or prepare MP3
  using the queue-backed worker.
- **Comfortable everywhere:** mobile-friendly pages, light/dark/system themes,
  recent fetches stored in the browser, and a version shown in the footer.
- **Self-hosted by design:** Docker Compose runs the app, extractor, Nginx, Redis,
  worker, and scheduler. Application storage remains under the operator's control.
- **Controlled delivery:** short-lived download references, allowlisted upstream
  hosts, bounded requests, and no need to expose the extractor or Redis publicly.

## Supported platforms

| Platform | Public media support |
| --- | --- |
| YouTube and Shorts | Video and audio formats, MP4 preparation, MP3, and thumbnails |
| X | Post images, videos, GIFs, quality options, and collection downloads |
| Instagram | Posts and reels, including supported image/video carousels |
| LinkedIn | Public posts and progressive public media |
| Pinterest | Public Pin images and videos; beta |
| TikTok | Public video; beta. Photo posts are not supported |
| Facebook | Supported public videos, reels, and share links |

A public URL does not guarantee that a provider will expose downloadable media.
Private, protected, login-required, and DRM-protected content is outside the supported
scope. Respect content owners' rights and the rules of each platform.

## Quick start

Requirements: Docker Engine, Docker Compose v2, and persistent storage for the
database and application files. To build from source:

```bash
git clone https://github.com/mkaand/save-it.git save-it
cd save-it
cp .env.example .env
docker compose build
docker compose run --rm --no-deps app php artisan key:generate --force
docker compose run --rm --no-deps app php artisan migrate --force
docker compose up -d
```

The default Compose setup publishes the application on `127.0.0.1:8099`. Configure
`APP_URL`, persistent mounts, reverse proxy, TLS, and access controls for your own
environment. Keep `.env` and `APP_KEY` private. For requirements and verification,
see the [installation guide](docs/installation.md).

## Releases and updates

The [latest release](https://github.com/mkaand/save-it/releases/latest) is the source
of the current version and release assets; the running application's footer shows its
installed version. GitHub Actions validates main before publishing immutable app,
Nginx, and extractor images to GHCR.

A signed updater is **opt-in** and requires an operator-controlled initial setup.
It verifies the release manifest and image digests and defers a transition while
protected work is active. Releases that change the database migration fingerprint or
host updater/Compose contract require operator review. See the
[signed updater guide](docs/transactional-updater.md),
[GHCR deployment guide](docs/ghcr-deployment.md), and
[upgrade and rollback guide](docs/upgrade-and-rollback.md).

## How it works

Laravel handles the interface and download delivery. An internal FastAPI extractor
normalizes supported public URLs and returns bounded metadata and allowlisted media
references. Redis coordinates queued work; FFmpeg handles supported preparation.
X uses the platform's web metadata endpoint with a generic alternative source when
needed. Upstream provider behavior can change without notice.

```text
Browser → Laravel + Nginx → Internal extractor → Public provider
                  ↘ Redis → Worker / scheduler
```

The extractor is not published as a host port. Download URLs use short-lived signed
references; delivery does not forward the visitor's cookies or authorization headers
to upstream media hosts. See the [extractor API contract](docs/extractor-api-v1.md)
and [download delivery guide](docs/download-delivery.md) for security boundaries.

## Development

The application uses Laravel 12, PHP 8.2+, Python 3.12, FastAPI, Redis, SQLite,
Docker Compose, Vite, and FFmpeg. CI covers PHP, Python, frontend, Docker builds,
and updater integration. The complete setup, checks, and provider-specific behavior
are documented here:

- [Installation](docs/installation.md)
- [Provider regression matrix](docs/provider-regression-matrix.md)
- [Extractor API v1](docs/extractor-api-v1.md)
- [Download delivery](docs/download-delivery.md)
- [Deployment runbook](docs/deployment-runbook.md)
- [Contributing](CONTRIBUTING.md)

## License and credits

Save It is available under the [MIT License](LICENSE). Platform names and marks
belong to their respective owners and do not imply endorsement or affiliation.
The project is maintained by [@mkaand](https://github.com/mkaand) with AI-assisted
development support from OpenAI ChatGPT and Codex.


### Administrator operational diagnostics

Daily and weekly operational emails include a detailed error log, submitted post URL
(with sensitive query keys, URL credentials and fragments removed or masked), provider,
operation, technical error, available HTTP statuses, request ID, application version,
and recovered X primary-source failures. Background preparation errors and incomplete
media streams are reported separately from aggregate operation totals. If a report
contains more than ten diagnostic events it also attaches all retained events as CSV.

Diagnostic records are private to the configured report recipient and stored in
`storage/app/private/operational-errors/` on the existing shared storage mount,
not the analytics database. They are capped at 1 MiB per UTC day (the report explicitly
flags truncated or unreadable journals) and cleaned by the existing scheduled cleanup
after 30 days. Previous aggregate-only errors and expired or malformed download tokens
may not have a recoverable source URL. No database migration or updater configuration
change is required. Email copies are subject to the recipient's own mailbox retention.
