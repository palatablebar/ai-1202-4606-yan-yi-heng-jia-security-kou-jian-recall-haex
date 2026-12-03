> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 演艺桁架安全扣件召回（`scaffoldkit`）

面向**舞台工程器材主管**的纯 Python 3.11 标准库后端服务，围绕**巡演舞台桁架搭设配货单**提供在线检索、目录暂存发布与回滚、禁售与窗口校验、双时点遥测兼容及回执审计能力，最终输出**过滤超期未探伤禁租件后的成套扣件调拨清单**。

## 核心特性

- **零第三方依赖**：全程仅使用 Python 3.11 标准库（`sqlite3`、`http.server.ThreadingHTTPServer`、`dataclasses`、`argparse`、`unittest`），无需联网装包。
- **持久化状态与版本传播**：内置 SQLite WAL 账本与原子 JSON 回执导出，维护 `lexicon`、`catalog`、`restriction`、`telemetry` 四维世代号。
- **双形态交互**：提供结构化 CLI 子命令与 JSON HTTP API，内置 `sample_data/baseline_seed.json` 与 `sample_data/dirty_scenario.json`。

## 模块结构

- **M1 `rigging_parser`（桁架扣件术语规整）**：统一英公制扣件别名与桁架断面简写并追踪字符区间。
- **M2 `truss_registry`（器材台账增量发布）**：处理巡演器材入退库增量暂存、并发锁签发与回滚。
- **M3 `load_interlock`（探伤超期与荷载禁租）**：硬性过滤未过无损探伤或超出安全荷载的扣件批次。
- **M4 `kit_candidates`（规格与成套共现召回）**：融合规格倒排与成套搭配图谱得分并纠偏曝光位置偏置。
- **M5 `fatigue_metrics`（疲劳周次双时点监测）**：按检测与同步双时点读取受力疲劳度并提供标称兜底。
- **M6 `bundle_ranker`（成套配货安全排序）**：兼顾荷载安全系数、成套完整度与融合秩次输出清单，并对陈旧读数衰减与标称兜底可信度折减。
- **M7 `handover_log`（出库交接与失效审计）**：签发绑定探伤世代的交接回执，禁租更新后拒收旧单。
- **M8 `dispatch_allocation`（询单下限调拨清单）**：从既有召回入口按询单承载下限（`min_load_kn`，kN）执行安全门控（实测低于下限即剔除召回池），识别无查询时点前有效回传的**失联件**并在实测备件凑不齐时按两阶段配额补位；实测合格件先满配、失联件仅以 `substitute` 角色补缺，且排序可信度对陈旧读数与兜底标称值折减，防止高标称失联件挤掉实测件；标准化 z 分只以当前可见在用件为参照总体，已禁租件补报极端荷载也不能拉偏在用件得分。清单逐行输出 `basis`/`reasons`/`evidence` 依据。

## 快速开始

```bash
# 1. 初始化数据并检查状态
PYTHONPATH=src python3 -m scaffoldkit init-db
PYTHONPATH=src python3 -m scaffoldkit status

# 2. 执行常规查询与脏数据退化演示
PYTHONPATH=src python3 -m scaffoldkit recall-kits --query "重型快拆扣 主架" --at "2026-12-02T10:00:00Z"
PYTHONPATH=src python3 -m scaffoldkit demo-dirty

# 2b. 按询单承载下限出调拨清单（下限 8kN、需求 2 件；文本里也可直接写“承载下限8kN 需2套”）
PYTHONPATH=src python3 -m scaffoldkit dispatch-list \
  --query "重型快拆扣 主架" --at "2026-12-02T10:00:00Z" \
  --min-load-kn 8 --required-count 2
# 等价入口：recall-kits 追加同名参数；HTTP：POST /api/v1/kits 或 /api/v1/dispatch-list
#   {"query":"重型快拆扣 主架","at":"2026-12-02T10:00:00Z","min_load_kn":8,"required_count":2}
# 输出中的 dispatch_list 含 items（实测主配/失联补位角色、可信度折减、逐项依据）、
# excluded（门控剔除原因）、allocation（凑齐/缺口计数）与 basis_notes（时点、PIT、标准化池口径）。

# 3. 启动 HTTP 服务（默认端口 18245）
PYTHONPATH=src python3 -m scaffoldkit serve --host 0.0.0.0 --port 18245
```

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
pytest -q
```

## Docker Compose 部署

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18245/healthz
```

更多契约与运维细节请参阅 `docs/SPEC.md`、`docs/DEPTH.md` 与 `docs/RUNBOOK.md`。
