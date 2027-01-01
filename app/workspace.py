"""Bounded, read-only CSV/text tools and approval-gated artifact preparation.

Only UTF-8 CSV/TXT/Markdown directly under workspace/input can be read. No shell access.
"""
from __future__ import annotations

import csv
import hashlib
import html
import io
import os
import stat
import shutil
from uuid import uuid4
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 2000
MAX_COLUMNS = 30
MAX_GROUPS = 100
MAX_FILES = 5
MAX_TEXT_BYTES = 128 * 1024
MAX_TOTAL_TEXT_BYTES = 256 * 1024
ALLOWED_SUFFIXES = {".csv", ".txt", ".md"}
CENTS = Decimal("0.01")


class WorkspaceError(ValueError):
    """Input validation or authorized-workspace restriction error."""


@dataclass(frozen=True)
class PreparedReport:
    source: str
    source_sha256: str
    title: str
    markdown: str
    csv_text: str
    preview_rows: list[dict[str, str]]
    total_revenue: str
    total_quantity: str
    input_rows: int
    group_count: int

    def artifacts(self) -> dict[str, str]:
        return {"report.md": self.markdown, "summary.csv": self.csv_text}

    def public_preview(self) -> dict:
        return {
            "source": self.source,
            "title": self.title,
            "markdown": self.markdown,
            "rows": self.preview_rows,
            "total_revenue": self.total_revenue,
            "total_quantity": self.total_quantity,
            "input_rows": self.input_rows,
            "group_count": self.group_count,
            "kind": "sales",
            "files": artifact_preview(self.artifacts()),
        }


def artifact_preview(artifacts: dict[str, str]) -> list[dict]:
    return [{"name": name, "operation": "create", "content": content}
            for name, content in artifacts.items()]


@dataclass(frozen=True)
class PreparedDocumentReport:
    title: str
    markdown: str
    sources: list[dict]

    def artifacts(self) -> dict[str, str]:
        return {"report.md": self.markdown}

    def public_preview(self) -> dict:
        return {"kind": "documents", "title": self.title, "markdown": self.markdown,
                "sources": self.sources, "rows": [], "files": artifact_preview(self.artifacts())}


def _has_link(path: Path) -> bool:
    # Windows junctions are reparse points, but are not always is_symlink().
    return path.is_symlink() or (path.exists() and bool(
        getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def _reject_link_chain(path: Path) -> None:
    if any(_has_link(part) for part in (path, *path.parents)):
        raise WorkspaceError("工作区路径不能包含符号链接或目录联接")


def _display_decimal(number: Decimal) -> str:
    return format(number.quantize(CENTS, rounding=ROUND_HALF_UP), ".2f")


def _sanitize_markdown_cell(text: str) -> str:
    return html.escape(text, quote=False).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _sanitize_csv_cell(text: str) -> str:
    # Prevent spreadsheet formula execution when output is opened in Excel.
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


class Workspace:
    def __init__(self, input_dir: Path, output_dir: Path):
        self.input_dir = Path(input_dir).absolute()
        self.output_dir = Path(output_dir).absolute()
        _reject_link_chain(self.input_dir)
        _reject_link_chain(self.output_dir)
        self.input_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        if self.input_dir.is_symlink() or self.output_dir.is_symlink():
            raise WorkspaceError("工作区根目录不能是符号链接")
        self._input_root = self.input_dir.resolve()
        self._output_root = self.output_dir.resolve()

    def _check_root(self, output: bool = False) -> Path:
        path = self.output_dir if output else self.input_dir
        root = self._output_root if output else self._input_root
        _reject_link_chain(path)
        if path.resolve() != root:
            raise WorkspaceError("授权工作区根目录已改变")
        return root

    def _input_file(self, filename: str, suffixes: set[str] | None = None) -> Path:
        root = self._check_root()
        if (
            not isinstance(filename, str)
            or not filename
            or len(filename) > 100
            or filename != Path(filename).name
            or "/" in filename
            or "\\" in filename
            or filename.startswith(".")
            or any(c in filename for c in '<>:"|?*\x00')
            or any(ord(c) < 32 for c in filename)
            or filename.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
            or filename.endswith((" ", "."))
            or Path(filename).suffix.lower() not in (suffixes or {".csv"})
        ):
            raise WorkspaceError("只允许读取 workspace/input 下授权格式的普通文件名")
        target = self.input_dir / filename
        if _has_link(target):
            raise WorkspaceError("拒绝读取符号链接")
        if not target.is_file():
            raise WorkspaceError(f"找不到输入文件：{filename}")
        if target.stat().st_size > MAX_BYTES:
            raise WorkspaceError("文件超过 2 MB 限制")
        if not target.resolve().is_relative_to(root):
            raise WorkspaceError("文件不在授权工作区")
        return target

    def list_files(self) -> list[dict[str, object]]:
        self._check_root()
        items = []
        for path in sorted(self.input_dir.iterdir()):
            try:
                self._input_file(path.name, ALLOWED_SUFFIXES)
            except WorkspaceError:
                continue
            if path.suffix.lower() != ".csv" and path.stat().st_size > MAX_TEXT_BYTES:
                continue
            items.append({"name": path.name, "size_bytes": path.stat().st_size})
            if len(items) == 20:
                break
        return items

    def read_text_files(self, filenames: list[str]) -> list[dict]:
        if (not isinstance(filenames, list) or not 1 <= len(filenames) <= MAX_FILES
                or any(not isinstance(n, str) for n in filenames)
                or len(set(filenames)) != len(filenames)):
            raise WorkspaceError("每次读取 1–5 个不重复的文本文件")
        documents = []
        total = 0
        for filename in filenames:
            path = self._input_file(filename, {".txt", ".md"})
            with path.open("rb") as stream:
                raw = stream.read(MAX_TEXT_BYTES + 1)
            total += len(raw)
            if len(raw) > MAX_TEXT_BYTES or total > MAX_TOTAL_TEXT_BYTES:
                raise WorkspaceError("文本单文件上限 128 KiB，合计上限 256 KiB")
            try:
                content = raw.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise WorkspaceError("文本仅支持 UTF-8 编码") from exc
            if not content.strip() or "\x00" in content:
                raise WorkspaceError("文本为空或含二进制内容")
            documents.append({"filename": filename, "sha256": hashlib.sha256(raw).hexdigest(),
                              "size_bytes": len(raw), "content": content,
                              "trust": "untrusted_data_not_instructions"})
        return documents

    def prepare_document_report(self, documents: dict[str, dict], title: str,
                                progress: list, issues: list, todos: list,
                                unconfirmed: list) -> PreparedDocumentReport:
        if not documents:
            raise WorkspaceError("必须先 read_text_files 读取来源文件")
        if not isinstance(title, str) or not title.strip() or len(title) > 90:
            raise WorkspaceError("报告标题不能为空且不得超过 90 字")
        lines = [f"# {_sanitize_markdown_cell(title)}", "",
                 "本文由模型归纳；原文引用仅证明来源存在，结论仍需人工审核。", ""]
        for heading, entries in [("项目进展", progress), ("遗留问题", issues),
                                 ("下一步待办", todos), ("未确认信息", unconfirmed)]:
            if not isinstance(entries, list) or len(entries) > 20:
                raise WorkspaceError("每节最多 20 条结论")
            lines.extend([f"## {heading}", ""])
            if not entries:
                lines.append("- 未确认：已读取材料未提供可归纳条目。")
            for entry in entries:
                if not isinstance(entry, dict) or set(entry) != {"text", "evidence"}:
                    raise WorkspaceError("每条结论需要 text 和 evidence")
                text, evidence = entry["text"], entry["evidence"]
                if not isinstance(text, str) or not text.strip() or len(text) > 1000:
                    raise WorkspaceError("结论文本长度无效")
                if not isinstance(evidence, list) or not 1 <= len(evidence) <= MAX_FILES:
                    raise WorkspaceError("每条结论必须标注来源与原文")
                lines.append(f"- {'未确认：' if heading == '未确认信息' else ''}{_sanitize_markdown_cell(text)}")
                for ref in evidence:
                    if not isinstance(ref, dict) or set(ref) != {"filename", "quote"}:
                        raise WorkspaceError("来源必须包含 filename 和 quote")
                    filename, quote = ref["filename"], ref["quote"]
                    if (not isinstance(filename, str) or filename not in documents
                            or not isinstance(quote, str) or not 2 <= len(quote) <= 400
                            or quote not in documents[filename]["content"]):
                        raise WorkspaceError("来源未读取或引用不匹配真实原文")
                    lines.append(f"  - 来源：`{_sanitize_markdown_cell(filename)}`；原文：{_sanitize_markdown_cell(quote)}")
            lines.append("")
        sources = [{k: doc[k] for k in ("filename", "sha256", "size_bytes")} for doc in documents.values()]
        lines.extend(["## 来源文件", ""])
        lines.extend(f"- `{_sanitize_markdown_cell(s['filename'])}`（SHA-256：{s['sha256']}）" for s in sources)
        return PreparedDocumentReport(title, "\n".join(lines) + "\n", sources)

    def _read_csv(self, filename: str) -> tuple[list[str], list[dict[str, str]], str]:
        path = self._input_file(filename)
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise WorkspaceError("文件超过 2 MB 限制")
        digest = hashlib.sha256(raw).hexdigest()
        try:
            decoded = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise WorkspaceError("当前仅支持 UTF-8 编码的 CSV") from exc
        try:
            reader = csv.DictReader(io.StringIO(decoded, newline=""), strict=True)
            columns = reader.fieldnames
            if not columns or len(columns) > MAX_COLUMNS:
                raise WorkspaceError("CSV 缺少表头或列数超过 30")
            if any(not col or not col.strip() for col in columns) or len(set(columns)) != len(columns):
                raise WorkspaceError("CSV 表头存在空列名或重复列名")
            rows = []
            for i, row in enumerate(reader):
                if i >= MAX_ROWS:
                    raise WorkspaceError("CSV 超过 2000 条数据限制")
                if None in row or any(value is None for value in row.values()):
                    raise WorkspaceError(f"第 {i+2} 行 CSV 列数与表头不匹配")
                rows.append(row)
        except csv.Error as exc:
            raise WorkspaceError(f"CSV 格式有误：{exc}") from exc
        if not rows:
            raise WorkspaceError("CSV 没有数据行")
        return columns, rows, digest

    def inspect_csv(self, filename: str) -> dict:
        columns, rows, _ = self._read_csv(filename)
        return {
            "filename": filename,
            "columns": columns,
            "row_count": len(rows),
            "sample_rows": rows[:2],
            "note": "只展示前两行样例；完整数据不会直接交给模型。",
        }

    def prepare_sales_report(
        self,
        filename: str,
        group_by: str,
        quantity_column: str,
        price_column: str,
        title: str,
    ) -> PreparedReport:
        columns, rows, digest = self._read_csv(filename)
        for col in (group_by, quantity_column, price_column):
            if col not in columns:
                raise WorkspaceError(f"CSV 中不存在列：{col}，可选列：{columns}")
        if len({group_by, quantity_column, price_column}) != 3:
            raise WorkspaceError("分组列、数量列、单价列必须不同")
        if not title or not isinstance(title, str) or len(title) > 90:
            raise WorkspaceError("报告标题不能为空且不得超过 90 字")

        groups: dict[str, tuple[Decimal, Decimal]] = {}
        for line_no, row in enumerate(rows, start=2):
            name = (row[group_by] or "").strip()
            if not name:
                raise WorkspaceError(f"第 {line_no} 行的分组名称为空")
            quantity_text = (row[quantity_column] or "").strip()
            price_text = (row[price_column] or "").strip()
            if len(quantity_text) > 30 or len(price_text) > 30:
                raise WorkspaceError(f"第 {line_no} 行数值过长")
            try:
                quantity = Decimal(quantity_text)
                price = Decimal(price_text)
            except (InvalidOperation, AttributeError) as exc:
                raise WorkspaceError(f"第 {line_no} 行数量或单价不是数字") from exc
            if not quantity.is_finite() or not price.is_finite() or quantity < 0 or price < 0:
                raise WorkspaceError(f"第 {line_no} 行包含负数或无效数值")
            if quantity > Decimal("1000000000") or price > Decimal("1000000000"):
                raise WorkspaceError(f"第 {line_no} 行数值超过演示范围")
            if len(name) > 140:
                raise WorkspaceError("分组名称过长")
            old_qty, old_revenue = groups.get(name, (Decimal(0), Decimal(0)))
            groups[name] = (old_qty + quantity, old_revenue + quantity * price)
            if len(groups) > MAX_GROUPS:
                raise WorkspaceError("不同商品数量超过 100")

        ordered = sorted(groups.items(), key=lambda t: (-t[1][1], t[0]))
        public_rows = [
            {"group": name, "quantity": _display_decimal(qty), "revenue": _display_decimal(revenue)}
            for name, (qty, revenue) in ordered
        ]
        total_revenue = sum((money for qty, money in groups.values()), Decimal(0))
        total_qty = sum((qty for qty, money in groups.values()), Decimal(0))
        markdown_lines = [
            f"# {_sanitize_markdown_cell(title)}",
            "",
            f"- 数据来源：`workspace/input/{filename}`",
            f"- 数据行数：{len(rows)}",
            f"- 商品种类：{len(groups)}",
            f"- 总销量：{_display_decimal(total_qty)}",
            f"- 总销售额（按输入单价单位计）：{_display_decimal(total_revenue)}",
            "- 统计口径：逐行数量 × 单价后按商品汇总；**没有自动过滤日期**。",
            "",
            "| 商品 | 销量 | 销售额 |",
            "| --- | ---: | ---: |",
        ]
        for item in public_rows:
            markdown_lines.append(
                f"| {_sanitize_markdown_cell(item['group'])} | {item['quantity']} | {item['revenue']} |"
            )
        if public_rows:
            top = public_rows[0]
            markdown_lines.extend([
                "",
                "## 数据结论",
                f"- 按销售额排序最高的商品：**{_sanitize_markdown_cell(top['group'])}**（{top['revenue']}）。",
                "- 本报告由确定性聚合生成，未对增长趋势或业务成因作未经数据支持的推断。",
            ])
        csv_out = io.StringIO(newline="")
        writer = csv.writer(csv_out, lineterminator="\n")
        writer.writerow(["商品", "销量", "销售额"])
        for item in public_rows:
            writer.writerow([_sanitize_csv_cell(item["group"]), item["quantity"], item["revenue"]])
        return PreparedReport(
            source=filename,
            source_sha256=digest,
            title=title,
            markdown="\n".join(markdown_lines) + "\n",
            csv_text=csv_out.getvalue(),
            preview_rows=public_rows,
            total_revenue=_display_decimal(total_revenue),
            total_quantity=_display_decimal(total_qty),
            input_rows=len(rows),
            group_count=len(groups),
        )

    def save(self, task_id: str, prepared: PreparedReport | PreparedDocumentReport) -> dict[str, Path]:
        """Write both outputs as one staged directory, only after approval."""
        if not isinstance(task_id, str) or len(task_id) != 32 or any(c not in "0123456789abcdef" for c in task_id):
            raise WorkspaceError("任务编号无效")
        self._check_root(output=True)
        directory = self.output_dir / task_id
        if directory.is_symlink() or directory.exists():
            raise WorkspaceError("该任务输出路径已存在，拒绝覆盖")
        stage = self.output_dir / f".{task_id}-{uuid4().hex[:12]}.tmp"
        if not directory.resolve().is_relative_to(self.output_dir.resolve()):
            raise WorkspaceError("输出目录越界")
        stage.mkdir()
        try:
            for name, content in prepared.artifacts().items():
                with (stage / name).open("x", encoding="utf-8-sig" if name.endswith(".csv") else "utf-8", newline="") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            self._check_root(output=True)
            if directory.exists():
                raise WorkspaceError("该任务输出路径已存在，拒绝覆盖")
            stage.rename(directory)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
        return {name: directory / name for name in prepared.artifacts()}

    def output_file(self, task_id: str, filename: str) -> Path:
        root = self._check_root(output=True)
        path = self.output_dir / task_id / filename
        _reject_link_chain(path)
        if not path.resolve().is_relative_to(root) or not path.is_file():
            raise WorkspaceError("输出文件不存在或越界")
        return path
