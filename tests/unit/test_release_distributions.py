"""`tools/release.py` must upload distributions and nothing else.

`uv build` writes `dist/.gitignore` next to the artefacts. The release check used to treat
every entry in `dist/` as an artefact, so a fresh build failed with "built .gitignore, but the
version is 0.2.2" — a release that could not happen — and `twine check` would have been handed
the ignore file.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

RELEASE = Path(__file__).resolve().parents[2] / "tools" / "release.py"

WHEEL = Path("dist/querycleaner-0.2.2-py3-none-any.whl")
SDIST = Path("dist/querycleaner-0.2.2.tar.gz")


def _release() -> ModuleType:
    spec = importlib.util.spec_from_file_location("qc_release", RELEASE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_ignore_file_uv_writes_is_not_an_artefact() -> None:
    entries = [Path("dist/.gitignore"), WHEEL, SDIST]

    # Name order: `-py3` (0x2d) sorts before `.tar` (0x2e), so the wheel comes first.
    assert _release().distributions(entries) == [WHEEL, SDIST]


def test_a_stray_file_is_not_uploaded() -> None:
    # Anything that is not an sdist or a wheel would fail `twine check` for the wrong reason.
    entries = [Path("dist/notes.txt"), Path("dist/package.json"), WHEEL]

    assert _release().distributions(entries) == [WHEEL]


def test_an_empty_build_is_reported_as_empty() -> None:
    assert _release().distributions([Path("dist/.gitignore")]) == []
