"""End-to-end profiling tests over the fixture connector (M1 exit criteria)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qc.artifacts.profiles import load_profile, save_profile
from qc.config.policies import parse_policy
from qc.connectors.fixture import FixtureConnector
from qc.domain.enums import Budget, Confidence, LogicalType, Measurement
from qc.domain.errors import BudgetExceededError, NotFoundError, PolicyDeniedError
from qc.domain.models import (
    SCHEMA_VERSION_PROFILE,
    DatasetRef,
    EphemeralRow,
    ForeignKeyConstraint,
    SourceConfig,
)
from qc.profiling.engine import Profiler, ProfileSettings
from qc.security.policy import PolicyEngine


def policy_for(root: Path) -> PolicyEngine:
    text = """
name: test
sources:
  fixtures:
    access: read
    datasets: [people.jsonl, sparse.jsonl, empty.jsonl]
"""
    return PolicyEngine(parse_policy(text))


def source_config() -> SourceConfig:
    return SourceConfig(
        name="fixtures",
        connector="fixture",
        connection_ref="env:QC_FIXTURE_ROOT_NOT_USED",
    )


def dataset(name: str) -> DatasetRef:
    return DatasetRef(source_id="src", name=name, locator=name)


async def run_profile(
    root: Path,
    name: str,
    settings: ProfileSettings | None = None,
    engine: PolicyEngine | None = None,
):
    connector = FixtureConnector(root)
    engine = engine or policy_for(root)
    profiler = Profiler(connector, engine)
    result = await profiler.profile(
        source_config(),
        dataset(name),
        settings or ProfileSettings(sample_size=1000),
    )
    await connector.close()
    return result


@pytest.mark.asyncio
class TestProfileRun:
    async def test_basic_profile(self, fixture_root: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        art = result.artifact
        assert art.row_count == 8
        assert art.row_count_measurement == Measurement.EXACT
        assert len(art.columns) == 11
        assert result.budget_usage.queries > 0
        assert art.schema_version == SCHEMA_VERSION_PROFILE
        # The artifact states what the sample covers, not just how many rows it saw.
        assert art.representativeness is not None
        assert art.representativeness.sampled_rows == 8
        assert art.representativeness.coverage == 1.0
        assert "8 of 8 rows" in art.representativeness.statement
        assert art.profile_id.startswith("prof_")

    async def test_null_falsy_preserved(self, fixture_root: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        age = next(c for c in result.artifact.columns if c.name == "age")
        assert age.falsy.null_count == 3  # None, None, None
        assert age.falsy.zero_count == 2  # 0, 0
        note = next(c for c in result.artifact.columns if c.name == "note")
        assert note.falsy.empty_string_count == 1
        assert note.falsy.whitespace_only_count == 1
        assert note.falsy.string_null_count == 1  # "null"
        assert note.falsy.string_null_count != note.falsy.null_count

    async def test_type_inference(self, fixture_root: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        cols = {c.name: c for c in result.artifact.columns}
        assert cols["email"].logical_type == LogicalType.EMAIL
        assert cols["id"].logical_type in (
            LogicalType.IDENTIFIER,
            LogicalType.STRING,
        )  # leading zeros preserved
        assert cols["active"].logical_type == LogicalType.BOOLEAN
        assert cols["signup"].logical_type == LogicalType.DATE
        assert cols["age"].logical_type == LogicalType.INTEGER
        assert cols["age"].numeric is not None
        assert cols["age"].numeric.minimum == "0"
        assert cols["age"].numeric.maximum == "41"

    async def test_measured_vs_inferred_labels(self, fixture_root: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        cols = {c.name: c for c in result.artifact.columns}
        assert cols["age"].distinct_measurement == Measurement.EXACT
        assert cols["age"].distinct_count == 4  # 34, 0, 29, 41 (SQL: NULLs excluded)
        assert cols["age"].notes  # inference reasons recorded

    async def test_sensitivity_detection(self, fixture_root: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        email = next(c for c in result.artifact.columns if c.name == "email")
        labels = {f.label.value for f in email.sensitivity}
        assert "email" in labels
        assert all(f.evidence for f in email.sensitivity)
        # no raw values in evidence
        assert not any("@" in f.evidence for f in email.sensitivity)

    async def test_warnings_and_confidence(self, fixture_root: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        art = result.artifact
        assert "high" in art.confidence_summary
        assert art.deterministic_settings["algorithm_version"]

    async def test_sparse_dataset(self, fixture_root: Path) -> None:
        result = await run_profile(fixture_root, "sparse.jsonl")
        a = next(c for c in result.artifact.columns if c.name == "a")
        assert a.falsy.null_count == 5

    async def test_empty_dataset(self, fixture_root: Path) -> None:
        result = await run_profile(fixture_root, "empty.jsonl")
        art = result.artifact
        assert art.row_count == 0
        assert art.columns == []


class TestBudgets:
    async def test_zero_query_budget_fails_closed(self, fixture_root: Path) -> None:
        settings = ProfileSettings(budget=Budget(max_queries=0, max_rows=0))
        with pytest.raises(BudgetExceededError):
            await run_profile(fixture_root, "people.jsonl", settings)

    async def test_budget_exhausted_mid_run_records_incomplete(self, fixture_root: Path) -> None:
        # enough budget for row count + sampling, not for every column probe
        settings = ProfileSettings(budget=Budget(max_queries=6))
        result = await run_profile(fixture_root, "people.jsonl", settings)
        assert result.artifact.status == "completed"
        assert result.budget_usage.queries <= 6
        assert result.artifact.incomplete_checks  # blocked probes recorded
        # every column still reports what was measurable from metadata/sample
        assert len(result.artifact.columns) == 11


class TestPolicyGates:
    async def test_denied_dataset_raises(self, fixture_root: Path) -> None:
        engine = PolicyEngine(
            parse_policy("name: empty\nsources:\n  fixtures:\n    access: deny\n")
        )
        with pytest.raises(PolicyDeniedError):
            await run_profile(fixture_root, "people.jsonl", engine=engine)

    async def test_full_scan_probe_skipped_without_flag(self, fixture_root: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        skipped = [d for d in result.decisions if d.probe == "edge_rare_values"]
        assert skipped
        assert all(not d.selected for d in skipped)
        assert all(d.reason == "full_scan_not_allowed" for d in skipped)

    async def test_full_scan_flag_requires_policy_approval(self, fixture_root: Path) -> None:
        # policy has no allow_full_scan → asking for a full scan is denied
        settings = ProfileSettings(allow_full_scan=True)
        with pytest.raises(PolicyDeniedError):
            await run_profile(fixture_root, "people.jsonl", settings)

    async def test_full_scan_approved_by_policy(self, fixture_root: Path) -> None:
        engine = PolicyEngine(
            parse_policy(
                """
name: scan
allow_raw_samples: false
budget:
  allow_full_scan: true
sources:
  fixtures:
    access: read
    datasets: [people.jsonl]
"""
            )
        )
        settings = ProfileSettings(allow_full_scan=True)
        result = await run_profile(fixture_root, "people.jsonl", settings, engine=engine)
        selected = [d for d in result.decisions if d.probe == "edge_rare_values"]
        assert selected and all(d.selected for d in selected)


class TestArtifacts:
    async def test_roundtrip(self, fixture_root: Path, tmp_path: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        out = save_profile(tmp_path / "profiles", result.artifact)
        assert out.is_file()
        loaded = load_profile(out)
        assert loaded.profile_id == result.artifact.profile_id
        assert len(loaded.columns) == len(result.artifact.columns)
        # restrictive permissions
        assert oct(out.stat().st_mode)[-3:] in ("600", "644")

    async def test_no_raw_values_in_artifact(self, fixture_root: Path, tmp_path: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        out = save_profile(tmp_path / "profiles", result.artifact)
        text = out.read_text(encoding="utf-8")
        for secret in ("alice@example.com", "bob@example.com", "+1 555 123 4567"):
            assert secret not in text

    async def test_future_version_fails_safe(self, fixture_root: Path, tmp_path: Path) -> None:
        result = await run_profile(fixture_root, "people.jsonl")
        out = save_profile(tmp_path / "profiles", result.artifact)
        raw = json.loads(out.read_text(encoding="utf-8"))
        raw["schema_version"] = 99
        out.write_text(json.dumps(raw), encoding="utf-8")
        from qc.domain.errors import ValidationError

        with pytest.raises(ValidationError) as exc:
            load_profile(out)
        assert "upgrade" in str(exc.value)

    async def test_path_traversal_rejected(self, tmp_path: Path) -> None:
        from qc.artifacts.profiles import artifact_path
        from qc.domain.errors import ValidationError

        with pytest.raises(ValidationError):
            artifact_path(tmp_path, "../../etc/passwd", None)


class TestConnectorErrors:
    async def test_missing_dataset(self, fixture_root: Path) -> None:
        from qc.connectors.base import SampleRequest

        connector = FixtureConnector(fixture_root)
        with pytest.raises(NotFoundError):
            async for _ in connector.sample_rows(
                source_config(),
                SampleRequest(dataset=dataset("nope.jsonl"), limit=10),
            ):
                pass

    async def test_path_escape_rejected(self, fixture_root: Path) -> None:
        from qc.domain.errors import SourceError

        connector = FixtureConnector(fixture_root)
        with pytest.raises(SourceError):
            await connector.get_schema(source_config(), dataset("/etc/passwd"))

    async def test_a_number_is_only_a_number_when_its_spelling_round_trips(
        self, tmp_path: Path
    ) -> None:
        # `int("007")` is 7 and `float("1.50")` is 1.5: profiling the file rewrote a zip code and a
        # price before any policy saw them, and the sanitized export then wrote the number.
        from qc.connectors.base import SampleRequest

        (tmp_path / "codes.csv").write_text(
            "zip,price,ratio,signed,count,neg\n007,1.50,0.5,+7,42,-0\n", encoding="utf-8"
        )
        connector = FixtureConnector(tmp_path)
        request = SampleRequest(dataset=dataset("codes.csv"), limit=10)

        rows = [row.values async for row in connector.sample_rows(source_config(), request)]

        assert rows == [
            {"zip": "007", "price": "1.50", "ratio": 0.5, "signed": "+7", "count": 42, "neg": "-0"}
        ]

    async def test_a_utf8_bom_is_not_part_of_the_first_column_name(self, tmp_path: Path) -> None:
        # A BOM is a signature, not data: it made the first column `\ufeffid`, so the `id` policy
        # never matched and the column was nulled as unreviewed.
        from qc.connectors.base import SampleRequest

        (tmp_path / "bom.csv").write_bytes("\ufeffid,name\n1,alice\n".encode("utf-8"))
        connector = FixtureConnector(tmp_path)
        request = SampleRequest(dataset=dataset("bom.csv"), limit=10)

        rows = [row.values async for row in connector.sample_rows(source_config(), request)]
        assert rows == [{"id": 1, "name": "alice"}]

    async def test_a_duplicate_csv_header_is_refused(self, tmp_path: Path) -> None:
        # `DictReader` keeps only the last column of a repeated name; the fixture used to profile
        # the second column and silently ignore the first.
        from qc.domain.errors import SourceError

        (tmp_path / "dup.csv").write_text("a,a\n1,2\n", encoding="utf-8")
        connector = FixtureConnector(tmp_path)

        with pytest.raises(SourceError) as caught:
            await connector.get_schema(source_config(), dataset("dup.csv"))
        assert "repeats column 'a'" in str(caught.value)

    async def test_a_short_csv_row_reads_its_missing_cell_as_null(self, tmp_path: Path) -> None:
        # `DictReader` hands `None` for a cell a short row omits; `_coerce` called `.lower()`
        # on it, so profiling a normal ragged file died with AttributeError.
        from qc.connectors.base import SampleRequest

        (tmp_path / "short.csv").write_text("a,b\n1\n", encoding="utf-8")
        connector = FixtureConnector(tmp_path)
        request = SampleRequest(dataset=dataset("short.csv"), limit=10)

        rows = [row.values async for row in connector.sample_rows(source_config(), request)]
        assert rows == [{"a": 1, "b": None}]

    async def test_a_ragged_csv_row_is_refused_with_its_line(self, tmp_path: Path) -> None:
        # Fields past the header were filed under `None` and skipped, silently losing data.
        from qc.domain.errors import SourceError

        (tmp_path / "long.csv").write_text("a,b\n1,2,3\n", encoding="utf-8")
        connector = FixtureConnector(tmp_path)

        with pytest.raises(SourceError) as caught:
            await connector.get_schema(source_config(), dataset("long.csv"))
        assert "row 2 has more fields than the header (2 columns)" in str(caught.value)

    async def test_a_sibling_sharing_the_root_prefix_is_rejected(self, tmp_path: Path) -> None:
        # `str(path).startswith(str(root))` is a text prefix test: `data-evil` starts with
        # `data`, so `../data-evil/secret.csv` (and its absolute form) was accepted as inside.
        from qc.domain.errors import SourceError

        root = tmp_path / "data"
        root.mkdir()
        sibling = tmp_path / "data-evil"
        sibling.mkdir()
        (sibling / "secret.csv").write_text("a\n1\n", encoding="utf-8")

        connector = FixtureConnector(root)
        for locator in ("../data-evil/secret.csv", str(sibling / "secret.csv")):
            with pytest.raises(SourceError):
                await connector.get_schema(source_config(), dataset(locator))


class TestTopCategorySuppression:
    """`docs/profiling.md`: groups below a minimum are suppressed, scaled for tiny tables."""

    async def test_a_tiny_fixture_still_shows_its_categories(self, fixture_root: Path) -> None:
        # 8 rows → effective minimum min(5, 8 // 20 = 0 → 1) = 1, so the table is not
        # emptied by a threshold written for large tables.
        result = await run_profile(fixture_root, "people.jsonl")
        country = next(c for c in result.artifact.columns if c.name == "country")
        assert country.top_categories
        assert all(c.count >= 1 for c in country.top_categories)
        # The scaling is visible: groups smaller than the default 5 are shown here.
        assert any(c.count < 5 for c in country.top_categories)

    async def test_a_group_below_the_minimum_is_suppressed_on_a_larger_table(
        self, tmp_path: Path
    ) -> None:
        # 120 rows → min(5, 120 // 20 = 6) = 5: a 3-row group cannot identify anyone only
        # if it is absent, so it must not appear in the artifact.
        root = tmp_path / "big"
        root.mkdir()
        # A neutral column name: `city` would trip the address detector and the sensitive
        # branch would suppress the small group regardless of the arithmetic under test.
        rows = [{"plan": "pro"}] * 117 + [{"plan": "free"}] * 3
        (root / "big.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        engine = PolicyEngine(
            parse_policy(
                """
name: big
sources:
  fixtures:
    access: read
    datasets: [big.jsonl]
"""
            )
        )

        result = await run_profile(root, "big.jsonl", engine=engine)

        plan = next(c for c in result.artifact.columns if c.name == "plan")
        displays = [c.display for c in plan.top_categories]
        assert "pro" in displays
        assert "free" not in displays
        assert "free" not in result.artifact.model_dump_json()

    async def test_a_sensitivity_flagged_column_keeps_the_strict_minimum(
        self, fixture_root: Path
    ) -> None:
        # Every email is a singleton. On this tiny table the scaled minimum is 1, but the
        # column is sensitivity-flagged, so the strict 5 applies and nothing is shown.
        result = await run_profile(fixture_root, "people.jsonl")
        email = next(c for c in result.artifact.columns if c.name == "email")
        assert email.top_categories == []
        assert "alice@example.com" not in result.artifact.model_dump_json()


class TestRepresentativenessInArtifact:
    """`docs/profiling.md`: the artifact states coverage, the shortfall, and no sampling."""

    async def test_a_short_sample_names_the_shortfall(self, fixture_root: Path) -> None:
        # The engine passes the requested size, not just what arrived; without that wiring
        # the disclosure can never distinguish "the table has 3 rows" from "asked for 8,
        # got 3".
        class ShortSampler(FixtureConnector):
            async def sample_rows(self, config, request):  # type: ignore[no-untyped-def]
                rows = self._load(self._resolve(request.dataset))
                cols = request.columns or self._columns(rows)
                for i, row in enumerate(rows[:3]):
                    yield EphemeralRow(values={c: row.get(c) for c in cols}, row_number=i + 1)

        connector = ShortSampler(fixture_root)
        profiler = Profiler(connector, policy_for(fixture_root))
        try:
            result = await profiler.profile(
                source_config(),
                dataset("people.jsonl"),
                ProfileSettings(sample_size=1000),
            )
        finally:
            await connector.close()

        rep = result.artifact.representativeness
        assert rep is not None
        assert rep.sampled_rows == 3
        # The fixture has 8 rows, so that is what the engine asked for.
        assert any(
            "sample reached 3 of the requested 8 rows" in limitation
            for limitation in rep.limitations
        )

    async def test_a_zero_row_budget_gets_the_no_sampling_statement(
        self, fixture_root: Path
    ) -> None:
        # Budget 0 skips sampling, but the row count is still known. The record must say
        # "no sampling was performed", not "sampled 0 of N rows by none".
        result = await run_profile(
            fixture_root,
            "people.jsonl",
            ProfileSettings(budget=Budget(max_rows=0)),
        )

        rep = result.artifact.representativeness
        assert rep is not None
        assert rep.statement.startswith("no sampling was performed")
        assert rep.coverage is None
        assert rep.total_rows == 8  # the total is known; it just was not sampled


class TestRelationships:
    """`docs/profiling.md`: declared constraints are trusted; inferred ones are hypotheses."""

    async def test_declared_foreign_keys_are_trusted_and_inferred_ones_are_not(
        self, fixture_root: Path
    ) -> None:
        class DeclaredFk(FixtureConnector):
            async def get_schema(self, config, dataset):  # type: ignore[no-untyped-def]
                schema = await super().get_schema(config, dataset)
                return schema.model_copy(
                    update={
                        "foreign_keys": [
                            ForeignKeyConstraint(
                                name="fk_owner",
                                columns=["id"],
                                ref_namespace="public",
                                ref_name="owners",
                                ref_columns=["id"],
                            )
                        ]
                    }
                )

        connector = DeclaredFk(fixture_root)
        profiler = Profiler(connector, policy_for(fixture_root))
        try:
            result = await profiler.profile(
                source_config(),
                dataset("people.jsonl"),
                ProfileSettings(sample_size=1000),
            )
        finally:
            await connector.close()

        declared = [
            relationship
            for relationship in result.artifact.relationships
            if relationship.kind == "foreign_key"
        ]
        assert len(declared) == 1
        fk = declared[0]
        assert fk.declared is True
        assert fk.verified is True
        assert fk.confidence == Confidence.HIGH
        assert fk.to_dataset == "public.owners"
        assert fk.to_columns == ["id"]

        inferred = [
            relationship
            for relationship in result.artifact.relationships
            if relationship.kind != "foreign_key"
        ]
        assert inferred  # the fixture's `id` column is a sampled key candidate
        assert all(
            not relationship.declared and not relationship.verified for relationship in inferred
        )
