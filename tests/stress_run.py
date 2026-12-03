"""大规模流水自测：生成 N 行（默认 30 万）按号递增变更，流式落盘后跑完整试算，
并打印耗时与峰值 RSS，验证变更文件不整份载入内存、算法为线性扫描。

用法：
    PYTHONPATH=/workspace /tmp/venvtest/bin/python tests/stress_run.py [行数] [数据目录]
"""

from __future__ import annotations

import csv
import resource
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.engine import JobFiles, analyze_trial  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 300_000
DATA = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(tempfile.mkdtemp(prefix="waybill-stress-"))
B = 1000
DAYS = [f"2026-11-{d:02d}" for d in range(1, 31)]  # 30 个营业日
WAYBILLS = 4000


def generate() -> tuple[Path, Path, Path]:
    DATA.mkdir(parents=True, exist_ok=True)
    baseline_path = DATA / "baseline.csv"
    pending_path = DATA / "pending.csv"
    changes_path = DATA / "changes.csv"

    # 生成器自己维护一份小状态（运单上限 WAYBILLS），用于构造与引擎语义一致的数据
    state: dict[str, dict[str, int]] = {d: {} for d in DAYS}
    location: dict[str, tuple[str, int]] = {}  # waybill -> (day, amount)

    # 基准快照：每天放 120 张运单
    with baseline_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["营业日", "运单号", "金额(分)"])
        for di, day in enumerate(DAYS):
            for k in range(120):
                wb = f"B{di:02d}{k:04d}"
                amt = 1000 + di * 100 + k
                w.writerow([day, wb, amt])
                state[day][wb] = amt
                location[wb] = (day, amt)

    with changes_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["流水号", "运单号", "原日", "新日", "新金额"])
        for i in range(1, N + 1):
            seq = B + i
            wb = f"W{(i % WAYBILLS):06d}"
            kind = i % 20
            if wb not in location or kind == 0:
                # 新增（或删除后重新出现）
                day = DAYS[i % len(DAYS)]
                amt = 500 + (i % 9000)
                w.writerow([seq, wb, "", day, amt])
                state.setdefault(day, {})[wb] = amt
                location[wb] = (day, amt)
            elif kind in (1, 2, 3):
                # 跨日迁移 + 改金额
                old_day, old_amt = location[wb]
                old_idx = DAYS.index(old_day) if old_day in DAYS else i % len(DAYS)
                new_day = DAYS[(old_idx + 1) % len(DAYS)]
                new_amt = old_amt + (i % 50) + 1
                w.writerow([seq, wb, old_day, new_day, new_amt])
                state.get(old_day, {}).pop(wb, None)
                state[new_day][wb] = new_amt
                location[wb] = (new_day, new_amt)
            elif kind in (4, 5, 6, 7, 8):
                # 同日金额更正
                day, old_amt = location[wb]
                new_amt = old_amt + (i % 30)
                w.writerow([seq, wb, day, day, new_amt])
                state[day][wb] = new_amt
                location[wb] = (day, new_amt)
            elif kind == 9:
                # 删除
                day, _ = location[wb]
                w.writerow([seq, wb, day, "", ""])
                state.get(day, {}).pop(wb, None)
                location.pop(wb, None)
            else:
                # 跨日迁移但金额不变
                old_day, amt = location[wb]
                old_idx = DAYS.index(old_day) if old_day in DAYS else i % len(DAYS)
                new_day = DAYS[(old_idx + 2) % len(DAYS)]
                w.writerow([seq, wb, old_day, new_day, amt])
                state.get(old_day, {}).pop(wb, None)
                state[new_day][wb] = amt
                location[wb] = (new_day, amt)

    # 待交明细 = 全部变更结束后的最终状态（行序刻意打乱）
    final_rows = []
    for day, mapping in state.items():
        for wb, amt in mapping.items():
            final_rows.append([day, wb, amt])
    final_rows.sort(key=lambda r: (r[2] % 7, r[0], r[1]))
    with pending_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["营业日", "运单号", "金额(分)"])
        w.writerows(final_rows)
    return baseline_path, pending_path, changes_path


def main() -> int:
    print(f"[stress] N={N} 输出目录={DATA}")
    t0 = time.perf_counter()
    baseline, pending, changes = generate()
    gen_seconds = time.perf_counter() - t0
    size_mb = changes.stat().st_size / 1024 / 1024
    print(f"[stress] 生成完成：changes.csv {size_mb:.1f} MiB，生成耗时 {gen_seconds:.2f}s")

    files = JobFiles(baseline, pending, changes, B)
    t0 = time.perf_counter()
    result = analyze_trial(files, B, B + N)
    elapsed = time.perf_counter() - t0
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_mb = rss_kb / 1024

    if result["status"] != "ok":
        print("[stress] 意外结果：", result["status"], result.get("gap_ranges"))
        return 1
    best = result["best"]
    print(f"[stress] 试算耗时 {elapsed:.2f}s（含两次流式扫描：打分 + 最优号重建）")
    print(f"[stress] 峰值 RSS {rss_mb:.1f} MiB")
    print(f"[stress] 扫描变更行 {result['change_rows_seen']}，候选号 {result['candidate_count']}")
    print(f"[stress] 最优号 seq={best['seq']}（期望 {B + N}），"
          f"复用 {best['reused_days']}/{best['total_pending_days']} 日档，"
          f"重导日期 {len(result['reexport_dates'])} 个")
    ok = best["seq"] == B + N and best["reused_days"] == best["total_pending_days"]
    print("[stress] 结论：", "PASS" if ok else "FAIL")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
