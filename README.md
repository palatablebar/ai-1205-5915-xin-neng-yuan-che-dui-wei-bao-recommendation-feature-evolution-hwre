> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 新能源车队维保推荐特征演进兼容与冷启兜底 (`ev_maint_feats`)

纯 Python 3.11 标准库实现的新能源车队维保推荐特征流水线引擎，聚焦线上 BMS 健康度特征流与维保特征视图跨代演进兼容、严格历史观测窗防穿越、新车队分层冷启兜底及批单一致数值组装。

## 核心能力

- **多厂商车牌 / VIN / 电芯包别名合并 (`bms_event_normalizer`)**：通过并查集与确定性代表元规则归并多协议标识，乱序输入结果严格一致，并对空输入、损坏数值提供降级保护。
- **跨代 SOH 特征视图兼容 (`soh_schema_adapter`)**：支持 `v1`（归一化分值 / 欧姆内阻 / 百分制快充）与 `v2`（百分制 SOH / 毫欧内阻 / 归一化快充 / 6 段离散分箱）双向标度换算，并校验视图 `config_hash`。
- **在线 Welford 标准化与防未来穿越 (`fleet_zscore_reducer`)**：单趟增量归约规避大基数数值消去及零方差除零异常；严格按 `cutoff_ts` 截断遥测与工单，隔离未来标签泄露。
- **新车队分层冷启兜底 (`new_fleet_coldstart`)**：按车队经验统计 -> 化学体系+气候带+工况队列先验 -> 化学体系+气候带先验 -> 全局先验进行经验贝叶斯收缩；强制校验先验生效区间 `[effective_from, effective_to)` 冲突，并随视图 `config_hash` 变更自动失效缓存。
- **维保特征向量拼批等价 (`service_vector_assembler`)**：组装 12 维维保推荐特征向量与紧迫度评分，确保 `batch=1` 与 `batch=N` 数值差异 `< 1e-6`。
- **SQLite WAL 乐观锁视图演进 (`ev_view_version_db`)**：基于 `BEGIN IMMEDIATE` 事务与 `revision` 乐观锁执行视图演进与回滚，成功后向适配、冷启、凭证模块广播最新 `config_hash`。
- **特征血缘凭证与原子导出 (`ev_feature_receipt`)**：记录冷启路径、Welford 样本数、截断未来工单数及向量摘要，支持 `tempfile + os.replace` 原子 JSON 快照导出。
- **电池遥测缺项维保分级 (`maint_grading`, M8)**：报文逐指标独立解析，单字段缺项/损坏不丢弃同报文其余实测；每个指标的车队基线只统计该指标的有效实测（缺项不计入 n、不置零、不插补）；按绝对阈值分带 + 核心指标覆盖度 + 危急灰区规则定级 `normal/watch/warning/critical/pending_review`（正常/关注/预警/危急/待复核）。证据分不清是否危急时强制 `pending_review` 并进入 `manual_review` 队列、`regular_scheduling_allowed=false`（禁止常规排班）。原报文补齐后以同一 `cutoff_ts` 重新特征更新，在 SQLite WAL `BEGIN IMMEDIATE` 事务内将同一 `(fleet_id, vehicle_id, cutoff)` 的旧分级置为 `superseded` 并由新分级 `superseded_by` 指针衔接；新回执携带逐指标观测、逐指标基线计数、命中规则与中文定级依据，支持原子 JSON 导出。

## 目录结构

- `src/ev_maint_feats/core/`：SQLite WAL 基础设施与原子文件导出工具
- `src/ev_maint_feats/`：8 个物理隔离的功能子包及 `cli.py`、`server.py`（`grading.py` 与 `missing_field_grading/` 为 M8 兼容入口）
- `configs/`：视图默认参数、冷启/截断策略与缺项分级阈值策略 (`maint_grading_policy.json`)
- `sample_data/`：真实车队 BMS 遥测、冷启先验表、脏数据边界样本与缺项分级两阶段故事样本 (`missing_field_grading_cases.json`)
- `tests/`：8 个独立模块单元测试与端到端集成测试

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行标准演示流（含视图 v1->v2 演进与冷启特征打包）
PYTHONPATH=src python3 -m ev_maint_feats.cli demo

# 运行脏数据与降级保护演示流
PYTHONPATH=src python3 -m ev_maint_feats.cli degraded

# 运行缺项遥测维保分级故事流（初报缺项→待复核/实测危急→补齐→同截止点旧分级失效→新依据回执）
PYTHONPATH=src python3 -m ev_maint_feats.cli grade-missing \
  --receipt-out ./var/grade_receipt_snapshot.json

# 启动 HTTP 服务（默认端口 8000，Compose 映射宿主机 18715）
PYTHONPATH=src PORT=8000 EV_DB_PATH=./var/ev_maint_feats.db python3 -m ev_maint_feats.server
```

## 缺项维保分级语义（M8）

调度员在电池遥测缺字段时仍需立即拿到分级，而不是等读数齐全或沿用旧读数：

1. **报文不丢实测**：`maint_grading.partial_parser` 对 6 个分级指标槽位（SOH、DCIR、电芯温差、电芯压差、快充占比、日均里程）逐一解析，状态为 `present / missing / invalid`；任一槽位缺失或损坏只影响该指标，同报文其余有效实测全部进入分级依据与回执。
2. **缺项不进基线**：`baseline.py` 对每个指标单独做 Welford 归约，`count` 只含该指标有效实测，回执同时给出 `missing_count / invalid_count / population_size` 与 `baseline_rule=present_values_only__missing_excluded`。
3. **定级规则与排班约束**：任一实测指标越过绝对危急带 → `critical`（即使其余核心指标缺测，明确实测不被降级）；否则核心安全指标（SOH/DCIR/温差/压差）有效数 `< min_core_metrics_for_clear`（默认 3/4），或核心读数落入预警—危急灰区（`critical_gray_fraction=0.25`）→ `pending_review`（待复核），路由 `manual_review` 且 `regular_scheduling_allowed=false`（禁止常规排班）；覆盖充分时按最差观测带定为 `warning / watch / normal`，分别路由优先排检 / 常规巡检 / 常规排班。
4. **补齐即失效**：分级主键为 `(fleet_id, vehicle_id, cutoff_ts)`，决策 ID 由 `grade_key + 证据摘要 + 策略哈希` 内容寻址。同一截止点再次特征更新且证据变化时，`GradeDecisionWalStore.commit` 在 `BEGIN IMMEDIATE` 事务内把旧活动分级置 `superseded`、写入 `superseded_by` 与时间戳，新分级 `revision+1` 成为 `active`；完全相同的重放幂等，不产生失效。`POST /api/v1/ev/grading/supplement` 还支持把补报字段与原报文快照字段级合并后直接重评。
5. **回执依据**：每条 `GradeDecision.basis` 含中文定级结论、命中规则（阈值/实测值/车队 z）、不确定性原因、逐指标观测（含标度换算与 z-score）、逐指标基线统计与原报文快照；运行结果可经 `receipt_export_path` 原子导出。

## HTTP 接口

- `GET /healthz`：健康检查与当前激活视图摘要
- `GET /routes`：列出可用接口与路径说明
- `POST /api/v1/ev/features/pack`：执行车队特征打包、冷启兜底与血缘凭证写入（响应额外包含 `maint_grading` 缺项分级段）
- `POST /api/v1/ev/grading/evaluate`（别名 `/api/v1/ev/grading/grade`）：对缺项报文执行 M8 分级与同截止点失效
- `POST /api/v1/ev/grading/supplement`：提交原报文补齐字段并以同一截止点重评，返回新分级与被失效旧分级
- `GET /api/v1/ev/grading/decisions/recent`：查询最近分级决策（`limit`、`fleet_id`、`status`）
- `GET /api/v1/ev/grading/decisions/active`：按 `fleet_id/vehicle_id/cutoff_ts` 查询当前活动分级
- `POST /api/v1/ev/view/evolve`：乐观锁演进维保视图版本并广播 `config_hash`
- `POST /api/v1/ev/view/rollback`：回滚视图至指定历史版本并触发关联缓存失效
- `GET /api/v1/ev/receipts/recent`：查询最近的特征包血缘凭证与冷启审计记录

## Docker Compose 部署

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18715/healthz
```
