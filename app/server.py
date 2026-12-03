"""Flask 网页与 JSON API。

路由
----
- ``GET  /``                      单页操作界面
- ``GET  /healthz``               容器健康检查
- ``GET  /api/samples``           内置样例清单
- ``POST /api/sample/<name>``     一键装载内置样例（复制到新任务目录）
- ``POST /api/upload``            上传基准快照 / 待交明细 / 基准流水号 / 变更 CSV
- ``POST /api/trial``             在已上传任务上更换区间试算（无需重传）
- ``GET  /api/jobs/<id>``         查询任务元信息与校验摘要
- ``GET  /api/jobs/<id>/plan.csv`` 下载最优号下的重导日期清单（日期级）
- ``GET  /api/jobs/<id>/diff.csv`` 下载最优号下的运单级全量差异（流式）
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flask import (
    Flask, Response, jsonify, render_template, request,
)

from .csvio import CsvFormatError, inspect_changes
from .engine import (
    JobFiles, TrialError, analyze_trial, iter_waybill_diff_rows,
    parse_seq_param, plan_csv_rows, prepare_scan,
)
from .store import build_job_index, cleanup_stale_temp, read_index_stats

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(REPO_ROOT / "data")))
JOBS_DIR = DATA_DIR / "jobs"
SAMPLES_DIR = REPO_ROOT / "samples"
JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")
SAMPLE_NAMES = ("crossday", "gap_demo")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024 * 1024  # 1 GiB，流水可能较大
# Flask 3：JSON 响应直接输出 UTF-8 中文，而不是 \uXXXX 转义
try:
    app.json.ensure_ascii = False
except AttributeError:  # pragma: no cover - 旧版 Flask 兜底
    app.config["JSON_AS_ASCII"] = False

# 清理上次进程被强杀可能残留的索引/试算临时库（正常请求均在 finally 自删）
try:
    cleanup_stale_temp(JOBS_DIR)
except Exception:  # pragma: no cover - 清理失败不影响启动
    app.logger.warning("stale temp cleanup failed", exc_info=True)


def _csv_stream(rows: Any, filename: str, extra_headers: dict[str, str] | None = None) -> Response:
    """把「行可迭代对象」包装成逐块写出的 CSV 响应（带 UTF-8 BOM）。

    每块只缓存一行 CSV 文本，百万行差异也不会在进程内构造整份清单。
    """
    def generate():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        first_chunk = True
        for row in rows:
            writer.writerow(row)
            chunk = buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)
            if first_chunk:
                yield "\ufeff" + chunk
                first_chunk = False
            else:
                yield chunk

    headers = {"Content-Disposition": f"attachment; filename={filename}"}
    if extra_headers:
        headers.update(extra_headers)
    # 只给主类型：Flask/Werkzeug 会自动补上 charset=utf-8（勿在 mimetype
    # 里自带 charset，否则该版本会重复追加）；UTF-8 BOM 另由首块写入。
    return Response(
        generate(),
        mimetype="text/csv",
        headers=headers,
    )


# --------------------------------------------------------------------------- #
# 任务存储
# --------------------------------------------------------------------------- #

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _job_dir(job_id: str) -> Path:
    if not JOB_ID_RE.match(job_id):
        raise TrialError("非法任务编号")
    path = JOBS_DIR / job_id
    if not path.is_dir():
        raise FileNotFoundError(job_id)
    return path


def _write_meta(job_dir: Path, meta: dict[str, Any]) -> None:
    (job_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _read_meta(job_id: str) -> dict[str, Any]:
    return json.loads((_job_dir(job_id) / "meta.json").read_text(encoding="utf-8"))


def _summarize_job(job_dir: Path, baseline_seq: int) -> dict[str, Any]:
    """校验三份文件并生成上传摘要。

    两份日档流式入库到任务索引（百万行级单日明细内存平稳）；
    金额冲突会带两个冲突行号抛出 :class:`CsvFormatError`。
    """
    index_path = build_job_index(job_dir)
    stats = read_index_stats(index_path)
    baseline = stats["baseline"]
    pending = stats["pending"]
    changes = inspect_changes(job_dir / "changes.csv")

    warnings: list[str] = []
    if baseline.duplicate_rows:
        warnings.append(
            f"基准快照存在 {baseline.duplicate_rows} 条同营业日同运单重复行"
            "（金额一致，已按一笔幂等合并）"
        )
    if pending.duplicate_rows:
        warnings.append(
            f"待交明细存在 {pending.duplicate_rows} 条同营业日同运单重复行"
            "（金额一致，已按一笔幂等合并）"
        )
    if changes.errors:
        # inspect_changes 已收集前 20 条单调/字段问题
        raise CsvFormatError(changes.errors)
    if changes.seq_min is not None and changes.seq_min > baseline_seq + 1:
        warnings.append(
            f"变更首流水号为 {changes.seq_min}，晚于基准号 {baseline_seq} 的下一号；"
            f"若区间末号不超过 {changes.seq_max}，B+1..{changes.seq_min - 1} 将被报为缺口"
        )
    if changes.seq_max is not None and changes.seq_max < baseline_seq:
        warnings.append("变更 CSV 的最大流水号不大于基准流水号，区间只能取基准号单点")

    return {
        "baseline_seq": baseline_seq,
        "summary": {
            "baseline": {
                "physical_rows": baseline.physical_rows,
                "days": baseline.days,
                "waybill_rows": baseline.waybill_rows,
                "duplicate_rows": baseline.duplicate_rows,
            },
            "pending": {
                "physical_rows": pending.physical_rows,
                "days": pending.days,
                "waybill_rows": pending.waybill_rows,
                "duplicate_rows": pending.duplicate_rows,
            },
            "changes": {
                "rows": changes.rows,
                "seq_min": changes.seq_min,
                "seq_max": changes.seq_max,
                "strictly_increasing": changes.strictly_increasing,
            },
            "warnings": warnings,
        },
    }


def _new_job() -> tuple[str, Path]:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    for _ in range(5):
        job_id = uuid.uuid4().hex[:12]
        job_dir = JOBS_DIR / job_id
        try:
            job_dir.mkdir(parents=False, exist_ok=False)
            return job_id, job_dir
        except FileExistsError:
            continue
    raise RuntimeError("无法创建任务目录")


def _job_payload(job_id: str, baseline_seq: int, summary_block: dict[str, Any],
                 source_names: dict[str, str], sample: str | None) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "baseline_seq": baseline_seq,
        "sample": sample,
        "defaults": {
            "lo": baseline_seq,
            "hi": summary_block["summary"]["changes"]["seq_max"]
            if summary_block["summary"]["changes"]["seq_max"] is not None
            else baseline_seq,
        },
        **summary_block,
        "source_files": source_names,
    }


# --------------------------------------------------------------------------- #
# 页面与健康检查
# --------------------------------------------------------------------------- #

@app.get("/")
def index():
    return render_template("index.html")


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "service": "waybill-daily-reuse", "time": _now()})


@app.get("/api/samples")
def list_samples():
    items = []
    for name in SAMPLE_NAMES:
        manifest_path = SAMPLES_DIR / name / "sample.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        items.append({
            "name": name,
            "label": manifest.get("label", name),
            "description": manifest.get("description", ""),
            "baseline_seq": manifest.get("baseline_seq"),
        })
    return jsonify({"samples": items})


# --------------------------------------------------------------------------- #
# 上传与样例
# --------------------------------------------------------------------------- #

@app.post("/api/upload")
def upload():
    try:
        baseline_seq = parse_seq_param(request.form.get("baseline_seq", ""), "基准流水号")
    except TrialError as exc:
        return jsonify({"error": str(exc)}), 400

    files = {
        "baseline": request.files.get("baseline"),
        "pending": request.files.get("pending"),
        "changes": request.files.get("changes"),
    }
    missing = [key for key, f in files.items() if f is None or not f.filename]
    if missing:
        return jsonify({"error": f"缺少上传文件：{', '.join(missing)}"}), 400

    job_id, job_dir = _new_job()
    saved_names: dict[str, str] = {}
    try:
        for key, filename in (("baseline", "baseline.csv"),
                              ("pending", "pending.csv"),
                              ("changes", "changes.csv")):
            files[key].save(job_dir / filename)
            saved_names[key] = files[key].filename or filename

        try:
            block = _summarize_job(job_dir, baseline_seq)
        except CsvFormatError as exc:
            _write_meta(job_dir, {
                "job_id": job_id, "created_at": _now(),
                "baseline_seq": baseline_seq, "valid": False,
                "errors": exc.errors, "source_files": saved_names,
            })
            return jsonify({
                "error": "CSV 校验未通过",
                "errors": exc.errors[:30],
                "job_id": job_id,
            }), 422

        meta = {
            "job_id": job_id,
            "created_at": _now(),
            "baseline_seq": baseline_seq,
            "valid": True,
            "sample": None,
            "source_files": saved_names,
            "summary": block["summary"],
        }
        _write_meta(job_dir, meta)
        return jsonify(_job_payload(job_id, baseline_seq, block, saved_names, None)), 200
    except Exception:
        # 保存阶段的意外错误不向客户端泄露堆栈
        app.logger.exception("upload failed")
        return jsonify({"error": "上传或保存失败，请检查文件后重试"}), 500


@app.post("/api/sample/<name>")
def load_sample(name: str):
    if name not in SAMPLE_NAMES:
        return jsonify({"error": f"未知样例：{name}"}), 404
    sample_dir = SAMPLES_DIR / name
    manifest = json.loads((sample_dir / "sample.json").read_text(encoding="utf-8"))
    baseline_seq = parse_seq_param(manifest["baseline_seq"], "样例基准流水号")

    job_id, job_dir = _new_job()
    copied: dict[str, str] = {}
    try:
        for key, filename in (("baseline", "baseline.csv"),
                              ("pending", "pending.csv"),
                              ("changes", "changes.csv")):
            src = sample_dir / filename
            if not src.is_file():
                raise FileNotFoundError(f"样例缺少 {filename}")
            shutil.copyfile(src, job_dir / filename)
            copied[key] = f"samples/{name}/{filename}"

        block = _summarize_job(job_dir, baseline_seq)
        meta = {
            "job_id": job_id,
            "created_at": _now(),
            "baseline_seq": baseline_seq,
            "valid": True,
            "sample": name,
            "source_files": copied,
            "summary": block["summary"],
        }
        _write_meta(job_dir, meta)
        payload = _job_payload(job_id, baseline_seq, block, copied, name)
        payload["label"] = manifest.get("label", name)
        payload["description"] = manifest.get("description", "")
        payload["walkthrough"] = manifest.get("walkthrough", [])
        return jsonify(payload), 200
    except CsvFormatError as exc:
        app.logger.exception("sample invalid")
        return jsonify({"error": "内置样例校验失败", "errors": exc.errors[:30]}), 500
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404


@app.get("/api/jobs/<job_id>")
def get_job(job_id: str):
    try:
        meta = _read_meta(job_id)
    except TrialError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "任务不存在或已被清理"}), 404
    return jsonify(meta)


# --------------------------------------------------------------------------- #
# 试算与清单下载
# --------------------------------------------------------------------------- #

def _files_from_meta(meta: dict[str, Any]) -> JobFiles:
    job_dir = _job_dir(meta["job_id"])
    return JobFiles(
        baseline=job_dir / "baseline.csv",
        pending=job_dir / "pending.csv",
        changes=job_dir / "changes.csv",
        baseline_seq=int(meta["baseline_seq"]),
    )


@app.post("/api/trial")
def trial():
    body = request.get_json(silent=True) or {}
    job_id = str(body.get("job_id", ""))
    try:
        meta = _read_meta(job_id)
        if not meta.get("valid", False):
            return jsonify({"error": "该任务上传时校验未通过，请重新上传文件"}), 422
        files = _files_from_meta(meta)
        result = analyze_trial(files, body.get("lo"), body.get("hi"))
        return jsonify(result), 200
    except TrialError as exc:
        return jsonify({"error": str(exc)}), 400
    except CsvFormatError as exc:
        return jsonify({"error": "CSV 解析失败", "errors": exc.errors[:30]}), 422
    except FileNotFoundError:
        return jsonify({"error": "任务文件不存在或已被清理，请重新上传"}), 404


@app.get("/api/jobs/<job_id>/plan.csv")
def plan_csv(job_id: str):
    lo = request.args.get("lo")
    hi = request.args.get("hi")
    if lo is None or hi is None:
        return jsonify({"error": "需要 query 参数 lo 与 hi"}), 400
    try:
        meta = _read_meta(job_id)
        files = _files_from_meta(meta)
        result = analyze_trial(files, lo, hi)
    except TrialError as exc:
        return jsonify({"error": str(exc)}), 400
    except CsvFormatError as exc:
        return jsonify({"error": "CSV 解析失败", "errors": exc.errors[:30]}), 422
    except FileNotFoundError:
        return jsonify({"error": "任务不存在或文件缺失"}), 404

    if result["status"] == "gaps":
        return jsonify({
            "error": "存在流水缺口，本次不出方案，无法生成重导清单",
            "gap_ranges": result["gap_ranges"],
        }), 409

    # 清单与 result.best.seq 同源（同一次推荐号重建），文件名与响应头都带推荐号
    best_seq = result["best"]["seq"]
    filename = f"reexport_dates_seq{best_seq}.csv"
    rows = iter(plan_csv_rows(result))
    return _csv_stream(
        rows,
        filename,
        extra_headers={
            "X-Recommended-Seq": str(best_seq),
            "X-Total-Diff-Count": str(result.get("total_diff_count", 0)),
        },
    )


@app.get("/api/jobs/<job_id>/diff.csv")
def diff_csv(job_id: str):
    """下载推荐号下**运单级**全量差异明细（流式 CSV，百万行不驻留内存）。

    与 ``/api/trial``、``/plan.csv`` 使用相同的区间与选优规则：
    先单遍扫描确定推荐号（缺口则 409），再重建该号状态并以游标逐行产出。
    """
    lo = request.args.get("lo")
    hi = request.args.get("hi")
    if lo is None or hi is None:
        return jsonify({"error": "需要 query 参数 lo 与 hi"}), 400
    try:
        meta = _read_meta(job_id)
        files = _files_from_meta(meta)
        _lo, _hi, scan = prepare_scan(files, lo, hi)
    except TrialError as exc:
        return jsonify({"error": str(exc)}), 400
    except CsvFormatError as exc:
        return jsonify({"error": "CSV 解析失败", "errors": exc.errors[:30]}), 422
    except FileNotFoundError:
        return jsonify({"error": "任务不存在或文件缺失"}), 404

    if scan["gap_ranges"]:
        return jsonify({
            "error": "存在流水缺口，本次不出方案，无法生成差异明细",
            "gap_ranges": scan["gap_ranges"],
        }), 409

    best_seq = scan["best_seq"]
    if best_seq is None:  # 防御
        return jsonify({"error": "指定区间内没有可评估的流水号"}), 400

    filename = f"waybill_diff_seq{best_seq}.csv"
    return _csv_stream(
        iter_waybill_diff_rows(files, best_seq),
        filename,
        extra_headers={"X-Recommended-Seq": str(best_seq)},
    )


@app.errorhandler(413)
def too_large(_err):
    return jsonify({"error": "上传文件总大小超过 1 GiB 限制"}), 413


@app.errorhandler(404)
def not_found(_err):
    if request.path.startswith("/api/"):
        return jsonify({"error": "接口不存在"}), 404
    return render_template("index.html"), 404


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    app.run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()
