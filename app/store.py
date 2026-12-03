"""任务日档的磁盘索引（SQLite）。

为什么需要它
------------
单个营业日可能有上百万条运单。旧实现把基准/待交两张快照以
``营业日 -> {运单号: 金额}`` 的 Python 嵌套字典驻留进程内存，
当营业日数固定、单日行数 M 增长时，峰值 RSS 随 M 线性增长。

本模块把两份快照逐行流式解析后写入任务目录下的 ``index.sqlite3``
（标准库 sqlite3，无需额外依赖）：

- 解析与分批写入始终逐行进行，Python 侧只保留固定大小的批次；
- 同日同单重复行用 SQL 分组判定：同额合并为一笔（``dup_rows`` 计数），
  异额时取出**首行与首个异额行的行号和金额**，即使两行分处文件首尾也能
  精确指出冲突行并拒绝整份上传；
- 规范表 ``baseline / pending`` 以 ``(营业日, 运单号)`` 为主键
  （``WITHOUT ROWID`` 聚集索引），试算时的逐单 old/new 取值都是 O(log M)
  的主键点查，进程内存只保留 O(营业日数) 的 ``bad`` 计数与分页缓存。

CSV 仍是唯一的原始事实来源；``index.sqlite3`` 只是可重建的派生缓存：
旧任务目录（只有三份 CSV + meta.json）在首次试算时自动建索引，
因此兼容原 API 与旧任务数据。
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .csvio import (
    CsvFormatError,
    SNAPSHOT_FIELDS,
    cell,
    open_text,
    parse_cents,
    resolve_columns,
)

INDEX_FILENAME = "index.sqlite3"
INDEX_SCHEMA = 2
BATCH_ROWS = 20_000
CONFLICT_REPORT_LIMIT = 10
# 启动时清理超过该年龄的崩溃残留临时文件（秒）
STALE_TEMP_AGE_SECONDS = 3600


@dataclass(frozen=True)
class SnapshotIndexStats:
    """一份快照入库后的统计（行数均指去重后的规范笔数）。"""

    physical_rows: int
    duplicate_rows: int
    days: int
    waybill_rows: int

    def as_meta(self) -> dict[str, int]:
        return {
            "physical_rows": self.physical_rows,
            "duplicate_rows": self.duplicate_rows,
            "days": self.days,
            "waybill_rows": self.waybill_rows,
        }


def connect_readonly(path: Path) -> sqlite3.Connection:
    """以只读 URI 打开索引库（试算请求使用，绝不修改持久索引）。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _ingest_snapshot(db: sqlite3.Connection, csv_path: Path,
                     table: str, source: str) -> SnapshotIndexStats:
    """流式解析一份快照 CSV 并写入规范表 ``table``（``baseline``/``pending``）。

    校验失败抛 :class:`CsvFormatError`；金额冲突的错误信息带两个冲突行号。
    """
    raw_table = f"raw_{table}"
    db.execute(f"DROP TABLE IF EXISTS {table}")
    db.execute(f"DROP TABLE IF EXISTS {raw_table}")
    db.execute(
        f"CREATE TABLE {raw_table} ("
        "lineno INTEGER NOT NULL, day TEXT NOT NULL, "
        "waybill TEXT NOT NULL, amount INTEGER NOT NULL)"
    )

    columns: dict[str, int] | None = None
    physical_rows = 0
    batch: list[tuple[int, str, str, int]] = []

    def flush() -> None:
        if batch:
            db.executemany(
                f"INSERT INTO {raw_table}(lineno, day, waybill, amount) "
                "VALUES (?, ?, ?, ?)",
                batch,
            )
            batch.clear()

    with open_text(csv_path) as fh:
        reader = csv.reader(fh)
        for lineno, row in enumerate(reader, start=1):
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
            amount: int | None = None
            if amount_raw == "":
                errors.append(f"第 {lineno} 行：金额为空（金额单位：分）")
            else:
                try:
                    amount = parse_cents(amount_raw, lineno, "金额")
                except CsvFormatError as exc:
                    errors.extend(exc.errors)
            if errors:
                raise CsvFormatError(errors)

            batch.append((lineno, day, waybill, amount))  # type: ignore[arg-type]
            if len(batch) >= BATCH_ROWS:
                flush()
    flush()
    db.commit()

    # ---- 同日同单重复：先找金额不一致的组（即使两行隔了整个文件）--------
    conflict_groups = db.execute(
        f"SELECT day, waybill, COUNT(*) AS c, COUNT(DISTINCT amount) AS da "
        f"FROM {raw_table} GROUP BY day, waybill "
        f"HAVING da > 1 LIMIT {CONFLICT_REPORT_LIMIT + 1}"
    ).fetchall()

    conflict_messages: list[str] = []
    for day, waybill, group_count, _distinct in conflict_groups[:CONFLICT_REPORT_LIMIT]:
        first = db.execute(
            f"SELECT lineno, amount FROM {raw_table} "
            "WHERE day=? AND waybill=? ORDER BY lineno LIMIT 1",
            (day, waybill),
        ).fetchone()
        other = db.execute(
            f"SELECT lineno, amount FROM {raw_table} "
            "WHERE day=? AND waybill=? AND amount <> ? ORDER BY lineno LIMIT 1",
            (day, waybill, first[1]),
        ).fetchone()
        if other is None:  # 防御：HAVING 已保证存在异额行
            continue
        conflict_messages.append(
            f"{source}：营业日 {day} 下运单 {waybill} 的重复行金额冲突——"
            f"第 {first[0]} 行为 {first[1]} 分，第 {other[0]} 行为 {other[1]} 分"
            f"（该同单共 {group_count} 行）；同日同单异额必须指出冲突行并拒收，"
            "请核对两份行后重新上传"
        )

    total_conflict_groups = db.execute(
        f"SELECT COUNT(*) FROM ("
        f"SELECT 1 FROM {raw_table} GROUP BY day, waybill HAVING COUNT(DISTINCT amount) > 1)"
    ).fetchone()[0]
    if conflict_messages:
        shown = len(conflict_messages)
        if total_conflict_groups > shown:
            conflict_messages.append(
                f"另有 {total_conflict_groups - shown} 组同日同单金额冲突未逐一列出"
            )
        raise CsvFormatError(conflict_messages)

    # ---- 同额重复幂等合并为规范表（每 日+单 一笔）----------------------
    db.execute(
        f"CREATE TABLE {table} ("
        "day TEXT NOT NULL, waybill TEXT NOT NULL, amount INTEGER NOT NULL, "
        "first_lineno INTEGER NOT NULL, dup_rows INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (day, waybill)) WITHOUT ROWID"
    )
    db.execute(
        f"INSERT INTO {table}(day, waybill, amount, first_lineno, dup_rows) "
        f"SELECT day, waybill, MIN(amount), MIN(lineno), COUNT(*) - 1 "
        f"FROM {raw_table} GROUP BY day, waybill"
    )
    db.execute(f"DROP TABLE {raw_table}")
    db.commit()

    days = db.execute(f"SELECT COUNT(DISTINCT day) FROM {table}").fetchone()[0]
    waybill_rows = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return SnapshotIndexStats(
        physical_rows=physical_rows,
        duplicate_rows=max(0, physical_rows - waybill_rows),
        days=days,
        waybill_rows=waybill_rows,
    )


def _index_is_usable(path: Path) -> bool:
    """检查已有索引是否为当前版本且表结构完整（损坏则重建）。"""
    try:
        conn = connect_readonly(path)
        try:
            version = conn.execute(
                "SELECT value FROM index_meta WHERE key='schema'"
            ).fetchone()
            if version is None or int(version[0]) != INDEX_SCHEMA:
                return False
            for table in ("baseline", "pending"):
                conn.execute(f"SELECT day, waybill, amount FROM {table} LIMIT 1").fetchone()
            return True
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return False


def build_job_index(job_dir: Path) -> Path:
    """在任务目录中原子构建 ``index.sqlite3``，返回索引路径。

    先写同目录临时库，全部入库与校验成功后 ``os.replace`` 原子就位；
    任何失败都删除本次临时库，不留下半成品索引。
    """
    job_dir = Path(job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".index-build-", suffix=".sqlite3", dir=str(job_dir)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.unlink()  # 交由 sqlite 新建，避免 mkstemp 留下的空文件句柄语义
    except FileNotFoundError:
        pass

    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        baseline_stats = _ingest_snapshot(
            conn, job_dir / "baseline.csv", "baseline", "基准快照"
        )
        pending_stats = _ingest_snapshot(
            conn, job_dir / "pending.csv", "pending", "待交明细"
        )
        conn.execute(
            "CREATE TABLE index_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        meta_rows = [
            ("schema", str(INDEX_SCHEMA)),
            ("baseline", json.dumps(baseline_stats.as_meta(), ensure_ascii=False)),
            ("pending", json.dumps(pending_stats.as_meta(), ensure_ascii=False)),
        ]
        conn.executemany(
            "INSERT INTO index_meta(key, value) VALUES (?, ?)", meta_rows
        )
        conn.commit()
    except BaseException:
        conn.close()
        _quiet_unlink(tmp_path)
        for suffix in ("-journal", "-wal", "-shm"):
            _quiet_unlink(Path(str(tmp_path) + suffix))
        raise
    else:
        conn.close()

    final_path = job_dir / INDEX_FILENAME
    os.replace(tmp_path, final_path)
    return final_path


def ensure_job_index(job_dir: Path | str) -> Path:
    """返回可用的任务索引路径；旧任务（无索引）自动从 CSV 重建。"""
    job_dir = Path(job_dir)
    final_path = job_dir / INDEX_FILENAME
    if final_path.is_file() and _index_is_usable(final_path):
        return final_path
    return build_job_index(job_dir)


def read_index_stats(index_path: Path) -> dict[str, SnapshotIndexStats]:
    """从索引元数据读回两份快照的统计（上传摘要用）。"""
    conn = connect_readonly(index_path)
    try:
        out: dict[str, SnapshotIndexStats] = {}
        for key in ("baseline", "pending"):
            raw = conn.execute(
                "SELECT value FROM index_meta WHERE key=?", (key,)
            ).fetchone()
            if raw is None:  # 极旧/异常索引兜底：直接数表
                table = key
                days = conn.execute(
                    f"SELECT COUNT(DISTINCT day) FROM {table}"
                ).fetchone()[0]
                rows = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                out[key] = SnapshotIndexStats(rows, 0, days, rows)
            else:
                data = json.loads(raw[0])
                out[key] = SnapshotIndexStats(**data)
        return out
    finally:
        conn.close()


def cleanup_stale_temp(jobs_dir: Path | str, temp_dir: Path | str | None = None) -> int:
    """清理崩溃残留的索引构建临时库与试算临时库（仅删超过 1 小时的）。

    正常请求的临时库都在 ``finally`` 中即时删除；这里只处理进程被强杀等
    极端情况的残留，返回删除文件数。
    """
    import time

    now = time.time()
    removed = 0

    jobs = Path(jobs_dir)
    if jobs.is_dir():
        for pattern in (".index-build-*.sqlite3*",):
            for path in jobs.glob(f"*/{pattern}"):
                try:
                    if now - path.stat().st_mtime > STALE_TEMP_AGE_SECONDS:
                        path.unlink()
                        removed += 1
                except OSError:
                    pass

    tmp = Path(temp_dir) if temp_dir is not None else Path(tempfile.gettempdir())
    if tmp.is_dir():
        for path in tmp.glob("wb-trial-*.sqlite3*"):
            try:
                if now - path.stat().st_mtime > STALE_TEMP_AGE_SECONDS:
                    path.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def _quiet_unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
