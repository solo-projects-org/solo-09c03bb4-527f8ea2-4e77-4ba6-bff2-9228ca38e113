# 自测报告（交付前核对）

- 自测时间：2026-12-03
- 自测环境：Linux 沙箱（8 CPU / 16 GiB 内存，Python 3.11.2，SQLite 3.40.1 标准库）；
  因系统 Python 无 pip/venv，用 `get-pip.py` 引导后把 `Flask==3.1.3`、`gunicorn==27.0.1`
  （与 `requirements.txt` 锁定一致）及 `pyflakes` 安装到 `/tmp/pylibs`，以
  `PYTHONPATH=/workspace:/tmp/pylibs` 运行；前端用 Node v22.23.4 + jsdom 24.1.0（装在 `/tmp/jsdom-test`）；
  Docker Compose v2.32.4 独立二进制（`/tmp/docker-compose-bin`）做 `config` 校验。
- 说明：本沙箱**没有 Docker 守护进程/容器运行时**（无 `docker`/`podman`、无
  `/var/run/docker.sock`、无 sudo），未能实际执行 `docker compose up --build`；
  替代验证见第 6、7 节与文末“未完成项”。

本次改动围绕题目新增要求：**单日百万行下进程峰值内存不随单日明细条数线性增长**、
**首尾同单异额冲突指出行号并拒收**、**跨日更正迁出/迁入同号**、
**网页差异总数/截取明细/下载清单统一对应推荐号**、**失败清理临时数据且已上传任务可重试**、
**Compose 启动 + 大日档样本生成脚本**。原 22 个测试全部保留并通过，新增 9 个用例，共 **31 个**。

---

## 1. 一键自测（31 项测试 + 30 万流水压力 + 多档位内存对照）

命令（本环境实际使用）：

```bash
PYTHONPATH=/tmp/pylibs PY=python3 bash scripts/selftest.sh
# 等价分步：
#   PYTHONPATH=/workspace:/tmp/pylibs python3 -m unittest discover -s tests -p 'test_*.py' -v
#   PYTHONPATH=/workspace:/tmp/pylibs python3 tests/stress_run.py 300000
#   PYTHONPATH=/workspace:/tmp/pylibs python3 tests/memory_compare.py 20000,100000,200000
```

最终一次完整运行退出码 **0**，关键输出（`/tmp/selftest-final.log`）：

```text
== [1/3] 单元测试 + Flask API 测试（31 项） ==
Ran 31 tests in 4.846s
OK
== [2/3] 30 万行变更流水流式压力测试 ==
[stress] N=300000 输出目录=/tmp/waybill-stress-68xecs4e
[stress] 生成完成：changes.csv 11.8 MiB，生成耗时 1.04s
[stress] 试算耗时 11.34s（含两次流式扫描：打分 + 最优号重建）
[stress] 峰值 RSS 19.1 MiB
[stress] 扫描变更行 300000，候选号 300001
[stress] 最优号 seq=301000（期望 301000），复用 30/30 日档，重导日期 0 个
[stress] 结论： PASS
== [3/3] 不同单日明细行数下的峰值 RSS 对照（SQLite 磁盘索引） ==
[mem] M=  20,000 | CSV     1.1 MiB | 试算   1.10s | 峰值 RSS    23.4 MiB | best=1020 reused=1/1 diff=0 | OK
[mem] M= 100,000 | CSV     5.3 MiB | 试算   3.66s | 峰值 RSS    27.6 MiB | best=1020 reused=1/1 diff=0 | OK
[mem] M= 200,000 | CSV    10.7 MiB | 试算  10.49s | 峰值 RSS    27.4 MiB | best=1020 reused=1/1 diff=0 | OK
[mem] RSS 区间 23.4 ~ 27.6 MiB，跨度 4.2 MiB（行数 20,000 -> 200,000）
[mem] 正确性：全部符合期望；内存判定：PASS（峰值不随单日行数线性增长）
ALL SELFTEST STEPS PASSED
```

### 1.1 引擎测试（`tests/test_engine.py`，17 项全部通过）

原 13 项语义/缺口/平手/编码测试保持通过（跨日样例推荐 18、换区间推荐 20、
缺口 `[13,13]`、平手取晚、行序无关、生命周期、多段缺口、旧冲突报错、GB18030、模糊表头等）。
新增 4 项：

- `test_same_amount_duplicate_head_tail_merges_as_one`：第 2 行与第 502 行同 `(D1,WHEAD)`
  同额（中间 500 个填充行），索引规范表仅 1 笔，`physical_rows=502 / waybill_rows=501 /
  duplicate_rows=1`，试算推荐 0、复用 1 日、`total_diff_count=0`；
- `test_conflicting_duplicate_head_and_tail_reports_both_lines`：第 2 行 `WCONFLICT=100`、
  第 **2003** 行 `WCONFLICT=200`（中间 2000 行），`build_job_index` 抛 `CsvFormatError`，
  错误文本同时含 `第 2 行`、`第 2003 行`、`WCONFLICT`、`100`、`200`；失败后
  `index.sqlite3` 与 `.index-build-*` 临时库均不存在；
- `test_crossday_correction_move_out_and_in_count_same_seq`：B=4，唯一事件 5 号把
  `W1 D1→D2` 并改额；待交为 5 号时点两日状态。`[4,4]` 复用 0；`[4,5]` 推荐 **5**、
  `tie_count=1`、复用 **2/2**、`total_diff_count=0`，曲线 `{4:0, 5:2}`——证明迁出与迁入
  在同一流水号的同一个候选点内计入；
- `test_failed_trial_cleans_scratch_and_job_remains_retryable`：changes 含非法金额行时
  `analyze_trial` 抛 `CsvFormatError`，`WB_TRIAL_TMPDIR` 内无 `wb-trial-*` 残留；
  修正 changes 后同一 `JobFiles` 重新试算成功（推荐 2、复用 1、差异 0），仍无残留。

### 1.2 API 测试（`tests/test_api.py`，14 项全部通过）

原 9 项（健康检查/首页、样例清单、跨日全流程+换区间+400+plan.csv+BOM、缺口 409、
multipart 上传、缺列 422、缺文件 400、未知样例/任务 404）保持通过。新增 5 项：

- `test_upload_head_tail_amount_conflict_422_with_both_lines`：multipart 上传基准
  第 2 行 `WHEAD=100`、第 303 行 `WHEAD=200`（中间 300 行）→ **422**，`errors` 拼接文本含
  `第 2 行`/`第 303 行`/`WHEAD`；返回 `job_id` 对应目录无 `index.sqlite3`、无 `.index-build-*`；
- `test_upload_same_amount_duplicate_merges_and_reports_count`：首尾同额重复 → 200，
  `summary.baseline.duplicate_rows == 1`，warnings 含“重复行”；
- `test_total_diff_count_and_waybill_diff_csv_match_best_seq`：跨日样例 `[10,20]` →
  `best.seq=18`、`total_diff_count=1` 且等于逐日 `diff_count` 之和；`/diff.csv` → 200、
  `X-Recommended-Seq: 18`、文件名 `waybill_diff_seq18.csv`、正文含
  `2026-11-30,SF1006,800,,待交有/推得无（迁出或删除）`；缺口样例 `diff.csv` → 409；
- `test_old_task_without_index_is_compatible_and_repeated_trials`：手工构造旧版任务目录
  （三份 CSV + 旧形状 `meta.json`，**无 index.sqlite3**，job_id `abcdef012345`）→
  `/api/trial [10,20]` 200 且推荐 18，目录自动生成 `index.sqlite3`；再换 `[19,20]` → 推荐 20；
  `GET /api/jobs/<id>` 仍 200；
- `test_failed_trial_cleans_temp_and_same_job_can_retry`：样例任务的 `changes.csv`
  被改成非法金额 → trial 422 且指定临时目录无 `wb-trial-*`；恢复原文件后同一任务 trial 200、
  推荐 18，临时目录仍为空。

---

## 2. 单日不同行数下的峰值内存对照（核心验收）

方法：`scripts/gen_large_sample.py` 流式生成固定营业日数 D、每日 M 行的样本
（baseline 与 pending 各 M 行，changes 固定 N=20 个连续号，默认 pending=B+N 最终状态）；
`tests/memory_compare.py` 对每个 M 拉起**全新子进程**执行 worker
（`analyze_trial` 完整路径：首次 `ensure_job_index` 建 SQLite 索引 = 上传校验入库、
单遍打分、最优号重建与比较），用 `resource.getrusage(RUSAGE_SELF).ru_maxrss`
记录该进程生命周期峰值 RSS。

### 2.1 新实现（SQLite 磁盘索引 + O(D) 计数器），D=1，N=20

命令：`MEMORY_SIZES=100000,500000,1000000 python3 tests/memory_compare.py`
原始输出（`/tmp/mem-compare-1m.log`）：

```text
[mem] M= 100,000 | CSV     5.3 MiB | 生成 0.27s | 试算  3.58s | 峰值 RSS 27.7 MiB | best=1020 reused=1/1 diff=0 | OK
[mem] M= 500,000 | CSV    26.7 MiB | 生成 1.55s | 试算 20.38s | 峰值 RSS 27.6 MiB | best=1020 reused=1/1 diff=0 | OK
[mem] M=1,000,000 | CSV    53.4 MiB | 生成 4.64s | 试算 55.52s | 峰值 RSS 29.4 MiB | best=1020 reused=1/1 diff=0 | OK

M（单日行数） | 峰值 RSS(MiB) | RSS/千行(KiB) | 试算耗时(s)
     100,000 |         27.7 |          284.0 |        3.58
     500,000 |         27.6 |           56.6 |       20.38
   1,000,000 |         29.4 |           30.1 |       55.52

[mem] RSS 区间 27.6 ~ 29.4 MiB，跨度 1.8 MiB（行数 100,000 -> 1,000,000）
[mem] 正确性：全部符合期望；内存判定：PASS
```

10 倍行数跨度（CSV 5.3→53.4 MiB）下峰值 RSS 仅 27.6→29.4 MiB（+1.8 MiB，
主要是解释器/SQLite 固定开销与页缓存），**不随单日明细条数线性增长**。
55.5 s 的冷试算包含一次性索引构建（两份各 100 万行的流式入库 + 冲突分组 + 规范表聚合，
任务目录 `index.sqlite3` 约 114 MiB）；索引复用后的热试算见第 3 节 HTTP 实测（约 11.6 s）。

### 2.2 旧基线实现（HEAD 纯内存嵌套字典）同数据对照

为量化优化效果，用 `git archive HEAD app | tar -x -C /tmp/oldapp` 取出交付前代码，
对**同一批生成目录**跑独立 worker（`PYTHONPATH=/tmp/oldapp`，只含旧 `app` 包）：

```text
== OLD engine M=100k ==  {"rss_mb": 75.1,  "elapsed_s": 0.83, "best": 1020, "status": "ok", "reused": 1}
== OLD engine M=500k ==  {"rss_mb": 289.0, "elapsed_s": 4.59, "best": 1020, "status": "ok", "reused": 1}
== OLD engine M=1M ==    {"rss_mb": 565.4, "elapsed_s": 9.97, "best": 1020, "status": "ok", "reused": 1}
```

| 单日行数 M | 旧实现峰值 RSS | 新实现峰值 RSS | 旧/新 |
|---:|---:|---:|---:|
| 100,000 | 75.1 MiB | 27.7 MiB | 2.7× |
| 500,000 | 289.0 MiB | 27.6 MiB | 10.5× |
| 1,000,000 | **565.4 MiB**（约 0.56 MiB/千行，线性） | **29.4 MiB**（基本持平） | 19.2× |

旧实现还要在选优后第二次 `load_snapshot` 重建一份百万级字典并构造并集集合/排序差异列表，
M 继续增大时 RSS 会继续线性上升；新实现把这些映射全部放到 SQLite 磁盘表。

### 2.3 营业日数 D=3 对照（营业日数固定、每日行数增长）

命令：`MEMORY_DAYS=3 MEMORY_SIZES=100000,300000 python3 tests/memory_compare.py`
（`/tmp/mem-compare-d3.log`）：

```text
[mem] M=100,000/日（合计 300,000 行） | CSV 16.0 MiB | 试算 10.26s | 峰值 RSS 27.8 MiB | best=1020 reused=3/3 diff=0
[mem] M=300,000/日（合计 900,000 行） | CSV 48.1 MiB | 试算 27.07s | 峰值 RSS 29.2 MiB | best=1020 reused=3/3 diff=0
[mem] RSS 区间 27.8 ~ 29.2 MiB，跨度 1.4 MiB
```

---

## 3. 真实 gunicorn + HTTP 端到端（含百万行上传的进程 RSS）

以与 Dockerfile 相同的 WSGI 入口/并发模型启动（本机 Python 3.11 + `/tmp/pylibs` 依赖）：

```bash
DATA_DIR=/tmp/waybill-runtime-data3 \
PYTHONPATH=/workspace:/tmp/pylibs \
python3 -m gunicorn --chdir /workspace -w 2 --threads 4 \
  -b 127.0.0.1:8011 --timeout 300 --graceful-timeout 30 app.server:app
# master pid 481，worker pid 482/483
```

### 3.1 百万行单日日档上传 + 试算 + 下载（真实 HTTP，RSS 取 `/proc/<pid>/status` 的 VmHWM）

数据：`/tmp/wb-mem-M1000000-gdpr1ec5/`（生成器产物）：`baseline.csv` 与 `pending.csv`
各 **28,000,033 字节（约 26.7 MiB）/ 1,000,000 行 / 1 个营业日**，`changes.csv` 20 行
（号 1001..1020 连续），`baseline_seq=1000`。

```text
GET /healthz -> {"ok":true,...}
POST /api/upload (multipart 三份文件, baseline_seq=1000)
  HTTP 200 time 40.22s
  summary: baseline {days:1, physical_rows:1000000, waybill_rows:1000000, duplicate_rows:0}
           pending  {days:1, physical_rows:1000000, waybill_rows:1000000, duplicate_rows:0}
           changes  {rows:20, seq_min:1001, seq_max:1020, strictly_increasing:true}
上传前后处理 worker（pid 482）VmHWM：31,756 kB -> 43,164 kB（VmRSS 42,768 kB）
另一 worker（pid 483）始终 31,244 kB（请求被调度到 482）

POST /api/trial {"job_id":"416917730815","lo":1000,"hi":1020}
  HTTP 200 time 11.56s
  status=ok best.seq=1020 reused=1/1 total_diff_count=0
  day_results[0]: pending_rows=1000000 derived_rows=1000000 diff_count=0
试算+两次下载后 worker 482 VmHWM=46,668 kB（VmRSS 46,344 kB），worker 483 仍 31,244 kB

GET /api/jobs/416917730815/plan.csv?lo=1000&hi=1020 -> 200, 9.15s
  Content-Type: text/csv; charset=utf-8（修复了旧写法在当前 Werkzeug 下 charset 重复的问题）
  正文仅 BOM+表头（全部日档可复用，无重导日期行，符合预期）
  响应头 X-Recommended-Seq: 1020
GET /api/jobs/416917730815/diff.csv?lo=1000&hi=1020 -> 200, 6.30s, 82 字节（BOM+表头，无差异）
/tmp 下 wb-trial-* 残留数：0
```

即：**处理 200 万条快照明细（基准+待交各百万）的整个上传/试算/下载过程中，
gunicorn worker 峰值 RSS ≈ 47 MiB**，与第 2 节独立 worker 的 ~29 MiB 同量级
（差值为 Flask/gunicorn/线程与请求缓冲），远低于旧实现单份百万字典 565 MiB 的水平。

### 3.2 首尾重复冲突与同额合并（HTTP）

```bash
python3 scripts/gen_large_sample.py --out /tmp/large-conflict --rows 2000 --days 1 --changes 5 --dup-conflict
python3 scripts/gen_large_sample.py --out /tmp/large-dupsame  --rows 2000 --days 1 --changes 5 --dup-same
```

- 冲突上传 → **HTTP 422**，原文：

  ```json
  {"error":"CSV 校验未通过","errors":["基准快照：营业日 2026-11-01 下运单 W010000000 的重复行金额冲突——第 2 行为 1000 分，第 2002 行为 8777 分（该同单共 2 行）；同日同单异额必须指出冲突行并拒收，请核对两份行后重新上传"],"job_id":"a88395e97d4a"}
  ```

  失败任务目录仅有 `baseline.csv/pending.csv/changes.csv/meta.json`（`valid:false`），
  无 `index.sqlite3`、无 `.index-build-*`；对该 job 调 `/api/trial` → 422
  `{"error":"该任务上传时校验未通过，请重新上传文件"}`（与旧版行为一致）。
- 同额重复上传 → **HTTP 200**：`baseline.duplicate_rows=1, physical_rows=2001,
  waybill_rows=2000`，warnings 含“存在 1 条同营业日同运单重复行（金额一致，已按一笔幂等合并）”；
  该任务 trial `[1000,1005]` → 推荐 1005、复用 1/1、差异 0。
- `find DATA_DIR/jobs -name '.index-build-*' -o -name 'wb-trial-*'` 无输出。

### 3.3 跨日样例与清单一致性（HTTP 冒烟）

- `POST /api/sample/crossday` → job；`POST /api/trial [10,20]` →
  `best=18 reuse=2 tie=2 [17,18] total_diff=1 reexport=['2026-11-30'] curve_pts=11`；
- `GET plan.csv?lo=10&hi=20` → 200，`Content-Disposition: attachment;
  filename=reexport_dates_seq18.csv`、`X-Recommended-Seq: 18`、`X-Total-Diff-Count: 1`，
  正文 BOM + `2026-11-30,须重导,2,1,1,...`；
- `GET diff.csv?lo=10&hi=20` → 200，`filename=waybill_diff_seq18.csv`、
  `X-Recommended-Seq: 18`，正文唯一差异行
  `2026-11-30,SF1006,800,,待交有/推得无（迁出或删除）`（与页面逐日表一致）；
- 换 `[19,20]` trial → `best=20 total_diff=3 reexport=['2026-11-29','2026-11-30']`；
  `diff.csv?lo=19&hi=20` 三行：
  `2026-11-29,SF1001,1200,1300,金额不一致`、
  `2026-11-29,SF2003,,700,推得有/待交无（新增或迁入）`、
  `2026-11-30,SF1006,800,,待交有/推得无（迁出或删除）`；
- 缺口样例 `[10,15]`：trial `status=gaps gap_ranges=[{start:13,end:13,count:1}]`；
  `plan.csv` 与 `diff.csv` 均 **HTTP 409**；
- 非法区间 `lo=9` → 400 中文原文 `区间起点 9 不能早于基准流水号 10`（API 单测亦覆盖）。

---

## 4. 前端 jsdom DOM 集成测试（22 项全部通过）

用 jsdom 24 加载 `app/templates/index.html` 内联脚本（`runScripts:"dangerously"`），
把页面 `fetch` 桥接到第 3 节运行中的真实 gunicorn（`http://127.0.0.1:8011`），
并 polyfill `scrollIntoView`；模拟点击样例按钮、提交区间表单、切换缺口样例。
脚本：`/tmp/jsdom-test/ui_test.cjs`（临时目录，未入库）。结果：

```text
PASS - 页面含运单级差异下载按钮
PASS - 初始下载链接为 #
PASS - 推荐最优号 18
PASS - 复用 2/3
PASS - 差异总数卡片标注推荐号 18
PASS - 差异总数为 1（对应推荐号 18）
PASS - 逐日面板标题含差异合计 1 单
PASS - 重导日期 2026-11-30 已渲染
PASS - plan 下载链接对应 [10,20]
PASS - diff 下载链接对应 [10,20]
PASS - SVG 曲线已渲染
PASS - 候选榜含选定标记
PASS - 换区间后推荐号 20
PASS - 换区间后差异总数为 3（对应推荐号 20）
PASS - 换区间后 diff 链接对应 [19,20]
PASS - 换区间后 plan 链接对应 [19,20]
PASS - 换区间后重导 11-29
PASS - 缺口面板含缺号 13
PASS - 缺口时无推荐卡
PASS - 缺口时 plan 链接禁用(#)
PASS - 缺口时 diff 链接禁用(#)
PASS - 缺口提示本次不出方案
UI TEST 22/22 PASSED
```

内联脚本另经 `node --check` 语法校验通过；页面无任何外部 CDN/网络依赖。

---

## 5. 静态检查

```bash
PYTHONPATH=/tmp/pylibs python3 -m pyflakes app/ tests/ scripts/gen_large_sample.py
# 退出码 0，无告警（开发中出现的 2 个未使用变量已修复）
python3 -m compileall -q app tests scripts        # 通过
bash -n scripts/selftest.sh                       # 通过
node --check <(提取 app/templates/index.html 内联 script)  # 通过
```

---

## 6. Docker Compose 配置校验

```bash
/tmp/docker-compose-bin -f /workspace/docker-compose.yml config -q
# 退出码 0
```

完整 config 含：build context `/workspace`、镜像 `waybill-daily-reuse:latest`、
端口 `8000:8000`、`DATA_DIR=/data`、命名卷 `waybill-data -> /data`、
healthcheck（`/healthz`，interval 15s/timeout 5s/retries 5/start_period 5s）、
gunicorn `-w 2 --threads 4 --timeout 300 app.server:app`。

`Dockerfile` 本次更新：基于 `python:3.12-slim`；pip 安装锁定依赖后
`apt-get install -y --no-install-recommends libsqlite3-0` 并在构建期执行
`python -c "import sqlite3; print(sqlite3.sqlite_version)"`（保证新存储层运行时可用）；
`COPY app/samples/scripts`（生成脚本进入镜像）；`.dockerignore` 排除
`tests/`、`*.md`、`__pycache__` 与 `*.sqlite3*` 派生文件。

---

## 7. 交付前核对清单（对照需求）

| 需求 | 落地与验证 |
|---|---|
| 单日百万行，峰值内存不随单日条数线性增长 | `app/store.py` SQLite 磁盘索引 + scratch 状态库；第 2 节 10万/50万/100万 RSS 27.7/27.6/29.4 MiB；旧实现对照 75/289/565 MiB；HTTP worker HWM ≈47 MiB |
| 变更流水仍逐行处理 | `iter_changes` 生成器逐行；30 万行压力 RSS 19.1 MiB、PASS；评分/重建均流式 |
| 同单重复同额只算一笔 | SQL `GROUP BY` 规范表一笔 + `dup_rows`；引擎/API/HTTP 三重测试 |
| 异额指出冲突行并拒收（含首尾） | 错误带两个行号/金额；引擎 2003 行用例、API 303 行用例、HTTP 2002 行实跑均 422 |
| 跨日更正迁出迁入同一流水号 | `apply_event` 同一事件两次 `set_entry`、一个候选点；专项测试断言曲线与复用数 |
| 缺号停供清单、平手取晚 | 原测试全保留；跨日样例 17/18→18、缺口 409、多段缺口均通过 |
| 网页差异总数/截取明细/下载对应推荐号 | 新增 `total_diff_count` 与页面卡片/表头；`plan.csv`、`diff.csv` 均由同一 best 重建；jsdom 22 项 |
| 兼容原 API 与旧任务数据 | 原 22 测试全过；字段只增不改；旧无索引任务自动重建（专项 API 测试） |
| 上传后反复换区间 | 跨日 [10,20]→[19,20]、旧任务换区间、jsdom 均验证 |
| 失败清理本次临时数据、已上传任务可重试 | scratch `finally` 删除 + 启动清理陈旧残留；引擎/API 清理断言；失败后同任务重试 200 |
| Docker Compose 启动网页 | compose config 通过；gunicorn 同入口本地实测；守护进程缺失的限制如实记录 |
| 可生成大日档样本的脚本 | `scripts/gen_large_sample.py`（stdlib、流式、可注入首尾重复）；已生成 100 万样本并完成 HTTP 验证 |
| 交付前核对改动并自测、对照不同行数峰值内存、写清实现/结果/未完成项 | `scripts/selftest.sh` 三步全绿；本文件与 README 第七~九节 |

---

## 8. 未能在本沙箱完成的验证（如实记录）

1. **未实际执行 `docker compose up --build`**：沙箱无 Docker 守护进程/容器运行时
   （无 `docker`/`dockerd`/`podman`、无 `/var/run/docker.sock`）且无 root/sudo，
   无法构建镜像或启动容器。替代验证：Compose v2.32.4 `config` 通过；`requirements.txt`
   锁定版本在 Python 3.11 真实安装成功（Flask 3.1.3/gunicorn 27.0.1）；
   容器将使用的 gunicorn 命令与 WSGI 入口已在本地以 2 worker + 4 thread 实测，
   并完成百万行 HTTP 全流程；Dockerfile 仅在标准 `python:3.12-slim` 上增加
   `libsqlite3-0` 安装与 sqlite 导入自检，无特殊构建步骤。需在有 Docker Engine +
   Compose v2 的环境执行 `docker compose up --build -d` 做最终容器验证
   （建议顺带 `docker compose exec waybill-reconcile python -c "import sqlite3"`）。
2. 未在真实图形浏览器（Chrome/Firefox）人工点击；前端逻辑由 jsdom 24 执行真实页面脚本、
   对接真实 gunicorn 的 22 项断言覆盖，页面无外部依赖。
3. 内存对照最大到 **100 万行/日（D=1）** 与 **30 万行/日 × D=3（合计 90 万）**；
   算法与存储结构对更大档位（如 500 万/日）仍为 O(行数) 时间、O(D+批次+截取上限) 内存，
   可用 `MEMORY_SIZES=500000,2000000 python3 tests/memory_compare.py` 复验
   （冷建索引耗时与磁盘占用随行数增长，100 万行档索引约 114 MiB）。
4. 沙箱内 `/tmp/pylibs`、`/tmp/jsdom-test`、`/tmp/oldapp` 与各 `/tmp/wb-mem-*`
   为自测临时环境/数据，不属于交付仓库；仓库内运行测试可能在 `samples/*/` 下生成
   `index.sqlite3` 派生缓存（已被 `.gitignore`/`.dockerignore` 忽略，交付前已删除）。
