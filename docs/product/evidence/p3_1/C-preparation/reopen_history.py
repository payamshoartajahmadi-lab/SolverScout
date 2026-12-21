"""Fresh read-only API/UI acceptance for the completed P3.1 campaign.

Run from frozen checkout with PYTHONPATH=$PWD/src after campaign has stopped.
"""
from collections import Counter
import hashlib
import json
import ipaddress
import os
from pathlib import Path
import secrets
import socket
from contextlib import contextmanager, closing
import sqlite3
import subprocess
import sys
import time
from threading import Thread
from uuid import uuid4

import httpx
import uvicorn

from p_mc_optimizer.api import create_app
from p_mc_optimizer.ui.theme import streamlit_theme_args


def digest(body):
    return hashlib.sha256(body).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sqlite_snapshot(data):
    db = data / "state.sqlite3"
    result = {}
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"jobs", "agent_jobs", "llm_calls", "agent_model_calls", "agent_invocations", "trials",
                    "stage_executions", "qualification_runs", "qualification_checks", "reports", "artifacts"}
        assert required <= tables, ("Missing ledger table(s)", sorted(required - tables))
        for table in sorted(tables):
            escaped = table.replace('"', '""')
            data_rows = conn.execute(f'SELECT * FROM "{escaped}"').fetchall()
            encoded = sorted(json.dumps(row, ensure_ascii=False,
                                        default=lambda b: {"sqlite_blob_hex": b.hex()}) for row in data_rows)
            result[table] = {"count": len(data_rows), "sha256": digest("\n".join(encoded).encode())}
    return result



def file_snapshot(data):
    return {str(path.relative_to(data)): digest(path.read_bytes()) for directory in ("artifacts", "catalog-artifacts")
            for path in sorted((data / directory).rglob("*")) if path.is_file()}


def wait_for(client, url, child=None):
    until = time.monotonic() + 40
    while time.monotonic() < until:
        if child is not None and child.poll() is not None:
            raise RuntimeError("UI exited before readiness")
        try:
            if client.get(url, timeout=.5).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(.15)
    raise RuntimeError("Local service startup timed out")


@contextmanager
def local_socket_only(attempts):
    """Block outgoing network connections from this process during replay."""
    original_connect, original_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def checked(fn):
        def guard(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                try:
                    allowed = ipaddress.ip_address(address[0]).is_loopback
                except (ValueError, TypeError, IndexError):
                    allowed = False
                if not allowed:
                    attempts["unexpected_non_loopback_connection"] += 1
                    raise RuntimeError("Network connection disallowed during history replay")
            return fn(sock, address)
        return guard

    socket.socket.connect = checked(original_connect)
    socket.socket.connect_ex = checked(original_connect_ex)
    try:
        yield
    finally:
        socket.socket.connect = original_connect
        socket.socket.connect_ex = original_connect_ex


def main():
    campaign, output = (Path(arg).resolve() for arg in sys.argv[1:3])
    output.mkdir(parents=True, exist_ok=False)
    data = campaign / "private-data"
    outcome = read(campaign / "summary.json")
    assert outcome["status"] == "A_B_PASSED_C_PENDING", "Only completed A/B campaigns can be replayed"
    a, b = outcome["A_job_id"], outcome["B_job_id"]
    assert a and b
    ledger = campaign / "dispatches.jsonl"
    assert ledger.is_file() and ledger.stat().st_size
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == "f024400e3fe22ab685363dd5b9446ffa420b174e"
    assert not subprocess.check_output(["git", "status", "--porcelain"], text=True).strip()
    original = {name: digest((campaign / name).read_bytes()) for name in
                ("A-report.json", "A-report.html", "B-report.json", "B-report.html", "dispatches.jsonl")}
    pre_db, pre_artifacts = sqlite_snapshot(data), file_snapshot(data)
    token, instance = secrets.token_urlsafe(32), str(uuid4())
    attempts, reads = Counter(), []
    server = thread = ui = None
    status = "FAIL"
    reports, ui_report_reads = {}, Counter()

    def reject(*args, **kwargs):
        attempts["unexpected_provider_or_tool"] += 1
        raise RuntimeError("Unexpected computation in history replay")

    def get(client, route):
        response = client.get(route)
        response.raise_for_status()
        return response

    guard = local_socket_only(attempts)
    guard.__enter__()
    try:
        app = create_app(data, token, instance_id=instance, agent_autostart=False,
                         llm_campaign_guard=reject, agent_campaign_guard=reject, agent_campaign_tool_guard=reject,
                         transport=httpx.MockTransport(reject), library_transport=httpx.MockTransport(reject),
                         research_search=reject, research_fetch=reject)

        @app.middleware("http")
        async def read_only(request, call_next):
            from starlette.responses import Response
            if request.method not in {"GET", "HEAD"}:
                attempts["unexpected_http_mutation"] += 1
                return Response(status_code=405)
            reads.append(request.url.path)
            return await call_next(request)

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        api_addr = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, lifespan="off"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        with httpx.Client(headers={"X-PMC-Internal-Token": token}, timeout=15, trust_env=False) as client:
            wait_for(client, api_addr + "/healthz")

            def reports_snapshot(write_files=False):
                list_a = get(client, api_addr + "/jobs?include_problem_summary=true").json()
                assert {row["job_id"] for row in list_a} == {a}
                assert list_a[0]["job_status"] == "completed"
                list_b = get(client, api_addr + "/agent/jobs").json()["jobs"]
                assert {row["job_id"] for row in list_b} == {b}
                assert list_b[0]["status"] == "completed"
                row_a = get(client, api_addr + f"/jobs/{a}/report").json()
                raw_a = {}
                for artifact in row_a["artifacts"]:
                    kind = artifact["kind"]
                    if kind in {"report_json", "report_html"}:
                        body = get(client, api_addr + f"/artifacts/{artifact['artifact_id']}").content
                        assert digest(body) == artifact["sha256"]
                        raw_a[kind] = body
                assert json.loads(raw_a["report_json"]) == row_a["report"] == read(campaign / "A-report.json")
                assert digest(raw_a["report_html"]) == original["A-report.html"]
                rb = get(client, api_addr + f"/agent/jobs/{b}/report")
                hb = get(client, api_addr + f"/agent/jobs/{b}/report?format=html")
                assert rb.json() == read(campaign / "B-report.json")
                assert digest(hb.content) == original["B-report.html"]
                if write_files:
                    (output / "reopened-A-artifact.json").write_bytes(raw_a["report_json"])
                    (output / "reopened-A.html").write_bytes(raw_a["report_html"])
                    (output / "reopened-B.json").write_bytes(rb.content)
                    (output / "reopened-B.html").write_bytes(hb.content)
                canonical = lambda obj: digest(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                                           separators=(",", ":")).encode())
                return {"A": {"job_id": a, "json_artifact_sha256": digest(raw_a["report_json"]),
                              "json_canonical_sha256": canonical(row_a["report"]),
                              "html_sha256": digest(raw_a["report_html"])},
                        "B": {"job_id": b, "api_json_sha256": digest(rb.content),
                              "json_canonical_sha256": canonical(rb.json()), "html_sha256": digest(hb.content)}}

            reports = reports_snapshot()
            before_browser_reads = Counter(reads)
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                port = reserve.getsockname()[1]
            url = f"http://127.0.0.1:{port}"
            env = dict(os.environ, PMC_INTERNAL_TOKEN=token, PMC_API_URL=api_addr,
                       PMC_DATA_DIR=str(data), PMC_INSTANCE_ID=instance, STREAMLIT_BROWSER_GATHER_USAGE_STATS="false",
                       LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
            with (output / "C-ui.private.log").open("wb") as ui_log:
                app_file = Path(__import__("p_mc_optimizer").__file__).parent / "ui/app.py"
                ui = subprocess.Popen([sys.executable, "-m", "streamlit", "run", str(app_file),
                    "--server.address=127.0.0.1", f"--server.port={port}", "--server.headless=true",
                    "--server.enableStaticServing=true", "--server.fileWatcherType=none",
                    "--browser.gatherUsageStats=false", *streamlit_theme_args()], env=env,
                    stdout=ui_log, stderr=subprocess.STDOUT)
                wait_for(client, url + "/_stcore/health", child=ui)
                subprocess.run(["node", str(Path(__file__).with_name("history-browser.cjs")), url, a, b, str(output)],
                               timeout=100, check=True)
                ui_report_reads = Counter(reads) - before_browser_reads
                assert ui_report_reads[f"/jobs/{a}/report"] >= 1 and ui_report_reads[f"/agent/jobs/{b}/report"] >= 1, (
                    "Browser history did not read both reports", dict(ui_report_reads))
                assert reports_snapshot(write_files=True) == reports

            assert not attempts, attempts
            status = "PASS"
    finally:
        if ui is not None and ui.poll() is None:
            ui.terminate()
            try:
                ui.wait(timeout=10)
            except subprocess.TimeoutExpired:
                ui.kill()
                ui.wait(timeout=5)
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=15)
        guard.__exit__(None, None, None)
        post_db, post_artifacts = sqlite_snapshot(data), file_snapshot(data)
        stable = (pre_db == post_db and pre_artifacts == post_artifacts and
                  all(digest((campaign / name).read_bytes()) == sha for name, sha in original.items()))
        write(output / "C-history.json", {
            "status": status if stable and not attempts else "FAIL",
            "fresh_api_pid": os.getpid(), "fresh_ui_pid": ui.pid if ui else None,
            "instance_id": instance, "guarded_mode": "fresh API and Streamlit UI; workers off; read-only routes",
            "report_comparison": reports, "original_report_and_dispatch_hashes": original,
            "saved_reports_and_ledgers_unchanged": stable, "ledger_tables_before": pre_db,
            "ledger_tables_after": post_db, "artifact_files_before": len(pre_artifacts),
            "artifact_files_after": len(post_artifacts), "artifact_hashes_unchanged": pre_artifacts == post_artifacts,
            "read_routes": dict(Counter(reads)), "browser_only_report_reads": dict(ui_report_reads),
            "blocked_attempts": dict(attempts), "fresh_solver_executions": 0 if stable else None,
            "fresh_model_sends": 0 if stable else None, "fresh_objective_evaluations": 0 if stable else None,
            "browser_result_file": "C-browser.json" if (output / "C-browser.json").exists() else None,
        })
        assert stable, "History replay changed a stored ledger, report or artifact"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
