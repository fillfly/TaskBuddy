from __future__ import annotations

from fastapi.testclient import TestClient

from app import main
from app.state import TaskStore
from app.workspace import Workspace


def make_client(monkeypatch, tmp_path, *, configured=True):
    ws = Workspace(tmp_path / "input", tmp_path / "output")
    (ws.input_dir / "sales.csv").write_text("商品,数量,单价\n鼠标,2,19.99\n", encoding="utf-8")
    monkeypatch.setattr(main, "workspace", ws)
    monkeypatch.setattr(main, "store", TaskStore())
    monkeypatch.setattr(main, "llm_settings", lambda: ("fake-key", "fake-model", "") if configured else ("", "", ""))

    def fake_run(task, workspace):
        task.set_status("running")
        task.add_event("tool", "读取测试 CSV")
        task.prepared = workspace.prepare_sales_report("sales.csv", "商品", "数量", "单价", "报告")
        task.set_status("awaiting_approval")

    monkeypatch.setattr(main, "run_agent", fake_run)
    return TestClient(main.app), ws


def test_homepage_and_health(monkeypatch, tmp_path):
    client, _ = make_client(monkeypatch, tmp_path)
    assert client.get("/").status_code == 200
    assert "TaskBuddy" in client.get("/").text
    assert client.get("/api/health").json()["model_configured"] is True
    assert client.get("/api/files").json()["files"][0]["name"] == "sales.csv"


def test_model_not_configured_prevents_work(monkeypatch, tmp_path):
    client, _ = make_client(monkeypatch, tmp_path, configured=False)
    response = client.post("/api/tasks", json={"goal":"整理 sales.csv 中的数据并生成报告"})
    assert response.status_code == 400
    assert "配置" in response.json()["detail"]


def test_full_review_approve_and_download(monkeypatch, tmp_path):
    client, ws = make_client(monkeypatch, tmp_path)
    post = client.post("/api/tasks", json={"goal":"整理 sales.csv 中的数据并生成报告"})
    assert post.status_code == 202
    task_id = post.json()["task_id"]
    preview = client.get(f"/api/tasks/{task_id}").json()
    assert preview["status"] == "awaiting_approval"
    assert preview["preview"]["total_revenue"] == "39.98"
    assert list(ws.output_dir.iterdir()) == []
    assert client.get(f"/api/tasks/{task_id}/files/report.md").status_code == 403
    approved = client.post(f"/api/tasks/{task_id}/approve")
    assert approved.status_code == 200
    assert approved.json()["status"] == "completed"
    assert client.get(f"/api/tasks/{task_id}/files/report.md").status_code == 200
    assert client.get(f"/api/tasks/{task_id}/files/summary.csv").status_code == 200
    assert client.post(f"/api/tasks/{task_id}/approve").status_code == 409


def test_reject_keeps_disk_empty(monkeypatch, tmp_path):
    client, ws = make_client(monkeypatch, tmp_path)
    task_id = client.post("/api/tasks", json={"goal":"整理 sales.csv 中的数据并生成报告"}).json()["task_id"]
    response = client.post(f"/api/tasks/{task_id}/reject")
    assert response.json()["status"] == "rejected"
    assert client.get(f"/api/tasks/{task_id}").json()["preview"] is None
    assert list(ws.output_dir.iterdir()) == []
    assert client.post(f"/api/tasks/{task_id}/approve").status_code == 409


def test_download_only_fixed_artifacts(monkeypatch, tmp_path):
    client, _ = make_client(monkeypatch, tmp_path)
    task_id = client.post("/api/tasks", json={"goal":"整理 sales.csv 中的数据并生成报告"}).json()["task_id"]
    client.post(f"/api/tasks/{task_id}/approve")
    assert client.get(f"/api/tasks/{task_id}/files/secret.env").status_code == 404
    assert client.get("/api/tasks/missing").status_code == 404


def test_short_instruction_validation(monkeypatch, tmp_path):
    client, _ = make_client(monkeypatch, tmp_path)
    assert client.post("/api/tasks", json={"goal":"短"}).status_code == 422
