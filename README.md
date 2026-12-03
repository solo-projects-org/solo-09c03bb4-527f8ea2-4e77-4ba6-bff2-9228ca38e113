# 运单日档交接复用试算（Flask + Docker Compose）

月底交付需要“同一时点”的运单明细，但旧导出程序没有记录每个营业日档对应的流水号。
本工具上传**基准快照**、**待交明细**和按号递增的**变更流水**，填写**基准流水号 B** 后，
可反复更换**交接流水号区间 `[lo, hi]`** 试算（无需重传）：

- 对区间内每个流水号 `s`，用「基准快照（B 时点）+ 所有 `B < seq ≤ s` 的变更」推得当日明细；
- 某待交日档与推得当日 `{运单号: 金额(分)}` **完全一致（忽略行序）** 才判定可复用；
- 选出**可复用日档最多**的流水号；并列时**取较晚号**；
- 列出该最优号下**须重新导出的日期**与**差异运单总数**，可下载日期清单 CSV 与运单级差异明细 CSV；
- 若 `B+1 … hi` 之间**缺流水**，报出缺口区间，**本次不出方案**；
- **单个营业日可达上百万条运单**：日档以 SQLite 磁盘索引逐行入库，试算状态落在一次性 scratch 库，
  营业日数固定时进程峰值内存**不随单日明细条数线性增长**；变更流水仍逐行流式扫描。

---

## 一、快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml、Dockerfile）执行
docker compose up --build -d

# 查看状态/日志
docker compose ps
docker compose logs -f waybill-reconcile

# 打开网页
open http://localhost:8000        # Linux: 浏览器访问 http://localhost:8000
# 健康检查
curl http://localhost:8000/healthz
```

- 容器内用 gunicorn（2 worker × 4 thread，`--timeout 300`）启动 `app.server:app`，监听 `0.0.0.0:8000`；
  镜像基于 `python:3.12-slim`，显式安装 `libsqlite3-0` 并在构建期验证 `sqlite3` 可导入；
- 上传的三份 CSV、任务元数据与派生索引 `index.sqlite3` 保存在命名卷 `waybill-data` 的
  `/data/jobs/<job_id>/`，容器重建/重启后任务文件仍在；
- 镜像内置两个样例，页面上可一键装载：**跨日更正样例**、**缺流水样例**；
- 镜像同时包含 `scripts/gen_large_sample.py`，可在容器内生成大日档样本到数据卷：

  ```bash
  docker compose exec waybill-reconcile \
    python /app/scripts/gen_large_sample.py --out /data/large-1m --rows 1000000 --days 1
  docker cp waybill-reconcile:/data/large-1m /tmp/large-1m   # 取到宿主机后用网页/curl 上传
  ```

- 停止：`docker compose down`（加 `-v` 会同时删除上传数据卷）。

> 本仓库的开发自测环境没有 Docker 守护进程，因此镜像构建/启动未在本机实跑；
> 但 `docker compose config` 校验通过，容器所用 gunicorn 命令与入口已在本地用同一版本实测，
> 详见 [SELFTEST.md](SELFTEST.md) 的“未完成项”。

### 本地直接运行（无 Docker 时）

需要 Python 3.10+（开发自测使用 3.11），依赖仅 `Flask` 与 `gunicorn`（SQLite 为标准库）：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 方式 A：Flask 自带服务器
DATA_DIR=./data python -m app.server            # 默认 127.0.0.1:8000

# 方式 B：与容器一致的 gunicorn
DATA_DIR=./data gunicorn -w 2 --threads 4 -b 127.0.0.1:8000 \
  --timeout 300 --graceful-timeout 30 app.server:app
```

---

## 二、CSV 格式

三份文件均为 UTF-8 CSV（带 BOM 可识别；中文 Windows 导出的 GB18030 也可自动回退解析），
表头兼容题目中文列名与常见英文别名（见 `app/csvio.py` 的别名表与模糊兜底）。

### 1. 基准快照 / 待交明细（格式相同）

| 列 | 题目列名 | 说明 |
|---|---|---|
| 营业日 | `营业日`（或 `业务日`/`business_day`/`day` 等） | 如 `2026-11-28`，按字符串原样分组与展示 |
| 运单号 | `运单号`（或 `运单编号`/`waybill_no`/`tracking_no` 等） | 同一营业日内唯一 |
| 金额 | `金额(分)` / `金额（分）` / `金额` / `amount_cents` | **整数分**，如 `1200` 表示 12.00 元 |

行序任意。**同一营业日下同一运单出现重复行时**：

- 金额一致 → 按**一笔**幂等合并，上传摘要给出 `duplicate_rows` 与告警；
- 金额不一致 → **整份拒收（HTTP 422）**，错误信息同时指出**两个冲突行的行号与金额**，
  即使两行分别在文件第 2 行与最后一行也能定位（基于 SQLite 分组 + 首行/首个异额行查询）。

### 2. 变更 CSV（按流水号严格递增）

| 列 | 题目列名 | 说明 |
|---|---|---|
| 流水号 | `流水号`（或 `序号`/`seq`/`serial_no` 等） | 整数；文件须按号递增且不重复 |
| 运单号 | `运单号` | 变更对象 |
| 原日 | `原日`（或 `原营业日`/`old_day` 等） | **留空 = 新增** |
| 新日 | `新日`（或 `新营业日`/`new_day` 等） | **留空 = 删除** |
| 新金额 | `新金额` / `新金额(分)` / `new_amount` | 新日非空时必填（整数分）；删除行可留空 |

事件语义（严格按题目留白规则）：

- `原日` 空、`新日` 非空 → 在 `新日` 写入 `运单号 → 新金额`（新增）；
- `新日` 空、`原日` 非空 → 从 `原日` 删除该运单（删除）；
- 两日都非空 → 从 `原日` 移除、在 `新日` 写入 `新金额`（跨日更正；两日相同即同日改金额）。
  **一次跨日更正的迁出与迁入都计入同一个流水号**，打分只产生一个候选点，两个日档的差异计数在同一事件内更新。

### 3. 基准流水号 B

上传表单中单独填写（非负整数）。它是**基准快照所处的时点号**：基准快照已包含所有 `≤ B` 的变更，
试算只叠加 `B < seq ≤ s` 的事件。区间起点 `lo` 必须 `≥ B`。

---

## 三、页面操作流程

1. **第 1 步**：选择三份 CSV，填写基准流水号（样例为 `10`），点“上传并校验”；
   也可直接点“载入跨日更正样例 / 载入缺流水样例”（服务端把内置样例复制为一个新任务）。
   校验通过后显示行数、营业日数、重复合并数、流水范围与告警，并自动用默认区间 `[B, 变更最大号]` 试算一次。
   百万行级文件上传时，服务端逐行解析并写入 SQLite 索引，请求耗时主要在磁盘入库（100 万行/份约数十秒）。
2. **第 2 步**：修改 `lo / hi`（含首尾，`lo ≥ B`），点“开始试算”；可反复试算，文件与索引留在服务端任务目录，无需重传。
3. **结果区**（全部对应同一个推荐号 `best.seq`）：
   - 正常：推荐流水号、可复用 `x/总日档`、**差异运单总数**（逐日 `diff_count` 精确合计）、
     平手说明、可复用日期（绿）、须重导日期（红）、复用数曲线（SVG，标注最优号）、候选榜 Top20、
     逐日核对表（不一致日可展开：每侧截取前 200 行明细、前 100 个不一致运单号）、
     “下载重导日期清单 CSV”（日期级，含 BOM，Excel 可直接打开）与
     “下载运单级差异明细 CSV”（推荐号下**全量**差异逐行流式产出，百万差异也不驻留内存）。
   - 缺口：红色面板列出缺口区间 `[起, 止]` 与缺号数（少量缺口附完整缺号列表），
     明确“本次不出方案”，两个下载按钮均不可用；把 `hi` 改到缺口之前即可正常试算。

页面顶部口径说明与本文件一致；内联脚本无外部依赖、无 CDN，离线可用。

---

## 四、随附跨日更正样例（`samples/crossday/`）

虚构 2026 年 11 月末数据，`B=10`，变更号 `11..20` 连续，包含新增（12/16/19）、
删除（14）、同日改金额（13/17/20）与**跨日更正**（11：SF1001 `11-28→11-29` 且 1000→1200 分；
15：SF1005 `11-30→11-29`；18：SF1006 `11-30→11-28` 且 800→850 分）。

待交三份日档刻意停在不同时点（且整表行序打乱，验证忽略行序）：

| 待交日档 | 内容（运单:分） | 等价于推得状态的号 |
|---|---|---|
| `2026-11-28` | SF1002:2200, SF2002:999, SF1006:850 | 18、19、20 |
| `2026-11-29` | SF1004:2600, SF1001:1200, SF1005:3000 | 17、18 |
| `2026-11-30` | SF1006:800, SF2001:500 | 15、16、17 |

默认区间 `[10,20]` 试算预期：

- `17` 号复用 11-29、11-30 = 2 档；`18` 号复用 **11-28、11-29 = 2 档**（11-30 因 SF1006 迁出而不一致，
  该日差异 1 单，**`total_diff_count=1`**）；
- `17` 与 `18` 并列最多（2/3），**平手取较晚号 → 推荐 `18`**；
- **须按 18 号重导的日期：`2026-11-30`**；日期清单与运单级差异都只含 `2026-11-30,SF1006,800,（推得空）`。

把区间改成 `[19,20]`：19 号新增 SF2003、20 号把 SF1001 改为 1300 分后，
仅 `2026-11-28` 仍可复用，最优号变为 `20`，差异总数变为 **3**
（SF1001 金额不一致、SF2003 推得有/待交无、SF1006 待交有/推得无）。

另有 `samples/gap_demo/`：变更号 `11,12,14,15`（缺 `13`），默认 `[10,15]` 报缺口 `[13,13]`、不出方案；
区间截到 `[10,12]` 则因待交与基准相同而推荐 `10`、全部日档可复用。

---

## 五、大日档样本生成与内存对照脚本

```bash
# 生成「单个营业日 100 万行」样本（三份 CSV + sample.json，全程流式写盘）
python3 scripts/gen_large_sample.py --out /tmp/large-1m --rows 1000000 --days 1 --changes 20

# 常用参数：--days 营业日数（默认 1）、--changes 连续流水行数（默认 20）、
#          --baseline-seq B（默认 1000）、--diff-rows K（待交制造 K 行金额差异）
# 专门验证重复行规则的注入开关（与首行同单，重复行落在文件末尾）：
python3 scripts/gen_large_sample.py --out /tmp/conflict --rows 2000 --dup-conflict
python3 scripts/gen_large_sample.py --out /tmp/dupsame  --rows 2000 --dup-same
```

生成样本的语义与引擎严格对齐：默认 `pending` 恰为 `B+N` 号推得最终状态（逆序行序），
所以推荐号应为 `B+N`、全部日档可复用；`--diff-rows K` 时推荐号仍因平手取晚为 `B+N`、
`total_diff_count=K`。

对照不同单日行数下的**进程峰值 RSS**（每个档位在全新子进程中跑完整 `analyze_trial`，
含首次建索引；用 `ru_maxrss` 取峰值）：

```bash
python3 tests/memory_compare.py            # 默认 2万/10万/30万
MEMORY_SIZES=100000,500000,1000000 python3 tests/memory_compare.py
MEMORY_DAYS=3 MEMORY_SIZES=100000,300000 python3 tests/memory_compare.py
```

交付环境的实测对照表（含与旧纯内存实现的对比）见 [SELFTEST.md](SELFTEST.md)。

---

## 六、HTTP API

| 方法与路径 | 作用 |
|---|---|
| `GET /` | 单页界面 |
| `GET /healthz` | 健康检查 `{"ok":true}` |
| `GET /api/samples` | 内置样例清单 |
| `POST /api/sample/<name>` | 装载样例（`crossday`/`gap_demo`），返回 `job_id` 与摘要 |
| `POST /api/upload` | `multipart/form-data`：`baseline`、`pending`、`changes` 三个文件 + `baseline_seq` |
| `POST /api/trial` | JSON `{"job_id","lo","hi"}` → 试算结果（可反复调用） |
| `GET /api/jobs/<job_id>` | 任务元信息/校验摘要（旧任务数据原样可读） |
| `GET /api/jobs/<job_id>/plan.csv?lo=&hi=` | 下载最优号**重导日期清单**（缺口时 409） |
| `GET /api/jobs/<job_id>/diff.csv?lo=&hi=` | 下载最优号**运单级全量差异**流式 CSV（缺口时 409，新增） |

示例：

```bash
# 上传大日档样本
curl -F baseline=@/tmp/large-1m/baseline.csv \
     -F pending=@/tmp/large-1m/pending.csv \
     -F changes=@/tmp/large-1m/changes.csv \
     -F baseline_seq=1000 \
     http://localhost:8000/api/upload

# 试算（job_id 取上一步返回）
curl -X POST http://localhost:8000/api/trial \
  -H 'Content-Type: application/json' \
  -d '{"job_id":"<job_id>","lo":1000,"hi":1020}'

# 下载日期清单 / 运单级差异（响应头 X-Recommended-Seq 即对应推荐号）
curl -OJ "http://localhost:8000/api/jobs/<job_id>/plan.csv?lo=1000&hi=1020"
curl -OJ "http://localhost:8000/api/jobs/<job_id>/diff.csv?lo=1000&hi=1020"
```

`/api/trial` 正常响应关键字段（在原契约上**只增不改**）：`status:"ok"`、`best.seq`、
`best.reused_days`、`best.tie_count/tie_seqs`、`reuse_dates[]`、`reexport_dates[]`、
`total_diff_count`（推荐号下逐日不一致运单合计，新增）、`day_results[]`（含逐日行数、
`diff_count`、截断的 `diff_waybills` 与两侧 `pending_detail/derived_detail`）、
`top_candidates[]`、`curve[[seq,reused],...]`（≤480 采样点）。

缺口响应：`status:"gaps"`、`gap_ranges:[{start,end,count}]`、`missing_count`、
`missing_sequences`（缺口≤5000 时给完整列表），且不含 `best`。

两个下载端点都先做同一套区间校验与单遍选优：缺口 → 409；正常时文件名带推荐号
（`reexport_dates_seq<best>.csv` / `waybill_diff_seq<best>.csv`），
响应头带 `X-Recommended-Seq`（plan 另带 `X-Total-Diff-Count`）。

错误约定：参数非法 400；CSV 结构/内容错误（含同日同单异额冲突行号）422（带 `errors` 行号信息，
最多 30 条）；任务不存在 404；缺口下下载 409；上传超 1 GiB 返回 413。

**兼容性与失败清理**：

- 原 API 路径、请求/响应字段与页面行为保持兼容；旧任务目录（只有三份 CSV + `meta.json`、
  无 `index.sqlite3`）在首次试算时自动从 CSV 重建索引，无需迁移；
- 上传校验失败时不产生半成品索引（临时库原子替换 + 失败删除），任务目录保留 CSV 与
  `valid:false` 元数据（与旧版一致，trial 返回 422 要求重传）；
- 每次试算的一次性 scratch 库在 `finally` 中关闭并删除，处理失败也清理本次临时数据；
  已上传的有效任务文件与持久索引不受影响，可立即重新试算；进程启动时还会清理超过 1 小时的
  崩溃残留临时库。

---

## 七、实现内容

```
app/
  __init__.py
  csvio.py          # 表头别名/模糊识别、UTF-8-BOM/GB18030 自适应、csv 逐行流式解析与校验
  store.py          # 【新】SQLite 任务索引：快照分批流式入库、同单重复同额合并/异额报首尾行号、
                    #     原子构建、只读打开、旧任务自动重建、崩溃临时文件清理
  engine.py         # 状态模型、SqlBadTracker（O(D) 计数器 + SQLite 主键点查）、
                    #     单遍扫描缺口检测+全候选打分、平手取晚、最优号二次流式重建、
                    #     SQL 聚合逐日差异/截断明细、运单级差异流、CSV 行生成
  server.py         # Flask 路由、任务存储(DATA_DIR/jobs)、上传/样例/试算/两个清单下载、
                    #     流式 CSV 响应、X-Recommended-Seq 头、错误处理与临时清理
  templates/index.html  # 原生 HTML/CSS/JS 单页（无构建、无 CDN 依赖，离线可用）
scripts/
  selftest.sh               # 一键自测：31 项测试 + 30 万行流水压力 + 多档位内存对照
  gen_large_sample.py       # 【新】可生成百万行/单日大日档样本的流式脚本（含重复行注入）
tests/
  test_engine.py       # 引擎语义/缺口/平手/校验/首尾冲突/同额合并/同号跨日/失败清理 17 用例
  test_api.py           # Flask API 14 用例（含首尾冲突 422、diff.csv、旧任务兼容、失败重试）
  stress_run.py         # 30 万行变更流水流式压力与 RSS/耗时测量
  memory_compare.py     # 【新】不同单日行数下的峰值 RSS 对照（每档全新子进程 + worker 模式）
samples/
  crossday/  gap_demo/  # 两个内置样例（含 sample.json 导览）
Dockerfile              # python:3.12-slim + gunicorn + libsqlite3-0 与 sqlite 构建期校验
docker-compose.yml      # 端口 8000、命名卷 waybill-data、healthcheck、2w×4t
requirements.txt        # Flask==3.1.3, gunicorn==27.0.1（SQLite 为标准库）
SELFTEST.md             # 实测结果留档（含新旧内存对照与未完成项）
```

关键实现决策：

1. **磁盘承接百万行映射，内存只留 O(营业日数) 计数**：规范表
   `baseline/pending(day, waybill, amount, PRIMARY KEY(day,waybill)) WITHOUT ROWID`
   驻留任务索引 `index.sqlite3`；试算时把基准表复制到一次性 scratch 库的可变 `state` 表，
   待交表以只读 URI 挂载。增量 `bad[d]` 算法与旧版完全相同（精确、非哈希），
   但每次取旧值/待交值改为 SQLite 主键点查；Python 进程不再持有百万级嵌套字典。
   SQLite 页缓存限制约 2 MiB/连接，排序/分组可溢写磁盘。
2. **重复行冲突精确定位首尾**：原始行先批量写入 `raw_*` 表，`GROUP BY (day,waybill) HAVING
   COUNT(DISTINCT amount)>1` 找冲突组，再用 `ORDER BY lineno LIMIT 1` 取首行与首个异额行，
   错误信息带两个行号、金额与同单行数；同额组经 `MIN(amount)` 聚合为一笔并统计 `dup_rows`。
3. **单遍扫描评估整个区间**：变更文件只流式扫一次，同时完成缺口覆盖判定与全部候选号打分；
   不为每个候选保存状态快照；曲线在线分桶采样（≤480 点），候选榜用容量 20 的堆。
4. **选优后二次重放 + SQL 比较**：确定 `best` 后重建 `B+1..best` 状态，用
   `LEFT JOIN … UNION ALL … GROUP BY day` 一次算出所有日档的精确 `diff_count` 与总数，
   明细只 `LIMIT 200/100` 截取；运单级全量差异用游标流式产出。页面总数、截取明细、
   `plan.csv`、`diff.csv` 全部源自同一推荐号。
5. **任务隔离与可重复试算**：每次上传/样例装载生成 12 位 hex 任务目录，CSV 落盘、
   元数据写 `meta.json`、索引原子就位；试算只读持久索引、scratch 用完即删，换区间任意重复调用。

---

## 八、实测结果摘要

完整命令与原始输出见 [SELFTEST.md](SELFTEST.md)。开发环境：Linux 沙箱、Python 3.11.2、
Flask 3.1.3 / gunicorn 27.0.1（与 `requirements.txt` 一致）、Node v22 + jsdom 24、
Docker Compose v2.32.4 独立 CLI 校验；8 CPU / 16 GiB 内存。

- **31 个自动化测试全部通过**（引擎 17 + Flask API 14）；
- **22 项 jsdom 前端集成断言全部通过**（真实页面脚本 + 真实 gunicorn 后端，含新差异总数卡与下载按钮）；
- **30 万行 / 11.8 MiB 变更流水压力通过**：试算约 11.3 s（两次流式扫描），峰值 RSS ≈ 19.1 MiB，
  正确选出末号 `301000` 并复用 30/30 日档；
- **单日百万行内存对照（核心验收）**：新实现峰值 RSS 在 M=10万/50万/100万 时为
  **27.7 / 27.6 / 29.4 MiB**（10 倍行数跨度仅 +1.8 MiB）；旧纯内存实现同数据为
  **75.1 / 289.0 / 565.4 MiB**（约 0.56 MiB/千行线性增长）；D=3、单日 10万→30万行时
  RSS 27.8→29.2 MiB；
- **真实 gunicorn HTTP 端到端（100 万行/日 × 基准+待交各 100 万行）**：上传校验 40.2 s 返回 200，
  处理 worker 的 VmHWM 从空闲 31.8 MiB 升至 **43.2 MiB**，试算（11.6 s）与两次下载后最高 **46.7 MiB**；
  试算正确推荐 `1020`、逐日 1,000,000/1,000,000 行比对、差异 0；
- **首尾异额冲突经 HTTP 拒收**：`--dup-conflict --rows 2000` 上传返回 422，
  错误原文同时含 `第 2 行 1000 分` 与 `第 2002 行 8777 分`；同额重复上传 200 且 `duplicate_rows=1`；
- 跨日样例 HTTP 冒烟：默认 `[10,20]` → 推荐 **18**、`total_diff_count=1`，
  plan/diff 响应头 `X-Recommended-Seq: 18`、清单内容与推荐号一致；换 `[19,20]` → 推荐 **20**、
  差异 3 单且 diff.csv 三行正确；缺口样例两个下载均 409；
- `docker compose config` 校验通过；`pyflakes`、`compileall`、内联 JS `node --check` 无问题。

---

## 九、未完成项与已知限制

1. **本沙箱无 Docker 守护进程/运行时且无 root**（无 `docker`/`dockerd`/`podman`/
   `/var/run/docker.sock`、无 sudo），未实际执行 `docker compose up --build`；
   已做替代验证：Compose v2.32.4 `config` 通过；锁定依赖在 Python 3.11 真实安装；
   容器将使用的 gunicorn 命令与 WSGI 入口 `app.server:app` 已在本地以 2 worker + 4 thread
   实测（含百万行 HTTP 流程）；Dockerfile 为标准 `python:3.12-slim` + pip + apt `libsqlite3-0`
   + COPY，无特殊构建步骤。需在装 Docker Engine + Compose v2 的环境做最终容器验证。
2. 未在真实图形浏览器人工点击；前端逻辑由 jsdom 22 项对接真实后端的断言覆盖，页面无外部依赖。
3. 大文件上传上限 1 GiB；任务目录不自动清理（命名卷持久化），仅清理崩溃残留临时库；
   长期使用可加定期清理任务。
4. 金额按**整数分**严格解析；解析器对 `1200.0` 这类整数值宽容，对非整数小数/货币符号报错并给行号。
5. 变更 CSV 须严格按流水号递增且每号一行（上传校验拒绝重复/乱序并返回行号）；
   “缺流水”判定等价于 `B+1..hi` 整数覆盖检查。
6. 缺口极多时（>5000）API 不内联完整缺号数组，只返回区间（页面同样展示区间）。
7. 百万行级冷任务首次上传需一次性建 SQLite 索引（本机实测 200 万快照行约 40 s，
   磁盘索引约 114 MiB）；之后反复换区间试算复用索引（百万行档单次试算约 10–15 s）。
   耗时随行数近似线性、内存平稳；更大档位（如 500 万/日）可按
   `MEMORY_SIZES=500000,2000000` 复验。

---

## 十、数据与隐私

所有上传数据仅写入服务端 `DATA_DIR/jobs`（容器中为命名卷 `/data`），不会外发；
样例数据全部为虚构运单。本应用不包含任何遥测或外部网络请求（Python 依赖仅在构建时从 PyPI 安装）。
