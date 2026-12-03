"""Flask HTTP API 测试：样例装载、上传、区间换算、缺口与 CSV 下载。"""

import csv
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在导入 app.server 前把数据目录指向临时位置
_TMP_DATA = tempfile.mkdtemp(prefix="waybill-test-data-")
os.environ["DATA_DIR"] = _TMP_DATA

from app.server import JOBS_DIR, app  # noqa: E402

SAMPLES = ROOT / "samples"


def _head_tail_conflict_baseline() -> io.BytesIO:
    """构造第 2 行与末行同单异额、中间隔 300 行的基准 CSV。"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["营业日", "运单号", "金额(分)"])
    writer.writerow(["2026-11-01", "WHEAD", 100])          # 第 2 行
    for k in range(300):
        writer.writerow(["2026-11-01", f"FILL{k:05d}", 100 + k])
    writer.writerow(["2026-11-01", "WHEAD", 200])          # 第 303 行
    return io.BytesIO(buf.getvalue().encode("utf-8"))


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        app.config["TESTING"] = True
        self.client = app.test_client()

    def test_health_and_index(self) -> None:
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("运单日档交接复用试算", page.get_data(as_text=True))

    def test_samples_list(self) -> None:
        resp = self.client.get("/api/samples")
        names = {item["name"] for item in resp.get_json()["samples"]}
        self.assertEqual(names, {"crossday", "gap_demo"})

    def test_sample_crossday_full_flow_and_range_switch(self) -> None:
        resp = self.client.post("/api/sample/crossday")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        payload = resp.get_json()
        job_id = payload["job_id"]
        self.assertEqual(payload["baseline_seq"], 10)
        self.assertEqual(payload["defaults"], {"lo": 10, "hi": 20})

        # 默认区间试算：18 号胜出
        resp = self.client.post("/api/trial", json={
            "job_id": job_id, "lo": 10, "hi": 20})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        result = resp.get_json()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["best"]["seq"], 18)
        self.assertEqual(result["reexport_dates"], ["2026-11-30"])

        # 不重传，仅换区间
        resp = self.client.post("/api/trial", json={
            "job_id": job_id, "lo": 19, "hi": 20})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["best"]["seq"], 20)

        # 参数非法
        resp = self.client.post("/api/trial", json={
            "job_id": job_id, "lo": 9, "hi": 20})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不能早于基准流水号", resp.get_json()["error"])

        # 重导清单 CSV
        resp = self.client.get(f"/api/jobs/{job_id}/plan.csv?lo=10&hi=20")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["Content-Type"])
        body = resp.get_data(as_text=True)
        self.assertTrue(body.startswith("\ufeff"))  # Excel BOM
        self.assertIn("2026-11-30", body)
        self.assertIn("须重导", body)

        # 任务元信息可查
        resp = self.client.get(f"/api/jobs/{job_id}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["job_id"], job_id)

    def test_gap_sample_returns_gaps_and_csv_409(self) -> None:
        resp = self.client.post("/api/sample/gap_demo")
        job_id = resp.get_json()["job_id"]
        resp = self.client.post("/api/trial", json={
            "job_id": job_id, "lo": 10, "hi": 15})
        self.assertEqual(resp.status_code, 200)
        result = resp.get_json()
        self.assertEqual(result["status"], "gaps")
        self.assertEqual(result["gap_ranges"][0]["start"], 13)

        resp = self.client.get(f"/api/jobs/{job_id}/plan.csv?lo=10&hi=15")
        self.assertEqual(resp.status_code, 409)

    def test_multipart_upload_then_trial(self) -> None:
        cd = SAMPLES / "crossday"
        with (cd / "baseline.csv").open("rb") as fb, \
             (cd / "pending.csv").open("rb") as fp, \
             (cd / "changes.csv").open("rb") as fc:
            resp = self.client.post(
                "/api/upload",
                data={
                    "baseline": (fb, "baseline.csv"),
                    "pending": (fp, "pending.csv"),
                    "changes": (fc, "changes.csv"),
                    "baseline_seq": "10",
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        job_id = resp.get_json()["job_id"]
        resp = self.client.post("/api/trial", json={
            "job_id": job_id, "lo": 10, "hi": 20})
        self.assertEqual(resp.get_json()["best"]["seq"], 18)

    def test_upload_missing_column_422(self) -> None:
        bad_baseline = io.BytesIO("日期,单号\nD1,W1\n".encode("utf-8"))
        good_pending = (SAMPLES / "crossday" / "pending.csv").open("rb")
        good_changes = (SAMPLES / "crossday" / "changes.csv").open("rb")
        try:
            resp = self.client.post(
                "/api/upload",
                data={
                    "baseline": (bad_baseline, "bad.csv"),
                    "pending": (good_pending, "pending.csv"),
                    "changes": (good_changes, "changes.csv"),
                    "baseline_seq": "10",
                },
                content_type="multipart/form-data",
            )
        finally:
            good_pending.close()
            good_changes.close()
        self.assertEqual(resp.status_code, 422)
        self.assertIn("errors", resp.get_json())

    def test_upload_missing_file_400(self) -> None:
        resp = self.client.post("/api/upload", data={
            "baseline_seq": "10",
        }, content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)

    def test_unknown_sample_404(self) -> None:
        self.assertEqual(self.client.post("/api/sample/nope").status_code, 404)

    def test_unknown_job_trial_404(self) -> None:
        resp = self.client.post("/api/trial", json={
            "job_id": "deadbeefdead", "lo": 1, "hi": 2})
        self.assertEqual(resp.status_code, 404)

    def test_upload_head_tail_amount_conflict_422_with_both_lines(self) -> None:
        bad_baseline = _head_tail_conflict_baseline()
        good_pending = (SAMPLES / "crossday" / "pending.csv").open("rb")
        good_changes = (SAMPLES / "crossday" / "changes.csv").open("rb")
        try:
            resp = self.client.post(
                "/api/upload",
                data={
                    "baseline": (bad_baseline, "big_conflict.csv"),
                    "pending": (good_pending, "pending.csv"),
                    "changes": (good_changes, "changes.csv"),
                    "baseline_seq": "10",
                },
                content_type="multipart/form-data",
            )
        finally:
            good_pending.close()
            good_changes.close()
        self.assertEqual(resp.status_code, 422, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertIn("errors", body)
        joined = "\n".join(body["errors"])
        self.assertIn("第 2 行", joined)
        self.assertIn("第 303 行", joined)
        self.assertIn("WHEAD", joined)
        # 失败任务目录中不得留下半成品索引或临时库
        job_dir = JOBS_DIR / body["job_id"]
        self.assertFalse((job_dir / "index.sqlite3").exists())
        self.assertEqual(list(job_dir.glob(".index-build-*")), [])

    def test_upload_same_amount_duplicate_merges_and_reports_count(self) -> None:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["营业日", "运单号", "金额(分)"])
        writer.writerow(["2026-11-01", "WDUP", 100])      # 第 2 行
        for k in range(50):
            writer.writerow(["2026-11-01", f"F{k:04d}", 50 + k])
        writer.writerow(["2026-11-01", "WDUP", 100])      # 末行同额
        dup_baseline = io.BytesIO(buf.getvalue().encode("utf-8"))
        good_pending = (SAMPLES / "crossday" / "pending.csv").open("rb")
        good_changes = (SAMPLES / "crossday" / "changes.csv").open("rb")
        try:
            resp = self.client.post(
                "/api/upload",
                data={
                    "baseline": (dup_baseline, "dup.csv"),
                    "pending": (good_pending, "pending.csv"),
                    "changes": (good_changes, "changes.csv"),
                    "baseline_seq": "10",
                },
                content_type="multipart/form-data",
            )
        finally:
            good_pending.close()
            good_changes.close()
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        payload = resp.get_json()
        self.assertEqual(payload["summary"]["baseline"]["duplicate_rows"], 1)
        self.assertTrue(any("重复行" in w for w in payload["summary"]["warnings"]))

    def test_total_diff_count_and_waybill_diff_csv_match_best_seq(self) -> None:
        resp = self.client.post("/api/sample/crossday")
        job_id = resp.get_json()["job_id"]

        resp = self.client.post("/api/trial", json={
            "job_id": job_id, "lo": 10, "hi": 20})
        self.assertEqual(resp.status_code, 200)
        result = resp.get_json()
        self.assertEqual(result["best"]["seq"], 18)
        # 推荐号 18 下只有 2026-11-30 的 SF1006 一笔差异
        self.assertEqual(result["total_diff_count"], 1)
        self.assertEqual(
            sum(d["diff_count"] for d in result["day_results"]),
            result["total_diff_count"],
        )

        resp = self.client.get(
            f"/api/jobs/{job_id}/diff.csv?lo=10&hi=20")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["Content-Type"])
        self.assertEqual(resp.headers["X-Recommended-Seq"], "18")
        self.assertIn("waybill_diff_seq18.csv",
                      resp.headers["Content-Disposition"])
        body = resp.get_data(as_text=True)
        self.assertTrue(body.startswith("\ufeff"))
        self.assertIn("营业日,运单号,待交金额(分),推荐号推得金额(分),差异类型", body)
        self.assertIn("2026-11-30,SF1006,800,,待交有/推得无", body)

        # 缺口区间下运单级下载同样 409
        gap = self.client.post("/api/sample/gap_demo").get_json()["job_id"]
        resp = self.client.get(f"/api/jobs/{gap}/diff.csv?lo=10&hi=15")
        self.assertEqual(resp.status_code, 409)

    def test_old_task_without_index_is_compatible_and_repeated_trials(self) -> None:
        """模拟旧版本任务：只有三份 CSV + meta.json，无 index.sqlite3。"""
        job_id = "abcdef012345"
        job_dir = JOBS_DIR / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        cd = SAMPLES / "crossday"
        for name in ("baseline.csv", "pending.csv", "changes.csv"):
            shutil.copyfile(cd / name, job_dir / name)
        meta = {
            "job_id": job_id,
            "created_at": "2026-12-01T00:00:00+00:00",
            "baseline_seq": 10,
            "valid": True,
            "sample": None,
            "source_files": {"baseline": "old-baseline.csv",
                             "pending": "old-pending.csv",
                             "changes": "old-changes.csv"},
            "summary": {"baseline": {"physical_rows": 6, "days": 3,
                                     "waybill_rows": 6}},
        }
        (job_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        self.assertFalse((job_dir / "index.sqlite3").exists())

        resp = self.client.post("/api/trial", json={
            "job_id": job_id, "lo": 10, "hi": 20})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()["best"]["seq"], 18)
        # 旧任务首次试算自动补齐磁盘索引
        self.assertTrue((job_dir / "index.sqlite3").is_file())

        # 不重传，反复换区间仍然可用
        resp = self.client.post("/api/trial", json={
            "job_id": job_id, "lo": 19, "hi": 20})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["best"]["seq"], 20)

        # 旧 meta 仍可查询
        resp = self.client.get(f"/api/jobs/{job_id}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["job_id"], job_id)

    def test_failed_trial_cleans_temp_and_same_job_can_retry(self) -> None:
        resp = self.client.post("/api/sample/crossday")
        job_id = resp.get_json()["job_id"]
        job_dir = JOBS_DIR / job_id
        scratch = Path(tempfile.mkdtemp(prefix="waybill-scratch-test-"))

        changes_path = job_dir / "changes.csv"
        good_changes = (SAMPLES / "crossday" / "changes.csv").read_bytes()
        bad_changes = (
            "流水号,运单号,原日,新日,新金额\n"
            "11,SF1001,2026-11-28,2026-11-29,not-an-int\n"
        ).encode("utf-8")
        try:
            changes_path.write_bytes(bad_changes)
            with mock.patch.dict(os.environ, {"WB_TRIAL_TMPDIR": str(scratch)}):
                resp = self.client.post("/api/trial", json={
                    "job_id": job_id, "lo": 10, "hi": 20})
            self.assertEqual(resp.status_code, 422)
            self.assertIn("errors", resp.get_json())
            # 本次试算的 scratch 库必须全部清理
            self.assertEqual(list(scratch.glob("wb-trial-*")), [])

            # 恢复变更文件后，同一已上传任务可重新试算成功
            changes_path.write_bytes(good_changes)
            with mock.patch.dict(os.environ, {"WB_TRIAL_TMPDIR": str(scratch)}):
                resp = self.client.post("/api/trial", json={
                    "job_id": job_id, "lo": 10, "hi": 20})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
            self.assertEqual(resp.get_json()["best"]["seq"], 18)
            self.assertEqual(list(scratch.glob("wb-trial-*")), [])
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
