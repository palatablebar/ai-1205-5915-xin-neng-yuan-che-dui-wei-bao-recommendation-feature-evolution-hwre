# 系统契约与架构规范 (`ev_maint_feats`)

## 1. 模块依赖拓扑 (DAG)

系统划分为 7 个物理隔离的 Python 子包及 `core/` 底层设施，所有跨模块调用仅通过各子包的 `__init__.py`、`contracts.py` 或 `service.py` 暴露的公开符号完成：

```text
core.ev_wal_db
   ├── bms_event_normalizer (M1)
   └── ev_view_version_db (M6)
          ├── soh_schema_adapter (M2) <--- M1
          │      └── fleet_zscore_reducer (M3) <--- M1
          │             └── new_fleet_coldstart (M4) <--- M6
          │                    └── service_vector_assembler (M5) <--- M1, M2, M3, M6
          │                           └── ev_feature_receipt (M7) <--- M4, M6, core
```

任何下层模块不得反向导入上层模块，且严禁跨模块直接导入算法实现文件（如 `bms_parser.py`、`soh_adapter.py`、`zscore_welford.py` 等）。

## 2. 视图版本演进与 `config_hash` 同步协议

1. **哈希计算**：`config_hash = SHA-256(canonical_json({view_name, version_tag, scale_mode, soh_bin_edges, dcir_unit, fast_charge_unit}))`。
2. **乐观锁更新**：`ViewVersionService.evolve_view` 与 `rollback_view` 在 SQLite `BEGIN IMMEDIATE` 事务中执行 `UPDATE ev_view_revision_head SET current_revision = current_revision + 1 ... WHERE view_name = ? AND current_revision = ?`。受影响行数不为 1 时立即抛出 `OptimisticLockConflictError`（HTTP 409）。
3. **跨模块广播**：事务提交后依次通知 3 个观察者：
   - `soh_schema_adapter`：更新激活绑定，校验入参 `expected_config_hash`。
   - `new_fleet_coldstart`：清空与旧 `config_hash` 关联的先验缓存条目并切换先验版本。
   - `ev_feature_receipt`：同步凭证写入及原子快照导出使用的激活视图哈希。

## 3. HTTP API 契约

| 方法与路径 | 请求体关键字段 | 成功响应 | 错误状态码 |
| --- | --- | --- | --- |
| `GET /healthz` | 无 | `status`, `journal_mode=wal`, `active_view`, `revision`, `config_hash` | - |
| `GET /routes` | 无 | `routes` 数组 | - |
| `POST /api/v1/ev/features/pack` | `fleet_id`, `cutoff_ts`, `telemetry_events`, `alias_links`, `work_orders`, `fleet_profiles`, `expected_config_hash` | `normalization`, `view_binding`, `window_guard`, `coldstart`, `feature_pack`, `receipt_ids` | 400 / 409 |
| `POST /api/v1/ev/view/evolve` | `version_tag`, `scale_mode`, `expected_revision`, `soh_bin_edges` | `action`, `active_binding`, `notified_subscribers`, `coldstart_invalidated_entries` | 400 / 409 |
| `POST /api/v1/ev/view/rollback` | `target_version_tag`, `expected_revision` | `action`, `active_binding`, `notified_subscribers` | 400 / 409 |
| `GET /api/v1/ev/receipts/recent` | Query `limit`, `fleet_id` | `count`, `active_config_hash`, `receipts` | - |

## 4. CLI 命令行契约

- `python3 -m ev_maint_feats.cli demo [--db-path PATH]`：加载样本遥测与冷启先验，执行 `v1 -> v2` 演进、成熟车队与冷启新车队打包，输出 JSON。
- `python3 -m ev_maint_feats.cli degraded [--db-path PATH]`：加载 `dirty_ev_maint_cases.json`，验证空批次、损坏数值、零方差及区间重叠检测，输出 JSON。
- `python3 -m ev_maint_feats.cli pack-features [--input JSON] [--fleet-id ID] [--cutoff-ts TS] [--receipt-out PATH]`：按指定时间戳打包并原子写出凭证快照。
- `python3 -m ev_maint_feats.cli evolve-view --version-tag v2 [--scale-mode percentage_v2] [--expected-revision N]`：执行视图版本演进。
