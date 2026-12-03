#!/usr/bin/env python3
"""生成「大日档」自测样本：营业日数固定、单个营业日可含上百万条运单。

三份 CSV 全部流式写盘，生成器自身不累积明细行，内存为 O(批次)：

    python3 scripts/gen_large_sample.py --out /tmp/large-1m \\
        --rows 1000000 --days 1 --changes 20

生成内容（字段与题目一致，UTF-8）：

- ``baseline.csv``：``--days`` 个营业日，每日 ``--rows`` 条运单
  （运单号 ``W<日序号两位><行号七位>``，金额按行号确定性生成）；
- ``changes.csv``：``B+1 .. B+--changes`` 连续流水（无缺号），事件只触及
  每天前几张「锚定运单」与少量新增运单，覆盖新增 / 删除 / 同日改金额 /
  跨日更正（``--days>=2`` 时在 D1↔D2 间迁移）；
- ``pending.csv``：恰好等于 ``B+N`` 号的推得最终状态（行序逆序打乱），
  因此默认试算的推荐号应为 ``B+N`` 且全部营业日可复用；
  ``--diff-rows K`` 可让 K 张锚定运单的待交金额与推得值不同，
  此时推荐号仍因平手取晚为 ``B+N``，但 ``total_diff_count == K``；
- ``sample.json``：记录参数与期望结果，供记忆对照脚本 / 人工核对。

可选的重复行注入（专门验证上传校验的同单重复规则）：

- ``--dup-same``：在 baseline.csv 末尾追加首行运单的**同额**重复行
  （应幂等合并，摘要 duplicate_rows=1）；
- ``--dup-conflict``：在 baseline.csv 末尾追加首行运单的**异额**重复行，
  与文件第 2 行分处首尾（上传应 422，错误同时指出第 2 行与末行）。

仅使用 Python 标准库，无需安装依赖。
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

DAY_PREFIX = "2026-11-{d:02d}"
HEADER_SNAP = ["营业日", "运单号", "金额(分)"]
HEADER_CHANGE = ["流水号", "运单号", "原日", "新日", "新金额"]

# 变更流水会触及的、每个营业日开头的锚定运单行号（k=0..3）
ANCHOR_KS = (0, 1, 2, 3)
# --diff-rows 扰动使用的行号区间（避开锚定行）
DIFF_K_START = 1000


def waybill(day_index: int, k: int) -> str:
    return f"W{day_index + 1:02d}{k:07d}"


def base_amount(day_index: int, k: int) -> int:
    return 1000 + (k % 9000) + day_index


def day_label(day_index: int) -> str:
    return DAY_PREFIX.format(d=day_index + 1)


def generate(out: Path, rows: int, days: int, change_rows: int,
             baseline_seq: int, diff_rows: int = 0,
             dup_same: bool = False, dup_conflict: bool = False) -> dict:
    if rows <= 0:
        raise ValueError("--rows 必须为正整数")
    if days <= 0:
        raise ValueError("--days 必须为正整数")
    if change_rows < 0:
        raise ValueError("--changes 不能为负")
    if diff_rows < 0 or DIFF_K_START + diff_rows > rows:
        raise ValueError(f"--diff-rows 需满足 0 <= K 且 {DIFF_K_START}+K <= rows")
    if dup_same and dup_conflict:
        raise ValueError("--dup-same 与 --dup-conflict 互斥")

    out.mkdir(parents=True, exist_ok=True)
    day_labels = [day_label(d) for d in range(days)]
    first_day = day_labels[0]
    second_day = day_labels[1] if days >= 2 else first_day

    # 变更配方的微型状态（只含被变更触及的少量运单，O(N)，与 M 无关）。
    # special[wb] = {"day": 营业日, "amount": 金额, "alive": bool, "orig_day": 原日序号}
    special: dict[str, dict] = {}
    for d in range(days):
        for k in ANCHOR_KS:
            wb = waybill(d, k)
            special[wb] = {
                "day": day_labels[d], "amount": base_amount(d, k),
                "alive": True, "orig_day": d,
            }

    changes_path = out / "changes.csv"
    with changes_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER_CHANGE)
        for i in range(1, change_rows + 1):
            seq = baseline_seq + i
            kind = i % 5
            if kind == 0:
                # 同日金额更正：W<day1,k0>
                wb = waybill(0, 0)
                sp = special[wb]
                sp["amount"] += 100 + i
                w.writerow([seq, wb, sp["day"], sp["day"], sp["amount"]])
            elif kind == 1:
                # 新增运单到第一个营业日
                wb = f"NEW{i:06d}"
                amt = 5000 + i
                special[wb] = {"day": first_day, "amount": amt,
                               "alive": True, "orig_day": -1}
                w.writerow([seq, wb, "", first_day, amt])
            elif kind == 2:
                # 跨日更正 W<day1,k1>：D1 -> D2（只有一个营业日时退化为同日改额）
                wb = waybill(0, 1)
                sp = special[wb]
                target_day = second_day if sp["day"] == first_day else first_day
                sp["amount"] += i
                w.writerow([seq, wb, sp["day"], target_day, sp["amount"]])
                sp["day"] = target_day
            elif kind == 3:
                # 删除两行前由 kind==1 新增的运单 NEW(i-2)
                target_i = i - 2
                wb = f"NEW{target_i:06d}"
                sp = special.get(wb)
                if sp is not None and sp["alive"]:
                    w.writerow([seq, wb, sp["day"], "", ""])
                    sp["alive"] = False
                else:
                    # 兜底：删除一个锚定运单（保证每行都是有效事件）
                    wb = waybill(0, 3)
                    sp = special[wb]
                    w.writerow([seq, wb, sp["day"], "", ""])
                    sp["alive"] = False
            else:  # kind == 4
                # 跨日迁移 W<day1,k2>，金额不变（D1<->D2；单日时同日改额）
                wb = waybill(0, 2)
                sp = special[wb]
                target_day = second_day if sp["day"] == first_day else first_day
                new_amount = sp["amount"] + (i if days == 1 else 0)
                w.writerow([seq, wb, sp["day"], target_day, new_amount])
                sp["amount"] = new_amount
                sp["day"] = target_day

    # ---- baseline.csv：流式写 D*M 行 -------------------------------------
    baseline_path = out / "baseline.csv"
    first_wb = waybill(0, 0)
    first_amount = base_amount(0, 0)
    with baseline_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER_SNAP)
        for d, label in enumerate(day_labels):
            for k in range(rows):
                w.writerow([label, waybill(d, k), base_amount(d, k)])
        if dup_same or dup_conflict:
            # 与文件第 2 行（首条数据行）同 (日,单) 的重复行，落在文件末尾
            if dup_same:
                w.writerow([first_day, first_wb, first_amount])
            else:
                w.writerow([first_day, first_wb, first_amount + 7777])

    # ---- pending.csv：B+N 号最终状态（逆序行序），可选 K 行金额扰动 ------
    pending_path = out / "pending.csv"
    perturbed = {DIFF_K_START + j: 999_999 + j for j in range(diff_rows)}
    with pending_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER_SNAP)

        def emit_transformed(label: str, d: int, k: int) -> None:
            wb = waybill(d, k)
            amt = base_amount(d, k)
            if d == 0 and k in perturbed:
                amt = perturbed[k]
            sp = special.get(wb)
            if sp is not None:
                if not sp["alive"]:
                    return  # 已删除
                if sp["day"] == label:
                    amt = sp["amount"]
                else:
                    return  # 已迁到别的日，在下面的 extras 中按新日输出
            w.writerow([label, wb, amt])

        for d in range(days - 1, -1, -1):
            label = day_labels[d]
            for k in range(rows - 1, -1, -1):  # 逆序，验证忽略行序
                emit_transformed(label, d, k)

        # 被迁移到非原始日的锚定运单 + 仍然存活的新增运单
        for wb, sp in special.items():
            if not sp["alive"]:
                continue
            is_baseline_anchor = wb.startswith("W") and len(wb) == 10
            if is_baseline_anchor:
                orig_d = sp["orig_day"]
                if sp["day"] != day_labels[orig_d]:
                    w.writerow([sp["day"], wb, sp["amount"]])
            else:
                w.writerow([sp["day"], wb, sp["amount"]])

    manifest = {
        "name": "large_single_day",
        "label": f"大日档样本（每日 {rows} 行 × {days} 日）",
        "baseline_seq": baseline_seq,
        "rows_per_day": rows,
        "days": days,
        "change_rows": change_rows,
        "range": {"lo": baseline_seq, "hi": baseline_seq + change_rows},
        "expected_best_seq": baseline_seq + change_rows,
        "expected_diff_count": diff_rows,
        "dup_same_injected": dup_same,
        "dup_conflict_injected": dup_conflict,
        "notes": [
            "默认 pending 等于 B+N 号推得状态，推荐号应为 B+N 且全部日档可复用；",
            f"--diff-rows={diff_rows} 时推荐号仍为 {baseline_seq + change_rows}"
            f"（所有候选复用日档数相同，平手取晚），total_diff_count={diff_rows}；",
            "可用于对照不同单日行数下的进程峰值内存（见 tests/memory_compare.py）。",
        ],
    }
    (out / "sample.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description="生成大日档试算样本（流式写盘）")
    ap.add_argument("--out", required=True, type=Path, help="输出目录")
    ap.add_argument("--rows", type=int, default=200_000,
                     help="每个营业日的运单行数（默认 200000）")
    ap.add_argument("--days", type=int, default=1, help="营业日数量（默认 1）")
    ap.add_argument("--changes", type=int, default=20,
                    help="连续变更流水行数（默认 20，流水号 B+1..B+N）")
    ap.add_argument("--baseline-seq", type=int, default=1000, help="基准流水号 B")
    ap.add_argument("--diff-rows", type=int, default=0,
                    help="在待交中制造 K 行金额差异（默认 0）")
    ap.add_argument("--dup-same", action="store_true",
                    help="在 baseline 末尾注入首行运单的同额重复行")
    ap.add_argument("--dup-conflict", action="store_true",
                    help="在 baseline 末尾注入首行运单的异额重复行（首尾冲突）")
    args = ap.parse_args()

    manifest = generate(
        args.out, args.rows, args.days, args.changes, args.baseline_seq,
        diff_rows=args.diff_rows, dup_same=args.dup_same,
        dup_conflict=args.dup_conflict,
    )
    for name in ("baseline.csv", "pending.csv", "changes.csv", "sample.json"):
        path = args.out / name
        size_mb = path.stat().st_size / 1024 / 1024
        print(f"[gen] {path}: {size_mb:.2f} MiB")
    print(f"[gen] 完成：每日 {manifest['rows_per_day']} 行 × {manifest['days']} 日，"
          f"变更 {manifest['change_rows']} 行，B={manifest['baseline_seq']}，"
          f"期望推荐号 {manifest['expected_best_seq']}，"
          f"期望差异总数 {manifest['expected_diff_count']}")
    if manifest["dup_conflict_injected"]:
        print("[gen] 已注入首尾异额重复行：上传 baseline.csv 应返回 422 且错误含第 2 行与末行行号")
    if manifest["dup_same_injected"]:
        print("[gen] 已注入首尾同额重复行：应幂等合并，摘要 duplicate_rows=1")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
