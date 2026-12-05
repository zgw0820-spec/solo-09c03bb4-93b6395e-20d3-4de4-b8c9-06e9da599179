# 输送带急停录像保全服务（FastAPI + Docker Compose）

输送带急停后，值班员需要留住事发前后的录像。本服务接收**单路、连续编号、等长**的
录像片段：录制区在本地卷上**循环保留最近 N 段**；值班员按**最新已录片号**申请保全
「当段 + 前后各两段」共 5 段。保全按**去重片数限额**，重叠申请共用片段，尚未录制的
片段也立即占用名额；缺旧片或名额不足时**整单退回**，录制与已受理单不受影响。受理单的
片段**与录制区共用同一份原片**（开单与补片都不再另写一份），记录轮转或同号重传时把
共用文件原子改名移入保全库，受理单始终能取回**当时保全的原始字节**；五段全部保全后
才开放 ZIP 下载。

## 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 接收单路连续编号、等长片段 | `PUT /api/segments/{seq}`（请求体即原始字节），另支持 `POST /api/segments`（multipart）；逐段计算 SHA-256 |
| 本地卷循环保留最近 N 段 | `DATA_DIR/ring/seg-<seq>.bin` + SQLite 注册表；每收到新段按 `latest - N` 清理旧段文件与记录 |
| 按最新已录片号保全当段及前后各两段 | `GET /api/segments/latest` 取号；`POST /api/orders {"anchor_seq": k}` 预留 `[k-2, k+2]` |
| 同号重提返回原单 | `orders.anchor_seq` 唯一约束；重复提交返回同一订单，HTTP 200 且 `"replayed": true`（首次为 201） |
| 保全按片数限额 | `PRESERVE_QUOTA_SEGMENTS`，按所有已受理单窗口的**去重并集**计数 |
| 重叠申请共用片段 | 名额按 `DISTINCT seq` 计；保全以**共享引用**指向录制区原片，重叠单不会重复写、重复计费 |
| 待录片段也占名额 | 建单时即写入 5 条 `order_segments`，未来片号立即进入名额并集 |
| 缺旧片或名额不足整单退回 | 校验/配额检查在任何写入之前；失败返回 409（`missing_segments` / `quota_exceeded`），事务回滚，不留订单 |
| 录制和已受理单照常 | 上传链路与下单链路解耦；拒绝不影响后续上传与既有订单（冒烟测试覆盖拒绝后继续上传 19/20） |
| 开单/补片共用录制区原片、零额外写盘 | `_register_shared_locked` 把 `ring/seg-<seq>.bin` 直接登记为保全源（`shared=1`），不复制 |
| 轮转或同号重传后仍取回当时保全县字节 | 轮转/同号重传前 `_detach_shared_locked` 用 `os.replace` 把文件原子移入 `preserve/`（改名不重写），旧单字节不变 |
| 旧卷可直接使用 | 启动时 `_migrate_schema` 为旧表补列；旧的独立副本记为 `shared=0`、`bytes_written=size`，继续可取回 |
| 五段都保全后才开放下载 | `GET /api/orders/{id}/download` 在任一维段为 `pending` 时返回 409 `order_not_ready`；齐备后返回 ZIP（5 个原片 + `MANIFEST.json`） |
| 查询名额占用、额外写入字节与保全独占比特 | `GET /api/stats` → `preservation.used_segments` / `quota_segments` / `preserved_bytes_written` / `preserved_bytes_extra` |
| Docker Compose 启动 + 可操作样例 | `Dockerfile`、`docker-compose.yml`、`scripts/api_examples.sh`、`scripts/smoke_test.py` |

## 存储布局

```
/data  （Compose 中绑定挂载到仓库 ./data；本地运行默认 ./data 或 DATA_DIR）
├── ring/                 # 录制区：只保留最近 N 段
│   └── seg-000000000007.bin ... seg-000000000012.bin
├── preserve/             # 保全库：`shared=0` 的独占保全文件（轮转/重传时由改名而来）
│   └── seg-000000000010.bin ...
├── tmp/                  # 上传分片、ZIP 导出临时文件（响应后删除）
└── state.db              # SQLite：segments / preserved_segments / orders / order_segments / meta
```

`ring/` 与 `preserve/` 共用字节：保全记录（`preserved_segments`）带 `shared` 标志。
`shared=1` 时 `path` 指向仍在录制区的 `ring/seg-<seq>.bin`，**不占额外空间**；轮转或同号
重传前用 `os.replace` 将其改名进 `preserve/` 并置 `shared=0`（改名不产生重写）。旧的
独立副本（升级前的卷）保持 `shared=0`，开箱即用。

统计口径：

- `preserved_bytes_written`：保全累计**额外写入**的字节。共享引用为 0；轮转/重传的改名
  也不计入；只有升级前的独立副本（`bytes_written=size`）计入。
- `preserved_bytes_extra`：保全**当前独占**的录像字节，即 `SUM(shared=0 的 size)`；共享
  片计 0，旧卷的独立副本与已改名的文件按片长计。
- 失败的上传/开单不改变这两项（只统计已提交的数据）。

## 快速开始（Docker Compose，推荐）

```bash
# 在仓库根目录
docker compose up -d --build
docker compose ps                       # 健康检查由 compose healthcheck 执行
curl -sS http://127.0.0.1:8000/api/health
# 交互式 API 文档：http://127.0.0.1:8000/docs
```

Compose 默认使用**演示配置**（见 `docker-compose.yml`）：`RING_KEEP_SEGMENTS=6`、
`PRESERVE_QUOTA_SEGMENTS=8`，数据绑定到宿主机 `./data`，端口仅绑定 `127.0.0.1:8000`。
要重置演示数据：`docker compose down -v && rm -rf ./data && docker compose up -d --build`。

生产调参示例（修改 compose 的 environment 或自建 override）：

```yaml
RING_KEEP_SEGMENTS: "120"        # 录制区保留最近 120 段
PRESERVE_QUOTA_SEGMENTS: "60"    # 保全去重片号总额度 60
WINDOW_HALF: "2"                 # 前后各 2 段（窗口 5 段）
```

> 端口若需对局域网开放，把 `"127.0.0.1:8000:8000"` 改为 `"8000:8000"`。
> 也可把绑定挂载换成 named volume（如 `video-data:/data` + `volumes: [video-data:/data]`）。

## 本地裸跑（无 Docker 时）

需要 Python 3.11+：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
./scripts/run_local.sh            # 默认 DATA_DIR=./data-local, N=6, 配额=8, 127.0.0.1:8000
```

（Debian 若提示 `ensurepip` 不可用，可先 `apt install python3-venv`，或用
`get-pip.py` 引导 pip 后再安装依赖。）

## 可操作 API 样例（curl 全流程）

一键走查脚本（自动生成等长测试片段、上传、申请、重提、拒绝分支、下载并逐字节校验；
需要 `curl`、`python3`、`jq`）：

```bash
bash scripts/api_examples.sh
# 可选：BASE_URL=http://127.0.0.1:8000 CLIP_DIR=/tmp/clips SEG_BYTES=65536 bash scripts/api_examples.sh
```

下面是等价的手工命令（假设服务在 `http://127.0.0.1:8000`，片段文件在 `/tmp/clips`，
可用 `python3 scripts/make_clips.py --out /tmp/clips --count 21 --size 65536` 生成）：

```bash
BASE=http://127.0.0.1:8000

# 1) 健康检查 / 初始统计
curl -sS $BASE/api/health
curl -sS $BASE/api/stats | jq .

# 2) 按连续编号上传片段（请求体就是原始字节；等长由采集端保证）
curl -sS -X PUT $BASE/api/segments/1 \
  -H 'Content-Type: application/octet-stream' \
  --data-binary @/tmp/clips/clip-0000000001.bin

# 也支持 multipart：
curl -sS -X POST $BASE/api/segments \
  -F 'seq=1' -F 'file=@/tmp/clips/clip-0000000001.bin;type=application/octet-stream'

# 3) 查询最新已录片号（急停后值班员以此号申请）
curl -sS $BASE/api/segments/latest
# {"latest_seq": 12, "next_seq": 13, "ring_keep_segments": 6}

# 4) 申请保全 anchor=12 -> 窗口 [10,11,12,13,14]
curl -sS -X POST $BASE/api/orders \
  -H 'Content-Type: application/json' -d '{"anchor_seq": 12}' | jq .

# 5) 同号重提：返回原单（200, replayed=true，id 不变）
curl -sS -i -X POST $BASE/api/orders \
  -H 'Content-Type: application/json' -d '{"anchor_seq": 12}' | jq '{id, replayed}'

# 6) 五段未齐时下载 -> 409 order_not_ready
curl -sS -i $BASE/api/orders/ORD-xxxx/download

# 7) 继续录入 13、14；上传钩子把待录片段登记为保全（共用同一份原片），订单变为 complete

# 8) 五段齐备后下载 ZIP（5 个原片 + MANIFEST.json，STORED 不压缩）
curl -sS -L -OJ $BASE/api/orders/ORD-xxxx/download
unzip -l ORD-xxxx-anchor-12-segments.zip
unzip -t ORD-xxxx-anchor-12-segments.zip

# 9) 单段原字节（保全源优先；轮转/重传后仍可取）
curl -sS $BASE/api/segments/10/raw -o seg-10.bin
sha256sum seg-10.bin   # 与上传时响应的 sha256 一致

# 10) 查询名额占用、额外写入字节与保全独占比特
curl -sS $BASE/api/stats | jq '.preservation'
```

一键脚本还演示了**同号重传**：对已被 O2 保全、仍在录制区的 16 号重传不同字节，
然后下载 O2 证明五段仍是重传前保全的原片（轮转与重传均发生在下载之前）。

### 业务拒绝响应（均为整单退回，不产生订单）

```json
// 409 missing_segments：窗口内“应已录制”的片段在 ring 与 preserve 都找不到
{ "detail": { "code": "missing_segments", "anchor_seq": 5,
  "window": [3,4,5,6,7], "missing_seqs": [3,4,5,6], "latest_seq": 12 } }

// 409 quota_exceeded：并集超出名额
{ "detail": { "code": "quota_exceeded", "quota_segments": 8, "used_segments": 8,
  "window": [16,17,18,19,20], "new_unique_seqs": [18,19,20], "would_use_segments": 11 } }

// 409 order_not_ready：五段未保全完，下载未开放
{ "detail": { "code": "order_not_ready", "order_id": "ORD-...", "pending_seqs": [13,14] } }
```

`POST /api/orders` 的请求体也可省略 `anchor_seq`，此时服务器用当前最新已录片号。
`anchor_seq < 3`（无法覆盖前两段）返回 400 `invalid_anchor`。

## 测试

```bash
# 自包含端到端测试：自动用临时 DATA_DIR 拉起 uvicorn（N=6, 配额=8），
# 跑 161 项断言（含全部拒绝分支、共享/重叠、轮转与同号重传后的字节校验、失败路径）
python3 scripts/smoke_test.py

# 对已运行的 Compose/本地服务跑同一套场景（配置需为 N=6、配额=8，与 compose 一致）
python3 scripts/smoke_test.py --base-url http://127.0.0.1:8000

# 生成等长测试片段
python3 scripts/make_clips.py --out /tmp/clips --count 21 --size 65536
```

测试场景与实测结果见 [`docs/REPORT.md`](docs/REPORT.md)。

## 配置项（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | 容器内 `/data`；本地 `./data` | 数据根目录（ring/preserve/tmp/state.db） |
| `RING_KEEP_SEGMENTS` | `12`（Compose 设 `6`） | 录制区循环保留的最新片数 N |
| `PRESERVE_QUOTA_SEGMENTS` | `30`（Compose 设 `8`） | 保全名额，按去重片号并集计数 |
| `WINDOW_HALF` | `2` | 锚点前后各保留几段（窗口 = 2×half+1） |
| `APP_HOST` / `APP_PORT` | `0.0.0.0` / `8000` | 仅 `run_local.sh`/手动 uvicorn 使用 |

## 目录结构

```
app/
  config.py      # 环境变量与路径
  storage.py     # SQLite + 文件存储、轮转/改名、共享保全登记、名额核算、ZIP 导出
  schemas.py     # 请求模型
  main.py        # FastAPI 路由
scripts/
  make_clips.py  # 确定性等长测试片段生成器
  smoke_test.py  # 端到端断言套件（可自启服务器或对接外部服务）
  api_examples.sh# 可操作 curl 全流程走查
  run_local.sh   # 无 Docker 时的本地启动脚本
Dockerfile
docker-compose.yml
requirements.txt
docs/REPORT.md   # 实现说明、实测结果、未完成项
```
