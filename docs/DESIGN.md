# 系统设计文档 · 整车货源报价线上特征版本兼容与冷启兜底（`freight_bid_feats`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：以 SQLite WAL 持久化维护半开 UTC 区间 Schema 契约版本与 `config_hash` 摘要，传播至跨版本走廊特征桥接、点对点防穿越过滤、Welford 漂移监控、层级冷启 OOD 兜底与批不变特征帧装配，并将版本血缘写入审计台账。
- 使用者与场景：整车货运报价算法工程师在 Schema 升级、冷启新线路上线、未来运单防穿越核验与大偏移传感器异常下验证特征稳定性与缓存一致性。
- **业务对象与输出**：对象：货运司机接单请求特征快照与路线里程 Schema 版本；结果：防穿越版本对齐的货源报价特征帧与新线路冷启兜底包
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| Schema 生效注册中心 · `haul_schema_registry` | 半开 UTC 区间重叠校验、CAS 乐观锁版本切换、`config_hash` 生成与失效广播 | 公开 `service.py` / `contracts.py` | `src/freight_bid_feats/haul_schema_registry/contracts.py` `src/freight_bid_feats/haul_schema_registry/edition_store.py` `src/freight_bid_feats/haul_schema_registry/service.py` | `tests/test_haul_schema_registry.py` |
| 跨版本走廊特征桥接 · `lane_feature_bridge` | 将 `v1` 里程/吨位/路桥费对齐至 `v2` 走廊特征并按 `config_hash` 隔离缓存 | 公开 `service.py` / `contracts.py` | `src/freight_bid_feats/lane_feature_bridge/contracts.py` `src/freight_bid_feats/lane_feature_bridge/corridor_adapter.py` `src/freight_bid_feats/lane_feature_bridge/service.py` | `tests/test_lane_feature_bridge.py` |
| 运单防穿越拦截盾 · `trip_leakage_shield` | 按 `event_ts < request_ts_utc` 截断历史运单并屏蔽发车后字段，支持因果 OOF 编码 | 公开 `service.py` / `contracts.py` | `src/freight_bid_feats/trip_leakage_shield/contracts.py` `src/freight_bid_feats/trip_leakage_shield/pit_filter.py` `src/freight_bid_feats/trip_leakage_shield/service.py` | `tests/test_trip_leakage_shield.py` |
| 路桥费漂移监控 · `toll_drift_detector` | Welford 单趟方差与大偏移/零方差 z-score 标准化、平滑 PSI 分布漂移判定 | 公开 `service.py` / `contracts.py` | `src/freight_bid_feats/toll_drift_detector/contracts.py` `src/freight_bid_feats/toll_drift_detector/welford_psi.py` `src/freight_bid_feats/toll_drift_detector/service.py` | `tests/test_toll_drift_detector.py` |
| 冷启层级兜底器 · `cold_lane_fallback` | `lane -> province_pair -> global` 层级回退、温度校准与 OOD 拒识及哈希缓存失效 | 公开 `service.py` / `contracts.py` | `src/freight_bid_feats/cold_lane_fallback/contracts.py` `src/freight_bid_feats/cold_lane_fallback/hierarchy_prior.py` `src/freight_bid_feats/cold_lane_fallback/service.py` | `tests/test_cold_lane_fallback.py` |
| 报价特征帧装配器 · `bid_feature_assembler` | 空批/全缺失三态安全、独立掩码 `batch=1` vs `batch=8` 批不变性与缓存失效 | 公开 `service.py` / `contracts.py` | `src/freight_bid_feats/bid_feature_assembler/contracts.py` `src/freight_bid_feats/bid_feature_assembler/frame_packer.py` `src/freight_bid_feats/bid_feature_assembler/service.py` | `tests/test_bid_feature_assembler.py` |
| 结算证据报价批装配 · `quote_assembly` | 本线路报价前已完结运单均价入特征、晚到撤回剔除与批内单隔离、冷启依据裁定回执、证据指纹幂等与并发 exactly-once 台账 | 公开 `service.py` / `contracts.py` | `src/freight_bid_feats/quote_assembly/{contracts,evidence,adjudicator,receipt_ledger,service}.py` | `tests/test_quote_batch_assembly.py` |
| 特征血缘审计账本 · `haul_feat_journal` | SQLite WAL 持久化装配帧摘要、`config_hash`、回退统计与防穿越拦截审计 | 公开 `service.py` / `contracts.py` | `src/freight_bid_feats/haul_feat_journal/contracts.py` `src/freight_bid_feats/haul_feat_journal/lineage_ledger.py` `src/freight_bid_feats/haul_feat_journal/service.py` | `tests/test_haul_feat_journal.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 版本生效时间窗重叠控制 (M1) | 新旧 Schema 生效时间重叠或紧邻边界丢失；常见误区：闭区间判定导致边界重叠或随机命中其一 | 半开 UTC 区间 `[valid_from_utc, valid_until_utc)` 校验并拒绝重叠 | `src/freight_bid_feats/haul_schema_registry/edition_store.py:141` | `tests/test_haul_schema_registry.py::TestHaulSchemaRegistry::test_overlapping_window_rejected_and_flagged` |
| 并发更新乐观锁冲突拦截 (M1) | 并发发布 Schema 时旧版本号覆盖新版本号；常见误区：无条件 `INSERT OR REPLACE` 静默覆盖 | SQLite `BEGIN IMMEDIATE` 校验 `expected_revision` CAS 锁 | `src/freight_bid_feats/haul_schema_registry/edition_store.py:127` | `tests/test_haul_schema_registry.py::TestHaulSchemaRegistry::test_optimistic_lock_rejects_stale_revision` |
| 单趟方差归约与零方差保护 (M4) | 特征带 `1e5` 大偏移或常数零方差时 `z-score` 出现 `NaN`；常见误区：`E[x^2]-E[x]^2` 灾难性抵消或直接除以 `0` | 单趟 Welford 中心化递推并将 `eps` 置于 `sqrt(var + eps)` 内 | `src/freight_bid_feats/toll_drift_detector/welford_psi.py:45` | `tests/test_toll_drift_detector.py::TestTollDriftDetector::test_welford_stable_under_large_offset` |
| 时序防穿越与折外隔离 (M3) | 未来运单或发车后结算字段泄密进当前报价特征；常见误区：未做时间戳截断或全量均值聚合导致未来信息穿越 | 严格执行 `event_ts < request_ts_utc` 与因果 OOF 切分并拦截发车后字段 | `src/freight_bid_feats/trip_leakage_shield/pit_filter.py:60` | `tests/test_trip_leakage_shield.py::TestTripLeakageShield::test_rejects_future_and_simultaneous_trip_events` |
| 空集与零正样本安全评测 (M6) | 空请求批次或全缺失样本导致均值/掩码除零崩溃；常见误区：直接求 `sum / len` 引发 `ZeroDivisionError` | 显式区分 `EMPTY_BATCH`、`ALL_MISSING_FEATURES`、`PARTIAL_MISSING_FEATURES` 三态 | `src/freight_bid_feats/bid_feature_assembler/frame_packer.py:117` | `tests/test_bid_feature_assembler.py::TestBidFeatureAssembler::test_empty_batch_returns_explicit_empty_status` |
| 置信度校准与分布外拒识 (M5) | 未校准高置信度误放行 OOD 极端线路样本；常见误区：直接把未缩放 Logit 当置信度且无 OOD 拒识 | 温度缩放降低 ECE 并按 `ood_distance > ood_z_threshold` 显式拒识限幅 | `src/freight_bid_feats/cold_lane_fallback/hierarchy_prior.py:138` | `tests/test_cold_lane_fallback.py::TestColdLaneFallback::test_ood_input_triggers_explicit_rejection_and_caps_confidence` |
| 单条与拼批推理结果一致性 (M6) | `batch=1` 与 `batch=8` 动态补齐输出对同一样本特征漂移；常见误区：跨样本均值/补零混入有效位置改变输出向量 | 逐样本独立计算特征并传递严格有效掩码，屏蔽填充槽位 | `src/freight_bid_feats/bid_feature_assembler/frame_packer.py:143` | `tests/test_bid_feature_assembler.py::TestBidFeatureAssembler::test_batch_one_vs_padded_batch_eight_invariance` |
| 版本与参数变更缓存自动失效 (M2 / M5 / M6) | 上游 Schema 参数变化后下游仍命中陈旧特征缓存；常见误区：缓存仅按 `sample_id` 索引未绑定配置指纹 | 全链路缓存键绑定 `config_hash` 并由注册中心变更自动失效 | `src/freight_bid_feats/lane_feature_bridge/corridor_adapter.py:55` | `tests/test_lane_feature_bridge.py::TestLaneFeatureBridge::test_config_hash_change_invalidates_bridge_cache` |
| 晚到结算撤回与批内隔离 (报价批) | 出帧前到达的撤回价若仍进均值会污染整批特征；单条异常若冒泡会导致同批其余报价无法发出 | 撤回按 `as_of_utc` 可见性与结算 id 整单剔除，线路统计与逐单装配均 try 隔离，失败/拒绝只落本单回执 | `src/freight_bid_feats/quote_assembly/evidence.py`、`service.py` | `tests/test_quote_batch_assembly.py::TestWithdrawalBatchIsolation` |
| 并发重试幂等与台账不重复 (报价批) | 同一批相同证据并发重试可能重复入账、回执漂移；常见误区：先查后插无唯一约束或台账与回执分两事务 | `quote_batch_receipts` 主键幂等键 + 进程内 per-key 锁 + SQLite `BEGIN IMMEDIATE` 双检，回执行与 `haul_audit_log` 帧行同事务原子写入；重放返回冻结回执 | `src/freight_bid_feats/quote_assembly/receipt_ledger.py` | `tests/test_quote_batch_assembly.py::TestIdempotentConcurrentRetry` |

## 4. 核心不变式与一致性约束

- 持久化一致性：每次 Schema 发布在 SQLite WAL 中生成新 `revision_num` 与 SHA-256 `config_hash`，并原子落盘 JSON 快照。
- 批不变性：`batch=1` 与 `batch=8` 补齐批次的 `frame_digest` 与非填充行向量误差严格 `< 1e-6`。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
