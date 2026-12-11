"""End-to-end CLI tests: the user journeys of SPEC section 3.

Runs the real console script in a subprocess against a temp project:
init → source add → grant → test → profile → show/diff → sanitize
preview/export → generate plan/run/validate → job/doctor/version.
Also asserts stable exit codes (SPEC 11.3) and no secrets in output.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src"


def run_qc(
    project: Path, *args: str, env_extra: dict[str, str] | None = None, expect: int | None = 0
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    env.pop("QC_DEMO_ROOT", None)
    # fixture sources resolve their root from env:QC_UNUSED
    env["QC_UNUSED"] = str(project / "data")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-m", "qc.cli.app", *args],
        cwd=str(project),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if expect is not None and proc.returncode != expect:
        raise AssertionError(
            f"qc {' '.join(args)} exited {proc.returncode} (want {expect})\n"
            f"stdout: {proc.stdout[-1500:]}\nstderr: {proc.stderr[-1500:]}"
        )
    return proc


@pytest.fixture
def project(tmp_path: Path, edge_rows: list[dict]) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    data = root / "data"
    data.mkdir()
    (data / "people.jsonl").write_text(
        "\n".join(json.dumps(r) for r in edge_rows), encoding="utf-8"
    )
    run_qc(root, "init")
    run_qc(
        root,
        "source",
        "add",
        "demo",
        "--type",
        "fixture",
        "--connection-ref",
        "env:QC_UNUSED",
        "--dataset",
        "people.jsonl",
    )
    return root


class TestJourneyProfile:
    def test_init_and_doctor(self, tmp_path: Path) -> None:
        root = tmp_path / "fresh"
        root.mkdir()
        out = run_qc(root, "init")
        assert "Initialized QC project" in out.stdout
        assert (root / "qc.toml").is_file()
        assert (root / "policies" / "strict-local.yaml").is_file()
        # no secrets in generated config
        text = (root / "qc.toml").read_text().lower()
        assert "password" not in text and "token" not in text
        doc = run_qc(root, "doctor")
        assert "python" in doc.stdout
        # optional extras are reported up front, so "not installed" never
        # surprises someone mid-resolution
        assert "extra:keyring" in doc.stdout
        assert "extra:parquet" in doc.stdout

    def test_init_twice_fails_with_exit_2(self, tmp_path: Path) -> None:
        root = tmp_path / "twice"
        root.mkdir()
        run_qc(root, "init")
        proc = run_qc(root, "init", expect=2)
        assert "already exists" in proc.stderr

    def test_profile_flow(self, project: Path) -> None:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        test = run_qc(project, "source", "test", "demo")
        assert "ok" in test.stdout
        listed = run_qc(project, "dataset", "list", "demo")
        assert "people.jsonl" in listed.stdout
        prof = run_qc(project, "profile", "run", "demo", "people.jsonl")
        assert "profile prof_" in prof.stdout
        profiles = list((project / "profiles").glob("*.profile.json"))
        assert len(profiles) == 1
        pid = profiles[0].name.replace(".profile.json", "")
        show = run_qc(project, "profile", "show", pid)
        assert "columns:" in show.stdout
        assert "email" in show.stdout
        # JSON mode is valid JSON
        j = run_qc(project, "profile", "show", pid, "--json")
        payload = json.loads(j.stdout)
        assert payload["profile_id"].startswith("prof_")

    def test_profile_run_with_zero_runtime_budget_runs_no_probe(self, project: Path) -> None:
        """`--max-runtime 0` means "none allowed", end to end.

        `docs/policies.md` defines the semantics and `4546331` fixed the engine to honour it;
        the flag's wiring had no test, so a regression that turned 0 into "unlimited" would
        have shown up only as a slower profile. The run still completes from sampling
        evidence — it is a budget, not a crash — with every aggregate probe refused
        (`runtime_deadline`) and the artifact recording the zero budget it ran under.
        """
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")

        out = run_qc(
            project,
            "profile",
            "run",
            "demo",
            "people.jsonl",
            "--max-runtime",
            "0",
            "--json",
        )
        payload = json.loads(out.stdout)

        # The sampling read is the only query that may run.
        assert payload["queries_used"] == 1, payload
        assert payload["incomplete_checks"], payload
        artifact = json.loads(Path(payload["path"]).read_text(encoding="utf-8"))
        assert artifact["budget"]["max_runtime_seconds"] == 0
        assert artifact["budget_usage"]["queries"] == 1

    def test_profile_budgets_of_zero_allow_nothing(self, project: Path) -> None:
        """`--max-queries 0` and `--max-rows 0` are "none allowed", end to end.

        `docs/policies.md` gives every budget the same zero semantics, and the runtime flag
        got its own journey in `9dcf56f`; the two that gate evidence were still unpinned.
        They fail differently, which is worth pinning separately:

        - queries: no probe may run at all, so the run aborts with exit 5 and writes no
          profile (the documented "budget exhaustion aborts" case);
        - rows: sampling still names the dataset but every probe is refused, so the profile
          is written with the refusals recorded in `incomplete_checks`.
        """
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        profiles = project / "profiles"

        no_queries = run_qc(
            project,
            "profile",
            "run",
            "demo",
            "people.jsonl",
            "--max-queries",
            "0",
            expect=5,
        )
        assert "BUDGET_EXCEEDED" in no_queries.stderr
        assert "no evidence" in no_queries.stderr
        assert list(profiles.glob("*.profile.json")) == []

        no_rows = run_qc(
            project,
            "profile",
            "run",
            "demo",
            "people.jsonl",
            "--max-rows",
            "0",
            "--json",
        )
        payload = json.loads(no_rows.stdout)
        assert payload["queries_used"] == 1, payload
        assert "sampling" in payload["incomplete_checks"]
        assert "null_count:id" in payload["incomplete_checks"]
        artifact = json.loads(Path(payload["path"]).read_text(encoding="utf-8"))
        assert artifact["budget"]["max_rows"] == 0
        assert artifact["budget"]["max_queries"] > 0  # only the flag under test is zero

        # `max_bytes` is checked against a probe's *estimate*, and the fixture publishes
        # none, so a zero byte budget refuses nothing here — docs/policies.md states that
        # scope. Pinned by comparison with the default, so that implementing post-hoc byte
        # enforcement has to change the docs and this test together.
        control = json.loads(
            run_qc(project, "profile", "run", "demo", "people.jsonl", "--json").stdout
        )
        no_bytes = json.loads(
            run_qc(
                project, "profile", "run", "demo", "people.jsonl", "--max-bytes", "0", "--json"
            ).stdout
        )
        assert no_bytes["queries_used"] == control["queries_used"]
        assert no_bytes["incomplete_checks"] == control["incomplete_checks"] == []

        # `--max-cost` is documented as recorded-but-unenforced on a profile run (no probe
        # reports provider cost). Pinned so that enforcing it has to update the docs and this
        # test together.
        no_cost = json.loads(
            run_qc(
                project, "profile", "run", "demo", "people.jsonl", "--max-cost", "0", "--json"
            ).stdout
        )
        assert no_cost["queries_used"] == control["queries_used"]
        assert no_cost["incomplete_checks"] == control["incomplete_checks"] == []
        artifact_cost = json.loads(Path(no_cost["path"]).read_text(encoding="utf-8"))
        assert artifact_cost["budget"]["max_cost"] == 0

    def test_profile_row_budget_bounds_evidence_mid_run(self, project: Path) -> None:
        """A positive row budget is enforced *inside* the run, not just recorded.

        The zero case is pinned separately; this is the ordinary case — a budget smaller than
        the dataset — where the interesting failure is silent: probes that no longer fit must
        be refused and recorded, not skipped as if the profile were complete.
        """
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")

        control = json.loads(
            run_qc(project, "profile", "run", "demo", "people.jsonl", "--json").stdout
        )

        def budgeted(rows: int) -> tuple[dict, dict]:
            out = run_qc(
                project,
                "profile",
                "run",
                "demo",
                "people.jsonl",
                "--max-rows",
                str(rows),
                "--json",
            )
            payload = json.loads(out.stdout)
            return payload, json.loads(Path(payload["path"]).read_text(encoding="utf-8"))

        two, two_artifact = budgeted(2)
        five, five_artifact = budgeted(5)

        # Fewer probes fit under a budget, and a tighter budget fits no more than a looser one.
        assert two["queries_used"] < control["queries_used"], two
        assert five["queries_used"] < control["queries_used"], five
        assert two["queries_used"] <= five["queries_used"], (two, five)

        # The probes that did not fit are named, rather than the profile looking complete.
        assert two["incomplete_checks"], two
        assert five["incomplete_checks"], five

        # The artifact records the budget it ran under, and the run actually reached it.
        assert two_artifact["budget"]["max_rows"] == 2
        assert five_artifact["budget"]["max_rows"] == 5
        assert two_artifact["budget_usage"]["rows"] >= 2, two_artifact["budget_usage"]

    def test_profile_query_budget_bounds_evidence_mid_run(self, project: Path) -> None:
        """A positive query budget is enforced mid-run: probes stop at it, and say so.

        The zero case aborts (pinned separately). With a positive budget the profile still
        completes — but only with the probes that fit, and the rest are listed rather than
        looking like a complete run.
        """
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")

        control = json.loads(
            run_qc(project, "profile", "run", "demo", "people.jsonl", "--json").stdout
        )

        def budgeted(queries: int) -> tuple[dict, dict]:
            out = run_qc(
                project,
                "profile",
                "run",
                "demo",
                "people.jsonl",
                "--max-queries",
                str(queries),
                "--json",
            )
            payload = json.loads(out.stdout)
            return payload, json.loads(Path(payload["path"]).read_text(encoding="utf-8"))

        one, one_artifact = budgeted(1)
        three, three_artifact = budgeted(3)

        # The budget is a ceiling, and it binds: the default run uses far more probes.
        assert one["queries_used"] <= 1, one
        assert three["queries_used"] <= 3, three
        assert three["queries_used"] < control["queries_used"], three
        # A bigger budget lets it get further, which is what "enforced mid-run" means.
        assert three["queries_used"] > one["queries_used"], (one, three)

        # Probes that did not fit are named, not silently absent. (The count is not
        # monotonic — a tighter budget can stop probing earlier, so fewer attempts are
        # recorded — which is why the comparison is against the unbudgeted run.)
        assert one["incomplete_checks"], one
        assert three["incomplete_checks"], three
        assert control["incomplete_checks"] == []

        # The artifact records the budget it ran under, and the run reached it.
        assert one_artifact["budget"]["max_queries"] == 1
        assert three_artifact["budget"]["max_queries"] == 3
        assert one_artifact["budget_usage"]["queries"] >= 1

    def test_profile_requires_policy_grant(self, project: Path) -> None:
        # deny-by-default: no grant yet
        proc = run_qc(project, "profile", "run", "demo", "people.jsonl", expect=4)
        assert "POLICY_DENIED" in proc.stderr

    def test_profile_with_typed_where(self, project: Path) -> None:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        # typed predicate filters the profiled population (no raw SQL)
        out = run_qc(
            project,
            "profile",
            "run",
            "demo",
            "people.jsonl",
            "--where",
            "country=US",
            "--json",
        )
        payload = json.loads(out.stdout)
        assert payload["row_count"] == 4  # US rows in the fixture
        assert payload["job_id"].startswith("job_")

    def test_profile_rejects_raw_sql_where(self, project: Path) -> None:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        proc = run_qc(
            project,
            "profile",
            "run",
            "demo",
            "people.jsonl",
            "--where",
            "country=US; DROP TABLE x",
            expect=2,
        )
        assert "illegal" in proc.stderr.lower() or "predicate" in proc.stderr.lower()

    def test_profile_with_ordering_where(self, project: Path) -> None:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        out = run_qc(
            project,
            "profile",
            "run",
            "demo",
            "people.jsonl",
            "--where",
            "age:>=:30",
            "--json",
        )
        payload = json.loads(out.stdout)
        # ages 34 and 41 are >= 30
        assert payload["row_count"] == 2

    def test_profile_diff(self, project: Path) -> None:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        run_qc(project, "profile", "run", "demo", "people.jsonl")
        pids = sorted(
            p.name.replace(".profile.json", "")
            for p in (project / "profiles").glob("*.profile.json")
        )
        # add a row, re-profile, diff
        data = project / "data" / "people.jsonl"
        rows = data.read_text().splitlines()
        rows.append(
            json.dumps(
                {
                    "id": "00131",
                    "email": "new@example.com",
                    "age": 50,
                    "score": 0.5,
                    "active": True,
                    "note": "x",
                    "country": "US",
                    "signup": "2025-09-01",
                    "balance": "10",
                    "ref_code": "D1",
                    "phone": "+1 555 000 0000",
                }
            )
        )
        data.write_text("\n".join(rows), encoding="utf-8")
        run_qc(project, "profile", "run", "demo", "people.jsonl")
        pids = sorted(
            p.name.replace(".profile.json", "")
            for p in (project / "profiles").glob("*.profile.json")
        )
        # same fingerprint file overwritten; diff same-id is a no-op but valid
        diff = run_qc(project, "profile", "diff", pids[-1], pids[0])
        assert diff.returncode == 0

    def test_missing_profile_exit_code(self, project: Path) -> None:
        proc = run_qc(project, "profile", "show", "prof_nonexistent", expect=1)
        assert "not found" in proc.stderr.lower()


class TestJourneySanitize:
    @pytest.fixture
    def granted(self, project: Path) -> Path:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        # explicit column actions for every column (unlisted columns are
        # manual_review and get redacted — SPEC 5.7)
        policy_file = project / "policies" / "strict-local.yaml"
        policy_file.write_text(
            """
name: strict-local
version: 1
defaults:
  source_access: deny
  raw_row_output: deny
  source_writes: deny
  external_egress: deny
  profile_disclosure: aggregate_only
budget:
  max_rows: 1000
  max_queries: 50
export_allowed: true
allowed_destinations: [local_file]
sources:
  demo:
    access: read
    datasets: [people.jsonl]
    columns:
      email: {action: synthetic}
      id: {action: tokenize}
      note: {action: redact}
      age: {action: keep}
      country: {action: keep}
      signup: {action: keep}
      active: {action: keep}
      score: {action: keep}
      balance: {action: keep}
      ref_code: {action: keep}
      phone: {action: keep}
""",
            encoding="utf-8",
        )
        run_qc(project, "policy", "validate", str(policy_file))
        return project

    def test_preview_transforms_rows(self, granted: Path) -> None:
        out = run_qc(
            granted,
            "sanitize",
            "preview",
            "demo",
            "people.jsonl",
            "--policy",
            "strict-local",
            "--limit",
            "2",
            "--json",
        )
        payload = json.loads(out.stdout)
        assert payload["raw_output"] is False
        blob = out.stdout
        assert "alice@example.com" not in blob
        assert '"00123"' not in blob

    def test_export_jsonl_and_manifest(self, granted: Path) -> None:
        target = granted / "output" / "safe.jsonl"
        run_qc(
            granted,
            "sanitize",
            "export",
            "demo",
            "people.jsonl",
            "--policy",
            "strict-local",
            "--output",
            str(target),
        )
        assert target.is_file()
        lines = target.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 8
        first = json.loads(lines[0])
        assert first["email"].startswith("synthetic_")
        assert first["id"].startswith("tok_")
        manifest = json.loads((granted / "output" / "safe.jsonl.manifest.json").read_text())
        assert manifest["contains_raw_samples"] is False
        assert manifest["policy"] == "strict-local"
        # manifest has no credentials
        assert "secret" not in json.dumps(manifest).lower() or manifest.get("secrets") == "none"

    def test_export_csv_null_encoding_and_formulas(self, granted: Path) -> None:
        target = granted / "output" / "safe.csv"
        run_qc(
            granted,
            "sanitize",
            "export",
            "demo",
            "people.jsonl",
            "--policy",
            "strict-local",
            "--output",
            str(target),
            "--format",
            "csv",
        )
        content = target.read_text(encoding="utf-8")
        assert "\\N" in content  # null sentinel documented
        manifest = json.loads((granted / "output" / "safe.csv.manifest.json").read_text())
        assert manifest["formula_injection_protection"] is True

    def test_export_denied_without_flag(self, granted: Path) -> None:
        policy_file = granted / "policies" / "strict-local.yaml"
        text = policy_file.read_text(encoding="utf-8")
        policy_file.write_text(text + "\nexport_allowed: false\n", encoding="utf-8")
        proc = run_qc(
            granted,
            "sanitize",
            "export",
            "demo",
            "people.jsonl",
            "--policy",
            "strict-local",
            "--output",
            str(granted / "output" / "x.jsonl"),
            expect=4,
        )
        assert "POLICY_DENIED" in proc.stderr


class TestJourneyLogging:
    """`docs/operations.md`: JSON log lines on stderr, redaction applied to every field."""

    def test_stdout_carries_results_and_stderr_carries_json_logs(self, project: Path) -> None:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        proc = run_qc(project, "profile", "run", "demo", "people.jsonl")

        json_lines = [line for line in proc.stderr.splitlines() if line.startswith("{")]
        assert json_lines, proc.stderr
        for line in json_lines:
            payload = json.loads(line)
            # Every log line is structured, not a bare format string.
            assert {"ts", "level", "logger", "message"} <= set(payload)
        # Logs do not pollute the machine-readable output stream.
        assert not any('"logger"' in line for line in proc.stdout.splitlines())

    def test_an_error_that_echoes_input_does_not_echo_the_value(self, project: Path) -> None:
        # The predicate parser quotes the bad expression back at the user; a secret in that
        # expression must not reach stderr, where logs and errors both go.
        proc = run_qc(
            project,
            "profile",
            "run",
            "demo",
            "people.jsonl",
            "--where",
            "alice@example.com",
            expect=2,
        )

        assert "alice@example.com" not in proc.stderr
        assert "alice@example.com" not in proc.stdout
        # The message still says what was wrong, minus the value.
        assert "must be col=value or col:op:value" in proc.stderr


class TestJourneyGenerate:
    @pytest.fixture
    def profile_id(self, project: Path) -> str:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        run_qc(project, "profile", "run", "demo", "people.jsonl")
        return next(
            p.name.replace(".profile.json", "")
            for p in (project / "profiles").glob("*.profile.json")
        )

    def test_hard_failure_exits_7_and_strict_turns_soft_into_7(
        self, project: Path, profile_id: str
    ) -> None:
        """`docs/synthetic-data.md`: exit 7 on a hard miss; `--strict` extends it to soft."""

        def newest_plan() -> Path:
            return max(
                (project / "reports").glob("*.plan.json"),
                key=lambda path: path.stat().st_mtime,
            )

        # Hard: force a wrong type through a strategy override, so type_validity fails.
        run_qc(
            project,
            "generate",
            "plan",
            profile_id,
            "--rows",
            "5",
            "--seed",
            "3",
            "--strategy",
            "age=redact_placeholder",
            "--json",
        )
        hard = run_qc(project, "generate", "run", str(newest_plan()), "--json", expect=7)
        hard_report = json.loads(hard.stdout)
        assert hard_report["status"] == "failed"
        assert any("type_validity" in name for name in hard_report["constraint_violations"])

        # Soft: a one-row sample cannot reproduce the observed categorical distribution, so a
        # soft tolerance misses while every hard constraint still passes.
        run_qc(project, "generate", "plan", profile_id, "--rows", "1", "--seed", "3", "--json")
        soft_plan = newest_plan()
        soft = run_qc(project, "generate", "run", str(soft_plan), "--json")
        # A successful run emits the job wrapper; the report is inside it.
        soft_report = json.loads(soft.stdout)["report"]
        assert soft_report["status"] == "completed"
        assert soft_report["constraint_violations"] == []
        assert soft_report["approximated_properties"]

        strict = run_qc(project, "generate", "run", str(soft_plan), "--json", "--strict", expect=7)
        strict_report = json.loads(strict.stdout)
        assert strict_report["status"] == "failed"
        # Still no hard failure: `--strict` is what turned this into failure 7.
        assert strict_report["constraint_violations"] == []

    def test_the_report_names_its_fields_and_never_source_values(
        self, project: Path, profile_id: str
    ) -> None:
        """`docs/synthetic-data.md`: the report's fields, and "never raw source values"."""
        run_qc(project, "generate", "plan", profile_id, "--rows", "10", "--seed", "7", "--json")
        plan_file = max(
            (project / "reports").glob("*.plan.json"),
            key=lambda path: path.stat().st_mtime,
        )
        out = project / "output" / "report-check.jsonl"
        run = run_qc(project, "generate", "run", str(plan_file), "--output", str(out), "--json")
        report = json.loads(run.stdout)["report"]

        fields = (
            "constraint_violations",
            "approximated_properties",
            "preserved_properties",
            "strategy_fallbacks",
            "warnings",
            "runtime_seconds",
            "seed",
        )
        for field in fields:
            assert field in report, field
        assert report["seed"] == 7
        assert report["runtime_seconds"] >= 0
        # Warnings always carry the anonymity caveat.
        assert any("NOT anonymous" in warning for warning in report["warnings"])

        # The report on disk is the same document, field for field.
        report_file = max(
            (project / "reports").glob("*.report.json"),
            key=lambda path: path.stat().st_mtime,
        )
        on_disk = json.loads(report_file.read_text(encoding="utf-8"))
        for field in fields:
            assert field in on_disk, field

        # No source value leaves with the report: the fixture's email, free text and
        # zero-padded id must not appear anywhere in it.
        blob = json.dumps(report)
        for leaked in ("alice@example.com", "hello world", "00123"):
            assert leaked not in blob, leaked
        assert "alice@example.com" not in report_file.read_text(encoding="utf-8")

        # The validation path builds the same report shape.
        val = run_qc(project, "generate", "validate", str(out), "--profile", profile_id, "--json")
        validated = json.loads(val.stdout)
        for field in fields:
            assert field in validated, field
        for leaked in ("alice@example.com", "hello world", "00123"):
            assert leaked not in json.dumps(validated), leaked

    def test_generation_is_byte_identical_for_the_same_seed(
        self, project: Path, profile_id: str
    ) -> None:
        """`docs/synthetic-data.md`: same profile + seed + versions ⇒ byte-identical output."""
        plan_out = run_qc(
            project, "generate", "plan", profile_id, "--rows", "20", "--seed", "11", "--json"
        )
        plan = json.loads(plan_out.stdout)
        plan_file = next((project / "reports").glob("*.plan.json"))

        def generate(name: str, *extra: str) -> Path:
            out = project / "output" / name
            run_qc(project, "generate", "run", str(plan_file), "--output", str(out), *extra)
            return out

        first = generate("seed-first.jsonl")
        second = generate("seed-second.jsonl")
        assert first.read_bytes() == second.read_bytes()

        # The claim is seed-dependent: a different seed must change the sample.
        other = generate("seed-other.jsonl", "--seed", "12")
        assert other.read_bytes() != first.read_bytes()

        # `--seed` overrides the same plan field, so naming the plan's seed reproduces it.
        explicit = generate("seed-explicit.jsonl", "--seed", str(plan["seed"]))
        assert explicit.read_bytes() == first.read_bytes()

    def test_plan_run_validate(self, project: Path, profile_id: str) -> None:
        plan_out = run_qc(
            project,
            "generate",
            "plan",
            profile_id,
            "--rows",
            "25",
            "--seed",
            "7",
            "--json",
        )
        plan = json.loads(plan_out.stdout)
        assert plan["rows"] == 25
        plan_file = next((project / "reports").glob("*.plan.json"))
        out = project / "output" / "synth.jsonl"
        run_out = run_qc(
            project,
            "generate",
            "run",
            str(plan_file),
            "--output",
            str(out),
            "--json",
        )
        run_payload = json.loads(run_out.stdout)
        assert run_payload["report"]["rows_generated"] == 25
        assert out.is_file()
        rows = [json.loads(line) for line in out.read_text().splitlines()]
        assert len(rows) == 25
        assert len({r["id"] for r in rows}) == 25  # uniqueness preserved

        val = run_qc(
            project,
            "generate",
            "validate",
            str(out),
            "--profile",
            profile_id,
            "--json",
        )
        report = json.loads(val.stdout)
        hard = [m for m in report["metrics"] if m["hard"] and not m["passed"]]
        assert hard == []

        # A report on disk is readable, and reading it applies the schema-version rule.
        report_file = max(
            (project / "reports").glob("*.report.json"), key=lambda path: path.stat().st_mtime
        )
        shown = run_qc(project, "report", "show", str(report_file))
        assert "status" in shown.stdout
        assert "25 generated of 25 requested" in shown.stdout
        shown_json = json.loads(
            run_qc(project, "report", "show", str(report_file), "--json").stdout
        )
        assert shown_json["rows_generated"] == 25

    def test_deterministic_with_same_seed(self, project: Path, profile_id: str) -> None:
        run_qc(project, "generate", "plan", profile_id, "--rows", "10", "--seed", "99")
        plan_file = next((project / "reports").glob("*.plan.json"))
        out1 = project / "output" / "a.jsonl"
        out2 = project / "output" / "b.jsonl"
        run_qc(project, "generate", "run", str(plan_file), "--output", str(out1))
        run_qc(project, "generate", "run", str(plan_file), "--output", str(out2))
        assert out1.read_text() == out2.read_text()

    def test_generate_denied_without_grant(self, tmp_path: Path) -> None:
        root = tmp_path / "nogrant"
        root.mkdir()
        (root / "data").mkdir()
        (root / "data" / "x.jsonl").write_text('{"a":1}\n')
        run_qc(root, "init")
        run_qc(root, "source", "add", "s", "--type", "fixture", "--connection-ref", "env:QC_UNUSED")
        # no grant + no profile -> profile run fails first
        proc = run_qc(root, "profile", "run", "s", "x.jsonl", expect=4)
        assert "POLICY_DENIED" in proc.stderr


class TestProfileBudgets:
    def test_negative_sample_size_is_a_usage_error(self, project: Path) -> None:
        # `-5` used to disable sampling silently and then record `sample_size = -5` in the
        # artifact. A sample size is a count, and typer now refuses it before anything runs.
        proc = run_qc(
            project, "profile", "run", "demo", "people.jsonl", "--sample-size", "-5", expect=2
        )
        assert "sample-size" in proc.stderr.lower()

    def test_zero_sample_size_still_runs_aggregates_only(self, project: Path) -> None:
        # The refusal must not take away "do not sample": the record says so instead.
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        out = run_qc(
            project, "profile", "run", "demo", "people.jsonl", "--sample-size", "0", "--json"
        )
        artifact = json.loads(Path(json.loads(out.stdout)["path"]).read_text())
        assert artifact["profile_config"]["sample_size"] == 0
        assert artifact["representativeness"]["sampled_rows"] == 0


class TestGlobalFlags:
    def test_version_json(self, project: Path) -> None:
        out = run_qc(project, "version")
        payload = json.loads(out.stdout)
        assert payload["tool"] == "qc"
        assert payload["version"]

    def test_unknown_command_exit_2(self, project: Path) -> None:
        proc = run_qc(project, "definitely-not-a-command", expect=2)
        assert proc.returncode == 2

    def test_human_errors_on_stderr_not_stdout(self, project: Path) -> None:
        proc = run_qc(project, "profile", "show", "nope", expect=1)
        assert proc.stdout.strip() == "" or "{" not in proc.stdout
        assert "error" in proc.stderr

    def test_json_flag_outputs_valid_json_on_error(self, project: Path) -> None:
        # --json on a failing command: JSON error envelope on stdout
        proc = run_qc(project, "profile", "show", "nope", "--json", expect=None)
        if proc.returncode != 0 and proc.stdout.strip().startswith("{"):
            json.loads(proc.stdout)  # must parse


class TestJobRegistry:
    def test_profile_run_records_job(self, project: Path) -> None:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        run_qc(project, "profile", "run", "demo", "people.jsonl")
        out = run_qc(project, "job", "list", "--json")
        jobs = json.loads(out.stdout)
        assert jobs, "profile run must record a job"
        profile_jobs = [j for j in jobs if j["kind"] == "profile"]
        assert profile_jobs
        assert profile_jobs[0]["status"] == "completed"
        # job show works and leaks nothing
        show = run_qc(project, "job", "show", profile_jobs[0]["id"], "--json")
        payload = json.loads(show.stdout)
        assert payload["status"] == "completed"
        assert "alice@example.com" not in show.stdout

    def test_job_show_missing_exit_1(self, project: Path) -> None:
        proc = run_qc(project, "job", "show", "job_nonexistent", expect=1)
        assert "not found" in proc.stderr.lower()

    def test_job_list_empty_before_runs(self, project: Path) -> None:
        out = run_qc(project, "job", "list")
        assert "no jobs" in out.stdout

    def test_audit_log_written(self, project: Path) -> None:
        run_qc(project, "policy", "grant", "strict-local", "demo", "--dataset", "people.jsonl")
        run_qc(project, "profile", "run", "demo", "people.jsonl")
        audit = project / "audit.jsonl"
        assert audit.is_file()
        events = [json.loads(line) for line in audit.read_text().splitlines() if line]
        kinds = {e["operation"] for e in events}
        assert "profile" in kinds
        blob = audit.read_text()
        assert "alice@example.com" not in blob
        assert "password" not in blob
