# 系统契约与架构规范 (`ev_maint_feats`)

## 1. 模块依赖拓扑 (DAG)

系统划分为 8 个物理隔离的 Python 子包（M1..M8）及 `core/` 底层设施，所有跨模块调用仅通过各子包的 `__init__.py`、`contracts.py` 或 `service.py` 暴露的公开符号完成：

```text
core.ev_wal_db
   ├── bms_event_normalizer (M1)
   ├── ev_view_version_db (M6)
   │      ├── soh_schema_adapter (M2) <--- M1
   │      │      └── fleet_zscore_reducer (M3) <--- M1
   │      │             └── new_fleet_coldstart (M4) <--- M6
   │      │                    └── service_vector_assembler (M5) <--- M1, M2, M3, M6
   │      │                           └── ev_feature_receipt (M7) <--- M4, M6, core
   │      └──（config_hash 广播观察者：M2 / M4 / M7）
   └── maint_grading (M8)  [仅依赖 core：缺项容错解析 / 逐指标 present-only 基线 /
                             阈值灰区定级 / 同截止点分级失效链；由引擎与 pack_features 同级编排]
```

M8 是与 M1..M7 物理隔离的第 8 个子包：只通过 `ev_maint_feats.maint_grading` 公开契约与 `EvMaintPipelineEngine` 交互，不反向导入任何上层算法实现；其分级存储复用 `core.ev_wal_db.EvWalDatabase` 的同一 SQLite WAL 库与 `BEGIN IMMEDIATE` 事务原语。

任何下层模块不得反向导入上层模块，且严禁跨模块直接导入算法实现文件（如 `bms_parser.py`、`soh_adapter.py`、`zscore_welford.py` 等）；M8 的标度换算与身份归并在包内自包含实现，避免依赖 M1/M2 的算法文件。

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
| `POST /api/v1/ev/features/pack` | `fleet_id`, `cutoff_ts`, `telemetry_events`, `alias_links`, `work_orders`, `fleet_profiles`, `expected_config_hash` | `normalization`, `view_binding`, `window_guard`, `coldstart`, `feature_pack`, `receipt_ids`, `maint_grading` | 400 / 409 |
| `POST /api/v1/ev/grading/evaluate`（别名 `/grade`） | `fleet_id`, `cutoff_ts`, `messages`（待分级报文）或 `telemetry_events`, `baseline_events`（可选车队基线观测）, `alias_links`, `grading_policy`, `receipt_export_path` | `decision_count`, `decisions[]`（含 `grade_level`/`routing`/`regular_scheduling_allowed`/`revision`/`basis`）, `invalidated[]`, `summary` | 400 |
| `POST /api/v1/ev/grading/supplement` | `grade_id` 或 `fleet_id`+`vehicle_id`+`cutoff_ts`, `supplement`（完整报文或 `{"fields": {...}}` 补报）, `baseline_events`（可选） | 同 evaluate，另含 `supplement_info`；`invalidated[]` 给出被失效旧分级 | 400 / 404 |
| `GET /api/v1/ev/grading/decisions/recent` | Query `limit`, `fleet_id`, `status`（`active`/`superseded`） | `count`, `policy_hash`, `decisions[]` | - |
| `GET /api/v1/ev/grading/decisions/active` | Query `fleet_id`, `vehicle_id`, `cutoff_ts` | `decision`（无活动分级时为 `null`） | - |
| `POST /api/v1/ev/view/evolve` | `version_tag`, `scale_mode`, `expected_revision`, `soh_bin_edges` | `action`, `active_binding`, `notified_subscribers`, `coldstart_invalidated_entries` | 400 / 409 |
| `POST /api/v1/ev/view/rollback` | `target_version_tag`, `expected_revision` | `action`, `active_binding`, `notified_subscribers` | 400 / 409 |
| `GET /api/v1/ev/receipts/recent` | Query `limit`, `fleet_id` | `count`, `active_config_hash`, `receipts` | - |

## 3.1 M8 缺项分级契约不变式

1. **逐槽位保留**：每条报文对策略内全部指标输出 `MetricObservation(status ∈ {present, missing, invalid})`；单个槽位缺失/损坏不得导致整条报文或其余实测丢失。
2. **基线只计实测**：`MetricBaseline.count` 等于该指标 `present` 观测数；`missing_count`/`invalid_count` 单列；缺项不置零、不插补、不进入均值/方差。
3. **分级与排班**：等级枚举 `normal|watch|warning|critical|pending_review`，中文标签 `正常|关注|预警|危急|待复核`；路由映射 `regular_schedule|routine_inspection|priority_inspection|immediate_inspection|manual_review`。`pending_review` 必须满足 `routing=manual_review`、`regular_scheduling_allowed=false`、`schedule_blocked=true`。
4. **待复核触发**：存在危急带实测时直接 `critical`；否则当核心指标有效数 `< min_core_metrics_for_clear`（默认 3）或核心读数落入 `critical_gray_fraction` 灰区时判 `pending_review`。
5. **同截止点失效**：分级主键 `grade_key=f"{fleet_id}|{vehicle_id}|{cutoff_ts}"`；内容寻址 `grade_id=GRADE-<sha256(grade_key|evidence_digest|policy_hash)[:16]>`。证据/策略变化后的重评在同一事务内将旧活动行置 `superseded`（`superseded_by=新grade_id`、`revision+1`），相同内容重放幂等。
6. **回执依据完整**：每个决策的 `basis` 必须包含 `rationale_zh`、`rules_fired`、`observations`、`baselines`、`coverage` 与原报文快照 `source_message`。

## 4. CLI 命令行契约

- `python3 -m ev_maint_feats.cli demo [--db-path PATH]`：加载样本遥测与冷启先验，执行 `v1 -> v2` 演进、成熟车队与冷启新车队打包，输出 JSON。
- `python3 -m ev_maint_feats.cli degraded [--db-path PATH]`：加载 `dirty_ev_maint_cases.json`，验证空批次、损坏数值、零方差及区间重叠检测，输出 JSON。
- `python3 -m ev_maint_feats.cli grade-missing [--input JSON] [--db-path PATH] [--receipt-out PATH]`：默认加载 `sample_data/missing_field_grading_cases.json`，执行两阶段故事流（初报缺项分级 → 补齐后同截止点重评），输出 `invariant_checks`、两阶段分级摘要、失效链与完整决策回执；`--input` 指向含 `messages`/`telemetry_events` 的普通载荷时执行单次分级。
- `python3 -m ev_maint_feats.cli pack-features [--input JSON] [--fleet-id ID] [--cutoff-ts TS] [--receipt-out PATH]`：按指定时间戳打包并原子写出凭证快照。
- `python3 -m ev_maint_feats.cli evolve-view --version-tag v2 [--scale-mode percentage_v2] [--expected-revision N]`：执行视图版本演进。
