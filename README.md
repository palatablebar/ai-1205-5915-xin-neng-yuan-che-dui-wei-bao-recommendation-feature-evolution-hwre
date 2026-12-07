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

## 目录结构

- `src/ev_maint_feats/core/`：SQLite WAL 基础设施与原子文件导出工具
- `src/ev_maint_feats/`：7 个物理隔离的功能子包及 `cli.py`、`server.py`
- `configs/`：视图默认参数与冷启/截断策略配置
- `sample_data/`：真实车队 BMS 遥测、冷启先验表与脏数据边界样本
- `tests/`：7 个独立模块单元测试与端到端集成测试

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行标准演示流（含视图 v1->v2 演进与冷启特征打包）
PYTHONPATH=src python3 -m ev_maint_feats.cli demo

# 运行脏数据与降级保护演示流
PYTHONPATH=src python3 -m ev_maint_feats.cli degraded

# 启动 HTTP 服务（默认端口 8000，Compose 映射宿主机 18715）
PYTHONPATH=src PORT=8000 EV_DB_PATH=./var/ev_maint_feats.db python3 -m ev_maint_feats.server
```

## HTTP 接口

- `GET /healthz`：健康检查与当前激活视图摘要
- `GET /routes`：列出可用接口与路径说明
- `POST /api/v1/ev/features/pack`：执行车队特征打包、冷启兜底与血缘凭证写入
- `POST /api/v1/ev/view/evolve`：乐观锁演进维保视图版本并广播 `config_hash`
- `POST /api/v1/ev/view/rollback`：回滚视图至指定历史版本并触发关联缓存失效
- `GET /api/v1/ev/receipts/recent`：查询最近的特征包血缘凭证与冷启审计记录

## Docker Compose 部署

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18715/healthz
```
