# 演艺桁架安全扣件召回运行与验收手册

## 1. 本地直接运行（零装包）

```bash
PYTHONPATH=src python3 -m scaffoldkit init-db --force
PYTHONPATH=src python3 -m scaffoldkit status
PYTHONPATH=src python3 -m scaffoldkit recall-kits --query "重型快拆扣 主架" --at "2026-12-02T10:00:00Z"
PYTHONPATH=src python3 -m scaffoldkit demo-dirty
```

## 2. 本地测试验证

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
pytest -q
```

## 3. 容器化启动与重启持久化检查

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18245/healthz
curl -s http://127.0.0.1:18245/routes
docker compose restart
curl -s http://127.0.0.1:18245/api/v1/editions
docker compose down -v --remove-orphans
```

## 4. 常见问题排查

- **409 冲突（目录发布或回滚失败）**：先请求 `GET /api/v1/editions` 获取最新 `catalog` 世代号，再填入 `expected_generation`。
- **409 陈旧回执（反馈被拒）**：词典、目录、禁售约束或遥测读数之一发生过更新，需重新调用 `/api/v1/kits` 获取新回执。
- **SQLite 路径覆盖**：通过环境变量 `SCAFFOLDKIT_DB_PATH` 或命令行 `--db` 指定独立数据文件路径。

## 5. 询单承载下限调拨清单（M8）

```bash
# CLI：从既有 recall-kits 入口带上下限与需求件数
PYTHONPATH=src python3 -m scaffoldkit dispatch-list \
  --query "重型快拆扣 主架" --at "2026-12-02T10:00:00Z" \
  --min-load-kn 8 --required-count 2
# 查询文本也可直接携带口径：--query "重型快拆扣 主架 承载下限8kN 需2套"
# 等价 HTTP：
curl -s -X POST http://127.0.0.1:18245/api/v1/dispatch-list \
  -H 'Content-Type: application/json' \
  -d '{"query":"重型快拆扣 主架","at":"2026-12-02T10:00:00Z","min_load_kn":8,"required_count":2}'
```

- 响应 `dispatch_list.status_code`：`SCF_DISPATCH_FULFILLED_MEASURED`（实测足额）、`SCF_DISPATCH_FULFILLED_WITH_SUBSTITUTES`（失联件补位补齐，开演前须复测）、`SCF_DISPATCH_PARTIAL_SHORTFALL`（仍有缺口）、`SCF_DISPATCH_EMPTY`、`SCF_DISPATCH_NO_FLOOR`。
- `items[].allocation_role` 区分 `SCF_ROLE_MEASURED_PRIMARY`（实测主配）与 `SCF_ROLE_LOST_CONTACT_SUBSTITUTE`（失联补位）；`excluded[]` 给出被安全门控剔除的件与原因（实测低于下限 / 标称低于下限 / 不可见）。
- `basis_notes` 与每件 `basis` 写明：查询时点双时点 PIT 口径（晚于 `at` 回传的读数不计已到）、陈旧衰减与兜底可信度折减系数、标准化参照池仅含可见在用件、两阶段补位顺序与盘点计数。
- 非法下限（负数或不可解析）返回 CLI 退出码 2 / HTTP `400 SCF_INVALID_LOAD_FLOOR`。
