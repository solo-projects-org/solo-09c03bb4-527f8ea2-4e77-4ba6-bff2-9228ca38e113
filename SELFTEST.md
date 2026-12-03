# 自测报告（交付前核对）

- 自测时间：2026-12-03
- 自测环境：Linux 沙箱（Python 3.11.2），独立 venv 安装 `Flask==3.1.3`、`gunicorn==27.0.1`（与 `requirements.txt` 锁定一致）；另用 Node v22 + jsdom 24 做前端 DOM 集成测试；用 Docker Compose v2.32.4 独立 CLI 做 `compose config` 校验。
- 说明：本沙箱**没有 Docker 守护进程/容器运行时**（无 `docker`/`dockerd`/`podman`、无 `/var/run/docker.sock`、无 sudo），因此未能在本机实际执行 `docker compose up --build`；容器内启动命令与本地 gunicorn 实测命令一致，详见文末“未完成项”。

## 1. 自动化测试（22 项，全部通过）

命令：

```bash
PY=/tmp/venvtest/bin/python bash scripts/selftest.sh
# 等价于：
PYTHONPATH=/workspace /tmp/venvtest/bin/python -m unittest discover -s tests -p 'test_*.py' -v
```

结果（真实输出节选）：

```text
test_default_range_tie_picks_later_18 (test_engine.CrossDaySampleTests) ... ok
test_narrow_late_range_recompute_without_reupload ... ok
test_range_validation ... ok
test_single_baseline_point_range ... ok
test_missing_seq_reports_gap_and_no_plan ... ok
test_range_ending_before_gap_is_ok ... ok
test_row_order_ignored ... ok
test_add_move_delete_lifecycle ... ok
test_tie_goes_to_later_seq ... ok
test_multiple_gap_ranges ... ok
test_conflicting_duplicate_amount_raises ... ok
test_fuzzy_chinese_header_variants ... ok
test_header_aliases_and_gbk ... ok
test_health_and_index (test_api.ApiTests) ... ok
test_samples_list ... ok
test_sample_crossday_full_flow_and_range_switch ... ok
test_gap_sample_returns_gaps_and_csv_409 ... ok
test_multipart_upload_then_trial ... ok
test_upload_missing_column_422 ... ok
test_upload_missing_file_400 ... ok
test_unknown_sample_404 ... ok
test_unknown_job_trial_404 ... ok

----------------------------------------------------------------------
Ran 22 tests in 0.053s

OK
```

覆盖点：

- 跨日更正样例默认区间 `[10,20]` → 最优号 **18**（17/18 并列复用 2 个日档，平手取晚），复用 `2026-11-28、2026-11-29`，重导 `2026-11-30`；
- 同任务换区间 `[19,20]` 不重传 → 最优号 **20**、仅 11-28 可复用；
- 单点区间 `[10,10]`、`lo < B` 拒绝、`hi < lo` 拒绝、非整数拒绝；
- 缺口样例 `[10,15]` → 报缺口 `[13,13]`、`missing_sequences=[13]`、响应无 `best`；区间截到 `[10,12]` → 正常出方案且最优 10；
- 行序无关、新增/跨日迁移/删除全生命周期、合成平手取晚、多段缺口区间 `[13,13] + [15,16]`、同日运单金额冲突报错；
- 英文表头别名 + GB18030 编码、中文修饰表头模糊识别；
- Flask test client：健康检查、首页、样例列表、样例装载全流程、multipart 上传、缺列 422、缺文件 400、未知样例/任务 404、缺口时 CSV 下载返回 409、正常清单 CSV 含 UTF-8 BOM 与中文日期。

## 2. 30 万行流水流式压力测试（PASS）

命令：

```bash
PYTHONPATH=/workspace /tmp/venvtest/bin/python tests/stress_run.py 300000
```

真实输出：

```text
[stress] N=300000 输出目录=/tmp/waybill-stress-yfhysi2r
[stress] 生成完成：changes.csv 11.8 MiB，生成耗时 0.91s
[stress] 试算耗时 4.32s（含两次流式扫描：打分 + 最优号重建）
[stress] 峰值 RSS 17.8 MiB
[stress] 扫描变更行 300000，候选号 300001
[stress] 最优号 seq=301000（期望 301000），复用 30/30 日档，重导日期 0 个
[stress] 结论： PASS
```

说明：变更文件 11.8 MiB / 30 万行全程 `csv.reader` 逐行迭代，未构造行列表；峰值 RSS 约 18 MiB（主要为解释器与基准/待交映射），不随流水行数线性增长。试算含两次扫描（一次打分选优、一次重建最优号状态出明细）。

## 3. 真实 gunicorn + HTTP 冒烟（通过）

以与 Dockerfile 相同的 WSGI 入口启动：

```bash
DATA_DIR=/tmp/waybill-runtime-data2 \
  /tmp/venvtest/bin/gunicorn --chdir /workspace -w 2 --threads 4 \
  -b 127.0.0.1:8011 --timeout 180 --graceful-timeout 30 app.server:app
```

`curl` 冒烟结果：

- `GET /healthz` → `{"ok":true,"service":"waybill-daily-reuse",...}`；
- `GET /` 返回页面且含标题；
- `POST /api/sample/crossday` → 任务创建；`POST /api/trial {"lo":10,"hi":20}` → `best=18 reuse=2 tie=2 reuse_dates=['2026-11-28','2026-11-29'] reexport=['2026-11-30'] curve_pts=11`；
- 换 `[19,20]` → `best=20 reuse=1 reexport=['2026-11-29','2026-11-30']`；
- `GET /api/jobs/<id>/plan.csv?lo=10&hi=20` → 200，CSV 首行为 BOM+`营业日,结论,待交行数,...`，含 `2026-11-30,须重导,2,1,1,...`；
- 缺口样例试算 → `status=gaps ranges=[{'start':13,'end':13,'count':1}]`；其 `plan.csv` → HTTP 409；
- `POST /api/upload`（`curl -F` 三份真实样例文件 + `baseline_seq=10`）→ 200，摘要 `changes {rows:10, seq_min:11, seq_max:20, strictly_increasing:true}`；
- 非法区间 `lo=9` → 400 且中文错误原文直出：`{"error":"区间起点 9 不能早于基准流水号 10"}`。

## 4. 前端 jsdom DOM 集成测试（16 项全部通过）

用 jsdom 加载 `app/templates/index.html` 内联脚本，`fetch` 桥接到上述真实 gunicorn，模拟点击/提交：

```text
PASS - 最优号 18
PASS - 复用 2/3
PASS - 重导天数 1
PASS - 重导日期 2026-11-30
PASS - 复用日期 11-28
PASS - 复用日期 11-29
PASS - SVG 曲线
PASS - 候选榜选定标记
PASS - 下载链接指向 plan.csv
PASS - 任务摘要已渲染
PASS - 换区间后最优 20
PASS - 换区间后复用 1
PASS - 前端区间校验提示
PASS - 缺口面板含 13
PASS - 缺口时无推荐卡
PASS - 缺口时下载链接禁用(href=#)
UI TEST ALL PASS
```

内联脚本另经 `node --check` 语法校验通过。

## 5. Docker Compose 配置校验（通过）

```bash
/tmp/docker-compose-bin -f /workspace/docker-compose.yml config -q
# 退出码 0；完整 config 输出含 build context=/workspace、端口 8000:8000、
# 卷 waybill-data -> /data、healthcheck、gunicorn 启动命令等
```

Python 源码经 `python -m compileall` 与 `pyflakes` 检查（仅曾有 2 个未使用导入，已清理；复跑无告警）。

## 6. 未能在本沙箱完成的验证（如实记录）

1. **未实际执行 `docker compose up --build`**：沙箱无 Docker 守护进程且无 root/sudo，无法构建镜像或启动容器。已完成的替代验证：compose YAML 经 Compose v2.32.4 `config` 校验；`requirements.txt` 锁定版本在 Python 3.11 venv 中真实安装成功；容器将使用的 gunicorn 命令与 WSGI 入口 `app.server:app` 已在本地以 2 worker + 4 threads 实测通过；Dockerfile 为标准 `python:3.12-slim` + pip 安装 + COPY，无特殊构建步骤。
2. 未在真实浏览器（Chrome/Firefox）中人工点击页面；已用 jsdom 执行真实页面脚本并对接后端完成 16 项断言，页面无外部 CDN 依赖，离线可用。
3. 未做超过 30 万行（如百万行）的实测；算法为 O(流水行数) 单次扫描 + 常数级逐日更新，压力结果显示耗时与内存均随行数线性/平稳，百万行量级可按相同方式复验：`STRESS_N=1000000 PY=/tmp/venvtest/bin/python bash scripts/selftest.sh`（脚本内压力步会运行）。
