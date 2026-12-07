> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# freight_bid_feats — 整车货源报价线上特征版本兼容与冷启兜底

纯 Python 3.11 标准库实现的整车货源报价特征工程与冷启兜底服务（CLI + ThreadingHTTPServer + SQLite WAL 持久化台账）。

## 核心能力

- **Schema 生效窗口与乐观锁 (`haul_schema_registry`)**：半开 UTC 区间 `[valid_from_utc, valid_until_utc)` 重叠检验、`expected_revision` CAS 乐观锁与确定性 `config_hash` 计算。
- **跨版本特征桥接 (`lane_feature_bridge`)**：将 `v1` 里程/吨位/过路费快照对齐至 `v2` 走廊归一化向量，并按 `config_hash` 自动失效本地缓存。
- **时序防穿越拦截 (`trip_leakage_shield`)**：严格按 `event_ts < request_ts_utc` 截断历史运单并拦截 `actual_unload_ts` 等发车后字段，支持因果 Out-Of-Fold 均值计算。
- **数值稳定漂移监控 (`toll_drift_detector`)**：基于 Welford 单趟方差与偏移免疫算法（`1e5` 偏移及常数特征零除保护）与平滑 PSI 监控路桥费分布漂移。
- **多级冷启与 OOD 兜底 (`cold_lane_fallback`)**：按 `lane -> province_pair -> global` 层级回退，结合温度缩放置信度校准与 OOD 拒识门限。
- **批不变特征帧装配 (`bid_feature_assembler`)**：处理空批/全缺失/部分缺失三态安全，保证 `batch=1` 与 `batch=8` 动态补齐输出严格一致。
- **结算证据驱动的整车报价批装配 (`quote_assembly`)**：历史均价只取**本线路、报价前已完结**运单（严格 `completed_ts < quote_ts`），撤回记录按出帧时钟 `as_of_utc` 可见性剔除晚到撤回价且单条失败/拒识不阻断同批其余报价；历史价不足时按 `lane -> province_pair -> global` 裁定冷启依据并在回执中给出机器码与中文依据；同一批相同结算证据经 `Idempotency-Key`/证据指纹幂等，并发重试回执逐字一致、`quote_batch_receipts` 与 `haul_audit_log` 原子只入账一次。
- **SQLite WAL 血缘审计 (`haul_feat_journal`)**：记录每次装配帧摘要、`config_hash`、回退计数与穿越拦截次数。

## 快速运行

```bash
# 单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# CLI 演示与退化测试
PYTHONPATH=src python3 -m freight_bid_feats.cli demo
PYTHONPATH=src python3 -m freight_bid_feats.cli degraded

# 结算证据报价批装配（历史均价/晚到撤回/冷启裁定/幂等回执）
PYTHONPATH=src python3 -m freight_bid_feats.cli quote-batch \
  --input-json sample_data/quote_batch_evidence.json
PYTHONPATH=src python3 -m freight_bid_feats.cli quote-batch   # 省略 --input-json 时使用内置样例

# 启动 HTTP 服务（默认端口 8000，Compose 映射 18513）
PYTHONPATH=src PORT=18513 python3 -m freight_bid_feats.server
```

报价批接口：`POST /v1/quotes/batch`（别名 `/v1/quotes/assemble`、`/v1/quote/assemble`、`/v1/features/quote-batch`），请求体含 `bids`、`settlements`、`withdrawals`、`quote_ts_utc`、`as_of_utc`，可用 `idempotency_key` 或 `Idempotency-Key` 头做并发幂等；返回体即回执 `receipt`（内含模型可用的 6 维 `frame`、逐单 `bid_receipts` 依据与 `lane_price_stats` 过滤审计）。Python 入口：`FreightFeatureEngine.assemble_quote_batch(payload)` 或 `QuoteBatchAssemblyService.assemble_batch(payload)`。
