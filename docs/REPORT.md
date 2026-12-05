# 完工报告：输送带急停录像保全服务（共用原片版）

日期：2026-12-05
范围：FastAPI 服务 + 本地卷循环录制 + 急停保全（±2 段）+ 共用原片/零额外写盘 + 双字节统计 + Docker Compose + API 样例与实测。

---

## 1. 本次改动

### 1.1 目标

原实现里，开单会把窗口内已录片段从 `ring/` **复制**一份到 `preserve/`，补片（上传钩子）
同样复制；同一段往往被写两遍。本次改为：

1. 开单、补片都直接**共用循环区的原片**，不再复制、省掉这次写盘。
2. 轮转或同号重传后，原单仍能下载**当时保全的字节**。
3. 重叠单按不同片号合计名额，待录片照算（原规则不变）。
4. 旧卷（升级前已有独立副本）可直接使用。
5. `/api/stats` 保留 `preserved_bytes_written`（额外写入字节），另报
   `preserved_bytes_extra`（保全当前多占的录像字节）。
6. 开单或补片失败时既有单照常查询、已保全原片仍可取回；两项字节统计只计已提交数据。

### 1.2 实现方式

`preserved_segments` 从“一份独立副本”改为“一个保全字节源”，新增两列：

| 列 | 含义 |
| --- | --- |
| `shared` | 1 = 字节仍在录制区 `ring/seg-<seq>.bin`（共用，占 0 额外字节）；0 = 独占文件在 `preserve/` |
| `bytes_written` | 该保全片实际额外写入的字节（共享登记 0；升级前旧副本为片长） |

- **开单共用**：`create_order` 对窗口内已可取的片调用 `_register_shared_locked`，把
  `ring/` 文件登记为保全源（`shared=1`），**零写盘**；未来片保持 `pending`，照常占名额。
- **补片共用**：`commit_upload` 发现该片号被受理单覆盖时同样只登记共享，响应里
  `shared_to_preserve=[seq]`，`copied_to_preserve` 为空。上传本身仍只写一次 `ring/`。
- **轮转/同号重传保全**：
  - 轮转前在独立事务里 `_detach_shared_locked` 用 `os.replace` 把共享文件**改名**进
    `preserve/`（改名不重写），`shared=0`；随后才删除/覆盖 ring 文件。
  - 同号重传时先对旧 ring 文件做同样的改名，再 `os.replace` 新上传进 `ring/`；原单的
    `preserved_segments.path` 早已指向 `preserve/`，字节不变。
  - 旧单的 ZIP/原字节接口都按 `preserved_segments.path` 取文件，不再假设
    `preserve/seg-<seq>.bin`。
- **失败不影响既有数据**：改名在独立事务中先提交；开单的缺片/配额检查在任何插入之前，
  上传空体 400 在 `commit_upload` 之前返回。失败不会产生保全记录或改变字节统计。
- **旧卷迁移**：`_init_schema` 后执行 `_migrate_schema`，补 `shared`/`bytes_written` 两列；
  旧行默认 `shared=0`、并把 `bytes_written` 回填为 `size`（旧副本确实是真实写入）。
- **统计口径**：
  - `preserved_bytes_written = SUM(bytes_written)`：只统计保全产生的额外写入字节；
    共享登记与轮转改名均为 0，升级前旧副本按片长计。
  - `preserved_bytes_extra = SUM(shared=0 的 size)`：保全**当前独占**的录像字节；共享片
    计 0，旧卷独立副本与已改名文件按片长计。
  - 另返回 `preserved_exclusive_count`（独占片数）便于核对。
- 订单详情每个片段新增 `shared_with_ring`，可见当前是否仍共用录制区文件。

### 1.3 需求对照（更新后）

| 需求 | 实现 |
| --- | --- |
| 开单/补片共用循环区原片、省一次写盘 | 共享登记（`shared=1`），不复制；上传响应含 `shared_to_preserve` |
| 轮转或同号重传后原单可取回当时字节 | 轮转/重传前 `os.replace` 改名进 `preserve/`，ZIP 按登记路径读取 |
| 重叠单按不同片号合计名额，待录照算 | `DISTINCT seq FROM order_segments`，建单即写入 5 条预留 |
| 旧卷可直接使用 | `_migrate_schema` 补列并回填；旧独立副本继续可下载 |
| 保留额外写入字节、另报保全多占字节 | `preserved_bytes_written` + `preserved_bytes_extra` |
| 失败时既有单可查、原片可取、统计只计已提交 | 校验前置 + 改名独立提交 + 统计来自已提交记录 |
| Docker Compose + API 演示 | `docker compose up -d --build`；`scripts/api_examples.sh` 覆盖开单/补片/轮转/同号重传 |

### 1.4 涉及文件

- `app/storage.py`：共享登记、改名保全、迁移、按登记路径取字节、双字节统计、订单详情
  `shared_with_ring`。
- `scripts/smoke_test.py`：断言改为共享/零写入口径，新增失败路径、轮转改名、同号重传、
  字节一致性与统计一致性检查（129 → 161 项）。
- `scripts/api_examples.sh`：输出改用 `shared_to_preserve`，新增同号重传与重传后下载校验。
- `README.md`：存储布局、统计口径、需求对照与样例说明。
- `docs/REPORT.md`：本报告。

---

## 2. 实测结果

### 2.1 测试环境

- Debian 12（bookworm），Linux 7.0，Python 3.11.2；测试用临时 venv 安装
  `fastapi 0.165.2`、`uvicorn 0.55.0`。
- **本沙箱没有 Docker 运行时**（`docker` 不在 PATH、无 `/var/run/docker.sock`，非 root），
  因此 `docker compose up` 未能实际执行；Compose/Dockerfile 做结构核对，功能用本地
  Uvicorn 以 compose 相同配置（N=6、配额=8）实测，见 3.1。

### 2.2 自包含端到端冒烟

```bash
/tmp/vpvenv/bin/python scripts/smoke_test.py
```

结果：

```
SMOKE RESULT: 161/161 checks passed, 0 failed
```

覆盖的关键点（全部 PASS）：

- 1..12 上传、轮转保持 6 段；缺旧片整单 409 后 `orders_total/used/bytes` 仍为 0。
- O1（anchor=12）：10/11/12 立即 `preserved` 且 `shared_with_ring=true`，
  `preserved_bytes_written=0`、`preserved_bytes_extra=0`；13/14 pending 占名额。
- 同号重提返回原单；未齐下载 409。
- **补片共享**：上传 13/14 响应 `shared_to_preserve=[13]/[14]`、
  `copied_to_preserve=[]`，O1 complete，两个字节统计仍为 0。
- **失败路径**：向 13 上传空体 → 400；O1 仍可查询（pending `[13,14]`）、
  `seq 10 raw` 字节可取回、`used=5` 且两项字节统计未变。
- **重叠 O2**（anchor=15）：13/14 复用，15 共享登记；并集 8 个片号。
- 上传 18 轮转淘汰 12，触发改名：`preserved_exclusive_count=2`、
  `preserved_bytes_extra=2×64KiB`、`preserved_bytes_written=0`。
- 名额不足后继续上传 19/20 照常；满额完全重叠 O4 接受且零新增字节。
- **轮转后下载**：O1 五段 10..14 已全部离开 ring，ZIP 200、`testzip=None`，
  五段与上传原片逐字节一致；`seq 10 raw` 一致，`seq 9 raw` 404。
- **同号重传**：对仍被 O2 保全的 16 重传等长不同字节 → 201；`raw 16` 仍返回
  **最初保全字节**；`preserved_bytes_written` 仍为 0（改名不计写入，
  `preserved_bytes_extra` 增加该片一次）；O2 ZIP 五段仍与最初上传一致。
- multipart 上传、400/404 分支、最终磁盘布局（ring 6 个、preserve 7 个独占文件、
  无临时残留）均通过。

### 2.3 旧卷迁移实测

用旧 schema 手工构造一卷：ring 8..13、`preserve/` 独立副本 8..12、一张 complete 单
（anchor=10），无新列。用新代码启动：

- `stats`：`preserved_bytes_written=327680=5×64KiB`、`preserved_bytes_extra=327680`，
  旧单 `complete/ready`，`raw 8` 指向 `preserve/seg-8.bin`。
- 新建 anchor=13 单（窗口 11..15）：11/12 复用旧独立副本（`shared_with_ring=false`），
  13 登记共享（`shared=true`），14/15 pending；名额 8/8。
- 继续上传 14..19：8/9 在轮转时改名（`evicted=[8]`/`[9]`），旧单 O ZIP 五段仍与
  最初字节逐字节一致；最终 ring 14..19、独占 8..13 共 6 个文件。

说明旧卷无需迁移脚本人工干预，历史副本参与两个统计且不影响新逻辑。

### 2.4 curl 样例实跑（Compose 同配置）

对全新数据目录起 Uvicorn（N=6、配额=8），执行
`BASE_URL=http://127.0.0.1:18082 bash scripts/api_examples.sh`，`EXIT=0`。关键输出：

| 步骤 | 结果 |
| --- | --- |
| 初始/拒绝后统计 | `used=0, written=0, extra=0`；缺片 409 后仍为 0 |
| O1 anchor=12 | 201，10/11/12 preserved（共享），13/14 pending；两项字节 0 |
| 补片 13/14 | 201，`shared_to_preserve=[13]/[14]`，O1 complete |
| 重叠 O2 anchor=15 | 201，13/14 复用、15 共享；`used=8` |
| 录完 16/17 | `preserved_bytes_written=0`、`preserved_bytes_extra=131072`（2 片已轮转改名） |
| O3 anchor=18 | 409 quota_exceeded（8/8，新增 3 → 11/8） |
| 轮转后（19/20） | `used=8, written=0, extra=327680`（5 片独占） |
| O1 ZIP | 200，329722 字节，五段与上传原片逐字节一致 |
| `seq 10 raw` | 200，65536 字节，`cmp` 一致 |
| 同号重传 16 | 201 新 SHA；重传后 `extra=393216`、`written` 仍 0 |
| 重传后 O2 ZIP | 200，五段仍与**最初**上传字节一致 |

### 2.5 静态核对

- `python -m py_compile app/*.py scripts/*.py` 通过；`bash -n scripts/api_examples.sh` 通过。
- 无残留 `_copy_ring_to_preserve_locked` 调用；`copied_to_preserve` 仅作为兼容字段返回空列表。
- 冒烟结束后断言 `tmp/` 与 `*.copy-*.tmp` 无残留。

---

## 3. 未完成项与限制

1. **Docker Compose 未在本沙箱实际启动**：无容器运行时且非 root。已用与 compose 相同的
   环境变量在本地 Uvicorn 实测；请在具备 Docker 的机器上执行
   `docker compose up -d --build` 后按 README 走查（外部模式冒烟默认 6/8）。
2. **改名依赖同一文件系统**：`ring/` 与 `preserve/` 都在 `DATA_DIR` 下，`os.replace`
   原子且在典型卷内为改名；若未来把两目录挂到不同文件系统，需改为复制+校验。
3. **极端崩溃窗口**：文件改名与数据库更新跨两个事务；进程在两次提交之间被杀时可能出现
   孤儿文件或登记路径暂缺，缺片检查会保守拒绝整单。当前按“已提交数据才计数”的语义
   优先，未实现启动时自动对账修复。
4. **同号重传不改变 `latest_seq`**（仍取历史最大值）；这是原有契约，未在本次调整。
5. **无鉴权/多通道/生命周期管理**、**不强制等长/分片上传**等原有边界保持不变，详见
   README 与各接口文档。
6. 未创建 git 提交（用户未要求），改动均在当前工作区。

---

## 4. 结论

本次把保全从“复制副本”改为“共用原片 + 轮转/重传时改名独占”：开单与补片不再产生额外
写盘，重叠与待录名额规则不变，轮转和同号重传后旧单仍取回当时字节，旧卷可直接启动。
`/api/stats` 同时给出额外写入字节与保全当前多占字节，失败路径不污染既有数据与统计。
自包含冒烟 **161/161**、curl 全流程（含开单、补片、轮转、同号重传）零错误，旧卷迁移
实测通过；唯一未做的是本环境无法执行的 Docker 构建/启动。
