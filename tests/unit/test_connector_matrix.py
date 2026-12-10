"""The documented server matrix must match the plan that actually runs it.

A compatibility table is only worth its maintenance cost if it breaks when it goes
stale. `docs/connectors.md#server-compatibility` names the images the live database
tests use; the `integration-db` job in `tools/ci/plan.yml` is the source of truth, and
`tools/ci/run.py` is what executes it on this machine (there is no hosted CI). This test
fails on either kind of drift:

- a server the plan exercises but the table does not document, and
- a server tag the table promises that the plan never runs.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PLAN = ROOT / "tools" / "ci" / "plan.yml"
DOC = ROOT / "docs" / "connectors.md"

#: Only the live database job; other jobs run against fixtures.
JOB = "integration-db"


def _job() -> dict[str, object]:
    plan = yaml.safe_load(PLAN.read_text(encoding="utf-8"))
    return plan["jobs"][JOB]


def _services() -> dict[str, str]:
    job = _job()
    services = job["services"]
    assert isinstance(services, dict)
    return {name: service["image"] for name, service in services.items()}


def _compatibility_section() -> str:
    text = DOC.read_text(encoding="utf-8")
    start = text.index("## Server compatibility")
    end = text.index("\n## ", start + 1)
    return text[start:end]


def _documented_images() -> set[str]:
    # Every container image tag named in the section, in any column.
    return set(re.findall(r"`([a-z][a-z0-9-]*:[0-9][\w.\-]*)`", _compatibility_section()))


def test_every_exercised_image_is_documented() -> None:
    documented = _documented_images()

    for name, image in _services().items():
        assert image in documented, (
            f"{JOB} exercises {name} via `{image}` but docs/connectors.md does not list it "
            "in the server compatibility table"
        )


def test_no_documented_image_is_unexercised() -> None:
    exercised = set(_services().values())

    for image in _documented_images() - exercised:
        raise AssertionError(
            f"docs/connectors.md claims `{image}` but {JOB} never runs it; either add the "
            "service to the plan or drop the claim"
        )


def test_the_plan_still_has_the_live_database_job() -> None:
    """A silent rename would make the two tests above vacuous."""
    services = _job()["services"]
    assert isinstance(services, dict)

    assert set(services) == {"postgres", "mysql"}
    # The container port is the part that matters; the runner publishes it on an
    # ephemeral host port so a local database on 5432 is not a conflict.
    assert services["postgres"]["container_port"] == 5432
    assert services["mysql"]["container_port"] == 3306
    assert services["postgres"]["health"]
    assert services["mysql"]["health"]


def test_the_documented_dsn_variables_match_the_plan() -> None:
    job = _job()
    env = job["env"]
    assert isinstance(env, dict)
    section = _compatibility_section()

    assert set(env) == {"QC_TEST_POSTGRES_DSN", "QC_TEST_MYSQL_DSN"}
    for name, template in env.items():
        # The DSN is wired to the service the runner started, not to a fixed port: a
        # placeholder that the runner cannot fill would be a dead test.
        service = re.search(r"\{(\w+)\}", str(template))
        assert service, f"{name} has no {{service}} placeholder: {template}"
        assert service.group(1) in job["services"]
        assert name in DOC.read_text(encoding="utf-8")
    assert "integration-db" in section


def test_the_runner_can_execute_the_plan() -> None:
    """The plan is only a source of truth if something reads it."""
    runner = ROOT / "tools" / "ci" / "run.py"

    assert runner.is_file()
    text = runner.read_text(encoding="utf-8")
    assert "plan.yml" in text
    assert "services" in text and "docker" in text
