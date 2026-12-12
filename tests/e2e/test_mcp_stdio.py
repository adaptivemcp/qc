"""MCP stdio integration: reference client against the real server (SPEC 12).

Covers: tool inventory (exactly v1 set, no excluded tools), strict schemas,
policy denial, budget ceilings, envelope shape, error codes, and the
"no raw rows by default" guarantee.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

TOOL_NAMES = {
    "list_sources",
    "list_datasets",
    "get_dataset_schema",
    "profile_dataset",
    "get_profile",
    "preview_sanitized_data",
    "generate_synthetic_data",
    "validate_synthetic_data",
    "get_job_status",
    "cancel_job",
    "get_policy_summary",
}

EXCLUDED = {
    "execute_sql",
    "run_python",
    "update_policy",
    "create_source",
    "write_rows",
    "export_to_url",
    "get_raw_rows",
}


@pytest.fixture
def inline_byte_cap(mcp_project: Path) -> Callable[[int], Path]:
    """Rewrite the project's `max_inline_mcp_bytes`; a new client reads it at startup."""

    def with_cap(cap: int) -> Path:
        config = mcp_project / "qc.toml"
        config.write_text(
            config.read_text(encoding="utf-8").replace(
                "max_inline_mcp_bytes = 65536", f"max_inline_mcp_bytes = {cap}"
            ),
            encoding="utf-8",
        )
        return mcp_project

    return with_cap


def build_mcp_project(
    root: Path,
    edge_rows: list[dict],
    disclosure: str = "aggregate_only",
    raw_mcp_rows: bool = False,
) -> Path:
    """A QC project with fixture source + granted policy, and the given disclosure level."""
    root.mkdir(parents=True)
    data = root / "data"
    data.mkdir()
    (data / "people.jsonl").write_text(
        "\n".join(json.dumps(r) for r in edge_rows), encoding="utf-8"
    )
    (root / "qc.toml").write_text(
        'version = 1\ndefault_policy = "strict-local"\n'
        'state_dir = "' + str(root / "state") + '"\n'
        'profile_dir = "' + str(root / "profiles") + '"\n'
        "[budgets]\nmax_queries = 100\nmax_rows = 100000\n"
        "max_bytes = 67108864\nmax_runtime_seconds = 300\n"
        "max_inline_mcp_rows = 5\nmax_inline_mcp_bytes = 65536\n"
        f"[security]\nraw_mcp_rows = {str(raw_mcp_rows).lower()}\nsource_writes = false\n"
        "external_model_calls = false\n",
        encoding="utf-8",
    )
    # sources registry
    from qc.application.sources import SourceRegistry
    from qc.domain.models import SourceConfig

    reg = SourceRegistry(root / "sources.json")
    reg.add(
        SourceConfig(
            name="demo",
            connector="fixture",
            connection_ref=f"env:QC_MCP_FIXTURE_{os.getpid()}",
            options={"root": str(data)},
        )
    )
    # policy: grant demo + people.jsonl; email synthetic
    (root / "policies").mkdir()
    policy = """
name: strict-local
version: 1
defaults:
  source_access: deny
  raw_row_output: deny
  profile_disclosure: __DISCLOSURE__
budget:
  max_rows: 1000
  max_queries: 50
sources:
  demo:
    access: read
    datasets: [people.jsonl]
    columns:
      email: {action: synthetic}
      id: {action: tokenize}
      age: {action: keep}
      note: {action: redact}
""".replace("__DISCLOSURE__", disclosure)
    (root / "policies" / "strict-local.yaml").write_text(policy, encoding="utf-8")
    return root


@pytest.fixture
def mcp_project(tmp_path: Path, edge_rows: list[dict]) -> Path:
    return build_mcp_project(tmp_path / "proj", edge_rows)


@pytest.fixture
def no_disclosure_project(tmp_path: Path, edge_rows: list[dict]) -> Path:
    return build_mcp_project(tmp_path / "none", edge_rows, disclosure="none")


@pytest.fixture
def full_disclosure_project(tmp_path: Path, edge_rows: list[dict]) -> Path:
    # The ceiling stays at its default (`raw_mcp_rows = false`): `full` is dataset-scoped, and this
    # policy grants `demo`/`people.jsonl`, so the profile's own dataset passes the inner read. The
    # old fixture widened the ceiling because the gate asked for a source it never had.
    return build_mcp_project(tmp_path / "full", edge_rows, disclosure="full")


class StdioClient:
    """Minimal MCP stdio reference client (initialize → tools/call)."""

    def __init__(self, project: Path) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
        env["QC_MCP_STDIO"] = "1"
        self.proc = subprocess.Popen(
            [sys.executable, "-c", "from qc.mcp.__main__ import main; main()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=env,
            cwd=str(project),
        )
        self._id = 0

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("mcp server closed stdout (crash?)")
        return json.loads(line)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n"
        )
        self.proc.stdin.flush()

    def initialize(self) -> dict[str, Any]:
        resp = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "qc-test", "version": "0"},
            },
        )
        self.notify("notifications/initialized")
        return resp

    def list_tools(self) -> list[dict[str, Any]]:
        return self.request("tools/list")["result"]["tools"]

    def list_resources(self) -> list[dict[str, Any]]:
        return self.request("resources/list")["result"]["resources"]

    def read_resource(self, uri: str) -> list[dict[str, Any]]:
        return self.request("resources/read", {"uri": uri})["result"]["contents"]

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        return _payload(resp)

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def _payload(resp: dict[str, Any]) -> dict[str, Any]:
    """Extract structured JSON payload from an MCP tools/call response.

    FastMCP pre-validates arguments against the strict tool schema before
    our dispatcher runs; those transport-level rejections come back as
    isError text, not QC envelopes. Normalize them to stable codes so
    assertions target SPEC 12.4 semantics either way.
    """
    if "error" in resp:
        msg = str(resp["error"].get("message", ""))
        return {"status": "error", "error": _classify(msg), "message": msg}
    result = resp.get("result", {})
    if result.get("structuredContent"):
        return result["structuredContent"]
    for block in result.get("content", []):
        if block.get("type") == "text":
            text = block["text"]
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict) and ("error" in parsed or "data" in parsed):
                    return parsed
            except json.JSONDecodeError:
                pass
            if result.get("isError"):
                return {"status": "error", "error": _classify(text), "message": text}
            return {"status": "error", "message": text}
    return result


def _classify(message: str) -> str:
    lowered = message.lower()
    if "unknown tool" in lowered or "not available" in lowered:
        return "UNSUPPORTED_CAPABILITY"
    if "validation error" in lowered or "invalid" in lowered or "less than" in lowered:
        return "VALIDATION_FAILED"
    if "denied" in lowered:
        return "POLICY_DENIED"
    return "INTERNAL"


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> Any:
    # project is built per-test; this fixture is replaced in tests below
    raise NotImplementedError


@pytest.mark.integration
class TestMcpStdio:
    def test_initialize_and_tool_inventory(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            init = c.initialize()
            assert init["result"]["serverInfo"]["name"] == "qc"
            tools = c.list_tools()
            names = {t["name"] for t in tools}
            assert names == TOOL_NAMES
            assert not names & EXCLUDED
            # strict schemas: every tool has inputSchema with properties
            for t in tools:
                assert t["inputSchema"]["type"] == "object"
                # standard MCP annotations: explicitly non-destructive, and a
                # read-only hint is always present (SPEC 12.2)
                annotations = t.get("annotations") or {}
                assert annotations.get("destructiveHint") is False
                assert annotations.get("openWorldHint") is False
                assert "readOnlyHint" in annotations
        finally:
            c.close()

    def test_every_tool_result_carries_the_documented_envelope(self, mcp_project: Path) -> None:
        """`docs/mcp.md`: the same envelope on success and on error, with a stable code."""
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            successes = [
                c.call("list_sources", {}),
                c.call(
                    "get_dataset_schema",
                    {"source_id": "demo", "dataset_id": "people.jsonl"},
                ),
                c.call("get_policy_summary", {"policy_id": "strict-local"}),
            ]
            for out in successes:
                assert {
                    "status",
                    "job_id",
                    "data",
                    "warnings",
                    "provenance",
                    "truncated",
                } <= set(out), out
                assert out["status"] == "completed", out
                assert isinstance(out["data"], dict)
                assert isinstance(out["warnings"], list)
                assert out["truncated"] is False
                # These calls run no job.
                assert out["job_id"] is None
                # The documented provenance fields, not an empty object.
                assert out["provenance"].get("tool_version"), out
                assert "policy_version" in out["provenance"]
                assert "profile_id" in out["provenance"]

            err = c.call("get_job_status", {"job_id": "job_missing"})
            assert {
                "status",
                "job_id",
                "data",
                "warnings",
                "provenance",
                "truncated",
                "error",
                "message",
                "detail",
            } <= set(err), err
            assert err["status"] == "error"
            assert err["error"] == "NOT_FOUND"
            assert err["data"] == {}
            assert err["provenance"].get("tool_version")
        finally:
            c.close()

    def test_no_prompt_templates_and_only_the_advisory_resource(self, mcp_project: Path) -> None:
        """`docs/mcp.md` (decided): no `qc://` resources, no prompt templates."""
        c = StdioClient(mcp_project)
        try:
            init = c.initialize()
            capabilities = init["result"]["capabilities"]
            # Absent, not present-and-broken: a client that trusts the block must not call.
            assert "prompts" not in capabilities

            # Probing anyway yields no templates. The SDK's handler stays registered, so the
            # answer is an honest empty list rather than an error — the missing capability is
            # what tells a client not to ask, and nothing here invents a template.
            probed = c.request("prompts/list")
            assert "error" not in probed, probed
            assert probed["result"] == {"prompts": []}, probed

            uris = [resource["uri"] for resource in c.list_resources()]
            assert uris == ["dev.adaptivemcp://tools-metadata"]
            assert not any(uri.startswith("qc://") for uri in uris)
        finally:
            c.close()

    def test_publishes_adaptive_tools_metadata_resource(self, mcp_project: Path) -> None:
        """Adaptive hosts read the advisory policy from an ordinary MCP
        resource (SEP-2133); a client that never reads it sees no difference."""
        import yaml

        from qc.mcp.metadata import TOOLS_METADATA_MIME, TOOLS_METADATA_URI

        c = StdioClient(mcp_project)
        try:
            c.initialize()
            resources = c.list_resources()
            assert [r["uri"] for r in resources] == [TOOLS_METADATA_URI]
            assert resources[0]["mimeType"] == TOOLS_METADATA_MIME
            assert resources[0]["name"] == "tools-metadata"

            contents = c.read_resource(TOOLS_METADATA_URI)
            assert [item["mimeType"] for item in contents] == [TOOLS_METADATA_MIME]
            doc = yaml.safe_load(contents[0]["text"])
            # The names match tools/list exactly: a host maps them onto its
            # own (possibly namespaced) tool names.
            assert {t["name"] for t in doc["tools"]} == TOOL_NAMES
            high = {t["name"] for t in doc["tools"] if t["annotation"]["risk"] == "high"}
            assert high == {"preview_sanitized_data", "generate_synthetic_data"}
            # Nothing learned about the client is published back at it.
            for tool in doc["tools"]:
                assert "stats" not in tool and "insights" not in tool
        finally:
            c.close()

    def test_the_advisory_policy_matches_the_documented_risk_table(self, mcp_project: Path) -> None:
        """`docs/mcp.md` publishes a risk table; the resource must be that table."""
        import yaml

        from qc.mcp.metadata import TOOLS_METADATA_URI

        c = StdioClient(mcp_project)
        try:
            c.initialize()
            doc = yaml.safe_load(c.read_resource(TOOLS_METADATA_URI)[0]["text"])
            risks = {tool["name"]: tool["annotation"]["risk"] for tool in doc["tools"]}

            assert risks["preview_sanitized_data"] == "high"
            assert risks["generate_synthetic_data"] == "high"
            assert risks["profile_dataset"] == "medium"
            assert risks["cancel_job"] == "medium"
            medium_or_high = {
                "preview_sanitized_data",
                "generate_synthetic_data",
                "profile_dataset",
                "cancel_job",
            }
            assert set(risks) - medium_or_high  # the table's "everything else" is non-empty
            for name, risk in risks.items():
                if name not in medium_or_high:
                    assert risk == "low", name

            for tool in doc["tools"]:
                annotation = tool["annotation"]
                # A confirmation suggestion is only meaningful with matching risk …
                if annotation.get("require_approval"):
                    assert annotation["risk"] == "high", tool["name"]
                # … and QC never publishes a budget in the client's unit.
                assert "budget" not in annotation, tool["name"]
            assert "budget" not in doc
        finally:
            c.close()

    def test_list_sources_only_permits_policy_sources(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call("list_sources", {})
            assert out["status"] == "completed"
            names = [s["name"] for s in out["data"]["sources"]]
            assert names == ["demo"]
            blob = json.dumps(out)
            assert "connection_ref" not in blob
            assert "env:" not in blob
        finally:
            c.close()

    def test_profile_then_get_profile(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call(
                "profile_dataset",
                {"source_id": "demo", "dataset_id": "people.jsonl"},
            )
            assert out["status"] == "completed", out
            pid = out["data"]["profile_id"]
            assert pid.startswith("prof_")
            assert "queries_used" in out["data"]["coverage"]
            assert out["provenance"]["tool_version"]

            prof = c.call("get_profile", {"profile_id": pid})
            assert prof["status"] == "completed"
            assert prof["data"]["disclosure_level"] == "aggregate_only"
            # aggregate_only: no top categories exposed
            for col in prof["data"]["columns"]:
                assert "top_categories" not in col
        finally:
            c.close()

    def test_validate_synthetic_data_reports_metrics_without_source_values(
        self, mcp_project: Path
    ) -> None:
        """`docs/mcp.md`: `validate_synthetic_data` returns metrics/violations, no values."""
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            prof = c.call(
                "profile_dataset",
                {"source_id": "demo", "dataset_id": "people.jsonl"},
            )
            assert prof["status"] == "completed", prof
            profile_id = prof["data"]["profile_id"]
            generated = c.call(
                "generate_synthetic_data",
                {"profile_id": profile_id, "rows": 3, "seed": 7},
            )
            assert generated["status"] == "completed", generated

            out = c.call(
                "validate_synthetic_data",
                {"artifact_ref": generated["data"]["artifact_ref"], "profile_id": profile_id},
            )
            assert out["status"] == "completed", out
            data = out["data"]
            assert data["rows_validated"] == generated["data"]["rows_generated"] == 3
            assert data["metrics"], data
            for metric in data["metrics"]:
                assert {"name", "passed", "hard"} <= set(metric)
            # Violations name the metric, never a source value.
            assert all(
                isinstance(name, str) for name in data["hard_failures"] + data["soft_deviations"]
            )
            assert any("no source values" in warning for warning in out["warnings"])

            blob = json.dumps(out)
            for leaked in ("alice@example.com", "hello world", "00123"):
                assert leaked not in blob
        finally:
            c.close()

    def test_validate_synthetic_data_is_denied_under_no_disclosure(
        self, no_disclosure_project: Path
    ) -> None:
        # The validation tool reads a local artifact, not the source, so it gates on
        # PROFILE_DISCLOSE — the same gate as `get_profile`.
        c = StdioClient(no_disclosure_project)
        try:
            c.initialize()
            prof = c.call(
                "profile_dataset",
                {"source_id": "demo", "dataset_id": "people.jsonl"},
            )
            assert prof["status"] == "completed", prof
            profile_id = prof["data"]["profile_id"]
            generated = c.call("generate_synthetic_data", {"profile_id": profile_id, "rows": 2})
            assert generated["status"] == "completed", generated

            denied = c.call(
                "validate_synthetic_data",
                {"artifact_ref": generated["data"]["artifact_ref"], "profile_id": profile_id},
            )
            assert denied.get("error") == "POLICY_DENIED", denied
            assert denied["detail"]["operation"] == "profile_disclose"
            assert denied["detail"]["reason"] == "profile disclosure is none"
        finally:
            c.close()

    def test_every_mcp_operation_is_audited_without_source_values(self, mcp_project: Path) -> None:
        """`docs/mcp.md`: every operation audited with correlation id, decision, counts,
        duration — and no raw rows or credentials."""
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            prof = c.call(
                "profile_dataset",
                {"source_id": "demo", "dataset_id": "people.jsonl"},
            )
            assert prof["status"] == "completed", prof
            gen = c.call(
                "generate_synthetic_data",
                {"profile_id": prof["data"]["profile_id"], "rows": 2},
            )
            assert gen["status"] == "completed", gen
        finally:
            c.close()

        audit = mcp_project / "audit.jsonl"
        text = audit.read_text(encoding="utf-8")
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        assert events, "no audit events were written"

        kinds = {event["operation"] for event in events}
        assert {"profile", "generate"} <= kinds
        for event in events:
            assert event["correlation_id"].startswith("corr_"), event
            assert event["decision"] in ("allow", "deny"), event
            assert isinstance(event["rows_affected"], int) and event["rows_affected"] >= 0, event
            assert event["duration_seconds"] >= 0, event
            assert event["result_status"], event
            assert event["actor"] == "mcp", event

        # No source value travels with the audit trail.
        for leaked in ("alice@example.com", "hello world", "00123"):
            assert leaked not in text, leaked

    def test_a_service_error_that_echoes_a_value_is_redacted(self, mcp_project: Path) -> None:
        """`docs/mcp.md`: error text never contains raw values, including from a message."""
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call(
                "validate_synthetic_data",
                {"artifact_ref": "alice@example.com.jsonl", "profile_id": "prof_missing"},
            )
            assert out.get("error") == "NOT_FOUND", out
            # The name is reported without the address.
            assert "output not found" in out["message"]
            assert "alice@example.com" not in json.dumps(out)
        finally:
            c.close()

    def test_job_status_and_cancel_report_a_finished_job(self, mcp_project: Path) -> None:
        """`docs/mcp.md`: poll `get_job_status`; `cancel_job` "reports it already finished"."""
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call(
                "profile_dataset",
                {"source_id": "demo", "dataset_id": "people.jsonl"},
            )
            assert out["status"] == "completed", out
            job_id = out["job_id"]
            assert job_id, "every long-running tool returns its job_id"

            status = c.call("get_job_status", {"job_id": job_id})
            assert status["status"] == "completed", status
            job = status["data"]
            assert job["job_id"] == job_id
            assert job["kind"] == "profile"
            assert job["status"] == "completed"
            assert job["progress"] == 1.0
            assert job["created_at"] and job["updated_at"]
            # `cancellable` is a state: a finished job reports false, so a client stops offering a
            # cancel that could only report "already finished".
            assert job["cancellable"] is False

            # A terminal job is not an error to cancel: report its actual state.
            cancelled = c.call("cancel_job", {"job_id": job_id})
            assert cancelled["status"] == "completed", cancelled
            assert cancelled["data"]["job_id"] == job_id
            assert cancelled["data"]["status"] == "completed"
            assert cancelled["data"]["in_flight"] is False
        finally:
            c.close()

    def test_job_tools_report_unknown_ids(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            status = c.call("get_job_status", {"job_id": "job_missing"})
            assert status.get("error") == "NOT_FOUND", status
            cancel = c.call("cancel_job", {"job_id": "job_missing"})
            assert cancel.get("error") == "NOT_FOUND", cancel
        finally:
            c.close()

    def test_excluded_capabilities_return_unsupported_without_reading_the_source(
        self, mcp_project: Path
    ) -> None:
        """`docs/mcp.md`: excluded capabilities "return UNSUPPORTED_CAPABILITY" with a reason."""
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            listed = {tool["name"] for tool in c.list_tools()}
            for name, reason in [
                ("execute_sql", "arbitrary SQL execution is not exposed in v1"),
                ("get_raw_rows", "unrestricted raw rows are not exposed in v1"),
                ("write_rows", "source writes are not exposed in v1"),
            ]:
                assert name not in listed  # excluded, not merely unhelpful
                out = c.call(name, {"sql": "select * from people"})
                assert out.get("error") == "UNSUPPORTED_CAPABILITY", out
                assert f"tool '{name}' is not available" in out["message"]
                assert reason in out["message"]
                # The envelope carries no rows and no values.
                assert out["data"] == {}
                blob = json.dumps(out)
                assert "alice@example.com" not in blob
                assert "hello world" not in blob

            # A typo is not an exclusion: stable NOT_FOUND instead of transport text.
            typo = c.call("profile_datasets", {})
            assert typo.get("error") == "NOT_FOUND", typo
            assert "unknown tool: profile_datasets" in typo["message"]
        finally:
            c.close()

    def test_validation_errors_name_field_paths_not_values(self, mcp_project: Path) -> None:
        """`docs/mcp.md`: validation errors report field paths only, never input values."""
        secret = "alice@example.com-" + "x" * 120  # looks like a value, exceeds max_length
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call("get_profile", {"profile_id": secret})
            assert out.get("error") == "VALIDATION_FAILED", out
            # The field path is named; the submitted value is not echoed back.
            assert "profile_id" in out["message"]
            blob = json.dumps(out)
            assert secret not in blob
            assert "alice@example.com" not in blob
            # Pydantic's own marker for an echoed input; absence is the guaranteed part.
            assert "input_value" not in blob, blob
        finally:
            c.close()

    def test_profile_disclosure_strips_or_shows_category_values(
        self, mcp_project: Path, full_disclosure_project: Path
    ) -> None:
        """`docs/profiling.md`: MCP output strips category values unless `full`."""

        def profile_and_read(project: Path) -> dict:
            c = StdioClient(project)
            try:
                c.initialize()
                out = c.call(
                    "profile_dataset",
                    {"source_id": "demo", "dataset_id": "people.jsonl"},
                )
                assert out["status"] == "completed", out
                prof = c.call("get_profile", {"profile_id": out["data"]["profile_id"]})
                assert prof["status"] == "completed", prof
                return prof["data"]
            finally:
                c.close()

        aggregate = profile_and_read(mcp_project)
        assert aggregate["disclosure_level"] == "aggregate_only"
        for col in aggregate["columns"]:
            assert "top_categories" not in col
            assert "sensitivity" not in col

        full = profile_and_read(full_disclosure_project)
        assert full["disclosure_level"] == "full"
        # `country` keeps its groups through local suppression on the tiny fixture (effective
        # minimum 1), so the difference is the MCP shaping, not a different artifact.
        country = next(col for col in full["columns"] if col["name"] == "country")
        assert country["top_categories"]
        assert all(set(cat) == {"value", "count"} for cat in country["top_categories"])
        assert all(cat["value"] for cat in country["top_categories"])
        # Sensitivity is disclosed as labels, never as values; the email column's groups were
        # suppressed locally, so no address appears even at `full`.
        email = next(col for col in full["columns"] if col["name"] == "email")
        assert email["sensitivity"]
        assert email["top_categories"] == []
        assert "alice@example.com" not in json.dumps(full)

    def test_no_disclosure_redacts_column_names_and_denies_get_profile(
        self, no_disclosure_project: Path
    ) -> None:
        """`docs/policies.md`: `none` redacts column names themselves and blocks disclosure."""
        c = StdioClient(no_disclosure_project)
        try:
            c.initialize()
            schema = c.call(
                "get_dataset_schema",
                {"source_id": "demo", "dataset_id": "people.jsonl"},
            )
            assert schema["status"] == "completed", schema
            names = [col["name"] for col in schema["data"]["columns"]]
            assert names[:3] == ["col_0", "col_1", "col_2"]
            assert all(name.startswith("col_") for name in names)
            assert "email" not in names
            assert "alice@example.com" not in json.dumps(schema)
            assert any("column names may be redacted" in w for w in schema["warnings"])

            # Computing a profile locally is allowed; disclosing it is not.
            out = c.call(
                "profile_dataset",
                {"source_id": "demo", "dataset_id": "people.jsonl"},
            )
            assert out["status"] == "completed", out
            denied = c.call("get_profile", {"profile_id": out["data"]["profile_id"]})
            assert denied.get("error") == "POLICY_DENIED", denied
            assert denied["detail"]["operation"] == "profile_disclose"
            assert denied["detail"]["reason"] == "profile disclosure is none"
        finally:
            c.close()

    def test_preview_returns_only_transformed_rows(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call(
                "preview_sanitized_data",
                {
                    "source_id": "demo",
                    "dataset_id": "people.jsonl",
                    "policy_id": "strict-local",
                    "limit": 3,
                },
            )
            assert out["status"] == "completed", out
            # raw rows denied: the flag records that raw output is off
            assert out["data"]["raw_output"] is False
            blob = json.dumps(out)
            # source values must not appear: email synthetic, id tokenized,
            # note redacted, unreviewed columns blocked
            assert "alice@example.com" not in blob
            assert '"00123"' not in blob
            assert "hello world" not in blob
            # email column output is synthetic, not raw
            for row in out["data"]["rows"]:
                if row.get("email"):
                    assert row["email"].startswith("synthetic_")
        finally:
            c.close()

    def test_unlisted_dataset_denied(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call(
                "preview_sanitized_data",
                {
                    "source_id": "demo",
                    "dataset_id": "secrets.jsonl",
                    "policy_id": "strict-local",
                    "limit": 3,
                },
            )
            assert out["status"] == "error"
            assert out["error"] == "POLICY_DENIED"
        finally:
            c.close()

    def test_inline_byte_limit_enforced(self, inline_byte_cap: Callable[[int], Path]) -> None:
        # The row cap cannot bound the payload — one row can be large — so the byte ceiling
        # is the one that actually bounds what leaves the process (SPEC 12.6).
        project = inline_byte_cap(65_536)
        c = StdioClient(project)
        try:
            c.initialize()
            ok = c.call(
                "preview_sanitized_data",
                {
                    "source_id": "demo",
                    "dataset_id": "people.jsonl",
                    "policy_id": "strict-local",
                    "limit": 3,
                },
            )
            assert ok["status"] == "completed", ok
        finally:
            c.close()

        project = inline_byte_cap(64)  # any real row exceeds this
        c = StdioClient(project)
        try:
            c.initialize()
            refused = c.call(
                "preview_sanitized_data",
                {
                    "source_id": "demo",
                    "dataset_id": "people.jsonl",
                    "policy_id": "strict-local",
                    "limit": 3,
                },
            )
            assert refused["status"] == "error", refused
            assert refused["error"] == "BUDGET_EXCEEDED", refused
            assert "max_inline_mcp_bytes" in refused["message"], refused
        finally:
            c.close()

    def test_inline_generation_byte_limit_enforced(
        self, inline_byte_cap: Callable[[int], Path]
    ) -> None:
        # `generate_synthetic_data` is the second disclosure path and reuses the same
        # helper; without this it was the one enforcement callsite no test exercised.
        def generate(project: Path) -> dict[str, Any]:
            c = StdioClient(project)
            try:
                c.initialize()
                prof = c.call(
                    "profile_dataset",
                    {
                        "source_id": "demo",
                        "dataset_id": "people.jsonl",
                        "policy_id": "strict-local",
                        "sample_size": 20,
                    },
                )
                assert prof["status"] == "completed", prof
                return c.call(
                    "generate_synthetic_data",
                    {
                        "profile_id": prof["data"]["profile_id"],
                        "rows": 3,
                        "output_format": "inline",
                        "inline_limit": 3,
                    },
                )
            finally:
                c.close()

        ok = generate(inline_byte_cap(65_536))
        assert ok["status"] == "completed", ok
        assert ok["data"]["rows"]

        refused = generate(inline_byte_cap(64))  # any real row exceeds this
        assert refused["status"] == "error", refused
        assert refused["error"] == "BUDGET_EXCEEDED", refused
        assert "max_inline_mcp_bytes" in refused["message"], refused

    def test_inline_row_limit_enforced(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call(
                "preview_sanitized_data",
                {
                    "source_id": "demo",
                    "dataset_id": "people.jsonl",
                    "policy_id": "strict-local",
                    "limit": 999,  # exceeds server max_inline_mcp_rows=5
                },
            )
            assert out["status"] == "error"
            assert out["error"] == "VALIDATION_FAILED"
        finally:
            c.close()

    def test_budget_cannot_be_overridden(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call(
                "profile_dataset",
                {
                    "source_id": "demo",
                    "dataset_id": "people.jsonl",
                    "max_queries": 999999,  # exceeds schema le=1000
                },
            )
            assert out["status"] == "error"
            assert out["error"] == "VALIDATION_FAILED"
        finally:
            c.close()

    def test_unknown_and_excluded_tools(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            # excluded tools are not registered; server rejects by name
            out = c.call("execute_sql", {"query": "select 1"})
            assert out["status"] == "error"
            assert out["error"] in ("NOT_FOUND", "UNSUPPORTED_CAPABILITY")
        finally:
            c.close()

    def test_path_traversal_in_artifact_ref(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call(
                "validate_synthetic_data",
                {"artifact_ref": "../../etc/passwd", "profile_id": "x"},
            )
            assert out["status"] == "error"
            assert out["error"] in ("VALIDATION_FAILED", "NOT_FOUND")
        finally:
            c.close()

    def test_policy_summary_no_secrets(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call("get_policy_summary", {"policy_id": "strict-local"})
            assert out["status"] == "completed"
            blob = json.dumps(out)
            for word in ("password", "secret", "token", "hunter"):
                assert word not in blob.lower() or "deny" in blob.lower()
            assert out["data"]["server_ceiling"]["raw_mcp_rows"] is False
        finally:
            c.close()

    def test_missing_source_errors_safely(self, mcp_project: Path) -> None:
        c = StdioClient(mcp_project)
        try:
            c.initialize()
            out = c.call("list_datasets", {"source_id": "nope"})
            assert out["status"] == "error"
            assert out["error"] == "NOT_FOUND"
            assert "Traceback" not in json.dumps(out)
        finally:
            c.close()
