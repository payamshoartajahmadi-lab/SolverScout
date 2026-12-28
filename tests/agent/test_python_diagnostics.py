"""The generated-code diagnostic reaches the next mocked provider request."""
import json

import pytest

from test_engine import checked, reply, result_of, setup, start, tool
from test_local_workflow import select_local
from test_python_export_helper import BOOTSTRAP


@pytest.mark.parametrize("with_partial_result", [False, True])
def test_mock_model_receives_diagnostic_without_uploaded_content(tmp_path, with_partial_result):
    private = "private imported value only the tool should read"
    seen = []
    prefix = BOOTSTRAP
    if with_partial_result:
        # Candidate refs alone exceed the compact tool message size limit.
        prefix += 'runtime["emit_result"](summary="before error", candidates=[{"values": {"x": i}} for i in range(308)])\n'

    def model(body):
        seen.append(body)
        assert private not in json.dumps(body)
        if len(seen) == 1:
            return reply(calls=[tool("invalid", "run_python", {
                "code": prefix + 'raise ImportError(Path(runtime["input_files"]["input_1"]).read_text())',
                "input_artifact_refs": ["input_1"], "purpose": "analyze",
            })])
        failed = result_of(body, "invalid")
        assert failed["status"] == ("partial" if with_partial_result else "failed")
        if with_partial_result:
            assert failed["data"]["truncated"] and "candidate_refs" not in failed["data"]
        assert failed["error"]["code"] == "PYTHON_CHILD_FAILED"
        assert failed["error"]["details"]["diagnostic"] == {
            "error_type": "ImportError", "line": prefix.count("\n") + 1,
            "message": "Python could not resolve this import.",
        }
        return reply(content={"kind": "final", "answer_type": "partial_result",
                              "answer_markdown": "خطای اجرای کد ثبت شد."})

    engine, client = setup(tmp_path, model)
    select_local(client)
    source = checked(client.post("/agent/artifacts", files={"file": ("sample.txt", private.encode())}), 201)
    job = start(client, "فایل را تحلیل کن.", upload_refs=[source["artifact_ref"]], search_allowed=False)
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["usage"]["model_calls"] == len(seen) == 2
    assert private not in json.dumps(report)
