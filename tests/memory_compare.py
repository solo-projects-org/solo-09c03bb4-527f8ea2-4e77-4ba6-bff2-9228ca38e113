#!/usr/bin/env python3
"""对照不同「单日明细行数」下引擎进程的峰值 RSS。

每个行数档位都在**全新子进程**里跑 worker（生成好的 CSV 目录由驱动进程
预先用 ``scripts/gen_large_sample.py`` 流式生成），worker 内执行完整
``analyze_trial``（含首次建索引 = 上传校验入库、区间打分、最优号重建比较），
用 ``resource.getrusage(RUSAGE_SELF).ru_maxrss`` 取进程生命周期峰值。

用法：
    # 驱动 + 多档位对照（默认 2万/10万/30万 行，单日 D=1，变更 20 行）
    PYTHONPATH=/workspace python3 tests/memory_compare.py

    # 自定义档位 / 营业日数 / 差异行数
    MEMORY_SIZES=100000,500000,1000000 MEMORY_DAYS=1 MEMORY_CHANGES=20 \\
        MEMORY_DIFF=0 python3 tests/memory_compare.py

    # 仅跑 worker（一般由驱动自动拉起）
    python3 tests/memory_compare.py --worker <job_dir> <B> <N> <K>

判定：所有档位结果正确（推荐号 = B+N；K=0 时全部日档可复用），
且最大档位峰值 RSS 不超过 ``MEMORY_RSS_LIMIT_MB``（默认 256 MiB）、
最大与最小档位 RSS 增量不超过 ``MEMORY_RSS_GROWTH_MB``（默认 80 MiB）。
"""

from __future__ import annotations

import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MEM_RESULT_PREFIX = "MEM_RESULT "


def worker_main(argv: list[str]) -> int:
    job_dir = Path(argv[0])
    baseline_seq = int(argv[1])
    change_n = int(argv[2])
    diff_k = int(argv[3]) if len(argv) > 3 else 0  # 已烘焙进 pending，仅回显核对

    from app.engine import JobFiles, analyze_trial  # noqa: E402

    files = JobFiles(
        job_dir / "baseline.csv",
        job_dir / "pending.csv",
        job_dir / "changes.csv",
        baseline_seq,
    )
    t0 = time.perf_counter()
    result = analyze_trial(files, baseline_seq, baseline_seq + change_n)
    elapsed = time.perf_counter() - t0
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_mb = rss_kb / 1024

    if result["status"] != "ok":
        print(MEM_RESULT_PREFIX + json.dumps({
            "ok": False, "status": result["status"],
            "gap_ranges": result.get("gap_ranges"),
        }, ensure_ascii=False))
        return 1

    best = result["best"]
    payload = {
        "ok": True,
        "rss_mb": round(rss_mb, 2),
        "elapsed_s": round(elapsed, 2),
        "best_seq": best["seq"],
        "reused_days": best["reused_days"],
        "total_days": best["total_pending_days"],
        "total_diff": result["total_diff_count"],
        "candidate_count": result["candidate_count"],
        "diff_k_echo": diff_k,
    }
    print(MEM_RESULT_PREFIX + json.dumps(payload, ensure_ascii=False))
    return 0


def _load_generator():
    import importlib.util

    gen_path = ROOT / "scripts" / "gen_large_sample.py"
    spec = importlib.util.spec_from_file_location("gen_large_sample", gen_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def run_driver(sizes: list[int], days: int, changes: int, diff_k: int,
               baseline_seq: int) -> int:
    gen = _load_generator()
    rss_limit = float(os.environ.get("MEMORY_RSS_LIMIT_MB", "256"))
    growth_limit = float(os.environ.get("MEMORY_RSS_GROWTH_MB", "80"))

    rows_out: list[dict] = []
    print(f"[mem] 档位（单日行数 M）：{sizes}；营业日 D={days}；变更 N={changes}；"
          f"扰动差异 K={diff_k}；B={baseline_seq}")
    print(f"[mem] 判定阈值：最大档 RSS ≤ {rss_limit:.0f} MiB，"
          f"最大-最小 RSS 增量 ≤ {growth_limit:.0f} MiB（阈值可用环境变量调整）")

    for m in sizes:
        job_dir = Path(tempfile.mkdtemp(prefix=f"wb-mem-M{m}-"))
        t0 = time.perf_counter()
        manifest = gen.generate(
            job_dir, rows=m, days=days, change_rows=changes,
            baseline_seq=baseline_seq, diff_rows=diff_k,
        )
        gen_s = time.perf_counter() - t0
        assert manifest["expected_best_seq"] == baseline_seq + changes
        csv_mb = sum(
            (job_dir / name).stat().st_size
            for name in ("baseline.csv", "pending.csv", "changes.csv")
        ) / 1024 / 1024

        proc = subprocess.run(
            [sys.executable, str(Path(__file__)), "--worker",
             str(job_dir), str(baseline_seq), str(changes), str(diff_k)],
            capture_output=True, text=True, cwd=str(ROOT),
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            timeout=900,
        )
        line = next((ln for ln in proc.stdout.splitlines()
                     if ln.startswith(MEM_RESULT_PREFIX)), None)
        if line is None:
            print(f"[mem] M={m} worker 失败（rc={proc.returncode}）")
            print(proc.stdout[-2000:])
            print(proc.stderr[-4000:])
            return 1
        info = json.loads(line[len(MEM_RESULT_PREFIX):])
        if not info.get("ok"):
            print(f"[mem] M={m} 引擎返回非 ok：{info}")
            return 1

        expected_best = baseline_seq + changes
        correct = (
            info["best_seq"] == expected_best
            and info["reused_days"] == days - (1 if diff_k > 0 and days >= 1 else 0)
            and info["total_diff"] == diff_k
        )
        # 注：K>0 且 D=1 时唯一日档永不匹配；D>1 时仅第一个营业日受扰动
        rows_out.append({
            "M": m, "csv_mib": round(csv_mb, 1), "gen_s": round(gen_s, 2),
            **info, "correct": correct, "dir": str(job_dir),
        })
        print(
            f"[mem] M={m:>8,} | CSV {csv_mb:7.1f} MiB | 生成 {gen_s:5.2f}s | "
            f"试算 {info['elapsed_s']:6.2f}s | 峰值 RSS {info['rss_mb']:7.1f} MiB | "
            f"best={info['best_seq']} reused={info['reused_days']}/{info['total_days']} "
            f"diff={info['total_diff']} | {'OK' if correct else 'MISMATCH'}"
        )

    print()
    print("M（单日行数） | 峰值 RSS(MiB) | RSS/千行(KiB) | 试算耗时(s)")
    for r in rows_out:
        per_k = r["rss_mb"] * 1024 / (r["M"] / 1000)
        print(f"{r['M']:>12,} | {r['rss_mb']:>12.1f} | {per_k:>14.1f} | {r['elapsed_s']:>11.2f}")

    rss_values = [r["rss_mb"] for r in rows_out]
    rss_min, rss_max = min(rss_values), max(rss_values)
    growth = rss_max - rss_min
    all_correct = all(r["correct"] for r in rows_out)
    pass_memory = rss_max <= rss_limit and growth <= growth_limit
    print()
    print(f"[mem] RSS 区间 {rss_min:.1f} ~ {rss_max:.1f} MiB，"
          f"跨度 {growth:.1f} MiB（行数 {sizes[0]:,} -> {sizes[-1]:,}）")
    print(f"[mem] 正确性：{'全部符合期望' if all_correct else '存在不符'}；"
          f"内存判定：{'PASS（峰值不随单日行数线性增长）' if pass_memory else 'FAIL'}")
    if not all_correct or not pass_memory:
        return 2
    return 0


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--worker":
        return worker_main(args[1:])
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        return 0

    if args:
        sizes = [int(part) for arg in args for part in arg.split(",") if part.strip()]
    else:
        sizes = [int(x) for x in os.environ.get(
            "MEMORY_SIZES", "20000,100000,300000").split(",") if x.strip()]
    days = int(os.environ.get("MEMORY_DAYS", "1"))
    changes = int(os.environ.get("MEMORY_CHANGES", "20"))
    diff_k = int(os.environ.get("MEMORY_DIFF", "0"))
    baseline_seq = int(os.environ.get("MEMORY_BASELINE_SEQ", "1000"))
    return run_driver(sizes, days, changes, diff_k, baseline_seq)


if __name__ == "__main__":
    raise SystemExit(main())
