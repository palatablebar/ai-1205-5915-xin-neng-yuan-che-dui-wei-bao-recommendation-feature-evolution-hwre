# 系统设计文档 · 新能源车队维保推荐特征演进兼容与冷启兜底（`ev_maint_feats`）

## 1. 系统定位与架构概览

- **领域**：AI/ML - 搜索与推荐
- **形态**：CLI/API（纯 Python 3.11 标准库，无 Web 页面）
- **阶段定位**：线上特征版本兼容与兜底（新能源车队 BMS 健康度特征流与维保视图演进版本 -> 跨代标度兼容且带新车队冷启兜底的维保特征包）
- **业务对象与输出**：对象：新能源车队 BMS 健康度特征流与维保视图演进版本；结果：完成跨代标度兼容且带新车队冷启兜底的维保特征包
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 多厂商 BMS 遥测归一与等价合并 | 车牌/VIN/电芯包别名并查集归并、乱序一致代表元选取、空输入与损坏数值隔离 | 模块门面 `service.py` | `src/ev_maint_feats/bms_event_normalizer/__init__.py`, `src/ev_maint_feats/bms_event_normalizer/contracts.py`, `src/ev_maint_feats/bms_event_normalizer/bms_parser.py`, `src/ev_maint_feats/bms_event_normalizer/service.py` | `tests/test_bms_event_normalizer.py` |
| 电池 SOH 视图跨代适配 | `v1<->v2` SOH/内阻/快充占比标度转换、分箱映射、视图 `config_hash` 绑定校验 | 模块门面 `service.py` | `src/ev_maint_feats/soh_schema_adapter/__init__.py`, `src/ev_maint_feats/soh_schema_adapter/contracts.py`, `src/ev_maint_feats/soh_schema_adapter/soh_adapter.py`, `src/ev_maint_feats/soh_schema_adapter/service.py` | `tests/test_soh_schema_adapter.py` |
| 车队在线 Welford 标准化 | 单趟 Welford 与 Chan 并行归约、零方差除零保护、`cutoff_ts` 严格历史观测窗隔离 | 模块门面 `service.py` | `src/ev_maint_feats/fleet_zscore_reducer/__init__.py`, `src/ev_maint_feats/fleet_zscore_reducer/contracts.py`, `src/ev_maint_feats/fleet_zscore_reducer/zscore_welford.py`, `src/ev_maint_feats/fleet_zscore_reducer/service.py` | `tests/test_fleet_zscore_reducer.py` |
| 新车队分层冷启兜底 | 化学体系/气候带/工况队列分层经验贝叶斯收缩、先验区间冲突拦截、视图失效清缓存 | 模块门面 `service.py` | `src/ev_maint_feats/new_fleet_coldstart/__init__.py`, `src/ev_maint_feats/new_fleet_coldstart/contracts.py`, `src/ev_maint_feats/new_fleet_coldstart/coldstart_prior.py`, `src/ev_maint_feats/new_fleet_coldstart/service.py` | `tests/test_new_fleet_coldstart.py` |
| 维保推荐特征向量组装 | 12 维特征向量与紧迫度评分确定性计算、`batch=1` 与 `batch=N` 数值等价校验 | 模块门面 `service.py` | `src/ev_maint_feats/service_vector_assembler/__init__.py`, `src/ev_maint_feats/service_vector_assembler/contracts.py`, `src/ev_maint_feats/service_vector_assembler/vector_assembler.py`, `src/ev_maint_feats/service_vector_assembler/service.py` | `tests/test_service_vector_assembler.py` |
| SQLite WAL 视图版本库 | `BEGIN IMMEDIATE` 乐观锁演进/回滚维保视图、审计记录及 `config_hash` 跨模块广播 | 模块门面 `service.py` | `src/ev_maint_feats/ev_view_version_db/__init__.py`, `src/ev_maint_feats/ev_view_version_db/contracts.py`, `src/ev_maint_feats/ev_view_version_db/view_wal_store.py`, `src/ev_maint_feats/ev_view_version_db/service.py` | `tests/test_ev_view_version_db.py` |
| 特征包血缘凭证与原子导出 | 记录冷启路径、Welford 统计量、防穿越计数并基于 `os.replace` 原子写出 JSON 快照 | 模块门面 `service.py` | `src/ev_maint_feats/ev_feature_receipt/__init__.py`, `src/ev_maint_feats/ev_feature_receipt/contracts.py`, `src/ev_maint_feats/ev_feature_receipt/receipt_ledger.py`, `src/ev_maint_feats/ev_feature_receipt/service.py` | `tests/test_ev_feature_receipt.py` |
| 电池遥测缺项维保分级 (M8) | 缺项报文逐指标容错解析（其余实测不丢失）、每指标车队基线只计有效实测、阈值分带+覆盖度+灰区的分级规则、`待复核`阻断常规排班、同截止点补齐后 WAL 事务内旧分级失效与新依据回执 | 模块门面 `service.py` | `src/ev_maint_feats/maint_grading/__init__.py`, `contracts.py`, `partial_parser.py`, `baseline.py`, `grading_rules.py`, `grade_store.py`, `service.py`（兼容入口 `src/ev_maint_feats/grading.py`、`src/ev_maint_feats/missing_field_grading/`） | `tests/test_maint_grading.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 实体等价类归并一致性 | 多厂商车牌/VIN/电芯包别名等价类合并 | 固定优先级选定代表元并排序输出，打乱输入顺序结果完全一致 | `src/ev_maint_feats/bms_event_normalizer/bms_parser.py:128` | `tests/test_bms_event_normalizer.py::TestBmsEventNormalizer::test_alias_equivalence_order_invariance` |
| 版本生效时间窗重叠控制 | 冷启先验半开生效区间 `[effective_from | effective_to)` 校验，允许首尾相接但拒绝同队列同版本重叠区间 | `src/ev_maint_feats/new_fleet_coldstart/coldstart_prior.py:30` | `tests/test_new_fleet_coldstart.py::TestNewFleetColdStart::test_overlapping_effective_intervals_rejected` |
| 并发更新乐观锁冲突拦截 | 边界输入与退化状态处理（并发更新乐观锁冲突拦截） | 视图演进与回滚在 SQLite WAL `BEGIN IMMEDIATE` 中校对 `expected_revision`，并发陈旧写者触发乐观锁冲突 | `src/ev_maint_feats/ev_view_version_db/view_wal_store.py:133` | `tests/test_ev_view_version_db.py::TestEvViewVersionDb::test_optimistic_lock_rejects_stale_revision` |
| 单趟方差归约与零方差保护 | Welford 单趟在线归约避免 `1e9+delta` 大基数方差消去 | 样本不足或零方差时安全钳位 z-score 为 `0.0` | `src/ev_maint_feats/fleet_zscore_reducer/zscore_welford.py:19` | `tests/test_fleet_zscore_reducer.py::TestFleetZScoreReducer::test_welford_avoids_catastrophic_cancellation` |
| 时序防穿越与折外隔离 | 按 `cutoff_ts` 严格切分遥测流与历史维保工单 | 隔离未来工单标签与未来遥测穿越 | `src/ev_maint_feats/fleet_zscore_reducer/zscore_welford.py:86` | `tests/test_fleet_zscore_reducer.py::TestFleetZScoreReducer::test_strict_cutoff_excludes_future_workorders_and_telemetry` |
| 空集与零正样本安全评测 | 空批次、全缺失标识或 `NaN`/负里程输入下安全返回降级状态与隔离清单 | 不触发除零或空索引崩溃 | `src/ev_maint_feats/bms_event_normalizer/service.py:75` | `tests/test_bms_event_normalizer.py::TestBmsEventNormalizer::test_empty_and_none_input_protection` |
| 单条与拼批推理结果一致性 | 12 维特征与 `math.fsum` 紧迫度计算完全独立于拼批大小 | `batch=1` 与 `batch=N` 最大数值偏差 `< 1e-6` | `src/ev_maint_feats/service_vector_assembler/vector_assembler.py:46` | `tests/test_service_vector_assembler.py::TestServiceVectorAssembler::test_batch1_vs_batchN_numerical_equivalence` |
| 版本与参数变更缓存自动失效 | 边界输入与退化状态处理（版本与参数变更缓存自动失效） | 视图演进或回滚提交后向 `soh_schema_adapter`、`new_fleet_coldstart`、`ev_feature_receipt` 广播新 `config_hash` 并清旧缓存 | `src/ev_maint_feats/soh_schema_adapter/service.py:63` | `tests/test_soh_schema_adapter.py::TestSohSchemaAdapter::test_config_hash_sync_and_mismatch_rejection` |
| 缺项报文部分保留 | 电池遥测缺字段时不能因单个指标缺失/损坏丢弃整条报文的其余实测 | M8 对 6 个分级指标槽位独立解析为 `present/missing/invalid`，原始报文快照存入回执 `basis.source_message`；M1 的整条隔离仍服务于严格特征向量路径，M8 分级走原始报文容错路径并挂载到 pack 响应 `maint_grading` 段 | `src/ev_maint_feats/maint_grading/partial_parser.py:86` | `tests/test_maint_grading.py::TestPartialMessagePreservation::test_partial_message_keeps_present_measurements_and_lists_missing` |
| 缺项不进指标基线 | 缺失读数不得置零或插补后污染该指标车队基线 | `compute_metric_baselines` 按指标收集 `present` 值做 Welford 归约，`count/missing_count/invalid_count/population_size` 同时落回执 | `src/ev_maint_feats/maint_grading/baseline.py:52` | `tests/test_maint_grading.py::TestPresentOnlyFleetBaseline::test_missing_and_invalid_excluded_from_per_metric_counts` |
| 证据不足强制待复核 | 现有证据分不清是否危急时不得按常规排班 | 危急带实测直接 `critical`；核心指标有效数 < 3/4 或核心读数落入危急灰区时判 `pending_review`，路由 `manual_review` 且 `regular_scheduling_allowed=false` | `src/ev_maint_feats/maint_grading/grading_rules.py:150` | `tests/test_maint_grading.py::TestGradingDecisionRules::test_coverage_gap_with_normal_soh_is_pending_and_blocks_regular` |
| 补齐后同截止点旧分级失效 | 原报文补齐触发特征更新时，同一截止点旧分级必须失效且新回执给出依据 | 内容寻址 `grade_id` + `BEGIN IMMEDIATE` 事务按 `grade_key` 把旧活动行置 `superseded` 并写 `superseded_by/revision+1`；相同证据重放幂等；`/grading/supplement` 字段级合并原报文后重评 | `src/ev_maint_feats/maint_grading/grade_store.py:74` | `tests/test_maint_grading.py::TestSameCutoffInvalidationAndReceipt::test_supplement_update_invalidates_old_grade_at_same_cutoff` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **缺项分级证据一致性**：分级只使用报文内有效实测与逐指标 present-only 基线；待复核结论必须阻断常规排班；同一 `(fleet_id, vehicle_id, cutoff_ts)` 任意时刻至多一条 `active` 分级，补齐重评形成 `superseded -> active` 的 revision 链，新回执可还原全部定级依据。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
