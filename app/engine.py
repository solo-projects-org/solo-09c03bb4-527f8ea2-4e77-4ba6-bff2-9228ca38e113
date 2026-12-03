"""核心试算引擎（磁盘索引 + 精确增量计数）。

语义模型
========
- 基准快照是基准流水号 ``B`` 时点的状态：``营业日 -> {运单号: 金额分}``；
- 变更 CSV 按流水号递增，每行是一个事件：
  * 原日为空、新日非空：新增运单到新日；
  * 新日为空、原日非空：从原日删除运单；
  * 两者都非空：把运单从原日移到新日，并把金额更新为新金额
    （原日与新日相同即同日金额更正）。**一次跨日更正的迁出与迁入
    属于同一个流水号**，打分时只产生一个候选点，且两个日档的
    ``bad`` 计数在同一事件内先后更新。
- 流水号 ``s`` 下的推得状态 = 基准状态叠加所有 ``B < seq <= s`` 的变更。
- 某待交日档可复用  ⇔  待交该日的 ``{运单: 金额}`` 与推得当日映射完全相等
  （SQLite 主键 + 精确聚合比较，天然忽略行序）。

性能与内存
==========
- 百万行级日档以 SQLite 规范表驻留任务索引（磁盘），试算时把基准表
  复制到一次性 scratch 库作为可变 ``state``；Python 进程不持有
  ``营业日->{运单:金额}`` 大字典，峰值内存只随营业日数 D（固定）与
  响应截取上限增长，不随单日明细条数 M 线性增长；
- 变更文件始终用 ``iter_changes`` 逐行流式扫描一次：做缺口检测、状态
  推进与全部候选流水号打分；每个日档维护精确的 ``bad`` 计数
  （该日并集中金额/归属不一致的运单数），单次变更只触及至多两个日档，
  每次 O(1) 增减其贡献，旧/新值通过主键点查从 SQLite 取得；
  ``bad[d]==0`` 即两档完全相等，打分精确而非哈希近似；
- 选出最优号后，再流式重放一次变更重建该号状态，用 SQL 聚合产出
  逐日差异总数、截断明细与运单级差异流，保证网页差异总数、截取明细、
  日期清单与运单级下载全部对应同一个推荐号；
- 每次试算的 scratch 库在 ``finally`` 中删除，失败也清理本次临时数据；
  持久索引只读挂载，试算无状态，上传后可反复换区间。
"""

from __future__ import annotations

import heapq
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .csvio import MISSING, ChangeEvent, iter_changes
from .store import ensure_job_index, read_index_stats

CURVE_BUCKETS = 480          # 曲线最多保留的采样点
TOP_CANDIDATES = 20          # 返回的候选榜单条数
FLAT_MISSING_LIMIT = 5000    # 缺口号扁平列表的最大长度
DETAIL_LIMIT = 200           # 每个日档每侧明细截取行数
DIFF_WAYBILL_LIMIT = 100      # 每个日档内联列出的不一致运单数


class TrialError(ValueError):
    """试算参数或任务状态错误（对应 HTTP 400）。"""


@dataclass(frozen=True)
class JobFiles:
    baseline: Path
    pending: Path
    changes: Path
    baseline_seq: int

    @property
    def job_dir(self) -> Path:
        return self.baseline.parent


def parse_seq_param(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise TrialError(f"{name} 必须是整数")
    try:
        text = str(value).strip()
        number = int(text)
    except (TypeError, ValueError):
        raise TrialError(f"{name} 必须是整数，收到：{value!r}") from None
    if number < 0:
        raise TrialError(f"{name} 不能为负数，收到：{number}")
    return number


def validate_range(baseline_seq: int, lo: int, hi: int) -> None:
    if lo < baseline_seq:
        raise TrialError(
            f"区间起点 {lo} 不能早于基准流水号 {baseline_seq}"
        )
    if hi < lo:
        raise TrialError(f"区间末号 {hi} 不能小于区间起点 {lo}")


# --------------------------------------------------------------------------- #
# Scratch SQLite 库
# --------------------------------------------------------------------------- #

def _scratch_dir() -> Path:
    """试算临时库目录（可用 WB_TRIAL_TMPDIR 覆盖，便于自测清理断言）。"""
    directory = Path(os.environ.get("WB_TRIAL_TMPDIR", tempfile.gettempdir()))
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _new_scratch_db(index_path: Path) -> tuple[sqlite3.Connection, Path]:
    """创建一次性试算库：``state`` 从持久索引的基准表复制，``src`` 只读挂载。"""
    fd, tmp_name = tempfile.mkstemp(
        prefix="wb-trial-", suffix=".sqlite3", dir=str(_scratch_dir())
    )
    os.close(fd)
    scratch_path = Path(tmp_name)
    try:
        scratch_path.unlink()  # 交由 sqlite 新建
    except FileNotFoundError:
        pass

    conn = sqlite3.connect(str(scratch_path), uri=False)
    conn.execute("PRAGMA cache_size=-2048")  # 约 2 MiB 页缓存，避免随 M 膨胀
    conn.execute("PRAGMA temp_store=FILE")
    # 绑定参数 + URI 只读挂载持久任务索引（pending 表通过 src.pending 访问）
    conn.execute("ATTACH DATABASE ? AS src", (f"file:{index_path}?mode=ro",))
    conn.execute(
        "CREATE TABLE state ("
        "day TEXT NOT NULL, waybill TEXT NOT NULL, amount INTEGER NOT NULL, "
        "PRIMARY KEY (day, waybill)) WITHOUT ROWID"
    )
    conn.execute(
        "INSERT INTO state(day, waybill, amount) "
        "SELECT day, waybill, amount FROM src.baseline"
    )
    conn.commit()
    return conn, scratch_path


def _remove_scratch(scratch_path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            Path(str(scratch_path) + suffix).unlink()
        except OSError:
            pass


# 逐日 bad 初始聚合：每个营业日一行，bad = 并集中金额/归属不一致的运单数
_BAD_COUNT_SQL = """
SELECT day, SUM(bad) AS bad FROM (
    SELECT p.day AS day,
           CASE WHEN s.waybill IS NULL OR p.amount <> s.amount THEN 1 ELSE 0 END AS bad
    FROM src.pending p
    LEFT JOIN state s ON s.day = p.day AND s.waybill = p.waybill
    UNION ALL
    SELECT s.day AS day, 1 AS bad
    FROM state s
    LEFT JOIN src.pending p ON p.day = s.day AND p.waybill = s.waybill
    WHERE p.waybill IS NULL
) GROUP BY day
"""

# 某一日的不一致运单（截断列表，按运单号排序）
_DIFF_WAYBILLS_SQL = """
SELECT waybill FROM (
    SELECT p.waybill AS waybill,
           CASE WHEN s.waybill IS NULL OR p.amount <> s.amount THEN 1 ELSE 0 END AS bad
    FROM src.pending p
    LEFT JOIN state s ON s.day = p.day AND s.waybill = p.waybill
    WHERE p.day = ?
    UNION ALL
    SELECT s.waybill AS waybill, 1 AS bad
    FROM state s
    LEFT JOIN src.pending p ON p.day = s.day AND p.waybill = s.waybill
    WHERE s.day = ? AND p.waybill IS NULL
) WHERE bad = 1 ORDER BY waybill LIMIT ?
"""

# 运单级全量差异流（下载用，游标逐行读取，不构造大列表）
_DIFF_STREAM_SQL = """
SELECT day, waybill, pa, sa, kind FROM (
    SELECT p.day AS day, p.waybill AS waybill,
           p.amount AS pa, s.amount AS sa,
           CASE WHEN s.waybill IS NULL THEN '待交有/推得无（迁出或删除）'
                WHEN p.amount <> s.amount THEN '金额不一致'
                ELSE '' END AS kind
    FROM src.pending p
    LEFT JOIN state s ON s.day = p.day AND s.waybill = p.waybill
    WHERE s.waybill IS NULL OR p.amount <> s.amount
    UNION ALL
    SELECT s.day AS day, s.waybill AS waybill,
           NULL AS pa, s.amount AS sa,
           '推得有/待交无（新增或迁入）' AS kind
    FROM state s
    LEFT JOIN src.pending p ON p.day = s.day AND p.waybill = s.waybill
    WHERE p.waybill IS NULL
) ORDER BY day, waybill
"""


class SqlBadTracker:
    """维护每个营业日的精确 ``bad`` 计数与待交日档匹配总数。

    重型映射在 SQLite（``state`` 可变表 + ``src.pending`` 只读表），
    本对象只持有 D 个日档的计数器（D 固定）。
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.pending_days: set[str] = {
            row[0] for row in conn.execute("SELECT DISTINCT day FROM src.pending")
        }
        self.bad: dict[str, int] = {}
        for day, bad in conn.execute(_BAD_COUNT_SQL):
            self.bad[day] = int(bad)
        self.match_pending = sum(
            1 for day in self.pending_days if self.bad.get(day, 0) == 0
        )

    def set_entry(self, day: str, waybill: str, value: int | None) -> None:
        """把 ``day`` 下 ``waybill`` 置为 ``value``；``None`` 表示删除。"""
        conn = self.conn
        pending_row = conn.execute(
            "SELECT amount FROM src.pending WHERE day = ? AND waybill = ?",
            (day, waybill),
        ).fetchone()
        pending_value = pending_row[0] if pending_row is not None else MISSING

        current_row = conn.execute(
            "SELECT amount FROM state WHERE day = ? AND waybill = ?",
            (day, waybill),
        ).fetchone()
        old_value = current_row[0] if current_row is not None else MISSING

        bad = self.bad.get(day, 0)  # 变更首次引入的新日：此前当日为空、bad=0
        was_match = bad == 0

        # 先扣除该运单旧状态对 bad 的贡献
        if old_value != pending_value:
            bad -= 1

        if value is None:
            conn.execute(
                "DELETE FROM state WHERE day = ? AND waybill = ?",
                (day, waybill),
            )
            new_value: Any = MISSING
        else:
            conn.execute(
                "INSERT INTO state(day, waybill, amount) VALUES (?, ?, ?) "
                "ON CONFLICT(day, waybill) DO UPDATE SET amount = excluded.amount",
                (day, waybill, value),
            )
            new_value = value

        if new_value != pending_value:
            bad += 1

        self.bad[day] = bad
        is_match = bad == 0
        if day in self.pending_days:
            if was_match and not is_match:
                self.match_pending -= 1
            elif not was_match and is_match:
                self.match_pending += 1


def apply_event(tracker: SqlBadTracker, event: ChangeEvent) -> None:
    # 跨日更正的迁出与迁入在同一个流水号事件内先后计入，只对应一个候选点
    if event.old_day:
        tracker.set_entry(event.old_day, event.waybill, None)
    if event.new_day:
        tracker.set_entry(event.new_day, event.waybill, event.new_amount)


# --------------------------------------------------------------------------- #
# 单遍扫描：缺口检测 + 全候选打分
# --------------------------------------------------------------------------- #

def _run_score(files: JobFiles, lo: int, hi: int) -> dict[str, Any]:
    """流式扫描变更一次，完成缺口覆盖判定与全部候选号打分。

    使用一次性 scratch 库承载推进中的 ``state``；调用结束即删除，
    不修改任务持久索引。
    """
    baseline_seq = files.baseline_seq
    index_path = ensure_job_index(files.job_dir)
    conn, scratch_path = _new_scratch_db(index_path)

    curve_buckets: dict[int, list[Any]] = {}
    top_heap: list[tuple[int, int]] = []

    best_seq: int | None = None
    best_score = -1
    tie_count = 0
    tie_seqs: list[int] = []
    change_rows_seen = 0

    def record(seq: int, reused: int, ordinal: int) -> None:
        nonlocal best_seq, best_score, tie_count, tie_seqs
        candidate_count = hi - lo + 1
        width = max(1, (candidate_count + CURVE_BUCKETS - 1) // CURVE_BUCKETS)
        bucket = ordinal // width
        curve_buckets[bucket] = [seq, reused]

        heapq.heappush(top_heap, (reused, seq))
        if len(top_heap) > TOP_CANDIDATES:
            heapq.heappop(top_heap)

        if reused > best_score:
            best_score = reused
            best_seq = seq
            tie_count = 1
            tie_seqs = [seq]
        elif reused == best_score:
            # 扫描按流水号升序，后出现的同分为更晚号；平手取较晚号
            tie_count += 1
            best_seq = seq
            if len(tie_seqs) < 10:
                tie_seqs.append(seq)

    try:
        tracker = SqlBadTracker(conn)

        # 候选点 B（仅当区间起点就是基准号）：状态即基准快照
        if lo == baseline_seq:
            record(baseline_seq, tracker.match_pending, ordinal=0)

        missing_ranges: list[list[int]] = []
        cursor = baseline_seq + 1

        stream = iter_changes(files.changes)
        try:
            for event in stream:
                change_rows_seen += 1
                seq = event.seq

                # ---- 缺口检测：B+1 .. hi 中每个整数号都应在变更文件出现 ----
                if seq < cursor:
                    pass  # 重复号或 <=B 的旧号，不影响覆盖判定
                elif seq > hi:
                    if cursor <= hi:
                        missing_ranges.append([cursor, hi])
                    cursor = hi + 1
                else:  # cursor <= seq <= hi
                    if seq > cursor:
                        missing_ranges.append([cursor, seq - 1])
                    cursor = seq + 1

                # ---- 推进状态（只叠加 B < seq <= hi 的事件）----
                if baseline_seq < seq <= hi:
                    apply_event(tracker, event)
                    if lo <= seq <= hi:
                        record(seq, tracker.match_pending, ordinal=seq - lo)
        finally:
            stream.close()

        conn.commit()

        if cursor <= hi:
            missing_ranges.append([cursor, hi])

        missing_count = sum(end - start + 1 for start, end in missing_ranges)
        curve = [curve_buckets[k] for k in sorted(curve_buckets)]
        top_candidates = [
            {"seq": seq, "reused_days": reused}
            for reused, seq in sorted(top_heap, key=lambda x: (-x[0], -x[1]))
        ]

        return {
            "gap_ranges": missing_ranges,
            "missing_count": missing_count,
            "best_seq": best_seq,
            "best_reused": max(best_score, 0),
            "tie_count": tie_count,
            "tie_seqs": tie_seqs,
            "top_candidates": top_candidates,
            "curve": curve,
            "change_rows_seen": change_rows_seen,
            "final_match_pending": tracker.match_pending,
        }
    finally:
        conn.close()
        _remove_scratch(scratch_path)


def prepare_scan(files: JobFiles, lo_raw: Any, hi_raw: Any) -> tuple[int, int, dict[str, Any]]:
    """解析/校验区间并执行打分扫描，返回 ``(lo, hi, scan)``。"""
    B = files.baseline_seq
    lo = parse_seq_param(lo_raw, "区间起点")
    hi = parse_seq_param(hi_raw, "区间末号")
    validate_range(B, lo, hi)
    return lo, hi, _run_score(files, lo, hi)


# --------------------------------------------------------------------------- #
# 选优后二次重建 + 逐日精确比较
# --------------------------------------------------------------------------- #

def reconstruct_state(files: JobFiles, target_seq: int
                      ) -> tuple[sqlite3.Connection, Path]:
    """重新从基准索引流式重放 ``B+1..target_seq``，重建目标号状态库。

    返回打开的 scratch 连接与库路径；调用方负责关闭并 ``_remove_scratch``。
    """
    index_path = ensure_job_index(files.job_dir)
    conn, scratch_path = _new_scratch_db(index_path)
    B = files.baseline_seq
    stream = iter_changes(files.changes)
    try:
        for event in stream:
            seq = event.seq
            if seq <= B:
                continue
            if seq > target_seq:
                break  # 文件按号递增
            if event.old_day:
                conn.execute(
                    "DELETE FROM state WHERE day = ? AND waybill = ?",
                    (event.old_day, event.waybill),
                )
            if event.new_day:
                conn.execute(
                    "INSERT INTO state(day, waybill, amount) VALUES (?, ?, ?) "
                    "ON CONFLICT(day, waybill) DO UPDATE SET amount = excluded.amount",
                    (event.new_day, event.waybill, event.new_amount),
                )
        conn.commit()
    except BaseException:
        conn.close()
        _remove_scratch(scratch_path)
        raise
    else:
        return conn, scratch_path


def compare_days_sql(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], int]:
    """逐营业日比较待交档与推荐号推得档。

    差异总数与逐日计数全部在 SQL 内聚合（D 个日档）；内联明细只截取
    前 ``DETAIL_LIMIT`` 行 / 前 ``DIFF_WAYBILL_LIMIT`` 个运单，
    完整运单级差异走 ``iter_waybill_diff_rows`` 流式下载。
    """
    pending_days = {r[0] for r in conn.execute("SELECT DISTINCT day FROM src.pending")}
    derived_days = {r[0] for r in conn.execute("SELECT DISTINCT day FROM state")}

    pending_counts = dict(conn.execute("SELECT day, COUNT(*) FROM src.pending GROUP BY day"))
    derived_counts = dict(conn.execute("SELECT day, COUNT(*) FROM state GROUP BY day"))
    diff_counts = {day: int(bad) for day, bad in conn.execute(_BAD_COUNT_SQL)}

    results: list[dict[str, Any]] = []
    total_diff = 0
    for day in sorted(pending_days | derived_days):
        pending_rows = int(pending_counts.get(day, 0))
        derived_rows = int(derived_counts.get(day, 0))
        diff_count = int(diff_counts.get(day, 0))
        total_diff += diff_count
        match = diff_count == 0
        in_pending = day in pending_days
        in_derived = day in derived_days

        if match:
            reason = "完全一致，可直接复用"
        elif in_pending and in_derived:
            reason = "运单号或金额不一致，须按目标流水号重导"
        elif in_pending and not in_derived:
            reason = "推得当日已无明细（运单全部删除或迁出），须重导"
        else:
            reason = "待交明细缺少该营业日档，须按目标流水号补导"

        entry: dict[str, Any] = {
            "day": day,
            "match": match,
            "reason": reason,
            "present_in_pending": in_pending,
            "present_in_derived": in_derived,
            "pending_rows": pending_rows,
            "derived_rows": derived_rows,
            "diff_count": diff_count,
            "diff_waybills": [
                row[0]
                for row in conn.execute(
                    _DIFF_WAYBILLS_SQL, (day, day, DIFF_WAYBILL_LIMIT)
                )
            ],
            "diff_truncated": diff_count > DIFF_WAYBILL_LIMIT,
        }
        if not match:
            entry["pending_detail"] = [
                [waybill, amount]
                for waybill, amount in conn.execute(
                    "SELECT waybill, amount FROM src.pending WHERE day = ? "
                    "ORDER BY waybill LIMIT ?",
                    (day, DETAIL_LIMIT),
                )
            ]
            entry["derived_detail"] = [
                [waybill, amount]
                for waybill, amount in conn.execute(
                    "SELECT waybill, amount FROM state WHERE day = ? "
                    "ORDER BY waybill LIMIT ?",
                    (day, DETAIL_LIMIT),
                )
            ]
            entry["detail_truncated"] = (
                pending_rows > DETAIL_LIMIT or derived_rows > DETAIL_LIMIT
            )
        results.append(entry)
    return results, total_diff


def iter_waybill_diff_rows(files: JobFiles, best_seq: int) -> Iterator[list[Any]]:
    """运单级全量差异 CSV 行（首行为表头），游标流式产出、用完即清理。"""
    conn, scratch_path = reconstruct_state(files, best_seq)
    try:
        yield ["营业日", "运单号", "待交金额(分)", "推荐号推得金额(分)", "差异类型"]
        cursor = conn.execute(_DIFF_STREAM_SQL)
        for day, waybill, pending_amount, derived_amount, kind in cursor:
            yield [
                day,
                waybill,
                "" if pending_amount is None else pending_amount,
                "" if derived_amount is None else derived_amount,
                kind,
            ]
    finally:
        conn.close()
        _remove_scratch(scratch_path)


def _gap_payload(scan: dict[str, Any], baseline_seq: int, lo: int, hi: int,
                 counts: dict[str, int]) -> dict[str, Any]:
    ranges = scan["gap_ranges"]
    missing_sequences: list[int] | None = []
    for start, end in ranges:
        if missing_sequences is None:
            break
        if len(missing_sequences) + (end - start + 1) > FLAT_MISSING_LIMIT:
            missing_sequences = None
            break
        missing_sequences.extend(range(start, end + 1))
    return {
        "status": "gaps",
        "message": (
            f"基准流水号 {baseline_seq} 之后到区间末号 {hi} 之间共缺 "
            f"{scan['missing_count']} 个流水号，已报缺口，本次不出方案。"
        ),
        "baseline_seq": baseline_seq,
        "range": {"lo": lo, "hi": hi},
        "gap_ranges": [
            {"start": s, "end": e, "count": e - s + 1} for s, e in ranges
        ],
        "missing_count": scan["missing_count"],
        "missing_sequences": missing_sequences,
        "counts": counts,
    }


def _counts_for(files: JobFiles) -> dict[str, int]:
    index_path = ensure_job_index(files.job_dir)
    stats = read_index_stats(index_path)
    return {
        "baseline_days": stats["baseline"].days,
        "baseline_rows": stats["baseline"].waybill_rows,
        "pending_days": stats["pending"].days,
        "pending_rows": stats["pending"].waybill_rows,
    }


def analyze_trial(files: JobFiles, lo_raw: Any, hi_raw: Any) -> dict[str, Any]:
    """完整试算入口：校验参数 → 流式扫描打分 → 缺口短路 / 重建最优状态并比较。"""
    B = files.baseline_seq
    lo, hi, scan = prepare_scan(files, lo_raw, hi_raw)
    counts = _counts_for(files)

    if scan["gap_ranges"]:
        return _gap_payload(scan, B, lo, hi, counts)

    best_seq = scan["best_seq"]
    if best_seq is None:  # 理论上缺口为空时必有候选点，这里做防御
        raise TrialError("指定区间内没有可评估的流水号")

    conn, scratch_path = reconstruct_state(files, best_seq)
    try:
        day_results, total_diff = compare_days_sql(conn)
    finally:
        conn.close()
        _remove_scratch(scratch_path)

    reuse_dates = [r["day"] for r in day_results if r["match"]]
    reexport_dates = [r["day"] for r in day_results if not r["match"]]
    total_pending_days = counts["pending_days"]
    reused = len(reuse_dates)

    return {
        "status": "ok",
        "message": "试算完成",
        "baseline_seq": B,
        "range": {"lo": lo, "hi": hi},
        "counts": counts,
        "candidate_count": hi - lo + 1,
        "change_rows_seen": scan["change_rows_seen"],
        "total_diff_count": total_diff,
        "best": {
            "seq": best_seq,
            "reused_days": reused,
            "total_pending_days": total_pending_days,
            "reuse_rate": round(reused / total_pending_days, 4)
            if total_pending_days else None,
            "tie_count": scan["tie_count"],
            "tie_seqs": scan["tie_seqs"],
            "tie_rule": "平手取较晚流水号",
        },
        "reuse_dates": reuse_dates,
        "reexport_dates": reexport_dates,
        "day_results": day_results,
        "top_candidates": scan["top_candidates"],
        "curve": scan["curve"],
    }


def plan_csv_rows(result: dict[str, Any]) -> list[list[str]]:
    """根据 ok 结果生成重导日期清单的 CSV 行（含表头）。

    清单与 ``result['best']['seq']`` 同源：调用方必须对同一区间调用
    ``analyze_trial`` 后再用本函数，保证下载清单对应推荐号。
    """
    rows = [["营业日", "结论", "待交行数", "推得行数", "不一致运单数", "原因"]]
    for day in result["day_results"]:
        if day["match"]:
            continue
        rows.append([
            day["day"],
            "须重导",
            str(day["pending_rows"]),
            str(day["derived_rows"]),
            str(day["diff_count"]),
            day["reason"],
        ])
    return rows
