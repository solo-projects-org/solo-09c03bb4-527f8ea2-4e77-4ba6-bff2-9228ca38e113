"""核心试算引擎。

语义模型
========
- 基准快照是基准流水号 ``B`` 时点的状态：``营业日 -> {运单号: 金额分}``；
- 变更 CSV 按流水号递增，每行是一个事件：
  * 原日为空、新日非空：新增运单到新日；
  * 新日为空、原日非空：从原日删除运单；
  * 两者都非空：把运单从原日移到新日，并把金额更新为新金额
    （原日与新日相同即同日金额更正）。
- 流水号 ``s`` 下的推得状态 = 基准状态叠加所有 ``B < seq <= s`` 的变更。
- 某待交日档可复用  ⇔  待交该日的 ``{运单: 金额}`` 与推得当日映射完全相等
  （字典比较天然忽略行序；同一运单在同一日唯一）。

性能与内存
==========
- 变更文件逐行流式扫描一次：做缺口检测、状态推进与全部候选流水号打分；
- 不为每个候选保存状态快照。每个日档维护一个精确的 ``bad`` 计数
  （该日并集中金额/归属不一致的运单数），单次变更只触及至多两个日档，
  每次 O(1) 更新；日档是否相等即 ``bad == 0``，因此打分是精确的而非哈希近似；
- 选出最优号后，再流式重放一次变更重建该号状态，用于生成逐日差异与重导日期。
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .csvio import MISSING, ChangeEvent, load_snapshot, iter_changes

CURVE_BUCKETS = 480          # 曲线最多保留的采样点
TOP_CANDIDATES = 20          # 返回的候选榜单条数
FLAT_MISSING_LIMIT = 5000    # 缺口号扁平列表的最大长度


class TrialError(ValueError):
    """试算参数或任务状态错误（对应 HTTP 400）。"""


@dataclass(frozen=True)
class JobFiles:
    baseline: Path
    pending: Path
    changes: Path
    baseline_seq: int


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


def day_bad(current: dict[str, int], pending: dict[str, int]) -> int:
    """当日推得映射与待交映射之间不一致的运单数（精确）。"""
    bad = 0
    for waybill in set(current) | set(pending):
        if current.get(waybill, MISSING) != pending.get(waybill, MISSING):
            bad += 1
    return bad


class DayDiffTracker:
    """维护每个营业日的 ``bad`` 计数与待交日档匹配总数。"""

    def __init__(self, current: dict[str, dict[str, int]],
                 pending: dict[str, dict[str, int]]) -> None:
        self.pending = pending
        self.bad: dict[str, int] = {}
        self.match_pending = 0
        for day in set(current) | set(pending):
            bad = day_bad(current.get(day, {}), pending.get(day, {}))
            self.bad[day] = bad
            if day in pending and bad == 0:
                self.match_pending += 1

    def set_entry(self, current: dict[str, dict[str, int]], day: str,
                  waybill: str, value: int | None) -> None:
        """把 ``day`` 下 ``waybill`` 置为 ``value``；``value=None`` 表示删除。"""
        pending_map = self.pending.get(day, {})
        bad = self.bad.get(day)
        if bad is None:
            # 该日是变更首次引入、基准与待交中都没有的新日
            bad = day_bad(current.get(day, {}), pending_map)
            self.bad[day] = bad

        was_match = bad == 0
        current_map = current.get(day)
        old_value = current_map.get(waybill, MISSING) if current_map is not None else MISSING

        # 先扣除该运单旧状态对 bad 的贡献
        if old_value != pending_map.get(waybill, MISSING):
            bad -= 1

        if value is None:
            if current_map is not None:
                current_map.pop(waybill, None)
                if not current_map:
                    current.pop(day, None)
        else:
            if current_map is None:
                current_map = {}
                current[day] = current_map
            current_map[waybill] = value

        new_map = current.get(day)
        new_value = new_map.get(waybill, MISSING) if new_map is not None else MISSING
        if new_value != pending_map.get(waybill, MISSING):
            bad += 1

        self.bad[day] = bad
        is_match = bad == 0
        if day in self.pending:
            if was_match and not is_match:
                self.match_pending -= 1
            elif not was_match and is_match:
                self.match_pending += 1


def apply_event(tracker: DayDiffTracker, current: dict[str, dict[str, int]],
                event: ChangeEvent) -> None:
    if event.old_day:
        tracker.set_entry(current, event.old_day, event.waybill, None)
    if event.new_day:
        tracker.set_entry(current, event.new_day, event.waybill,
                          event.new_amount)


def sweep_and_score(baseline: dict[str, dict[str, int]],
                    pending: dict[str, dict[str, int]],
                    changes_path: Path, baseline_seq: int,
                    lo: int, hi: int) -> dict[str, Any]:
    """单次流式扫描：缺口检测 + 状态推进 + 全部候选打分。

    注意：本函数会就地修改 ``baseline`` 工作字典；调用方如需最终状态应重新加载。
    """
    tracker = DayDiffTracker(baseline, pending)

    candidate_count = hi - lo + 1
    width = max(1, (candidate_count + CURVE_BUCKETS - 1) // CURVE_BUCKETS)
    curve_buckets: dict[int, list[Any]] = {}
    top_heap: list[tuple[int, int]] = []

    best_seq: int | None = None
    best_score = -1
    tie_count = 0
    tie_seqs: list[int] = []
    change_rows_seen = 0

    def record(seq: int, reused: int, ordinal: int) -> None:
        nonlocal best_seq, best_score, tie_count, tie_seqs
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

    # 候选点 B（仅当区间起点就是基准号）：状态即基准快照
    if lo == baseline_seq:
        record(baseline_seq, tracker.match_pending, ordinal=0)

    missing_ranges: list[list[int]] = []
    cursor = baseline_seq + 1

    stream = iter_changes(changes_path)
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
                apply_event(tracker, baseline, event)
                if lo <= seq <= hi:
                    record(seq, tracker.match_pending, ordinal=seq - lo)
    finally:
        stream.close()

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


def build_state_at(baseline_path: Path, changes_path: Path,
                   baseline_seq: int, target_seq: int
                   ) -> dict[str, dict[str, int]]:
    """重新从基准流式重放变更，重建 ``target_seq`` 时点的推得状态。"""
    current = load_snapshot(baseline_path, "基准快照").days
    for event in iter_changes(changes_path):
        seq = event.seq
        if seq <= baseline_seq:
            continue
        if seq > target_seq:
            break  # 文件按号递增
        if event.old_day:
            day_map = current.get(event.old_day)
            if day_map is not None:
                day_map.pop(event.waybill, None)
                if not day_map:
                    current.pop(event.old_day, None)
        if event.new_day:
            current.setdefault(event.new_day, {})[event.waybill] = (
                event.new_amount  # type: ignore[index]
            )
    return current


def compare_days(pending: dict[str, dict[str, int]],
                 derived: dict[str, dict[str, int]],
                 detail_limit: int = 200, diff_limit: int = 100
                 ) -> list[dict[str, Any]]:
    """逐营业日比较待交档与推得档，返回带差异明细的结果列表。"""
    results: list[dict[str, Any]] = []
    for day in sorted(set(pending) | set(derived)):
        pending_map = pending.get(day, {})
        derived_map = derived.get(day, {})
        match = pending_map == derived_map
        diff_keys = sorted(
            w for w in set(pending_map) | set(derived_map)
            if pending_map.get(w, MISSING) != derived_map.get(w, MISSING)
        )
        in_pending = day in pending
        in_derived = day in derived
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
            "pending_rows": len(pending_map),
            "derived_rows": len(derived_map),
            "diff_count": len(diff_keys),
            "diff_waybills": diff_keys[:diff_limit],
            "diff_truncated": len(diff_keys) > diff_limit,
        }
        if not match:
            entry["pending_detail"] = [
                [w, amount] for w, amount in sorted(pending_map.items())
            ][:detail_limit]
            entry["derived_detail"] = [
                [w, amount] for w, amount in sorted(derived_map.items())
            ][:detail_limit]
            entry["detail_truncated"] = (
                len(pending_map) > detail_limit or len(derived_map) > detail_limit
            )
        results.append(entry)
    return results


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


def analyze_trial(files: JobFiles, lo_raw: Any, hi_raw: Any) -> dict[str, Any]:
    """完整试算入口：校验参数 → 流式扫描打分 → 缺口短路 / 重建最优状态并比较。"""
    B = files.baseline_seq
    lo = parse_seq_param(lo_raw, "区间起点")
    hi = parse_seq_param(hi_raw, "区间末号")
    validate_range(B, lo, hi)

    baseline_snapshot = load_snapshot(files.baseline, "基准快照")
    pending_snapshot = load_snapshot(files.pending, "待交明细")
    baseline = baseline_snapshot.days
    pending = pending_snapshot.days

    pending_rows = sum(len(m) for m in pending.values())
    baseline_rows = sum(len(m) for m in baseline.values())
    counts = {
        "baseline_days": len(baseline),
        "baseline_rows": baseline_rows,
        "pending_days": len(pending),
        "pending_rows": pending_rows,
    }

    scan = sweep_and_score(baseline, pending, files.changes, B, lo, hi)

    if scan["gap_ranges"]:
        return _gap_payload(scan, B, lo, hi, counts)

    best_seq = scan["best_seq"]
    if best_seq is None:  # 理论上缺口为空时必有候选点，这里做防御
        raise TrialError("指定区间内没有可评估的流水号")
    derived = build_state_at(files.baseline, files.changes, B, best_seq)
    day_results = compare_days(pending, derived)

    reuse_dates = [r["day"] for r in day_results if r["match"]]
    reexport_dates = [r["day"] for r in day_results if not r["match"]]
    total_pending_days = len(pending)
    reused = len(reuse_dates)

    return {
        "status": "ok",
        "message": "试算完成",
        "baseline_seq": B,
        "range": {"lo": lo, "hi": hi},
        "counts": counts,
        "candidate_count": hi - lo + 1,
        "change_rows_seen": scan["change_rows_seen"],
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
    """根据 ok 结果生成重导日期清单的 CSV 行（含表头）。"""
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
