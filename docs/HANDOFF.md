# 输送带急停录像保全——共用原片改造交接

日期：2026-12-05

## 改了什么

- `app/storage.py`：保全不再复制。新增 `preserved_segments.shared` / `bytes_written`
  两列与 `_register_shared_locked`（把 `ring/` 原片直接登记为保全源，零写盘）、
  `_detach_shared_locked`（轮转/同号重传前用 `os.replace` 把文件改名进 `preserve/`）。
  开单、补片都走共享登记；订单 ZIP 与原字节接口按登记路径取字节；`raw_bytes_path` 同步。
  `/api/stats` 新增 `preserved_bytes_extra`（保全当前独占字节）与
  `preserved_exclusive_count`，`preserved_bytes_written` 保留为“额外写入字节”。
  启动时 `_migrate_schema` 为旧卷补列并把旧独立副本回填为 `shared=0, bytes_written=size`。
- `scripts/smoke_test.py`：断言改为共享/零写入口径，新增失败上传路径、轮转改名、
  同号重传后原单字节校验、最终磁盘布局检查（161 项）。
- `scripts/api_examples.sh`：改用 `shared_to_preserve` 输出，新增第 16/17 步演示
  同号重传及重传后下载 O2 校验。
- `README.md` / `docs/REPORT.md`：同步存储布局、统计口径、需求对照与实测记录。
- `app/main.py`：仅文档字符串措辞（preserved source）。

## 实测结果

| 项目 | 结果 |
| --- | --- |
| `python -m py_compile app/*.py scripts/*.py` | 通过 |
| `bash -n scripts/api_examples.sh` | 通过 |
| `scripts/smoke_test.py`（自包含，N=6，配额=8） | **161/161 passed, 0 failed** |
| 旧卷迁移（旧 schema 直接启动） | 旧单 complete/可下载，字节统计按旧副本计入 |
| `scripts/api_examples.sh` 对本地实跑 | `EXIT=0`；开单/补片/轮转/同号重传前后统计与字节校验均符合预期 |

关键实测数值（64 KiB/段）：

- 开单 O1（10..14）：10/11/12 共享，`used=5`、`written=0`、`extra=0`。
- 补片 13/14：`shared_to_preserve=[13]/[14]`、`copied_to_preserve=[]`，统计仍 0。
- 轮转淘汰 2 个已保全片：`extra=2×64KiB`，`written` 仍 0。
- 同号重传 16：直接取回重传前字节；重传后 O2 ZIP 五段仍与最初上传逐字节一致。
- 失败上传（空体 400）：既有单可查、已保全片可取、`used` 与两项字节统计不变。

## 未完成项

1. 本沙箱无 Docker 运行时，`docker compose up -d --build` 未实际执行；已用同配置本地
   Uvicorn 实测，Compose/Dockerfile 仅做结构核对（见 `docs/REPORT.md` 2.1/3.1）。
2. 改名要求 `ring/` 与 `preserve/` 在同一文件系统（当前均在 `DATA_DIR`）；跨文件系统
   需改为复制+校验。
3. 改名与数据库更新跨两个事务；进程在两次提交间被杀可能留下孤儿文件或路径暂缺，
   缺片检查会保守拒绝整单，未实现启动自动对账。
4. 未创建 git 提交（用户未要求）。
