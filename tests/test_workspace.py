from __future__ import annotations

import csv
from pathlib import Path
from uuid import uuid4

import pytest

from app.workspace import Workspace, WorkspaceError


@pytest.fixture
def ws(tmp_path):
    ws = Workspace(tmp_path / "input", tmp_path / "output")
    (ws.input_dir / "sales.csv").write_text(
        "日期,商品,数量,单价\n2026-10-19,鼠标,2,19.99\n2026-10-20,键盘,1,109.95\n2026-10-21,鼠标,3,19.99\n",
        encoding="utf-8-sig",
    )
    return ws


def test_list_files(ws):
    assert ws.list_files() == [{"name": "sales.csv", "size_bytes": (ws.input_dir / "sales.csv").stat().st_size}]


def test_inspect_reads_columns_and_only_two_rows(ws):
    data = ws.inspect_csv("sales.csv")
    assert data["columns"] == ["日期", "商品", "数量", "单价"]
    assert data["row_count"] == 3
    assert len(data["sample_rows"]) == 2


def test_report_amount_math_and_preview(ws):
    p = ws.prepare_sales_report("sales.csv", "商品", "数量", "单价", "测试周报")
    assert p.total_revenue == "209.90"  # 5 * 19.99 + 109.95
    assert p.total_quantity == "6.00"
    assert p.input_rows == 3
    assert p.group_count == 2
    assert p.preview_rows[0]["group"] == "键盘"
    assert "没有自动过滤日期" in p.markdown
    assert p.source_sha256


@pytest.mark.parametrize("name", ["../secret.csv", "/tmp/data.csv", "..\\secrets.csv", "not.txt", ".hidden.csv", "folder/data.csv"])
def test_input_path_escape_denied(ws, name):
    with pytest.raises(WorkspaceError):
        ws.inspect_csv(name)


def test_symlink_denied(ws, tmp_path):
    target = tmp_path / "private.csv"
    target.write_text("商品,数量,单价\nA,2,3\n", encoding="utf-8")
    link = ws.input_dir / "danger.csv"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("操作系统不允许创建 symlink")
    with pytest.raises(WorkspaceError, match="符号链接"):
        ws.inspect_csv("danger.csv")


def test_invalid_numeric_denied(ws):
    (ws.input_dir / "bad.csv").write_text("商品,数量,单价\nA,nope,3\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="不是数字"):
        ws.prepare_sales_report("bad.csv", "商品", "数量", "单价", "报告")


def test_negative_numeric_denied(ws):
    (ws.input_dir / "bad.csv").write_text("商品,数量,单价\nA,-3,3\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="负数"):
        ws.prepare_sales_report("bad.csv", "商品", "数量", "单价", "报告")


def test_missing_column_denied(ws):
    with pytest.raises(WorkspaceError, match="不存在列"):
        ws.prepare_sales_report("sales.csv", "商品", "数量", "总价", "报告")


def test_duplicate_header_denied(ws):
    (ws.input_dir / "bad.csv").write_text("商品,数量,数量\nA,2,3\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="重复列名"):
        ws.inspect_csv("bad.csv")


def test_csv_formula_injection_is_escaped(ws):
    (ws.input_dir / "formula.csv").write_text("商品,数量,单价\n=HYPERLINK(x),2,3\n", encoding="utf-8")
    p = ws.prepare_sales_report("formula.csv", "商品", "数量", "单价", "报告")
    assert "'=HYPERLINK(x)" in p.csv_text
    assert "6.00" in p.markdown


def test_save_writes_only_after_explicit_call(ws):
    p = ws.prepare_sales_report("sales.csv", "商品", "数量", "单价", "测试")
    assert list(ws.output_dir.iterdir()) == []
    ident = uuid4().hex
    results = ws.save(ident, p)
    assert set(results) == {"report.md", "summary.csv"}
    assert results["report.md"].read_text(encoding="utf-8").startswith("# 测试")
    with results["summary.csv"].open(encoding="utf-8-sig", newline="") as f:
        assert list(csv.DictReader(f))[0]["商品"] == "键盘"
    with pytest.raises(WorkspaceError, match="拒绝覆盖"):
        ws.save(ident, p)


def test_invalid_task_id_cannot_write(ws):
    p = ws.prepare_sales_report("sales.csv", "商品", "数量", "单价", "测试")
    with pytest.raises(WorkspaceError, match="编号无效"):
        ws.save("../outside", p)


def test_too_many_rows_rejected(ws):
    (ws.input_dir / "many.csv").write_text("商品,数量,单价\n" + ("A,1,1\n" * 2001), encoding="utf-8")
    with pytest.raises(WorkspaceError, match="超过 2000"):
        ws.inspect_csv("many.csv")


def test_utf8_only(ws):
    (ws.input_dir / "legacy.csv").write_bytes("商品,数量,单价\nA,1,2\n".encode("gbk"))
    with pytest.raises(WorkspaceError, match="UTF-8"):
        ws.inspect_csv("legacy.csv")
