# 数据字典与特征规范 (`ev_maint_feats`)

## 1. 原始 BMS 遥测与实体标识字段 (`RawBmsEvent`)

| 字段名 | 类型 | 单位 / 约束 | 说明 |
| --- | --- | --- | --- |
| `seq_id` | `str` | 非空 | 厂商上报流水号 |
| `fleet_id` | `str` | 非空 | 车队编号（如 `FLT-SZ-RIDE-01`） |
| `vin` | `str` | 17 位字母数字（允许缺失） | 车辆识别代号，代表元最高优先级 |
| `plate` | `str` | 清洗空白与连字符 | 车牌号（用于等价类合并） |
| `pack_sn` | `str` | 非空前缀匹配 | 动力电池包序列号 |
| `obd_device_id` | `str` | 可选 | 车载诊断终端号 |
| `source_vendor` | `str` | `BYD-BMS` / `CATL-G3` / `GOTION-LFP` / `CALB-HV` | BMS 供应商协议标识 |
| `event_ts` | `int` | Unix 秒级时间戳 `> 0` | 遥测采集时间 |
| `schema_version` | `str` | `v1` 或 `v2` | 上报字段标度版本 |
| `soh_raw` | `float` | `v1`: `[0,1]`；`v2`: `[20,100]` | 电池健康度原始读数 |
| `dcir_raw` | `float` | `v1`: 欧姆；`v2`: 毫欧 `> 0` | 直流内阻原始读数 |
| `fast_charge_raw` | `float` | `v1`: `0-100`；`v2`: `0-1` | 历史快充占比 |
| `cell_temp_delta_c` | `float` | `[0, 45]` 摄氏度 | 电芯最大温差 |
| `daily_mileage_km` | `float` | `>= 0` 公里 | 日均行驶里程 |

## 2. 12 维维保推荐特征向量 (`FEATURE_NAMES`)

| 索引 | 特征名称 | 计算公式 / 物理意义 | 数值范围 |
| --- | --- | --- | --- |
| 0 | `soh_pct_norm` | `soh_pct_canonical / 100.0` | `[0.20, 1.00]` |
| 1 | `soh_bin_norm` | `soh_bin_idx / max(1, len(edges) - 2)` | `[0.0, 1.0]` |
| 2 | `dcir_mohm_norm` | `dcir_mohm_canonical / 100.0` | `[0.01, 3.50]` |
| 3 | `fast_charge_ratio` | 归一化快充占比 | `[0.0, 1.0]` |
| 4 | `cell_temp_delta_norm` | `min(2.5, cell_temp_delta_c / 20.0)` | `[0.0, 2.5]` |
| 5 | `daily_mileage_norm` | `min(2.5, daily_mileage_km / 300.0)` | `[0.0, 2.5]` |
| 6 | `soh_zscore` | 车队 Welford SOH 标准分（零方差钳位 `0.0`） | `[-6.0, 6.0]` |
| 7 | `dcir_zscore` | 车队 Welford 内阻标准分（零方差钳位 `0.0`） | `[-6.0, 6.0]` |
| 8 | `coldstart_soh_delta` | `(vehicle_soh - coldstart.blended_soh_pct) / 100.0` | `[-0.8, 0.8]` |
| 9 | `coldstart_dcir_delta` | `(vehicle_dcir - coldstart.blended_dcir_mohm) / 50.0` | `[-2.0, 6.0]` |
| 10 | `prior_workorder_severity` | `min(1.0, sum(wo.severity for wo.created_ts <= cutoff_ts))` | `[0.0, 1.0]` |
| 11 | `coldstart_workorder_rate` | 车队历史与分层先验收缩后的工单发生率 | `[0.0, 1.0]` |

## 3. SQLite WAL 核心数据表

- `ev_view_versions`：存储每个 `(view_name, version_tag)` 的标度模式、分箱边界、`config_hash` 与当前修订号。
- `ev_view_revision_head`：单行乐观锁头表，`BEGIN IMMEDIATE` 原子校验并递增 `current_revision`。
- `ev_view_audit`：记录 `bootstrap`、`evolve`、`rollback` 历史变更与操作原因。
- `ev_feature_receipts`：存储每个车辆特征包的血缘凭证，含 `config_hash`、`coldstart_tier`、`welford_count`、`leaked_future_count` 与向量摘要。
- `ev_maint_grade_decisions`（M8）：存储缺项维保分级决策与失效链。主键 `grade_id`（内容寻址 `GRADE-<sha256(grade_key|evidence_digest|policy_hash)[:16]>`）；`grade_key=f"{fleet_id}|{vehicle_id}|{cutoff_ts}"`；`revision` 为同一截止点的分级版本号；`decision_status` 为 `active/superseded`；`basis_json` 存完整分级依据（观测、逐指标基线、规则命中、覆盖度、原报文快照）；`superseded_by/superseded_at/superseded_reason` 构成补齐失效链。

## 4. M8 缺项维保分级词表与阈值 (`maint_grading_policy.json`)

### 4.1 分级指标槽位（缺项逐槽位独立解析）

| 指标 `metric` | 接受的原始字段 | 规范单位 | 标度换算 | 核心安全指标 | 关注线 watch | 预警线 warning | 危急线 critical |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `soh_pct` | `soh_raw`/`soh_pct`/`soh` | % | v1 分值 ≤1.5 ×100；v2 ≤1.2 ×100 | 是 | `< 88` | `< 80` | `< 70` |
| `dcir_mohm` | `dcir_raw`/`dcir_mohm`/`dcir` | mΩ | v1 欧姆 `<2` ×1000；v2 `<1` ×1000 | 是 | `≥ 40` | `≥ 55` | `≥ 80` |
| `cell_temp_delta_c` | `cell_temp_delta_c` 等 | ℃ | 原值 | 是 | `≥ 6` | `≥ 9` | `≥ 12` |
| `cell_imbalance_mv` | `cell_imbalance_mv` 等 | mV | 原值 | 是 | `≥ 25` | `≥ 40` | `≥ 60` |
| `fast_charge_ratio` | `fast_charge_raw` 等 | ratio | `>1` 时 /100 | 否 | `≥ 0.60` | `≥ 0.75` | `≥ 0.90` |
| `daily_mileage_km` | `daily_mileage_km` 等 | km | 原值 | 否 | `≥ 250` | `≥ 350` | `≥ 450` |

每个槽位状态：`present`（有效实测，含规范值与单位）、`missing`（字段缺失/`null`/空串/`nan` 类空标记）、`invalid`（非数值、非有限、布尔或超出物理区间）。`missing` 与 `invalid` 均不计入该指标基线样本数。

### 4.2 等级与调度路由

| `grade_level` | 中文标签 | 判定要点 | `routing` | `regular_scheduling_allowed` |
| --- | --- | --- | --- | --- |
| `normal` | 正常 | 核心覆盖 ≥3/4 且全部观测在正常带 | `regular_schedule`（常规排班） | `true` |
| `watch` | 关注 | 最差观测带为关注，无灰区歧义 | `routine_inspection`（常规巡检） | `true` |
| `warning` | 预警 | 最差观测带为预警且不处危急灰区 | `priority_inspection`（优先排检） | `false` |
| `critical` | 危急 | 任一指标存在有效危急带实测（缺项不降级） | `immediate_inspection`（立即检修） | `false` |
| `pending_review` | 待复核 | 核心有效数 `< min_core_metrics_for_clear=3`，或核心读数落入 `critical_gray_fraction=0.25` 的预警—危急灰区 | `manual_review`（人工复核） | `false`（`schedule_blocked=true`） |

### 4.3 分级回执 `basis` 关键字段

- `rationale_zh`：中文定级依据与调度动作；
- `rules_fired[]`：`R-CRITICAL-<metric>` / `R-WARNING-<metric>` / `R-WATCH-<metric>` / `R-COVERAGE-GAP` / `R-CRITICAL-GRAY-<metric>` / `R-BASELINE-EXTREME-<metric>` / `R-PENDING-REVIEW`，每条含阈值、实测值与车队 z；
- `observations[]`：逐指标 `status/value/band/gray_zone/zscore_clipped/reason/raw_value`；
- `baselines[]`：逐指标 `count/mean/stddev/min/max/median/missing_count/invalid_count/population_size`；
- `coverage`：`core_present_count/core_total/min_required/core_missing/missing_metrics/invalid_metrics/has_any_measurement`；
- `source_message`：定级所用原始报文快照（补齐合并与审计依据）。
