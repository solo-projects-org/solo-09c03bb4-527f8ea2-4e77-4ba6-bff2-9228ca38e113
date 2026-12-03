"""Flask HTTP API 测试：样例装载、上传、区间换算、缺口与 CSV 下载。"""

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在导入 app.server 前把数据目录指向临时位置
_TMP_DATA = tempfile.mkdtemp(prefix="waybill-test-data-")
os.environ["DATA_DIR"] = _TMP_DATA

from app.server import app  # noqa: E402

SAMPLES = ROOT / "samples"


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
