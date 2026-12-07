# 架构与核心设计 · 新能源车队维保推荐特征演进兼容与冷启兜底 (`ev_maint_feats`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| 多厂商 BMS 遥测归一与等价合并 | 多厂商 BMS 遥测归一与等价合并；车牌/VIN/电芯包别名并查集归并、乱序一致代表元选取、空输入与损坏数值隔离 | `src/ev_maint_feats/bms_event_normalizer/__init__.py` `src/ev_maint_feats/bms_event_normalizer/contracts.py` `src/ev_maint_feats/bms_event_normalizer/bms_parser.py` `src/ev_maint_feats/bms_event_normalizer/service.py` | `tests/test_bms_event_normalizer.py` |
| 电池 SOH 视图跨代适配 | 电池 SOH 视图跨代适配；`v1<->v2` SOH/内阻/快充占比标度转换、分箱映射、视图 `config_hash` 绑定校验 | `src/ev_maint_feats/soh_schema_adapter/__init__.py` `src/ev_maint_feats/soh_schema_adapter/contracts.py` `src/ev_maint_feats/soh_schema_adapter/soh_adapter.py` `src/ev_maint_feats/soh_schema_adapter/service.py` | `tests/test_soh_schema_adapter.py` |
| 车队在线 Welford 标准化 | 车队在线 Welford 标准化；单趟 Welford 与 Chan 并行归约、零方差除零保护、`cutoff_ts` 严格历史观测窗隔离 | `src/ev_maint_feats/fleet_zscore_reducer/__init__.py` `src/ev_maint_feats/fleet_zscore_reducer/contracts.py` `src/ev_maint_feats/fleet_zscore_reducer/zscore_welford.py` `src/ev_maint_feats/fleet_zscore_reducer/service.py` | `tests/test_fleet_zscore_reducer.py` |
| 新车队分层冷启兜底 | 新车队分层冷启兜底；化学体系/气候带/工况队列分层经验贝叶斯收缩、先验区间冲突拦截、视图失效清缓存 | `src/ev_maint_feats/new_fleet_coldstart/__init__.py` `src/ev_maint_feats/new_fleet_coldstart/contracts.py` `src/ev_maint_feats/new_fleet_coldstart/coldstart_prior.py` `src/ev_maint_feats/new_fleet_coldstart/service.py` | `tests/test_new_fleet_coldstart.py` |
| 维保推荐特征向量组装 | 维保推荐特征向量组装；12 维特征向量与紧迫度评分确定性计算、`batch=1` 与 `batch=N` 数值等价校验 | `src/ev_maint_feats/service_vector_assembler/__init__.py` `src/ev_maint_feats/service_vector_assembler/contracts.py` `src/ev_maint_feats/service_vector_assembler/vector_assembler.py` `src/ev_maint_feats/service_vector_assembler/service.py` | `tests/test_service_vector_assembler.py` |
| SQLite WAL 视图版本库 | SQLite WAL 视图版本库；`BEGIN IMMEDIATE` 乐观锁演进/回滚维保视图、审计记录及 `config_hash` 跨模块广播 | `src/ev_maint_feats/ev_view_version_db/__init__.py` `src/ev_maint_feats/ev_view_version_db/contracts.py` `src/ev_maint_feats/ev_view_version_db/view_wal_store.py` `src/ev_maint_feats/ev_view_version_db/service.py` | `tests/test_ev_view_version_db.py` |
| 特征包血缘凭证与原子导出 | 特征包血缘凭证与原子导出；记录冷启路径、Welford 统计量、防穿越计数并基于 `os.replace` 原子写出 JSON 快照 | `src/ev_maint_feats/ev_feature_receipt/__init__.py` `src/ev_maint_feats/ev_feature_receipt/contracts.py` `src/ev_maint_feats/ev_feature_receipt/receipt_ledger.py` `src/ev_maint_feats/ev_feature_receipt/service.py` | `tests/test_ev_feature_receipt.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 多厂商车牌/VIN/电芯包别名等价类合并，固定优先级选定代表元并排序输出，打乱输入顺序结果完全一致 | `src/ev_maint_feats/bms_event_normalizer/bms_parser.py:128` | `tests/test_bms_event_normalizer.py::TestBmsEventNormalizer::test_alias_equivalence_order_invariance` |
| INV-02 | 冷启先验半开生效区间 `[effective_from, effective_to)` 校验，允许首尾相接但拒绝同队列同版本重叠区间 | `src/ev_maint_feats/new_fleet_coldstart/coldstart_prior.py:30` | `tests/test_new_fleet_coldstart.py::TestNewFleetColdStart::test_overlapping_effective_intervals_rejected` |
| INV-03 | 视图演进与回滚在 SQLite WAL `BEGIN IMMEDIATE` 中校对 `expected_revision`，并发陈旧写者触发乐观锁冲突 | `src/ev_maint_feats/ev_view_version_db/view_wal_store.py:133` | `tests/test_ev_view_version_db.py::TestEvViewVersionDb::test_optimistic_lock_rejects_stale_revision` |
| INV-04 | Welford 单趟在线归约避免 `1e9+delta` 大基数方差消去，样本不足或零方差时安全钳位 z-score 为 `0.0` | `src/ev_maint_feats/fleet_zscore_reducer/zscore_welford.py:19` | `tests/test_fleet_zscore_reducer.py::TestFleetZScoreReducer::test_welford_avoids_catastrophic_cancellation` |
| INV-05 | 按 `cutoff_ts` 严格切分遥测流与历史维保工单，隔离未来工单标签与未来遥测穿越 | `src/ev_maint_feats/fleet_zscore_reducer/zscore_welford.py:86` | `tests/test_fleet_zscore_reducer.py::TestFleetZScoreReducer::test_strict_cutoff_excludes_future_workorders_and_telemetry` |
| INV-06 | 空批次、全缺失标识或 `NaN`/负里程输入下安全返回降级状态与隔离清单，不触发除零或空索引崩溃 | `src/ev_maint_feats/bms_event_normalizer/service.py:75` | `tests/test_bms_event_normalizer.py::TestBmsEventNormalizer::test_empty_and_none_input_protection` |
| INV-07 | 12 维特征与 `math.fsum` 紧迫度计算完全独立于拼批大小，`batch=1` 与 `batch=N` 最大数值偏差 `< 1e-6` | `src/ev_maint_feats/service_vector_assembler/vector_assembler.py:46` | `tests/test_service_vector_assembler.py::TestServiceVectorAssembler::test_batch1_vs_batchN_numerical_equivalence` |
| INV-08 | 视图演进或回滚提交后向 `soh_schema_adapter`、`new_fleet_coldstart`、`ev_feature_receipt` 广播新 `config_hash` 并清旧缓存 | `src/ev_maint_feats/soh_schema_adapter/service.py:63` | `tests/test_soh_schema_adapter.py::TestSohSchemaAdapter::test_config_hash_sync_and_mismatch_rejection` |
