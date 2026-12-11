#!/usr/bin/env python3
"""Build, verify and (optionally) publish the distribution — from this machine.

Publishing has two paths. `.github/workflows/release.yml` runs on a `v*` tag and uploads
through PyPI trusted publishing (GitHub OIDC — no token stored anywhere); this script is
the build/verify half it runs, and the whole path on a machine without Actions, where
`UV_PUBLISH_TOKEN` supplies the credential. The safety properties are the same on both:

* the tag and `pyproject.toml` must agree, so a mis-tagged release fails before building;
* the built artefact names must match the version, so a stale `dist/` cannot be uploaded;
* the metadata is validated with `twine check` before anything leaves the machine.

    uv run python tools/release.py --tag v0.3.0                 # build + verify only
    uv run python tools/release.py --tag v0.3.0 --publish        # upload to PyPI
    uv run python tools/release.py --tag v0.3.0 --publish --test # upload to TestPyPI

Publishing reads the token from `UV_PUBLISH_TOKEN` (never argv, so it does not appear in
the process list) and is a separate flag on purpose: building is safe to repeat, uploading
is not.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
TEST_INDEX = "https://test.pypi.org/legacy/"


class ReleaseError(Exception):
    """A precondition failed; nothing was published."""


def version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "([^"]+)"', text, re.MULTILINE)
    if match is None:
        raise ReleaseError("pyproject.toml has no top-level `version`")
    return match.group(1)


def check_tag(tag: str, declared: str) -> None:
    claimed = tag.removeprefix("v")
    if claimed != declared:
        raise ReleaseError(f"tag {tag} does not match pyproject version {declared}")
    head = subprocess.run(
        ["git", "tag", "--points-at", "HEAD"], cwd=ROOT, capture_output=True, text=True
    ).stdout.split()
    if tag not in head:
        raise ReleaseError(f"tag {tag} does not point at HEAD; release the tagged commit")


def distributions(paths: list[Path]) -> list[Path]:
    """The distributions in `dist/`, in name order.

    `uv build` also writes `dist/.gitignore` (containing `*`, so the directory stays out of
    git even where `dist/` is not ignored). Treating every entry as an artefact made the
    version check fail on a fresh build — "built .gitignore, but the version is 0.2.2" — and
    would have handed `.gitignore` to `twine check`. The suffix filter is the fix, not a
    workaround: only an sdist or a wheel is something to upload.
    """
    return sorted(path for path in paths if path.name.endswith((".whl", ".tar.gz")))


def build(declared: str) -> list[Path]:
    if DIST.exists():
        shutil.rmtree(DIST)
    subprocess.run(["uv", "build"], cwd=ROOT, check=True)
    artefacts = distributions(list(DIST.iterdir()))
    if not artefacts:
        raise ReleaseError("`uv build` produced no .whl or .tar.gz in dist/")

    expected = f"querycleaner-{declared}"
    for artefact in artefacts:
        if not artefact.name.startswith(expected):
            raise ReleaseError(f"built {artefact.name}, but the version is {declared}")
    subprocess.run(["uvx", "twine", "check", *map(str, artefacts)], cwd=ROOT, check=True)
    return artefacts


def publish(test: bool) -> None:
    if not os.environ.get("UV_PUBLISH_TOKEN"):
        raise ReleaseError(
            "UV_PUBLISH_TOKEN is not set; the token is read from the environment so it "
            "stays out of the process list and shell history"
        )
    command = ["uv", "publish"]
    if test:
        command += ["--index-url", TEST_INDEX]
    subprocess.run(command, cwd=ROOT, check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and publish querycleaner.")
    parser.add_argument("--tag", required=True, help="the release tag, e.g. v0.3.0")
    parser.add_argument("--publish", action="store_true", help="upload after verifying")
    parser.add_argument("--test", action="store_true", help="publish to TestPyPI")
    args = parser.parse_args(argv)

    try:
        declared = version()
        check_tag(args.tag, declared)
        artefacts = build(declared)
        print(f"[release] {declared}: {', '.join(a.name for a in artefacts)}")
        if args.publish:
            publish(args.test)
            print(f"[release] published {declared} to {'TestPyPI' if args.test else 'PyPI'}")
        else:
            print("[release] verified only; pass --publish to upload")
    except (ReleaseError, subprocess.CalledProcessError) as error:
        print(f"[release] {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
