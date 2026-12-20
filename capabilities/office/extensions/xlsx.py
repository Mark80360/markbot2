"""Office 能力包：xlsx 读写。openpyxl 缺失时给出明确提示而非崩溃。

安全约束：读取限制文件大小与 zip 解压后总大小（防 zip bomb）、行列与
输出长度；写入限制行列/单元格数，字符串单元格做公式注入转义
（``=``/``+``/``-``/``@`` 开头的值以文本形式存储，不被表格软件当公式
执行），并经同目录临时文件 + ``os.replace`` 原子落盘。
"""

from __future__ import annotations

import os
import tempfile
import zipfile
from pathlib import Path

from pydantic import BaseModel, Field

from markbot.api import ExtensionAPI, Tool, ToolResult

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 200
MAX_ROWS = 20_000
MAX_COLS = 200
MAX_CELLS = 200_000
MAX_CELL_CHARS = 10_000
MAX_OUTPUT_CHARS = 100_000
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _openpyxl():
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise RuntimeError(
            "需要 openpyxl：pip install 'markbot[office]' 或 pip install openpyxl"
        ) from exc
    return openpyxl


def _resolve(ctx, raw: str, *, write: bool = False) -> Path:
    """优先走执行环境：受保护目录（MarkBot home、学习层）与例外目录的判定只有一份。"""
    env = getattr(ctx, "env", None)
    if env is not None and callable(getattr(env, "resolve", None)):
        try:
            return env.resolve(raw, write=write)
        except TypeError:  # 旧执行环境的 resolve 不接受 write 参数
            return env.resolve(raw)
    path = Path(raw).expanduser()
    root = Path(ctx.policy.root).resolve()
    resolved = (root / path).resolve() if not path.is_absolute() else path.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PermissionError(f"路径越界: {raw}") from exc
    return resolved


def _check_readable(path: Path) -> None:
    if not path.is_file():
        raise FileNotFoundError(f"文件不存在: {path}")
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError(f"xlsx 文件过大（{size} 字节，上限 {MAX_FILE_BYTES}）")
    # xlsx 是 zip：限制条目数与解压后总大小，防 zip bomb
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise ValueError(f"xlsx 内含条目过多（{len(infos)}，上限 {MAX_ZIP_ENTRIES}）")
            total = sum(info.file_size for info in infos)
            if total > MAX_UNCOMPRESSED_BYTES:
                raise ValueError(
                    f"xlsx 解压后过大（{total} 字节，上限 {MAX_UNCOMPRESSED_BYTES}）"
                )
    except zipfile.BadZipFile as exc:
        raise ValueError(f"不是有效的 xlsx 文件: {path}") from exc


def _escape_cell(value):
    """公式注入转义：危险前缀的字符串按文本存储（quotePrefix）。"""
    if isinstance(value, str) and value[:1] in _FORMULA_PREFIXES:
        return value, True
    return value, False


class ReadIn(BaseModel):
    path: str = Field(description="xlsx 文件路径", json_schema_extra={"x-markbot-role": "path"})
    sheet: str = Field(default="", description="工作表名，留空取第一个")
    max_rows: int = Field(default=200, ge=1, le=5000)


class WriteIn(BaseModel):
    path: str = Field(description="输出 xlsx 路径", json_schema_extra={"x-markbot-role": "path"})
    sheet: str = Field(default="Sheet1")
    rows: list[list[str | int | float | None]] = Field(
        default_factory=list, description="二维表数据，第一行通常为表头"
    )


class ListIn(BaseModel):
    path: str = Field(description="xlsx 文件路径", json_schema_extra={"x-markbot-role": "path"})


def setup(api: ExtensionAPI) -> None:
    async def xlsx_list_sheets(ctx, args: ListIn) -> ToolResult:
        try:
            openpyxl = _openpyxl()
            path = _resolve(ctx, args.path)
            _check_readable(path)
            wb = openpyxl.load_workbook(path, read_only=True)
            try:
                names = list(wb.sheetnames)[:100]
            finally:
                wb.close()
        except Exception as exc:  # noqa: BLE001
            return ToolResult.error(str(exc))
        return ToolResult(content="\n".join(names) or "（无工作表）")

    async def xlsx_read(ctx, args: ReadIn) -> ToolResult:
        try:
            openpyxl = _openpyxl()
            path = _resolve(ctx, args.path)
            _check_readable(path)
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                ws = wb[args.sheet] if args.sheet else wb[wb.sheetnames[0]]
                rows: list[str] = []
                used = 0
                for index, row in enumerate(ws.iter_rows(values_only=True)):
                    if index >= args.max_rows:
                        break
                    cells = [
                        "" if cell is None else str(cell)[:MAX_CELL_CHARS]
                        for cell in list(row)[:MAX_COLS]
                    ]
                    line = "\t".join(cells)
                    used += len(line) + 1
                    if used > MAX_OUTPUT_CHARS:
                        rows.append("…（输出过长已截断）")
                        break
                    rows.append(line)
            finally:
                wb.close()
        except Exception as exc:  # noqa: BLE001
            return ToolResult.error(str(exc))
        return ToolResult(content="\n".join(rows) or "（空表）", details={"rows": len(rows)})

    async def xlsx_write(ctx, args: WriteIn) -> ToolResult:
        try:
            if len(args.rows) > MAX_ROWS:
                return ToolResult.error(f"行数过多（{len(args.rows)}，上限 {MAX_ROWS}）")
            cells_total = sum(len(row) for row in args.rows)
            if cells_total > MAX_CELLS:
                return ToolResult.error(f"单元格过多（{cells_total}，上限 {MAX_CELLS}）")
            if any(len(row) > MAX_COLS for row in args.rows):
                return ToolResult.error(f"列数过多（上限 {MAX_COLS}）")
            openpyxl = _openpyxl()
            path = _resolve(ctx, args.path, write=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = (args.sheet or "Sheet1")[:31]
            for row in args.rows:
                ws.append(
                    [
                        value[:MAX_CELL_CHARS] if isinstance(value, str) else value
                        for value in row
                    ]
                )
            # 公式转义：危险前缀字符串强制文本类型 + quotePrefix，
            # 表格软件打开时不会当作公式执行
            for row_cells in ws.iter_rows():
                for cell in row_cells:
                    _, risky = _escape_cell(cell.value)
                    if risky:
                        cell.data_type = "s"
                        cell.quotePrefix = True
            # 原子落盘：同目录临时文件写完再 replace，中途失败不留半截文件，
            # 也不跟随目标路径的符号链接写到别处（replace 替换链接本身）
            fd, tmp_name = tempfile.mkstemp(
                dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                wb.save(tmp_path)
                os.replace(tmp_path, path)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
        except Exception as exc:  # noqa: BLE001
            return ToolResult.error(str(exc))
        return ToolResult(content=f"已写入 {path}（{len(args.rows)} 行）")

    api.register_tool(
        Tool(
            name="xlsx_list_sheets",
            description="列出 xlsx 工作表名",
            params=ListIn,
            handler=xlsx_list_sheets,
            capabilities=frozenset({"fs.read:./**"}),
            safe_readonly=True,
            expose="deferred",
        )
    )
    api.register_tool(
        Tool(
            name="xlsx_read",
            description="读取 xlsx 工作表为制表符分隔文本",
            params=ReadIn,
            handler=xlsx_read,
            capabilities=frozenset({"fs.read:./**"}),
            safe_readonly=True,
            expose="deferred",
        )
    )
    api.register_tool(
        Tool(
            name="xlsx_write",
            description="把二维数据写入 xlsx 文件",
            params=WriteIn,
            handler=xlsx_write,
            capabilities=frozenset({"fs.write:./**"}),
            expose="deferred",
        )
    )


__all__ = ["setup"]
