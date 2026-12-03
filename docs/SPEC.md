# 演艺桁架安全扣件召回接口与数据契约规范

## 1. 服务定位

- **包名**：`scaffoldkit`
- **使用角色**：舞台工程器材主管
- **主业务对象**：巡演舞台桁架搭设配货单
- **主业务结果**：过滤超期未探伤禁租件后的成套扣件调拨清单
- **核心指标字段**：`safe_load_kn`（标准单位 `kN`，兼容辅助单位 `N`，换算倍率 `0.001`）
- **业务分区字段**：`truss_profile`

## 2. SQLite WAL 数据表清单

| 表名 | 角色 | 主键 / 唯一约束 |
| --- | --- | --- |
| `scf_edition_ledger` | 四维世代台账（lexicon/catalog/restriction/telemetry） | `PRIMARY KEY (scf_domain_slot)` |
| `scf_lexicon_rules` | 词典映射与生效时间窗规则 | `PRIMARY KEY (scf_rule_id)` |
| `scf_active_rigkits` | 在线主目录记录 | `PRIMARY KEY (kit_id)` |
| `scf_staged_rigkits` | 暂存待发布批次（坏行已隔离） | `PRIMARY KEY (scf_batch_id, kit_id)` |
| `scf_catalog_snapshots` | 历史目录世代全量快照 | `PRIMARY KEY (scf_generation)` |
| `scf_restriction_rules` | 禁售/停权独立约束表（不随目录回滚覆盖） | `PRIMARY KEY (kit_id, scf_win_start)` |
| `scf_telemetry_feed` | 双时点（采样/到达）遥测与实验观测流水 | 索引 `(kit_id, scf_sampled_at)` |
| `scf_issued_receipts` | 已签发回执与四维世代摘要台账 | `PRIMARY KEY (scf_receipt_id)` |
| `scf_runtime_state` | 授权凭据、Schema 版本与熔断开关状态 | `PRIMARY KEY (scf_state_key)` |

## 3. HTTP API 端点与状态码

- `GET /healthz` → `200 OK`：返回 WAL 模式、各表计数、四维世代与熔断状态。
- `GET /routes` → `200 OK`：返回全部已注册路由清单。
- `GET /api/v1/editions` → `200 OK`：返回当前四维世代号与有效 Schema。
- `GET|POST /api/v1/kits` → `200 OK`：执行主查询，返回 `approved_kits`、词典解析、可见性决策、召回轨迹、遥测摘要、绑定世代的 `receipt`，以及（传入承载下限时）`dispatch_list` 调拨清单。
- `GET|POST /api/v1/dispatch-list`（别名 `/api/v1/dispatch`、`/api/v1/transfer-list`、`/api/v1/allocation`）→ `200 OK`：同一召回入口的调拨清单视图，请求/查询参数与 `/api/v1/kits` 完全一致。
- 调拨清单参数（GET query 或 POST JSON，均支持别名）：`min_load_kn`（别名 `load_floor_kn`/`load_floor`/`carry_floor_kn`/`required_load_kn`/`min_load`/`承载下限`，单位 kN，接受 `"8kN"` 与 N 值）；`required_count`（别名 `demand_count`/`need_count`/`quantity`/`count`/`需求数量`，缺省取 `limit`）；`fallback_credibility`（兜底标称可信度系数，默认 0.5）；`decay_half_life_h`（陈旧读数衰减半衰期，默认 24h）；POST 还支持嵌套 `inquiry` 对象（键名同上）。未显式传下限时会尝试从查询文本解析“承载下限 X kN”。非法下限/件数 → `400 Bad Request`。
- `dispatch_list` 契约：`status_code`（`SCF_DISPATCH_FULFILLED_MEASURED` / `..._WITH_SUBSTITUTES` / `SCF_DISPATCH_PARTIAL_SHORTFALL` / `SCF_DISPATCH_EMPTY` / `SCF_DISPATCH_NO_FLOOR`）、`load_floor_kn`、`required_count`、`items[]`（`allocation_role` 为 `SCF_ROLE_MEASURED_PRIMARY` 或 `SCF_ROLE_LOST_CONTACT_SUBSTITUTE`；`contact_state`；`load` 采用值/来源/下限余量；`credibility` 含 `confidence`/`decay_factor`/`source_credibility`/`credible_load_kn`/`z_score`；`priority_score`；`list_rank`；`reasons`；中文 `basis`；`evidence`）、`allocation` 计数、`excluded[]`（`SCF_DISPATCH_MEASURED_LOAD_BELOW_FLOOR` / `SCF_DISPATCH_NOMINAL_LOAD_BELOW_FLOOR` / `SCF_DISPATCH_NOT_VISIBLE` 及依据）、`eligible_kit_ids`、`standardization_reference_pool`（仅可见在用件）、`basis_notes[]`、`pit_diagnostics`。
- `POST /api/v1/lexicon` → `200 OK` / `400 Bad Request`：写入或更新词典规则并递增 `lexicon` 世代。
- `POST /api/v1/catalog/stage` → `200 OK`：校验待发布批次，合法行写入暂存表，非法行原样返回至 `rejected`。
- `POST /api/v1/catalog/publish` → `200 OK` / `409 Conflict`：校验 `expected_generation` 乐观锁后签发新世代。
- `POST /api/v1/catalog/restore` → `200 OK` / `409 Conflict`：按历史快照恢复主目录并继续递增目录世代号，保留独立禁售约束。
- `POST /api/v1/restrictions` / `POST /api/v1/grants` / `POST /api/v1/telemetry` → `200 OK`：分别推进 `restriction` / `telemetry` 世代。
- `GET /api/v1/receipts/<receipt_id>` → `200 OK`（有效） / `409 Conflict`（世代已漂移） / `404 Not Found`。
- `POST /api/v1/receipts/<receipt_id>/feedback` → `200 OK` / `409 Conflict`（陈旧回执拦截）。

## 4. CLI 子命令约定

- `python3 -m scaffoldkit init-db [--force]`：建表并幂等装载 `sample_data/baseline_seed.json`。
- `python3 -m scaffoldkit status`：打印当前数据库状态与四维世代。
- `python3 -m scaffoldkit recall-kits --query "..." [--at ...] [--zone ...] [--min-load-kn 8] [--required-count 2]`：执行单次查询并输出结构化 JSON；追加承载下限参数后响应内含 `dispatch_list`，且门控剔除件在排序前移出召回池与回执 `item_ids`。`--min-load-kn` 兼容 `--load-floor-kn/--carry-floor-kn/--min-load` 别名，`--required-count` 兼容 `--demand-count/--need-count/--quantity`。
- `python3 -m scaffoldkit dispatch-list --query "..." [--at ...] [--zone ...] [--min-load-kn ...] [--required-count ...]`（别名子命令 `dispatch` / `transfer-list` / `allocation-list`）：同一召回链路的调拨清单入口，输出以 `dispatch_list` 为主体并附回执标识；查询文本可直接包含“承载下限 8kN 需2套”。
- `python3 -m scaffoldkit demo-dirty`：一键演示脏查询退化、零结果轨迹与坏行隔离。
- `python3 -m scaffoldkit stage / publish / restore / verify-receipt / feedback`：直接从终端验证目录发布、回滚与回执防漂移。
