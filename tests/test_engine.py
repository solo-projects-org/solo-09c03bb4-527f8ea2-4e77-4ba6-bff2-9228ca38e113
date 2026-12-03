"""核心引擎单元测试：语义、缺口、选优、平手规则与参数校验。"""

import csv
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.csvio import CsvFormatError  # noqa: E402
from app.engine import JobFiles, TrialError, analyze_trial  # noqa: E402
from app.store import build_job_index  # noqa: E402

SAMPLES = ROOT / "samples"
SNAP_HEADER = ["营业日", "运单号", "金额(分)"]
CHANGE_HEADER = ["流水号", "运单号", "原日", "新日", "新金额"]


def write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)


def make_job(directory: Path, baseline_rows, pending_rows, change_rows,
             baseline_seq: int) -> JobFiles:
    write_csv(directory / "baseline.csv", SNAP_HEADER, baseline_rows)
    write_csv(directory / "pending.csv", SNAP_HEADER, pending_rows)
    write_csv(directory / "changes.csv", CHANGE_HEADER, change_rows)
    return JobFiles(directory / "baseline.csv", directory / "pending.csv",
                    directory / "changes.csv", baseline_seq)


class CrossDaySampleTests(unittest.TestCase):
    """随仓库交付的跨日更正样例的端到端预期。"""

    def setUp(self) -> None:
        cd = SAMPLES / "crossday"
        self.files = JobFiles(cd / "baseline.csv", cd / "pending.csv",
                              cd / "changes.csv", 10)

    def test_default_range_tie_picks_later_18(self) -> None:
        result = analyze_trial(self.files, 10, 20)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["candidate_count"], 11)
        self.assertEqual(result["best"]["seq"], 18)
        self.assertEqual(result["best"]["reused_days"], 2)
        self.assertEqual(result["best"]["total_pending_days"], 3)
        self.assertEqual(result["best"]["tie_count"], 2)
        self.assertEqual(result["best"]["tie_seqs"], [17, 18])
        self.assertEqual(result["reuse_dates"],
                         ["2026-11-28", "2026-11-29"])
        self.assertEqual(result["reexport_dates"], ["2026-11-30"])
        # 逐日结果包含差异明细
        d30 = next(d for d in result["day_results"] if d["day"] == "2026-11-30")
        self.assertFalse(d30["match"])
        self.assertIn("SF1006", d30["diff_waybills"])
        self.assertEqual(d30["derived_rows"], 1)
        self.assertEqual(d30["pending_rows"], 2)

    def test_narrow_late_range_recompute_without_reupload(self) -> None:
        result = analyze_trial(self.files, 19, 20)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["best"]["seq"], 20)
        self.assertEqual(result["best"]["reused_days"], 1)
        self.assertEqual(result["reuse_dates"], ["2026-11-28"])
        self.assertEqual(set(result["reexport_dates"]),
                         {"2026-11-29", "2026-11-30"})

    def test_single_baseline_point_range(self) -> None:
        result = analyze_trial(self.files, 10, 10)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["best"]["seq"], 10)
        self.assertEqual(result["best"]["reused_days"], 0)
        self.assertEqual(len(result["reexport_dates"]), 3)

    def test_range_validation(self) -> None:
        with self.assertRaises(TrialError):
            analyze_trial(self.files, 9, 20)   # 起点早于基准号
        with self.assertRaises(TrialError):
            analyze_trial(self.files, 18, 17)  # 末号小于起点
        with self.assertRaises(TrialError):
            analyze_trial(self.files, "abc", 20)


class GapSampleTests(unittest.TestCase):
    def setUp(self) -> None:
        g = SAMPLES / "gap_demo"
        self.files = JobFiles(g / "baseline.csv", g / "pending.csv",
                              g / "changes.csv", 10)

    def test_missing_seq_reports_gap_and_no_plan(self) -> None:
        result = analyze_trial(self.files, 10, 15)
        self.assertEqual(result["status"], "gaps")
        self.assertEqual(result["missing_count"], 1)
        self.assertEqual(
            result["gap_ranges"],
            [{"start": 13, "end": 13, "count": 1}],
        )
        self.assertEqual(result["missing_sequences"], [13])
        self.assertNotIn("best", result)
        self.assertNotIn("reexport_dates", result)

    def test_range_ending_before_gap_is_ok(self) -> None:
        result = analyze_trial(self.files, 10, 12)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["best"]["seq"], 10)
        self.assertEqual(result["best"]["reused_days"], 2)
        self.assertEqual(result["reexport_dates"], [])


class SemanticsTests(unittest.TestCase):
    def test_row_order_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            baseline = [["D1", "W1", 100], ["D1", "W2", 200], ["D2", "W3", 50]]
            pending = [["D2", "W3", 50], ["D1", "W2", 200], ["D1", "W1", 100]]
            files = make_job(directory, baseline, pending, [], baseline_seq=1)
            result = analyze_trial(files, 1, 1)
            self.assertEqual(result["best"]["reused_days"], 2)
            self.assertEqual(result["reuse_dates"], ["D1", "D2"])
            self.assertEqual(result["reexport_dates"], [])

    def test_add_move_delete_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            # B=0：基准为空
            changes = [
                [1, "W1", "", "D1", 100],          # 新增
                [2, "W1", "D1", "D2", 150],        # 跨日更正
                [3, "W1", "D2", "", ""],            # 删除
            ]
            # 待交恰好是 2 号时点：D2={W1:150}
            pending = [["D2", "W1", 150]]
            files = make_job(directory, [], pending, changes, baseline_seq=0)
            result = analyze_trial(files, 0, 3)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["best"]["seq"], 2)
            self.assertEqual(result["best"]["reused_days"], 1)
            self.assertEqual(result["reuse_dates"], ["D2"])
            self.assertEqual(result["reexport_dates"], [])

    def test_tie_goes_to_later_seq(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            baseline = [["D1", "W1", 100]]
            # 2/3/4 号后 D1 都是 {W1:110}（3 号改的是 D2 的 W2）
            changes = [
                [1, "W2", "", "D2", 5],
                [2, "W1", "D1", "D1", 110],
                [3, "W2", "D2", "D2", 6],
                [4, "W1", "D1", "D1", 110],
            ]
            pending = [["D1", "W1", 110]]
            files = make_job(directory, baseline, pending, changes, baseline_seq=1)
            result = analyze_trial(files, 1, 4)
            self.assertEqual(result["best"]["reused_days"], 1)
            self.assertEqual(result["best"]["tie_count"], 3)  # 2,3,4
            self.assertEqual(result["best"]["seq"], 4)        # 平手取晚
            # D2 为推得有、待交无的日期，须补导
            self.assertEqual(result["reexport_dates"], ["D2"])

    def test_multiple_gap_ranges(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            changes = [
                [11, "W1", "", "D1", 1],
                [12, "W2", "", "D1", 2],
                # 13 缺
                [14, "W3", "", "D1", 3],
                # 15、16 缺
                [17, "W4", "", "D1", 4],
            ]
            files = make_job(directory, [["D1", "W0", 0]], [["D1", "W0", 0]],
                             changes, baseline_seq=10)
            result = analyze_trial(files, 10, 17)
            self.assertEqual(result["status"], "gaps")
            self.assertEqual(result["missing_count"], 3)
            self.assertEqual(
                result["gap_ranges"],
                [{"start": 13, "end": 13, "count": 1},
                 {"start": 15, "end": 16, "count": 2}],
            )

    def test_conflicting_duplicate_amount_raises(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            baseline = [["D1", "W1", 100], ["D1", "W1", 200]]
            files = make_job(directory, baseline, [["D1", "W1", 100]], [],
                             baseline_seq=1)
            from app.csvio import CsvFormatError
            with self.assertRaises(CsvFormatError):
                analyze_trial(files, 1, 1)

    def test_header_aliases_and_gbk(self) -> None:
        """英文表头别名 + GB18030 编码也能解析。"""
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            b = directory / "baseline.csv"
            b.write_bytes(
                "business_day,waybill_no,amount_cents\n"
                "2026-11-01,T1,1234\n".encode("gb18030")
            )
            p = directory / "pending.csv"
            write_csv(p, SNAP_HEADER, [["2026-11-01", "T1", 1234]])
            c = directory / "changes.csv"
            write_csv(c, CHANGE_HEADER, [])
            files = JobFiles(b, p, c, 0)
            result = analyze_trial(files, 0, 0)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["best"]["reused_days"], 1)

    def test_fuzzy_chinese_header_variants(self) -> None:
        """表头带修饰语（如“营业日期(自然日)”“变更后金额(分)”）可模糊识别。"""
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            write_csv(directory / "baseline.csv",
                      ["营业日期(自然日)", "运单编号", "金额(分)"],
                      [["2026-11-01", "T1", 100]])
            write_csv(directory / "pending.csv",
                      ["营业日", "运单号", "金额（分）"],
                      [["2026-11-01", "T1", 100],
                       ["2026-11-02", "T1", 120]])
            write_csv(directory / "changes.csv",
                      ["流水编号", "运单编号", "原营业日", "新营业日", "变更后金额(分)"],
                      [[1, "T1", "2026-11-01", "2026-11-02", 120]])
            files = JobFiles(directory / "baseline.csv", directory / "pending.csv",
                             directory / "changes.csv", 0)
            result = analyze_trial(files, 0, 1)
            self.assertEqual(result["status"], "ok")
            # 0 号与 1 号各复用 1 个日档，平手取较晚的 1 号
            self.assertEqual(result["best"]["seq"], 1)
            self.assertEqual(result["best"]["tie_count"], 2)
            self.assertEqual(result["reuse_dates"], ["2026-11-02"])
            self.assertEqual(result["reexport_dates"], ["2026-11-01"])


class DuplicateAndLargeDayTests(unittest.TestCase):
    """同日同单重复行规则、首尾冲突行号与跨日更正同号计入。"""

    def test_same_amount_duplicate_head_tail_merges_as_one(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            # 首条数据行（第 2 行）与末行是同一 (日,单) 且同额，中间夹大量行
            baseline_rows = [["D1", "WHEAD", 100]]
            baseline_rows += [["D1", f"FILL{k:05d}", 100 + k] for k in range(500)]
            baseline_rows.append(["D1", "WHEAD", 100])  # 末行，同额
            write_csv(directory / "baseline.csv", SNAP_HEADER, baseline_rows)
            write_csv(directory / "pending.csv", SNAP_HEADER,
                      [["D1", "WHEAD", 100]] + [["D1", f"FILL{k:05d}", 100 + k]
                                                for k in range(500)])
            write_csv(directory / "changes.csv", CHANGE_HEADER, [])

            index_path = build_job_index(directory)
            self.assertTrue(index_path.is_file())
            # 规范表中 WHEAD 只有一笔；重复计数为 1（物理 502 行 -> 规范 501 笔）
            import sqlite3
            conn = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True)
            try:
                self.assertEqual(
                    conn.execute(
                        "SELECT amount, COUNT(*) FROM baseline WHERE waybill='WHEAD' "
                        "GROUP BY amount").fetchall(),
                    [(100, 1)],
                )
                meta = dict(conn.execute(
                    "SELECT key, value FROM index_meta").fetchall())
                import json
                stats = json.loads(meta["baseline"])
                self.assertEqual(stats["physical_rows"], 502)
                self.assertEqual(stats["waybill_rows"], 501)
                self.assertEqual(stats["duplicate_rows"], 1)
            finally:
                conn.close()

            files = JobFiles(directory / "baseline.csv", directory / "pending.csv",
                             directory / "changes.csv", baseline_seq=0)
            result = analyze_trial(files, 0, 0)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["best"]["seq"], 0)
            self.assertEqual(result["best"]["reused_days"], 1)
            self.assertEqual(result["total_diff_count"], 0)

    def test_conflicting_duplicate_head_and_tail_reports_both_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            rows = [["D1", "WCONFLICT", 100]]  # 第 2 行（表头占第 1 行）
            rows += [["D1", f"FILL{k:05d}", 100 + k] for k in range(2000)]
            rows.append(["D1", "WCONFLICT", 200])  # 末行异额
            last_lineno = len(rows) + 1
            write_csv(directory / "baseline.csv", SNAP_HEADER, rows)
            write_csv(directory / "pending.csv", SNAP_HEADER, [["D1", "WCONFLICT", 100]])
            write_csv(directory / "changes.csv", CHANGE_HEADER, [])

            with self.assertRaises(CsvFormatError) as ctx:
                build_job_index(directory)
            message = "；".join(ctx.exception.errors)
            self.assertIn("第 2 行", message)
            self.assertIn(f"第 {last_lineno} 行", message)
            self.assertIn("WCONFLICT", message)
            self.assertIn("100", message)
            self.assertIn("200", message)
            # 失败后不得留下半成品索引或临时库
            self.assertFalse((directory / "index.sqlite3").exists())
            leftovers = list(directory.glob(".index-build-*"))
            self.assertEqual(leftovers, [])

    def test_crossday_correction_move_out_and_in_count_same_seq(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            # B=4：D1 有 W1(100) 与不动的 W2(200)
            baseline = [["D1", "W1", 100], ["D1", "W2", 200]]
            # 5 号一个事件：W1 从 D1 迁出到 D2 并改额 150（迁出+迁入同号）
            changes = [[5, "W1", "D1", "D2", 150]]
            # 待交正是 5 号时点：D1 只剩 W2，D2 有 W1
            pending = [["D1", "W2", 200], ["D2", "W1", 150]]
            files = make_job(directory, baseline, pending, changes, baseline_seq=4)

            at_b = analyze_trial(files, 4, 4)
            self.assertEqual(at_b["best"]["seq"], 4)
            self.assertEqual(at_b["best"]["reused_days"], 0)

            result = analyze_trial(files, 4, 5)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["best"]["seq"], 5)
            self.assertEqual(result["best"]["tie_count"], 1)
            self.assertEqual(result["best"]["reused_days"], 2)
            self.assertEqual(sorted(result["reuse_dates"]), ["D1", "D2"])
            self.assertEqual(result["reexport_dates"], [])
            self.assertEqual(result["total_diff_count"], 0)
            # 曲线只有 4、5 两个候选点，5 号复用数为 2
            curve = dict((s, v) for s, v in result["curve"])
            self.assertEqual(curve[4], 0)
            self.assertEqual(curve[5], 2)

    def test_failed_trial_cleans_scratch_and_job_remains_retryable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            scratch = Path(td) / "scratch"
            scratch.mkdir()
            # changes 中混入一行非法金额，扫描到该行时引擎抛 CsvFormatError；
            # 待交刻意等于修正后 2 号时点的状态（W1+W2）
            bad_changes = [
                [1, "W1", "", "D1", 100],
                [2, "W2", "", "D1", "not-an-int"],
            ]
            files = make_job(directory, [["D1", "W1", 100]],
                             [["D1", "W1", 100], ["D1", "W2", 200]],
                             bad_changes, baseline_seq=0)
            with mock.patch.dict(os.environ, {"WB_TRIAL_TMPDIR": str(scratch)}):
                with self.assertRaises(CsvFormatError):
                    analyze_trial(files, 0, 2)
                leftovers = list(scratch.glob("wb-trial-*"))
                self.assertEqual(leftovers, [])

            # 仅修正 changes（上传任务的 CSV 仍在、持久索引仍可用），同一任务重新试算成功
            write_csv(directory / "changes.csv", CHANGE_HEADER,
                      [[1, "W1", "", "D1", 100], [2, "W2", "", "D1", 200]])
            with mock.patch.dict(os.environ, {"WB_TRIAL_TMPDIR": str(scratch)}):
                result = analyze_trial(files, 0, 2)
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["best"]["seq"], 2)
                self.assertEqual(result["best"]["reused_days"], 1)
                self.assertEqual(result["total_diff_count"], 0)
                self.assertEqual(list(scratch.glob("wb-trial-*")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
