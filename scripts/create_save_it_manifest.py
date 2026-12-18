#!/usr/bin/env python3
"""Produce a deterministic Save It release manifest; sign its exact bytes with Ed25519."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


def database_contract(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted((root / "database" / "migrations").rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix().encode()
        content = path.read_bytes()
        h.update(len(relative).to_bytes(4, "big"))
        h.update(relative)
        h.update(len(content).to_bytes(8, "big"))
        h.update(content)
    return h.hexdigest()


def build(repository: str, revision: str, sequence: int, digests: dict[str, str],
          root: Path) -> dict:
    repository = repository.lower()
    owner = repository.split("/")[0]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9][a-z0-9._-]{0,99}", repository):
        raise ValueError("Invalid repository identity")
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Invalid revision")
    if sequence < 1:
        raise ValueError("Invalid release sequence")
    images = {}
    for name in ("app", "nginx", "extractor"):
        digest = digests[name]
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
            raise ValueError(f"Invalid {name} manifest digest")
        images[name] = f"ghcr.io/{owner}/save-it-{name}@{digest}"
    return {
        "format": 1,
        "repository": repository,
        "revision": revision,
        "sequence": sequence,
        "database_contract": database_contract(root),
        "images": images,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--sequence", required=True, type=int)
    parser.add_argument("--app-digest", required=True)
    parser.add_argument("--nginx-digest", required=True)
    parser.add_argument("--extractor-digest", required=True)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    manifest = build(
        args.repository, args.revision, args.sequence,
        {"app": args.app_digest, "nginx": args.nginx_digest,
         "extractor": args.extractor_digest}, args.root,
    )
    args.output.write_bytes((json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode())


if __name__ == "__main__":
    main()
