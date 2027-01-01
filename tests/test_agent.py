from __future__ import annotations

import json
from types import SimpleNamespace

from app.agent import run_agent
from app.state import TaskStore
from app.workspace import Workspace


class FakeCompletions:
    def __init__(self, outputs):
        self.outputs = iter(outputs)
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        calls = next(self.outputs)
        if calls is None:
            msg = SimpleNamespace(content="我只给建议，不调用工具", tool_calls=None)
        else:
            tool_calls = []
            for idx, (name, args) in enumerate(calls):
                tool_calls.append(SimpleNamespace(
                    id=f"call-{len(self.requests)}-{idx}",
                    function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)),
                ))
            msg = SimpleNamespace(content=None, tool_calls=tool_calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class FakeClient:
    def __init__(self, outputs):
        self.completions = FakeCompletions(outputs)
        self.chat = SimpleNamespace(completions=self.completions)


def test_agent_calls_three_real_tools_and_waits_for_approval(tmp_path):
    workspace = Workspace(tmp_path / "input", tmp_path / "output")
    (workspace.input_dir / "sales.csv").write_text("商品,数量,单价\n鼠标,2,19.99\n", encoding="utf-8")
    client = FakeClient([
        [("list_files", {})],
        [("inspect_csv", {"filename": "sales.csv"})],
        [("prepare_sales_report", {"filename": "sales.csv", "group_by": "商品", "quantity_column": "数量", "price_column": "单价", "title": "销售汇总"})],
    ])
    task = TaskStore().create("请读取 sales.csv 汇总各商品销售额")
    run_agent(task, workspace, client=client, model="fake-model")
    assert task.status == "awaiting_approval"
    assert task.prepared.total_revenue == "39.98"
    assert [e["kind"] for e in task.events].count("tool") == 3
    assert list(workspace.output_dir.iterdir()) == []
    assert len(client.completions.requests) == 3
    assert client.completions.requests[2]["messages"][-1]["role"] == "tool"
    assert all(x["tool_choice"] == "auto" for x in client.completions.requests)


def test_agent_cannot_prepare_before_inspection(tmp_path):
    workspace = Workspace(tmp_path / "input", tmp_path / "output")
    (workspace.input_dir / "sales.csv").write_text("商品,数量,单价\n鼠标,2,19.99\n", encoding="utf-8")
    valid_args = {"filename":"sales.csv","group_by":"商品","quantity_column":"数量","price_column":"单价","title":"销售汇总"}
    client = FakeClient([
        [("prepare_sales_report", valid_args)],
        [("inspect_csv", {"filename": "sales.csv"})],
        [("prepare_sales_report", valid_args)],
    ])
    task = TaskStore().create("请读取 sales.csv 汇总各商品销售额")
    run_agent(task, workspace, client=client, model="fake")
    assert task.status == "awaiting_approval"
    assert any(not ev["ok"] for ev in task.events)


def test_agent_no_tools_fails_safely(tmp_path):
    workspace = Workspace(tmp_path / "input", tmp_path / "output")
    client = FakeClient([None, None])
    task = TaskStore().create("请分析 sales.csv 中的销售数据")
    run_agent(task, workspace, client=client, model="fake")
    assert task.status == "failed"
    assert "工具调用" in task.error
    assert task.prepared is None
    assert list(workspace.output_dir.iterdir()) == []


def test_unknown_tool_is_rejected(tmp_path):
    workspace = Workspace(tmp_path / "input", tmp_path / "output")
    client = FakeClient([[("run_shell", {"command": "echo hi"})], None, None])
    task = TaskStore().create("执行我指定的任意系统命令")
    run_agent(task, workspace, client=client, model="fake")
    assert task.status == "failed"
    assert any("未授权" in ev["message"] for ev in task.events)
