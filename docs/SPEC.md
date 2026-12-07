# 规格契约 · freight_bid_feats

## 1. 输入输出数据结构契约

- **`LegacyHaulSnapshot`** (`src/freight_bid_feats/lane_feature_bridge/contracts.py`)
  - 输入字段：`sample_id` (`str`), `lane_code` (`str`), `province_pair` (`str`), `request_ts_utc` (`ISO-8601 UTC`), `schema_version` (`"v1" | "v2"`), `distance_km` (`float | None`), `cargo_tons` (`float | None`), `axle_count` (`int | None`), `estimated_toll_yuan` (`float | None`), `historical_events` (`tuple[dict]`), `metadata` (`dict`)。
  - 空值哨兵：`None`、`""`、`"N/A"` 统一归一化为 `None`，不参与均值/方差求和。
- **`AssembledBidFrame`** (`src/freight_bid_feats/bid_feature_assembler/contracts.py`)
  - 特征向量维度：`6` 维 `tuple[float, ...]`，依次对应 `(norm_distance_km, ton_km_density, axle_load_ratio, toll_per_km, corridor_bin_idx, lane_prior_rate)`。
  - 掩码约定：`validity_mask` 为等长 `6` 维整数元组（`1` 表示观测有效，`0` 表示缺失或填充槽位）；填充槽位 `is_padding=True` 恒置全 `0.0` 与全 `0` 掩码。
  - 批状态三态：`VALID_FRAME`、`EMPTY_BATCH`、`ALL_MISSING_FEATURES`、`PARTIAL_MISSING_FEATURES`。

## 2. 核心数学公式与数值容限

1. **跨版本走廊归一化 (`lane_feature_bridge`)**：
   - `norm_distance_km = distance_km / corridor_bins[-1]`
   - `ton_km_density = log1p((cargo_tons / tonnage_scale) * distance_km) / log1p(corridor_bins[-1])`
   - `axle_load_ratio = (cargo_tons / axle_count) / (tonnage_scale / 4.0)`
   - `toll_per_km = (estimated_toll_yuan * toll_multiplier) / distance_km`
2. **Welford 单趟方差与偏移免疫 (`toll_drift_detector`)**：
   - 递推更新：`delta = x - mean_prev`, `mean = mean_prev + delta / k`, `m2 += delta * (x - mean)`；方差 `var = max(0.0, m2 / n)`。
   - 标准化分母：`stddev = sqrt(var + eps)`，默认 `eps = 1e-8`，在 `1e5` 大偏移或零方差常数序列下不产生 `NaN/Inf`。
3. **温度缩放置信度与 OOD 距离 (`cold_lane_fallback`)**：
   - 标准化距离 `d_ood = sqrt(mean(z_i^2))`，当 `d_ood > ood_z_threshold` 时置 `ood_rejected=True` 并将 `calibrated_confidence` 限制在 `<= 0.25`。
4. **批不变性容限**：`batch=1` 与 `batch=8` 动态补齐对同一样本特征向量误差 `< 1e-6`，且 `frame_digest` 完全一致。

## 3. 退化样本原因码

| 状态/原因码 | 触发条件 | 下游处理 |
|---|---|---|
| `EMPTY_BATCH` | 请求列表为空或全部为填充槽位 | 返回 0 样本安全帧并落盘审计 |
| `ALL_MISSING_FEATURES` | 全部观测字段缺失或非有限数值 | 保持 `validity_mask` 观测位全 0 并触发冷启基线 |
| `SCHEMA_WINDOW_OVERLAP` | 新版 UTC `[valid_from, valid_until)` 与现存版本相交 | 拒绝发布并返回冲突版本列表 |
| `STALE_REVISION_CONFLICT` | `expected_revision` 与当前数据库游标不匹配 | SQLite `BEGIN IMMEDIATE` 事务回滚，返回 HTTP 409 |
| `OOD_REJECTED_*` | `ood_distance > ood_z_threshold` | 标记拒识并下调校准置信度 |
| `HISTORICAL_LANE_AVERAGE` | 本线路合格（已完结、报价前、未撤回）运单 ≥ `min_lane_history_samples`（默认 1） | 历史均价折合元/km 写入第 6 槽 `lane_prior_rate`，掩码置 1，回执载明均价与过滤计数 |
| `COLD_START_PROVINCE_PAIR` / `COLD_START_GLOBAL` / `COLD_START_LANE_PRIOR` | 线路合格历史不足，层级回退命中对应先验 | 以冷启先验填充第 6 槽，回执 `basis_description` 写清层级、key、样本量/置信度与原因码 |
| `COLD_START_*_OOD_REJECTED` | 冷启依据同时触发 OOD 门限 | 帧照常交付但 `ood_rejected=true`、置信度限幅 ≤0.25，回执提示模型降权 |
| `COLD_START_DENIED_NO_BASIS` | 请求策略 `cold_start_enabled=false` 且历史不足 | 该单不出帧（`FRAME_DENIED`），同批其余单照常装配，批状态 `PARTIAL` |
| `BID_PROCESSING_FAILED` | 单条报价输入不可处理（如非法数值） | 异常隔离为该单失败回执，不中断整批；批状态 `PARTIAL` |
| `IDEMPOTENCY_KEY_CONFLICT` | 同一 `idempotency_key` 携带不同证据摘要 | HTTP 409；不写入任何新台账 |

## 4. 结算证据报价批契约 (`quote_assembly`)

- **请求**（`POST /v1/quotes/batch` 或 `FreightFeatureEngine.assemble_quote_batch`）：
  - 批级：`batch_id`、`quote_ts_utc`（报价截止，缺省取最早 bid 时间/出帧时钟）、`as_of_utc`（出帧证据可见时钟，缺省为服务当前 UTC）、`idempotency_key`（亦可由 `Idempotency-Key` 头传入；缺省取请求体规范化 SHA-256）、`min_lane_history_samples`（默认 1）、`cold_start_enabled`（默认 true）、`pad_to_batch`。
  - `bids[]`：与 `LegacyHaulSnapshot` 同构（`bid_id` 兼作 `sample_id`、`lane_code`、`province_pair`、时间戳、里程/吨位/轴数/路桥费）。
  - `settlements[]`：`settlement_id`（兼容 `waybill_id/event_id`）、`lane_code`、`status`（`completed/settled/closed/finished/已完结/已结算…` 与 `in_transit/pending/已取消…`）、`completed_at_utc`（兼容 `finished_at_utc/event_ts_utc`）、`settled_amount_yuan`（兼容 `settled_rate_yuan/amount_yuan`）、可选 `distance_km`。
  - `withdrawals[]`：`withdrawal_id`、`settlement_id`（指向被撤回结算）、`withdrawn_at_utc`（兼容 `arrived_at_utc/created_at_utc`）、`reason`。
- **历史均价口径**：对每个 bid 线路，仅保留 `lane_code` 精确相等、状态已完结（或 `is_completed=true`）、`completed_at_utc < quote_ts_utc`（严格半开，等号排除）、价格为有限正数的结算；`withdrawn_at_utc <= as_of_utc` 的撤回所指结算整单剔除（晚到撤回在出帧前可见即生效；晚于 `as_of_utc` 的撤回本批不可见）。均价 `average_price_yuan = mean(金额)`；特征槽 `lane_prior_rate` 使用 `mean(金额/距离)`（每单距离可用时）或 `均价 / 该批该线路首单里程`。
- **回执 `QuoteBatchReceipt`**：`receipt_status`（`BATCH_RECEIPT_ISSUED/PARTIAL/EMPTY/FAILED`）、`frame`（完整 `AssembledBidFrame`）、`frame_digest`、`bid_receipts[]`（每单 `status/basis_code/basis_description/historical_average_price_yuan/historical_sample_count/cold_start/feature_row/error_*`）、`lane_price_stats[]`（含各排除计数与合格 id）、`withdrawal_audit`（可见/不可见/孤儿撤回）、`counts`、`journal_entry`、`idempotency_key`、`evidence_digest`。
- **幂等与台账**：`quote_batch_receipts.idempotency_key` 为主键；首请求在单个 `BEGIN IMMEDIATE` 事务内同写回执行与 `haul_audit_log` 帧行（原子 exactly-once）。并发重试命中同一 key+证据时返回已持久化回执（深相等），台账计数恒为 1；同 key 不同证据返回 `IDEMPOTENCY_KEY_CONFLICT`（HTTP 409）。
