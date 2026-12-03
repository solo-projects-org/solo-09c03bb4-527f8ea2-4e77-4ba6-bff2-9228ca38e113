"""CSV 读取、表头识别与逐行校验。

设计要点
--------
- 变更流水可能有几十万行，所有读取都基于 ``csv.reader`` 逐行迭代，
  绝不把整份文件读成 list/DataFrame；
- 表头同时兼容题目约定的中文列名与常见英文别名；
- 编码优先 UTF-8（含 BOM），解码失败时回退 GB18030（中文 Windows 导出常见）；
- 金额单位为分，按整数解析。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

MISSING = object()


class CsvFormatError(Exception):
    """CSV 结构或内容不符合约定。"""

    def __init__(self, errors: list[str] | str):
        if isinstance(errors, str):
            errors = [errors]
        self.errors = errors
        super().__init__("; ".join(errors[:5]))


def normalize_header(value: object) -> str:
    """表头归一化：去空白、转半角括号、小写，便于别名匹配。"""
    if value is None:
        return ""
    s = str(value).strip().lower()
    s = s.replace("（", "(").replace("）", ")")
    s = s.replace("　", "").replace(" ", "").replace("\t", "")
    return s


def _alias_map(fields: dict[str, list[str]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for field_name, aliases in fields.items():
        for alias in aliases:
            mapping[normalize_header(alias)] = field_name
    return mapping


SNAPSHOT_FIELDS: dict[str, list[str]] = {
    "day": [
        "营业日", "业务日", "营业日期", "日期", "日",
        "day", "business_day", "biz_day", "business_date", "biz_date", "date",
    ],
    "waybill": [
        "运单号", "运单编号", "运单号码", "运单", "单号",
        "waybill_no", "waybill", "waybill_number", "tracking_no",
        "tracking_number", "tracking", "bill_no",
    ],
    "amount": [
        "金额(分)", "金额（分）", "金额分", "金额",
        "amount_cents", "amount_fen", "amount_in_cents", "amount",
        "fee_cents", "fee", "amount_cent",
    ],
}

CHANGE_FIELDS: dict[str, list[str]] = {
    "seq": [
        "流水号", "流水", "流水序号", "流水编号", "序号",
        "serial_no", "serial_number", "serial", "seq", "sequence",
        "sequence_no", "id",
    ],
    "waybill": SNAPSHOT_FIELDS["waybill"],
    "old_day": [
        "原日", "原营业日", "原业务日", "原营业日期", "原日期", "旧营业日",
        "old_day", "original_day", "from_day", "source_day", "src_day",
    ],
    "new_day": [
        "新日", "新营业日", "新业务日", "新营业日期", "新日期",
        "new_day", "to_day", "target_day", "dest_day",
    ],
    "new_amount": [
        "新金额(分)", "新金额（分）", "新金额分", "新金额",
        "new_amount_cents", "new_amount_fen", "new_amount", "amount_cents",
        "amount",
    ],
}


def resolve_columns(header_row: list[str], fields: dict[str, list[str]],
                    source: str = "CSV") -> dict[str, int]:
    """把表头行解析为 ``字段 -> 列下标``，缺列时抛出 CsvFormatError。

    先按归一化别名精确匹配；未命中的字段再按常见子串模糊兜底，
    以兼容 ``营业日期(自然日)``、``变更后金额(分)`` 之类的表头变体。
    """
    alias_to_field = _alias_map(fields)
    columns: dict[str, int] = {}
    for index, cell in enumerate(header_row):
        key = normalize_header(cell)
        if not key:
            continue
        field_name = alias_to_field.get(key)
        if field_name is not None and field_name not in columns:
            columns[field_name] = index

    fuzzy_tokens: dict[str, list[str]] = {
        "day": ["营业日", "业务日", "营业日期", "业务日期", "日期",
                "day", "date", "biz"],
        "waybill": ["运单", "单号", "waybill", "tracking", "bill"],
        "amount": ["金额", "amount", "fee"],
        "seq": ["流水", "序号", "seq", "serial"],
        "old_day": ["原日", "原营业", "原业务", "old", "from", "source"],
        "new_day": ["新日", "新营业", "新业务", "new", "target", "dest"],
        "new_amount": ["新金额", "变更后金额", "newamount", "new_amount",
                       "amount", "金额"],
    }
    used = set(columns.values())
    for field_name in fields:
        if field_name in columns:
            continue
        tokens = fuzzy_tokens.get(field_name, [])
        for index, cell in enumerate(header_row):
            if index in used:
                continue
            key = normalize_header(cell)
            if key and any(token in key for token in tokens):
                columns[field_name] = index
                used.add(index)
                break

    missing = [name for name in fields if name not in columns]
    if missing:
        headers = " | ".join(str(h) for h in header_row)
        raise CsvFormatError(
            f"{source} 缺少必需列 {missing}；实际表头为：{headers}"
        )
    return columns


def open_text(path: str | Path):
    """以合适编码打开 CSV 文本文件（配合 csv 模块使用 ``newline=''``）。"""
    path = Path(path)
    encoding = "utf-8-sig"
    try:
        with path.open("rb") as fh:
            head = fh.read(4096)
        head.decode("utf-8-sig")
    except UnicodeDecodeError:
        encoding = "gb18030"
    return path.open("r", encoding=encoding, newline="")


def iter_rows(path: str | Path) -> Iterator[tuple[int, list[str]]]:
    """逐行产出 ``(行号, 行字段)``，行号从 1 开始（含表头行）。"""
    with open_text(path) as fh:
        reader = csv.reader(fh)
        for lineno, row in enumerate(reader, start=1):
            yield lineno, row


def cell(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return (row[index] or "").strip()


def parse_cents(raw: str, lineno: int, label: str) -> int:
    """把金额文本解析为整数分。"""
    s = (raw or "").strip().replace(",", "")
    if not s:
        raise CsvFormatError(f"第 {lineno} 行：{label}不能为空（金额单位：分）")
    try:
        return int(s)
    except ValueError:
        try:
            value = float(s)
        except ValueError:
            raise CsvFormatError(
                f"第 {lineno} 行：{label}不是整数分：{raw!r}"
            )
        if not value.is_integer():
            raise CsvFormatError(
                f"第 {lineno} 行：{label}必须是整数分，收到 {raw!r}"
            )
        return int(value)


@dataclass
class Snapshot:
    """快照解析结果：``营业日 -> {运单号: 金额分}``。"""

    days: dict[str, dict[str, int]]
    physical_rows: int = 0
    duplicate_rows: int = 0


def load_snapshot(path: str | Path, source: str = "快照 CSV") -> Snapshot:
    """流式加载营业日/运单/金额快照为嵌套字典。

    同一营业日内运单号重复且金额一致时按幂等处理；金额冲突直接报错。
    """
    days: dict[str, dict[str, int]] = {}
    physical_rows = 0
    duplicate_rows = 0
    columns: dict[str, int] | None = None

    for lineno, row in iter_rows(path):
        if lineno == 1:
            columns = resolve_columns(row, SNAPSHOT_FIELDS, source)
            continue
        if not any((c or "").strip() for c in row):
            continue  # 跳过空行
        assert columns is not None
        physical_rows += 1
        day = cell(row, columns["day"])
        waybill = cell(row, columns["waybill"])
        amount_raw = cell(row, columns["amount"])
        errors: list[str] = []
        if not day:
            errors.append(f"第 {lineno} 行：营业日为空")
        if not waybill:
            errors.append(f"第 {lineno} 行：运单号为空")
        amount = None
        if amount_raw == "":
            errors.append(f"第 {lineno} 行：金额为空")
        else:
            try:
                amount = parse_cents(amount_raw, lineno, "金额")
            except CsvFormatError as exc:
                errors.extend(exc.errors)
        if errors:
            raise CsvFormatError(errors)

        day_map = days.setdefault(day, {})
        if waybill in day_map:
            duplicate_rows += 1
            if day_map[waybill] != amount:
                raise CsvFormatError(
                    f"第 {lineno} 行：营业日 {day} 下运单 {waybill} "
                    f"金额冲突：此前为 {day_map[waybill]} 分，本行为 {amount} 分"
                )
        else:
            day_map[waybill] = amount  # type: ignore[assignment]

    return Snapshot(days=days, physical_rows=physical_rows,
                    duplicate_rows=duplicate_rows)


@dataclass(frozen=True)
class ChangeEvent:
    lineno: int
    seq: int
    waybill: str
    old_day: str          # 空串表示新增
    new_day: str          # 空串表示删除
    new_amount: int | None


def iter_changes(path: str | Path, source: str = "变更 CSV") -> Iterator[ChangeEvent]:
    """按文件顺序逐行解析变更事件（调用方负责保证文件按流水号递增）。"""
    columns: dict[str, int] | None = None
    for lineno, row in iter_rows(path):
        if lineno == 1:
            columns = resolve_columns(row, CHANGE_FIELDS, source)
            continue
        if not any((c or "").strip() for c in row):
            continue
        assert columns is not None
        seq_raw = cell(row, columns["seq"])
        waybill = cell(row, columns["waybill"])
        old_day = cell(row, columns["old_day"])
        new_day = cell(row, columns["new_day"])
        amount_raw = cell(row, columns["new_amount"])

        errors: list[str] = []
        try:
            seq = parse_cents(seq_raw, lineno, "流水号")
        except CsvFormatError as exc:
            seq = -1
            errors.extend(exc.errors)
        if not waybill:
            errors.append(f"第 {lineno} 行：运单号为空")
        if not old_day and not new_day:
            errors.append(f"第 {lineno} 行：原日与新日同时为空，不是有效变更")
        new_amount: int | None = None
        if new_day:
            if amount_raw == "":
                errors.append(
                    f"第 {lineno} 行：新日 {new_day} 非空时新金额不能为空"
                )
            else:
                try:
                    new_amount = parse_cents(amount_raw, lineno, "新金额")
                except CsvFormatError as exc:
                    errors.extend(exc.errors)
        if errors:
            raise CsvFormatError(errors)
        yield ChangeEvent(lineno=lineno, seq=seq, waybill=waybill,
                          old_day=old_day, new_day=new_day,
                          new_amount=new_amount)


@dataclass
class ChangeStats:
    rows: int = 0
    seq_min: int | None = None
    seq_max: int | None = None
    strictly_increasing: bool = True
    errors: list[str] = field(default_factory=list)


def inspect_changes(path: str | Path) -> ChangeStats:
    """上传时的轻量校验：行数、流水号范围、严格递增与字段合法性。"""
    stats = ChangeStats()
    last_seq: int | None = None
    for event in iter_changes(path):
        stats.rows += 1
        if stats.seq_min is None or event.seq < stats.seq_min:
            stats.seq_min = event.seq
        if stats.seq_max is None or event.seq > stats.seq_max:
            stats.seq_max = event.seq
        if last_seq is not None and event.seq <= last_seq:
            stats.strictly_increasing = False
            if len(stats.errors) < 20:
                stats.errors.append(
                    f"第 {event.lineno} 行：流水号 {event.seq} 未严格大于 "
                    f"上一行 {last_seq}（变更 CSV 须按号递增且不重复）"
                )
        last_seq = event.seq
    return stats
