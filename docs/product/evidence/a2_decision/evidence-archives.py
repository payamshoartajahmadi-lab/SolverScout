"""Read-only stored report check. Run from repo root with application on PYTHONPATH."""
from pathlib import Path
from p_mc_optimizer.agent.workspace_read import report_view
from p_mc_optimizer.agent.report import report_html, report_markdown
import json
count = selected = 0
for path in sorted(Path("docs").rglob("*.json")):
    if "report" not in path.name and "sample" not in path.name:
        continue
    report = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(report, dict) or report.get("schema_version") != "agent.report/1":
        continue
    original = report["facts"].get("selected")
    projected = report_view(report)
    assert projected["facts"].get("selected") == original, path
    assert not projected["facts"].get("evidence_error"), path
    assert report_view(projected) == projected, path
    assert report_html(report) and report_markdown(report), path
    assert report == json.loads(path.read_text(encoding="utf-8")), path
    count += 1
    selected += bool(original)
    print("PASS", path)
print(f"reports={count} selected={selected} other={count-selected}")
