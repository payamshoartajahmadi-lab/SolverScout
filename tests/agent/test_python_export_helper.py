"""Contract coverage for per-invocation file aliases and safe Python errors."""
import json
from pathlib import Path
from uuid import uuid4

import pytest

from p_mc_optimizer.agent.compute import docker_runner, local_runner


BOOTSTRAP = '''
import json
import os
from pathlib import Path
import runpy

inputs = Path(os.environ.get("SOLVERSCOUT_INPUTS", "/inputs"))
runtime = runpy.run_path(str(inputs / "solverscout_runtime.py"))
'''


def local(tmp_path, code, artifacts=None, aliases=None):
    return local_runner.execute(
        code=code, artifacts=artifacts or {}, artifact_aliases=aliases,
        problem=None, seed=1405, timeout=12, cancelled=lambda: False,
        data_dir=tmp_path, job_id=str(uuid4()), invocation_id=str(uuid4()),
    )


def test_staged_helper_reads_alias_and_keeps_canonical_path(tmp_path):
    source = tmp_path / "assignment costs.csv"
    source.write_text("worker,job,cost\na,x,9\n", encoding="utf-8")
    result = local(tmp_path, BOOTSTRAP + '''
context = json.loads((inputs / "context.json").read_text(encoding="utf-8"))
staged = Path(runtime["input_files"]["input_1"])
assert str(staged) == context["artifacts"]["canonical-artifact-ref"]
assert list((inputs / "artifacts").iterdir()) == [staged]
cost = int(staged.read_text(encoding="utf-8").splitlines()[1].split(",")[2])
Path("assignment.csv").write_text("worker,job\\na,x\\n", encoding="utf-8")
runtime["emit_result"](
    summary="Assignment prepared",
    proposed_problem={"data_refs": ["input_1"]},
    candidates=[{"values": {"assigned": 1}, "reported_objective_values": [cost]}],
    artifacts=[{"path": "assignment.csv", "media_type": "text/csv", "title": "Assignment"}],
)
''', {"canonical-artifact-ref": source}, {"input_1": "canonical-artifact-ref"})
    assert result["status"] == "succeeded", result["error"]
    assert result["result"]["proposed_problem"]["data_refs"] == ["input_1"]
    assert result["result"]["candidates"][0]["reported_objective_values"] == [9]
    assert result["result"]["claims"]["optimality"] == "unknown"
    assert result["artifacts"][0]["content"] == b"worker,job\na,x\n"


@pytest.mark.parametrize(("invalid", "path", "expected", "actual"), [
    ({"claims": ["private-value"]}, ["claims"], "object", "array"),
    ({"candidates": [{"values": {"x": 1}, "reported_objective_values": {"private-key": 9}}]},
     ["candidates", 0, "reported_objective_values"], "array", "object"),
    ({"artifacts": {"private-key": "private-value"}}, ["artifacts"], "array", "object"),
])
def test_direct_result_reports_safe_structural_error(tmp_path, invalid, path, expected, actual):
    payload = {"summary": "Example", "candidates": [], "artifacts": [], **invalid}
    code = "from pathlib import Path\nPath('result.json').write_text(" + repr(json.dumps(payload)) + ")"
    result = local(tmp_path, code)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "PYTHON_EXPORT_INVALID"
    assert result["error"]["details"] == {
        "field_path": path, "expected": expected, "actual_type": actual, "issue": "type_mismatch",
    }
    assert "private-" not in repr(result["error"])


def test_helper_refuses_unknown_alias_and_does_not_echo_input(tmp_path):
    artifact = tmp_path / "source.txt"
    artifact.write_text("safe", encoding="utf-8")
    result = local(tmp_path, BOOTSTRAP + '''
runtime["emit_result"](summary="Example", proposed_problem={"data_refs": ["private-unknown-value"]})
''', {"real-ref": artifact}, {"input_1": "real-ref"})
    assert result["status"] == "failed"
    assert result["error"]["code"] == "PYTHON_EXPORT_INVALID"
    assert result["error"]["details"] == {
        "field_path": ["proposed_problem", "data_refs", 0],
        "expected": "invocation input alias or artifact reference",
        "actual_type": "string", "issue": "unknown_alias", "allowed_aliases": ["input_1"],
        "child_exit_code": 1,
    }
    assert "private-unknown-value" not in repr(result["error"])


@pytest.mark.parametrize(("code", "error_type", "line", "message"), [
    ("pass\nprint(cost_matrix)", "NameError", 2, "Python could not resolve a name on this line."),
    ("pass\nfrom math import private_module_member", "ImportError", 2,
     "Python could not resolve this import."),
    ("pass\nif True\n    pass", "SyntaxError", 2, "Python could not parse the generated code."),
])
def test_child_exception_reports_generated_line_without_stderr(tmp_path, code, error_type, line, message):
    result = local(tmp_path, code)
    assert result["status"] == "failed"
    assert result["error"]["code"] == "PYTHON_CHILD_FAILED"
    assert result["error"]["details"] == {
        "field_path": ["result.json"], "expected": "valid result.json", "actual_type": "missing",
        "issue": "missing_result_file", "child_exit_code": 1,
        "diagnostic": {"error_type": error_type, "line": line, "message": message},
    }
    assert result["stderr"] == ""
    assert "private_module_member" not in repr(result)


@pytest.mark.parametrize(("code", "expected"), [
    ("pass", "PYTHON_EXPORT_INVALID"),
    ("raise SystemExit(7)", "PYTHON_CHILD_FAILED"),
])
def test_missing_result_without_exception_has_no_diagnostic(tmp_path, code, expected):
    result = local(tmp_path, code)
    assert result["status"] == "failed"
    assert result["error"]["code"] == expected
    details = result["error"]["details"]
    assert details["issue"] == "missing_result_file" and "diagnostic" not in details


def test_child_exit_can_preserve_valid_result_without_stderr(tmp_path):
    result = local(tmp_path, BOOTSTRAP + '''
runtime["emit_result"](summary="Validated data produced before child failure")
raise RuntimeError("private traceback")
''')
    assert result["status"] == "partial"
    assert result["error"]["code"] == "PYTHON_CHILD_FAILED"
    assert result["error"]["details"] == {
        "child_exit_code": 1,
        "diagnostic": {"error_type": "RuntimeError", "line": BOOTSTRAP.count("\n") + 3,
                       "message": "Python raised a runtime error."},
    }
    assert result["result"]["summary"] == "Validated data produced before child failure"
    assert result["stderr"] == ""
    assert "private traceback" not in repr(result)


def test_missing_input_files_key_reports_allowed_aliases(tmp_path):
    artifact = tmp_path / "source.txt"
    artifact.write_text("safe", encoding="utf-8")
    result = local(tmp_path, BOOTSTRAP + '''
Path(runtime["input_files"]["unknown-private-string"]).read_text()
''', {"real-ref": artifact}, {"input_1": "real-ref"})
    assert result["status"] == "failed"
    assert result["error"]["details"] == {
        "field_path": ["input_files"], "expected": "invocation input alias or artifact reference",
        "actual_type": "string", "issue": "unknown_alias", "allowed_aliases": ["input_1"],
        "child_exit_code": 1,
    }
    assert "unknown-private-string" not in repr(result)


def test_container_staging_is_compatible_and_reuses_single_copy(tmp_path):
    artifact = tmp_path / "costs.csv"
    artifact.write_text("worker,cost\na,9\n", encoding="utf-8")
    inputs = tmp_path / "inputs"
    artifacts = {"ref": artifact}
    docker_runner._stage_inputs(inputs, b"print(42)", artifacts, None, 1405,
                                artifact_aliases={"input_1234": "ref"})
    context = json.loads((inputs / "context.json").read_text(encoding="utf-8"))
    path = context["artifacts"]["ref"]
    assert path.startswith("/inputs/artifacts/")
    assert context["input_files"] == {"input_1234": path}
    assert [file.name for file in (inputs / "artifacts").iterdir()] == [Path(path).name]
    assert (inputs / "solverscout_runtime.py").is_file()
    with pytest.raises(ValueError, match="Invalid input alias mapping"):
        docker_runner._stage_inputs(tmp_path / "other", b"print(42)", artifacts, None, 1405,
                                    artifact_aliases={"input_1": "unowned"})
