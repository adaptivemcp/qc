"""The conformance adoption plan must stay executable, not decorative.

`docs/conformance.md` commits to a harness invocation, a baseline path and a blocking
gate. The plan is only worth writing down if the pieces it names exist and still parse, so
this checks:

- the baseline file is where the plan says, and is valid in the harness's schema;
- the documented invocation names the harness and the baseline;
- the local verification plan (`tools/ci/plan.yml`) has a conformance job that runs the
  script, and the script actually invokes the harness with the baseline;
- the pin is explicit (an unpinned `npx` is not reproducible evidence) and identical in
  the docs, the plan and the script;
- the roadmap still points at the plan.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PLAN = ROOT / "docs" / "conformance.md"
BASELINE = ROOT / "tools" / "conformance" / "conformance-baseline.yml"
PROXY = ROOT / "tools" / "conformance" / "bearer_proxy.py"
RUNNER = ROOT / "tools" / "conformance" / "run.sh"
PLAN_YML = ROOT / "tools" / "ci" / "plan.yml"
ROADMAP = ROOT / "docs" / "roadmap.md"

HARNESS = "@modelcontextprotocol/conformance"


def _plan() -> str:
    return PLAN.read_text(encoding="utf-8")


def test_the_baseline_exists_where_the_plan_says() -> None:
    assert BASELINE.is_file()
    assert "tools/conformance/conformance-baseline.yml" in _plan()


def test_the_baseline_uses_the_harness_schema() -> None:
    baseline = yaml.safe_load(BASELINE.read_text(encoding="utf-8"))

    assert isinstance(baseline, dict)
    assert set(baseline) <= {"server", "client"}
    for mode, entries in baseline.items():
        assert isinstance(entries, list), mode
        for entry in entries:
            assert isinstance(entry, str)
            # `<scenario>` or `<scenario>:<check-id>`; a space after the colon is YAML
            # for a mapping and is rejected by the harness.
            assert " " not in entry, entry


def test_the_documented_invocation_names_the_harness_and_baseline() -> None:
    plan = _plan()

    assert f"{HARNESS} server" in plan
    assert "--url" in plan
    assert "--expected-failures tools/conformance/conformance-baseline.yml" in plan


def test_the_harness_is_pinned_to_a_version() -> None:
    plan = _plan()

    pins = re.findall(rf"{re.escape(HARNESS)}@(\d+\.\d+\.\d+)", plan)
    assert pins, "the plan must pin a harness version; a floating npx is not evidence"
    assert len(set(pins)) == 1, f"one pin, not {sorted(set(pins))}"


def test_the_local_plan_has_a_blocking_conformance_job() -> None:
    """The documented gate must be the job that actually runs, not a snippet of one."""
    plan = yaml.safe_load(PLAN_YML.read_text(encoding="utf-8"))
    job = plan["jobs"]["conformance"]

    assert "checks" in job["needs"]
    commands = [step["run"] for step in job["steps"] if "run" in step]
    assert any("tools/conformance/run.sh" in command for command in commands)
    # There is no advisory escape hatch in the local plan: a job either passes or the run
    # fails. `allow_failure` exists only so a future change cannot quietly add one.
    assert "allow_failure" not in job

    script = RUNNER.read_text(encoding="utf-8")
    assert HARNESS in script
    assert "--expected-failures" in script
    assert "tools/conformance/conformance-baseline.yml" in script

    # One pin everywhere: the doc, the plan and the script must name the same harness, or
    # the evidence was produced by a version nobody can reproduce.
    pins = set(re.findall(rf"{re.escape(HARNESS)}@(\d+\.\d+\.\d+)", _plan() + script))
    assert len(pins) == 1, f"one harness pin across docs and script, not {sorted(pins)}"


def test_the_plan_names_the_proxy_that_exists() -> None:
    plan = _plan()

    # QC's HTTP transport requires auth and the harness has no header option, so the plan
    # is only executable if the proxy it names is actually there.
    assert "require_auth" in plan
    assert "tools/conformance/bearer_proxy.py" in plan
    assert PROXY.is_file()


def test_the_baseline_records_the_first_real_run() -> None:
    baseline = yaml.safe_load(BASELINE.read_text(encoding="utf-8"))["server"]
    plan = _plan()

    # Populated, not aspirational: the run is cited, and the entries are the harness's ids.
    assert len(baseline) >= 15
    assert len(set(baseline)) == len(baseline)
    assert "11 passed" in plan
    assert "resources-read-text" in baseline


def test_the_fixed_capability_defect_is_recorded_as_an_omission() -> None:
    baseline = yaml.safe_load(BASELINE.read_text(encoding="utf-8"))["server"]
    plan = _plan()

    # qc#46 fixed the advertisement; logging and completions stay baselined as accepted
    # omissions (optional in MCP, and QC's tools never ask the client for anything).
    assert "logging-set-level" in baseline
    assert "completion-complete" in baseline
    assert "#46" in plan
    assert "zero unexpected failures" in plan


def test_the_roadmap_points_at_the_plan() -> None:
    roadmap = ROADMAP.read_text(encoding="utf-8")

    assert "conformance.md" in roadmap
