# 演艺桁架安全扣件召回架构与工程深度登记

- **所属领域**：AI/ML — 搜索与推荐（多路召回与履约禁售联动）
- **服务角色**：面向舞台工程器材主管，承接巡演舞台桁架搭设配货单并输出过滤超期未探伤禁租件后的成套扣件调拨清单
- **运行依赖**：Python 3.11 纯标准库（零第三方依赖），持久化基于 SQLite WAL 与原子 JSON 导出
- **跨模块版本传播**：词典（lexicon）、目录（catalog）、限制/授权（restriction）、遥测（telemetry）四维世代号经 SQLite 台账单调推进，并在回执核验与反馈提交时严格校对

## 功能模块

| 编号 | 模块名称 | 职责摘要 | 核心文件 | 验证测试 |
| --- | --- | --- | --- | --- |
| M1 | 桁架扣件术语规整 | 统一英公制扣件别名与桁架断面简写并追踪字符区间。 | `src/scaffoldkit/rigging_parser/contracts.py`, `src/scaffoldkit/rigging_parser/truss_lexicon.py`, `src/scaffoldkit/rigging_parser/service.py` | `tests/test_rigging_parser.py` |
| M2 | 器材台账增量发布 | 处理巡演器材入退库增量暂存、并发锁签发与回滚。 | `src/scaffoldkit/truss_registry/contracts.py`, `src/scaffoldkit/truss_registry/stock_ledger.py`, `src/scaffoldkit/truss_registry/service.py` | `tests/test_truss_registry.py` |
| M3 | 探伤超期与荷载禁租 | 硬性过滤未过无损探伤或超出安全荷载的扣件批次。 | `src/scaffoldkit/load_interlock/contracts.py`, `src/scaffoldkit/load_interlock/ndt_cutoff.py`, `src/scaffoldkit/load_interlock/service.py` | `tests/test_load_interlock.py` |
| M4 | 规格与成套共现召回 | 融合规格倒排与成套搭配图谱得分并纠偏曝光位置偏置。 | `src/scaffoldkit/kit_candidates/contracts.py`, `src/scaffoldkit/kit_candidates/cooccur_recall.py`, `src/scaffoldkit/kit_candidates/service.py` | `tests/test_kit_candidates.py` |
| M5 | 疲劳周次双时点监测 | 按检测与同步双时点读取受力疲劳度并提供标称兜底。 | `src/scaffoldkit/fatigue_metrics/contracts.py`, `src/scaffoldkit/fatigue_metrics/cycle_sensor.py`, `src/scaffoldkit/fatigue_metrics/service.py` | `tests/test_fatigue_metrics.py` |
| M6 | 成套配货安全排序 | 兼顾荷载安全系数、成套完整度与融合秩次输出清单，并按可信度折减陈旧/兜底信号。 | `src/scaffoldkit/bundle_ranker/contracts.py`, `src/scaffoldkit/bundle_ranker/rig_selector.py`, `src/scaffoldkit/bundle_ranker/service.py` | `tests/test_bundle_ranker.py` |
| M7 | 出库交接与失效审计 | 签发绑定探伤世代的交接回执，禁租更新后拒收旧单。 | `src/scaffoldkit/handover_log/contracts.py`, `src/scaffoldkit/handover_log/rig_receipt.py`, `src/scaffoldkit/handover_log/service.py` | `tests/test_handover_log.py` |
| M8 | 询单下限调拨清单 | 按询单承载下限执行安全门控，识别失联件并两阶段补位，可信度折减排序，输出逐项依据。 | `src/scaffoldkit/dispatch_allocation/contracts.py`, `src/scaffoldkit/dispatch_allocation/allocator.py`, `src/scaffoldkit/dispatch_allocation/service.py` | `tests/test_dispatch_list_requirements.py` |

## 深度陷阱登记表

| 陷阱编号 | 业务边界与故障场景 | 处理位置 | 验证测试 |
| --- | --- | --- | --- |
| TRAP-19 | 禁售与授权有效窗口严格按左闭右开 [start, end) 判定，起止边界不误放也不误杀 | `src/scaffoldkit/load_interlock/ndt_cutoff.py` | `tests/test_load_interlock.py::TestTrussKitRestriction::test_half_open_window_boundary` |
| TRAP-23 | 目录发布与回滚校验预期世代号（乐观锁），冲突返回冲突异常，回滚时世代继续单调递增 | `src/scaffoldkit/truss_registry/service.py` | `tests/test_truss_registry.py::TestTrussKitCatalog::test_optimistic_lock_and_monotonic_restore` |
| TRAP-26 | 回执与审计快照经临时文件刷盘后原子替换写入，服务重启后可完整回读状态 | `src/scaffoldkit/handover_log/rig_receipt.py` | `tests/test_handover_log.py::TestTrussKitAudit::test_atomic_receipt_export_and_reload` |
| TRAP-35 | 回执绑定词典/目录/限制/遥测四维世代摘要，任一上游变更后沿用旧回执立即拦截 | `src/scaffoldkit/handover_log/service.py` | `tests/test_handover_log.py::TestTrussKitAudit::test_stale_receipt_rejected_after_mutation` |
| TRAP-42 | 结合词条倒排与代码编码双路召回并采用倒数秩融合（RRF）生成稳定候选集 | `src/scaffoldkit/kit_candidates/cooccur_recall.py` | `tests/test_kit_candidates.py::TestTrussKitRecall::test_dual_channel_rrf_fusion` |
| TRAP-43 | 禁售/停权规则独立于目录快照持久化，目录回滚至旧世代后不会复活已禁售项 | `src/scaffoldkit/load_interlock/service.py` | `tests/test_load_interlock.py::TestTrussKitRestriction::test_restriction_survives_catalog_restore` |
| TRAP-45 | 严格匹配无命中时按预设层级记录放宽轨迹或返回明确零结果/拒答状态码 | `src/scaffoldkit/kit_candidates/cooccur_recall.py` | `tests/test_kit_candidates.py::TestTrussKitRecall::test_zero_result_or_relaxation_trace` |
| TRAP-50 | 监测实验分组流量配比偏斜（SRM）及异常失败率，超阈值立即触发护栏告警与熔断 | `src/scaffoldkit/fatigue_metrics/cycle_sensor.py` | `tests/test_fatigue_metrics.py::TestTrussKitTelemetry::test_srm_guardrail_breach_detection` |
| TRAP-53 | 上游词典、目录、禁售或遥测任一变更均推进对应世代位并向回执与审计模块实时传播 | `src/scaffoldkit/handover_log/service.py` | `tests/test_handover_log.py::TestTrussKitAudit::test_edition_vector_propagation` |
| TRAP-54 | 脏查询、空白字符或过期凭据进入请求链时优雅退化并返回清晰可观测状态，不崩溃 | `src/scaffoldkit/rigging_parser/service.py` | `tests/test_rigging_parser.py::TestTrussKitLexicon::test_dirty_query_graceful_degradation` |
| TRAP-55 | 询单承载下限硬门控：点时点有效实测荷载（单位归一后）低于下限的件在排序前从召回池剔除，门控轨迹回灌召回与回执 `item_ids`；晚于查询时刻的低读数不得拉低门控采用值 | `src/scaffoldkit/dispatch_allocation/allocator.py`, `src/scaffoldkit/pipeline.py` | `tests/test_dispatch_list_requirements.py::TestDispatchFloorScenario::test_floor_gate_removes_measured_below_floor_from_pool` |
| TRAP-56 | 失联件（无查询时点前有效已到读数、仅靠目录标称兜底）只能在实测合格件凑不齐时以 `SCF_ROLE_LOST_CONTACT_SUBSTITUTE` 补位；两阶段配额保证高标称失联件不得凭标称荷载挤掉实测主配件 | `src/scaffoldkit/dispatch_allocation/allocator.py` | `tests/test_dispatch_list_requirements.py::TestDispatchFloorScenario::test_lost_contact_high_nominal_fills_gap_but_never_precedes_measured` |
| TRAP-57 | 双时点门控在调拨链路同样生效：`sampled_at>at` 或 `arrived_at>at` 的读数不算已到（含采样早但晚回传），计入 `pit_diagnostics` 并在清单依据中注明 | `src/scaffoldkit/fatigue_metrics/cycle_sensor.py`, `src/scaffoldkit/dispatch_allocation/allocator.py` | `tests/test_dispatch_list_requirements.py::TestDispatchFloorScenario::test_future_reading_after_query_time_not_counted_for_gate` |
| TRAP-58 | 排序可信度折减：实测信号按采样龄期半衰期指数衰减，兜底标称值施加来源可信度系数（默认 0.5）；`scf_score_components` 的荷载 z 项与可信度相乘并叠加可信度次序项 | `src/scaffoldkit/bundle_ranker/rig_selector.py`, `src/scaffoldkit/fatigue_metrics/cycle_sensor.py` | `tests/test_dispatch_list_requirements.py::TestDispatchFloorScenario::test_stale_and_fallback_credibility_discount_in_ranking` |
| TRAP-59 | 标准化参照总体只含当前可见/未禁租/窗口有效在用件；已禁租件即使补报极端荷载也不进入 Welford 均值/标准差，在用件 z 分逐位不变（禁租件自身仍按同一分布输出离群 z） | `src/scaffoldkit/fatigue_metrics/cycle_sensor.py`, `src/scaffoldkit/pipeline.py` | `tests/test_dispatch_list_requirements.py::TestDispatchFloorScenario::test_banned_kit_extreme_report_cannot_skew_inuse_zscore` |
| TRAP-60 | 调拨清单逐行输出中文依据与结构化因子（采用值/时间戳/龄期/衰减/可信度/z/排序分/忽略读数数），整单输出时点口径、折减规则、标准化池与盘点计数 | `src/scaffoldkit/dispatch_allocation/contracts.py`, `src/scaffoldkit/dispatch_allocation/allocator.py` | `tests/test_dispatch_list_requirements.py::TestDispatchFloorScenario::test_dispatch_list_writes_explicit_basis_for_every_line` |
