# 架构与核心设计 · freight_bid_feats — 整车货源报价线上特征版本兼容与冷启兜底

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：以 SQLite WAL 持久化维护半开 UTC 区间 Schema 契约版本与 `config_hash` 摘要，传播至跨版本走廊特征桥接、点对点防穿越过滤、Welford 漂移监控、层级冷启 OOD 兜底与批不变特征帧装配，并将版本血缘写入审计台账。
- **业务场景**：整车货运报价算法工程师在 Schema 升级、冷启新线路上线、未来运单防穿越核验与大偏移传感器异常下验证特征稳定性与缓存一致性。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `haul_schema_registry` | 半开 UTC 区间重叠校验、CAS 乐观锁版本切换、`config_hash` 生成与失效广播 | `src/freight_bid_feats/haul_schema_registry/contracts.py` `src/freight_bid_feats/haul_schema_registry/edition_store.py` `src/freight_bid_feats/haul_schema_registry/service.py` | `tests/test_haul_schema_registry.py` |
| `lane_feature_bridge` | 将 `v1` 里程/吨位/路桥费对齐至 `v2` 走廊特征并按 `config_hash` 隔离缓存 | `src/freight_bid_feats/lane_feature_bridge/contracts.py` `src/freight_bid_feats/lane_feature_bridge/corridor_adapter.py` `src/freight_bid_feats/lane_feature_bridge/service.py` | `tests/test_lane_feature_bridge.py` |
| `trip_leakage_shield` | 按 `event_ts < request_ts_utc` 截断历史运单并屏蔽发车后字段，支持因果 OOF 编码 | `src/freight_bid_feats/trip_leakage_shield/contracts.py` `src/freight_bid_feats/trip_leakage_shield/pit_filter.py` `src/freight_bid_feats/trip_leakage_shield/service.py` | `tests/test_trip_leakage_shield.py` |
| `toll_drift_detector` | Welford 单趟方差与大偏移/零方差 z-score 标准化、平滑 PSI 分布漂移判定 | `src/freight_bid_feats/toll_drift_detector/contracts.py` `src/freight_bid_feats/toll_drift_detector/welford_psi.py` `src/freight_bid_feats/toll_drift_detector/service.py` | `tests/test_toll_drift_detector.py` |
| `cold_lane_fallback` | `lane -> province_pair -> global` 层级回退、温度校准与 OOD 拒识及哈希缓存失效 | `src/freight_bid_feats/cold_lane_fallback/contracts.py` `src/freight_bid_feats/cold_lane_fallback/hierarchy_prior.py` `src/freight_bid_feats/cold_lane_fallback/service.py` | `tests/test_cold_lane_fallback.py` |
| `bid_feature_assembler` | 空批/全缺失三态安全、独立掩码 `batch=1` vs `batch=8` 批不变性与缓存失效 | `src/freight_bid_feats/bid_feature_assembler/contracts.py` `src/freight_bid_feats/bid_feature_assembler/frame_packer.py` `src/freight_bid_feats/bid_feature_assembler/service.py` | `tests/test_bid_feature_assembler.py` |
| `quote_assembly` | 结算证据驱动的报价批装配：本线路报价前已完结均价入特征、晚到撤回剔除与批内隔离、冷启依据裁定回执、证据指纹幂等与并发重试台账 exactly-once | `src/freight_bid_feats/quote_assembly/contracts.py` `src/freight_bid_feats/quote_assembly/evidence.py` `src/freight_bid_feats/quote_assembly/adjudicator.py` `src/freight_bid_feats/quote_assembly/receipt_ledger.py` `src/freight_bid_feats/quote_assembly/service.py` | `tests/test_quote_batch_assembly.py` |
| `haul_feat_journal` | SQLite WAL 持久化装配帧摘要、`config_hash`、回退统计与防穿越拦截审计 | `src/freight_bid_feats/haul_feat_journal/contracts.py` `src/freight_bid_feats/haul_feat_journal/lineage_ledger.py` `src/freight_bid_feats/haul_feat_journal/service.py` | `tests/test_haul_feat_journal.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | M1：新旧 Schema 生效时间重叠或紧邻边界丢失：半开 UTC 区间 `[valid_from_utc, valid_until_utc)` 校验并拒绝重叠 | `src/freight_bid_feats/haul_schema_registry/edition_store.py:141` | `tests/test_haul_schema_registry.py::TestHaulSchemaRegistry::test_overlapping_window_rejected_and_flagged` |
| INV-02 | M1：并发发布 Schema 时旧版本号覆盖新版本号：SQLite `BEGIN IMMEDIATE` 校验 `expected_revision` CAS 锁 | `src/freight_bid_feats/haul_schema_registry/edition_store.py:127` | `tests/test_haul_schema_registry.py::TestHaulSchemaRegistry::test_optimistic_lock_rejects_stale_revision` |
| INV-03 | M4：特征带 `1e5` 大偏移或常数零方差时 `z-score` 出现 `NaN`：单趟 Welford 中心化递推并将 `eps` 置于 `sqrt(var + eps)` 内 | `src/freight_bid_feats/toll_drift_detector/welford_psi.py:45` | `tests/test_toll_drift_detector.py::TestTollDriftDetector::test_welford_stable_under_large_offset` |
| INV-04 | M3：未来运单或发车后结算字段泄密进当前报价特征：严格执行 `event_ts < request_ts_utc` 与因果 OOF 切分并拦截发车后字段 | `src/freight_bid_feats/trip_leakage_shield/pit_filter.py:60` | `tests/test_trip_leakage_shield.py::TestTripLeakageShield::test_rejects_future_and_simultaneous_trip_events` |
| INV-05 | M6：空请求批次或全缺失样本导致均值/掩码除零崩溃：显式区分 `EMPTY_BATCH`、`ALL_MISSING_FEATURES`、`PARTIAL_MISSING_FEATURES` 三态 | `src/freight_bid_feats/bid_feature_assembler/frame_packer.py:117` | `tests/test_bid_feature_assembler.py::TestBidFeatureAssembler::test_empty_batch_returns_explicit_empty_status` |
| INV-06 | M5：未校准高置信度误放行 OOD 极端线路样本：温度缩放降低 ECE 并按 `ood_distance > ood_z_threshold` 显式拒识限幅 | `src/freight_bid_feats/cold_lane_fallback/hierarchy_prior.py:138` | `tests/test_cold_lane_fallback.py::TestColdLaneFallback::test_ood_input_triggers_explicit_rejection_and_caps_confidence` |
| INV-07 | M6：`batch=1` 与 `batch=8` 动态补齐输出对同一样本特征漂移：逐样本独立计算特征并传递严格有效掩码，屏蔽填充槽位 | `src/freight_bid_feats/bid_feature_assembler/frame_packer.py:143` | `tests/test_bid_feature_assembler.py::TestBidFeatureAssembler::test_batch_one_vs_padded_batch_eight_invariance` |
| INV-08 | M2 / M5 / M6：上游 Schema 参数变化后下游仍命中陈旧特征缓存：全链路缓存键绑定 `config_hash` 并由注册中心变更自动失效 | `src/freight_bid_feats/lane_feature_bridge/corridor_adapter.py:55` | `tests/test_lane_feature_bridge.py::TestLaneFeatureBridge::test_config_hash_change_invalidates_bridge_cache` |
| INV-09 | 报价历史均价穿越/串线：均价只统计同线路、`completed_at < quote_ts` 的已完结结算，边界等号排除，非完结/缺时间/负价剔除 | `src/freight_bid_feats/quote_assembly/evidence.py` (`build_lane_price_stats`) | `tests/test_quote_batch_assembly.py::TestEvidenceFiltering::test_only_same_lane_completed_before_quote_count` |
| INV-10 | 出帧前晚到的结算撤回污染本批且拖垮整批：`as_of_utc` 前可见撤回按结算 id 整单剔除，撤回价不进均值/特征；逐单 try 隔离，其余报价照常出帧，回执含过滤明细 | `src/freight_bid_feats/quote_assembly/evidence.py` + `service.py` | `tests/test_quote_batch_assembly.py::TestWithdrawalBatchIsolation::test_withdrawn_price_excluded_but_other_bids_still_issued` |
| INV-11 | 历史价不足时无依据出帧或回执说不清依据：逐单裁定历史均值/层级冷启/拒识/拒绝，回执 `basis_code`+中文依据+冷启快照；同证据并发重试幂等，`quote_batch_receipts` 主键 + `BEGIN IMMEDIATE` 同事务写 `haul_audit_log`，台账只入账一次 | `src/freight_bid_feats/quote_assembly/adjudicator.py` `receipt_ledger.py` | `tests/test_quote_batch_assembly.py::TestIdempotentConcurrentRetry::test_concurrent_same_evidence_returns_identical_receipt_and_one_ledger_row` |
