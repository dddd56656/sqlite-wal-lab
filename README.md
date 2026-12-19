# sqlite-wal-lab

**单机 SQLite WAL 并发陷阱复现与修复实验室** —— 6 个经典事务/并发 Bug 的 `BROKEN` vs `FIXED` 同场实测 + 真实 `PRAGMA` 矩阵基准测试 + 零 CDN 交互式 HTML 实验台。

- **零第三方依赖**：纯 Python 3.10+ 标准库（`sqlite3`、`threading`、`queue`、`argparse`、`json`、`html`、`unittest`）
- **确定性复现**：在 `BROKEN` 路径使用受控 `threading.Barrier` 精准制造竞态窗口，不靠碰运气
- **真实 SQLite 文件**：全部实验与基准均运行在独立临时磁盘数据库上，每线程独立连接、`isolation_level=None` 显式事务边界
- **零 CDN 报告**：一键输出 Markdown 报告、JSON 数据包与带 3 张内联 SVG 图表和可折叠 Diff 视图的离线 HTML 看板（严格 HTML 转义，无任何外部 URL）
- **License**：MIT © 2026 苏炜炜

---

## 目录结构

```text
sqlite-wal-lab/
├── wallab/
│   ├── __init__.py
│   ├── __main__.py      # 支持 python -m wallab
│   ├── db.py            # 显式事务连接、PRAGMA 初始化与 SQLITE_BUSY 退避重试
│   ├── scenarios.py     # 6 个 BROKEN vs FIXED 多线程实验 + SCD2 不变量审计器
│   ├── benchmark.py     # DELETE / TRUNCATE / WAL(FULL) / WAL(NORMAL) + busy_timeout 矩阵基准
│   ├── reporter.py      # Markdown / JSON / 零 CDN 交互式 HTML 看板生成器
│   └── cli.py           # demo / run / bench / report CLI
├── tests/
│   └── test_wallab.py   # unittest（兼容 pytest）测试套件
├── .github/workflows/ci.yml
├── pyproject.toml
├── LICENSE
└── README.md
```

---

## 快速开始

```bash
# 运行全部 6 个 BROKEN vs FIXED 实验 + PRAGMA 矩阵基准，并生成报告
python -m wallab demo --out-dir wallab-reports

# 单独运行某个并发实验（支持 broken / fixed / both 与 --json）
python -m wallab run flash_oversell
python -m wallab run scd2_overlap --mode both --json

# 单独运行 PRAGMA 矩阵基准（可自定义读线程数与操作数）
python -m wallab bench --readers 4 --writer-ops 60 --reader-ops 200

# 从已有 JSON 数据包重新生成 Markdown 与 HTML 实验台
python -m wallab report --input wallab-reports/results.json --out-dir wallab-reports

# 运行测试套件（无需安装 pytest）
python -m unittest discover -s tests -v
```

可选安装为命令行工具 `wallab`：

```bash
pip install --no-build-isolation --no-deps -e .
wallab demo --out-dir wallab-reports
```

---

## 实测结果一：六大并发陷阱 `BROKEN` vs `FIXED`

> 测量环境：`2026-12-19 04:03:54 UTC` · `Windows-10-10.0.19045-SP0 (AMD64)` · `Python 3.11.5` · `SQLite 3.42.0` · `WAL + synchronous=FULL + busy_timeout=5000ms`

总计：**`BROKEN` 累计 67 个缺陷 → `FIXED` 0 个缺陷（6/6 PASS）**

| 场景 | 并发度 | `BROKEN` 缺陷 | `BROKEN` 实测 | `FIXED` 缺陷 | `FIXED` 实测 | 修复机制 |
| :--- | :---: | :---: | :--- | :---: | :--- | :--- |
| `lost_update`（丢失更新） | 12 | **11** | `balance=1100, version=2` | **0** | `balance=2200, version=13`（18 次 CAS 重试） | 乐观锁 `WHERE id=? AND version=?` 重试 |
| `flash_oversell`（秒杀超卖） | 20 | **15** | `orders=20, stock=-15, rejected=0` | **0** | `orders=5, stock=0, rejected=15` | `BEGIN IMMEDIATE` + 条件 `UPDATE ... WHERE stock>=?` + `CHECK (stock >= 0)` |
| `outbox_double_claim`（Outbox 重复消费） | 8 | **7** | `deliveries=17, unique=10, duplicates=7` | **0** | `deliveries=10, unique=10, duplicates=0` | `BEGIN IMMEDIATE` 租约抢占（含过期回收）+ `worker_id` 完成栅栏 |
| `audit_rollback_loss`（审计日志随回滚蒸发） | 10 | **6** | `transfers=4, audit=4 (4 ok / 0 rb)` | **0** | `transfers=4, audit=10 (4 ok / 6 rb)` | 业务事务先 `COMMIT/ROLLBACK` 释放写锁，再由独立单写线程持久化审计 |
| `refresh_replay_race`（JWT Refresh 重放竞态） | 10 | **10** | `issued=10, active=10, family_revoked=False` | **0** | `issued=1, active=0, family_revoked=True` | `BEGIN IMMEDIATE` 单赢家原子轮换 + 检测到重放时整族吊销 |
| `scd2_overlap`（SCD2 区间重叠） | 10 | **18** | `rows=11, current=10, overlaps=9, gaps=0` | **0** | `rows=11, current=1, overlaps=0, gaps=0` | `BEGIN IMMEDIATE` 串行关闭/插入 + 单调 `valid_from` + partial UNIQUE 索引 + 审计器 |

### 几个容易忽略的 SQLite 细节

1. **审计写入不要和未结束的业务事务抢写锁**：在 SQLite 单写锁模型里，若在 `biz_conn` 尚未 `COMMIT/ROLLBACK` 前就同步调用独立审计连接写同一个库文件，会直接阻塞甚至死锁。`audit_rollback_loss` 的修复版严格在业务事务结束释放锁之后再交由独立写线程落盘。
2. **用 `isolation_level=None` 显式管理事务**：绕开 Python `sqlite3` 隐式事务在不同版本间的差异，明确使用 `BEGIN IMMEDIATE` 提前获取保留写锁，避免读事务升级写锁时触发不可重试的 `SQLITE_BUSY` 死锁。
3. **`TRUNCATE` 不是持久化 PRAGMA**：`WAL` 模式会写入数据库文件头并在后续连接自动生效，而 `TRUNCATE`、`DELETE`、`PERSIST` 仅对当前连接有效；重新打开连接会退回 `DELETE`。`wallab` 在基准测试的每个工作线程连接建立时都会显式校验并应用目标 `journal_mode`。

---

## 实测结果二：PRAGMA 矩阵基准测试

> 负载：**4 读线程 + 1 写线程**，`writer_ops=60`，`reader_ops=200`/读线程（总目标 860 ops），`seed_rows=200`，`seed=42`。  
> 同上环境：`Windows-10-10.0.19045-SP0 (AMD64)` · `Python 3.11.5` · `SQLite 3.42.0`。

| Profile | 实际 Journal | Sync | `busy_timeout` | 总吞吐 `ops/s` | 写 `ops/s` | 读 `ops/s` | `writer p99` | `reader p99` | `p50 / p95 / p99 (ms)` | `SQLITE_BUSY` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `DELETE \| FULL \| bt=0ms` | DELETE | FULL | 0 ms | 1401.4 | 125.8 | 1321.6 | 7.89 ms | 14.24 ms | 0.65 / 7.21 / 12.64 | **57** (w:7/r:50) |
| `DELETE \| FULL \| bt=5000ms` | DELETE | FULL | 5000 ms | 1229.9 | 114.7 | 1153.7 | 22.43 ms | **110.79 ms** | 0.46 / 7.24 / 108.92 | 0 |
| `TRUNCATE \| FULL \| bt=5000ms` | TRUNCATE | FULL | 5000 ms | 1579.1 | 166.2 | 1484.3 | 21.24 ms | 63.68 ms | 0.48 / 4.43 / 62.96 | 0 |
| `WAL \| FULL \| bt=5000ms` | WAL | FULL | 5000 ms | 2035.7 | 478.5 | 1992.4 | 3.40 ms | **3.37 ms** | 2.00 / 2.89 / 3.39 | 0 |
| `WAL \| NORMAL \| bt=0ms` | WAL | NORMAL | 0 ms | **2067.4** | **826.9** | **2045.8** | **2.64 ms** | 3.97 ms | 1.81 / 3.21 / 3.96 | 0 |
| `WAL \| NORMAL \| bt=5000ms` | WAL | NORMAL | 5000 ms | 1979.6 | 783.6 | 1941.0 | 2.66 ms | 3.84 ms | 1.92 / 3.36 / 3.84 | 0 |

观察摘要：
- 同样开启 `busy_timeout=5000ms`，`DELETE | FULL` 的 **`reader p99` 高达 110.79 ms**，而 `WAL | FULL` 仅 **3.37 ms**（约 **33×** 降低），因为 WAL 下读写不再相互阻塞。
- `DELETE | FULL | bt=0ms` 在并发读写碰撞时直接抛出 **57 次 `SQLITE_BUSY`**（其中 7 次写失败、50 次读失败）；生产配置应始终设置合理的 `busy_timeout` 并辅以有限退避重试。
- `WAL | NORMAL` 相比 `WAL | FULL` 写吞吐从 `478.5 ops/s` 提升至 `783.6–826.9 ops/s`（免去每次提交的 WAL fsync）。

---

## 诚实的硬件与文件系统声明

- 上述所有数字均测自**单台开发机临时目录（Windows 10 / NTFS）**，包含操作系统页缓存、杀毒软件钩子与桌面 SSD 的抖动；它们反映的是模式之间的**相对行为特征**，绝非跨平台承诺或生产 SLA。
- 在 Linux `ext4` / `xfs`、macOS `APFS`、容器 OverlayFS、NVMe 或机械盘上，`fsync` 延迟与 `SQLITE_BUSY` 分布会有显著差异。**WAL 依赖本地共享内存（`-shm`），严禁把 WAL 数据库放到 NFS / SMB 等网络文件系统上。**
- **`synchronous=NORMAL` 与 `FULL` 的取舍**：在 WAL 模式下，`NORMAL` 面对进程崩溃通常不会损坏数据库或丢失已提交数据，但遇到**操作系统崩溃或断电**时可能回滚最近尚未 checkpoint 的事务；账务、库存、审计等强持久场景建议保留 `FULL`。

---

## 何时从 SQLite WAL 毕业到 PostgreSQL / MySQL PXC？

```mermaid
flowchart TD
    A["业务需要关系型存储"] --> B{"是否需要多节点同时写入\n或跨可用区高可用?"}
    B -- "是" --> G1["MySQL PXC / Galera\n或分布式/多活方案"]
    B -- "否" --> C{"是否多个应用容器/主机\n需要共享同一数据库?"}
    C -- "是" --> G2["PostgreSQL（首选单库扩展）\n或独立 MySQL"]
    C -- "否" --> D{"单机持续写 QPS\n或 WAL checkpoint 尾延迟\n是否逼近瓶颈?"}
    D -- "是 (高频并发写/长事务)" --> G2
    D -- "否" --> E{"是否需要细粒度行锁/\n复杂 RBAC/逻辑复制/在线 DDL?"}
    E -- "是" --> G2
    E -- "否" --> F["继续使用单机 SQLite WAL\n+ BEGIN IMMEDIATE + busy_timeout\n+ 定期 checkpoint & 备份"]
```

简而言之：**单机、本地磁盘、读多写少（或可串行化中小规模写）**时，正确配置的 SQLite WAL 极具性价比；一旦出现**跨主机共享、多写节点、持续高并发写锁争用、或严格 HA/RPO=0 诉求**，就应果断迁移到 PostgreSQL 或 MySQL PXC。

---

## 协议

MIT © 2026 苏炜炜，详见 [LICENSE](LICENSE)。
