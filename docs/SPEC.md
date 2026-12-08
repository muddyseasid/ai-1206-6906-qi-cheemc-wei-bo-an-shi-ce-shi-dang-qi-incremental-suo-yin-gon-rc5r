# 汽车 EMC 微波暗室档期增量索引系统 · 模块契约与数值规格 (`SPEC.md`)

## 1. 通用时间、频段与空值哨兵契约

- **时间窗口表达**：所有排期档期与功放故障/校准撤排窗均以 UTC 整数分钟时间戳表示，严格遵循半开区间 `[start_min, end_min)`，合法窗口必须满足 `start_min < end_min`。两区间 `[s1, e1)` 与 `[s2, e2)` 重叠当且仅当 `s1 < e2 and s2 < e1`。
- **有效频段范围**：`26.0 MHz` 至 `40000.0 MHz`（`26MHz–40GHz`），划分为 12 个标准子频段位图位（bit `0..11`）：
  - `bit 0`: `B01_HF_26_80M` `[26, 80)` MHz
  - `bit 1`: `B02_VHF_80_200M` `[80, 200)` MHz
  - `bit 2`: `B03_UHF_200_400M` `[200, 400)` MHz
  - `bit 3`: `B04_L_400_1000M` `[400, 1000)` MHz
  - `bit 4`: `B05_S_1G_2G` `[1000, 2000)` MHz
  - `bit 5`: `B06_S_2G_3G` `[2000, 3000)` MHz
  - `bit 6`: `B07_C_3G_6G` `[3000, 6000)` MHz
  - `bit 7`: `B08_X_6G_12G` `[6000, 12000)` MHz
  - `bit 8`: `B09_KU_12G_18G` `[12000, 18000)` MHz
  - `bit 9`: `B10_K_18G_26G5` `[18000, 26500)` MHz
  - `bit 10`: `B11_KA_26G5_33G` `[26500, 33000)` MHz
  - `bit 11`: `B12_Q_33G_40G` `[33000, 40000]` MHz
- **空值哨兵清单**：`""`, `"-"`, `"N/A"`, `"NA"`, `"NULL"`, `"NONE"`, `"未知"`, `"未填写"`，解析阶段统一映射为 `None`，严禁被转为 `0` 参与载重或场强统计。

## 2. 模块接口契约与数据结构

1. **`emc_delta_stream`**：输入原始事件列表 `list[dict]` 与别名对列表；输出 `DeltaIngestResult(accepted_events, quarantined_records, deduplicated_count, alias_map, digest)`。冲突键（同 `event_id` 不同负载摘要）进入 `quarantined_records` 并标注 `CONFLICTING_PAYLOAD`。
2. **`band_shield_bitmap`**：输入规范化暗室增量事件；生成 `BitmapSegment(segment_id, generation, config_hash, chamber_masks, load_postings, slot_postings)`，支持多段位图与倒排表归并，并在 `config_hash` 变化时失效本地段缓存。
3. **`amp_fault_revoker`**：接收 `AmpFaultRecord(tombstone_id, chamber_id, amp_unit, start_min, end_min, reason_code, severity, active)`；提供 `is_window_blocked(chamber_id, start_min, end_min)` 与 `filter_available_slots(...)` 判定。
4. **`chamber_slot_search`**：接收 `ChamberSearchQuery(request_id, required_bands, min_freq_mhz, max_freq_mhz, required_load_kg, min_field_vm, target_vector, window_start, window_end, top_k, rrf_k)`；输出 `SearchResponse(results, rrf_k, config_hash, filtered_by_fault)`。
   - **RRF 公式**：$$\text{score}_{\text{RRF}}(d) = \sum_{r \in \{\text{bitmap}, \text{vector}\}} \frac{w_r \cdot \text{ips}(d)}{k + \text{rank}_r(d)}$$，默认 $k = 60$，$\text{ips}(d) = \frac{1}{\max(p(d), 0.05)}$。
5. **`test_fit_calibrator`**：
   - **Welford 增量更新**：$\delta = x - \mu_{n-1}$，$\mu_n = \mu_{n-1} + \delta / n$，$M_{2,n} = M_{2,n-1} + \delta(x - \mu_n)$，$\sigma = \sqrt{M_{2,n} / \max(n, 1) + \varepsilon}$，其中 $\varepsilon = 10^{-8}$。
   - **批不变性容限**：同一暗室候选在单条 `score_single` 与含填充混合批 `score_batch` 中输出的校准分绝对误差 $\le 10^{-9}$。
   - **OOD 拒识规则**：请求频段越出 `[26.0, 40000.0]` MHz、需求场强超出合法区间或归一化马氏/欧氏偏离度超过 `ood_threshold`（默认 `3.5`）时，返回 `ood_rejected=True` 与明确 `reason_code`。
6. **`chamber_gen_vault`**：维护世代指针 `(active_generation, config_hash, tx_seq)`；`commit_generation` 与 `rollback_to_generation` 在 SQLite `BEGIN IMMEDIATE` 事务中验证 `expected_generation`，不匹配则抛出 `StaleGenerationError`（代码 `STALE_GENERATION`）。
7. **`emc_publish_ledger`**：维护不可变序号台账条目 `LedgerReceipt(receipt_id, action, generation, config_hash, chamber_ids, reason_code, created_at)`；支持 `export_snapshot_json(target_path)` 通过 `.tmp` + `fsync` + `os.replace` 原子落盘，并受 `config_hash` 摘要缓存失效控制。合法 `action` 集合为 `PUBLISH`、`REVOKE_PA_FAULT`、`ROLLBACK`、`SEED_INIT`、`EVAL_SNAPSHOT`、`CORRECT_WITHDRAWAL`。撤排发布凭证的 `detail` 必须注明 `withdrawal_fingerprint`（`WD-FP-<sha256:16>`，由撤排批次的 `tombstone_id/chamber_id/amp_unit/start_min/end_min/reason_code` 规范化排序后哈希得到）、`tombstone_ids`、`withdrawal_tombstones` 与 `base_generation`；纠正发版凭证同样回注该指纹与 `correction_strategy`（`LOCAL_PATCH` / `FULL_REPLAY_ROLLBACK`）。
8. **`emc_search_eval`**：计算 `Recall@K` 与 `NDCG@K`：
   - 当查询相关集合为空时，返回 `Recall@K = 0.0`、`NDCG@K = 0.0` 并标记状态 `EMPTY_RELEVANT`；
   - 当检索命中列表为空时，标记 `EMPTY_RETRIEVED` 并返回 `0.0`；
   - 当理想排序收益 `IDCG@K == 0` 时，标记 `ALL_ZERO_GAINS` 并返回 `0.0`。
9. **`withdrawal_correction`**（错误撤排纠正与策略裁决）：
   - `compute_withdrawal_fingerprint(tombstones)` 输出与批次顺序无关、内容敏感的撤排指纹；`alias_map_digest(alias_map)` 输出生效版频段别名表指纹 `ALIAS-<sha256:16>`。
   - `WithdrawalCorrectionPlanner.plan(...)` 依据指纹解析原始撤排发版单/快照，计算受影响 `tombstone_ids`、`affected_chamber_ids`、与撤排窗半开重叠的 `affected_slots`、受影响标准频段等价类 `affected_band_codes`，以及撤排版与生效版别名类集合差异 `alias_drift_classes` 和 `later_generations`。
   - 裁决阈值（`configs/emc_policy.json` 的 `correction` 段，默认 `max_local_tombstones=2`、`max_local_chambers=1`、`max_local_slots=2`、`max_local_alias_classes=3`）全部满足且无别名漂移时决策 `LOCAL_PATCH`（局部修补：在当前生效世代仅移除指纹批次墓碑、保留全部后来档期、按生效别名表重建整段位图倒排）；任一阈值越界、别名映射漂移或指纹无法解析时决策 `FULL_REPLAY_ROLLBACK`（先把指针 `ROLLBACK` 到撤排前 `base_generation`，再沿 `later_generations` 重放持久化增量与别名谱系，并以“当前累计快照 − 错误批次墓碑”重建墓碑集，作为**新的单调世代**发版）。`strategy` 可显式指定 `local_patch`/`full_replay_rollback`（接受 `local`/`full`/`局部修补`/`整版回退` 等别名），此时 `forced=true` 并保留越界原因。
   - 纠正结果 `CorrectionPlan.to_dict()` / 编排器 `correct_erroneous_withdrawal(...)` 返回 `decision`、`strategy`、`reasons`、`plan.scope`、`commit`、`release_order`、`rollback`、`replay` 与 `alignment.before/after`（对受影响窗口真实召回探针的 `recalled`/`filtered_out` 对齐证据）。
10. **持久化幂等与世代不可变**：
    - `delta_dedup_log(event_id PRIMARY KEY, payload_digest, chamber_id, recorded_at)` 为跨重启增量幂等台账：同一 `event_id` 且 `payload_digest` 相同的重放只计 `deduplicated_count`、不产生新世代；同 `event_id` 不同摘要进入 `quarantined_records` 并标注 `CONFLICTING_PAYLOAD`，新内容绝不覆盖已记录负载。
    - `generation_snapshots` 每次发布持久化 `alias_map_json`（该世代生效的完整别名归并表）、`delta_events_json`（已规范化增量，供重放）与 `lineage_json`。世代号按 `MAX(generation)+1` 单调分配，快照写入使用普通 `INSERT`（禁止 `INSERT OR REPLACE`）；回滚只移动 `generation_pointer`，历史世代与历史档期永不删除或覆盖。
    - 检索的频段别名解析始终使用**当前生效世代**持久化的 `alias_map` 重建的 `BandAliasResolver`（重启引导、`rollback_generation`、纠正发版后均同步切换），搜索响应附带 `alias.alias_map_digest` 与 `resolved_required_bands`。

## 3. 退化与错误原因码表

| 原因码 | 所属模块 | 触发条件 |
|---|---|---|
| `INVALID_WINDOW` | `amp_fault_revoker` | 窗口起止时间不满足 `start_min < end_min` |
| `AMP_PA_FAULT` | `amp_fault_revoker` | 功放过温/驻波比超限故障撤排窗口命中 |
| `CAL_EXPIRED` | `amp_fault_revoker` | 功放校准证书超过有效半开时间窗 |
| `CONFLICTING_PAYLOAD` | `emc_delta_stream` | 同 `event_id` 重复投递但关键字段摘要不一致 |
| `MISSING_CHAMBER_ID` | `emc_delta_stream` | 暗室编号为空或命中空值哨兵 |
| `OOD_FREQUENCY_BAND` | `test_fit_calibrator` | 请求频率低于 `26 MHz` 或高于 `40 GHz` |
| `OOD_FEATURE_DISTANCE` | `test_fit_calibrator` | 特征偏离参考基线距离超过 `ood_threshold` |
| `STALE_GENERATION` | `chamber_gen_vault` | 提交或回滚传入的 `expected_generation` 落后于当前生效世代 |
| `ROLLBACK_TARGET_NOT_FOUND` | `chamber_gen_vault` | 回滚目标世代不存在或已被清理 |
| `CORRECTION_SCOPE_UNRESOLVED` | `withdrawal_correction` / 编排器 | 撤排指纹在台账、快照与活墓碑中均无法解析出精确批次，拒绝盲目修补 |
| `CORRECTION_SCOPE_TOMBSTONES_WIDE` | `withdrawal_correction` | 指纹批次墓碑数超过 `max_local_tombstones`，局部修补范围过大 |
| `CORRECTION_SCOPE_CHAMBERS_WIDE` | `withdrawal_correction` | 受影响暗室数超过 `max_local_chambers` |
| `CORRECTION_SCOPE_SLOTS_WIDE` | `withdrawal_correction` | 与撤排窗重叠的受影响档期段数超过 `max_local_slots` |
| `CORRECTION_ALIAS_SCOPE_WIDE` | `withdrawal_correction` | 受影响标准频段别名等价类数超过 `max_local_alias_classes`，局部重建难以保证别名与索引一致 |
| `CORRECTION_ALIAS_MAP_DRIFT` | `withdrawal_correction` | 撤排版与生效版在受影响别名类上出现代表元重根/映射漂移 |
| `CORRECTION_STRATEGY_EXPLICIT_OVERRIDE` | `withdrawal_correction` | 调用方显式指定 `local_patch`/`full_replay_rollback`，覆盖自动裁决（越界原因仍保留） |
| `GENERATION_ALREADY_EXISTS` | `wal_store` | 单调世代分配被破坏或尝试复用历史世代号，禁止覆盖历史快照 |
| `EMPTY_RELEVANT` / `EMPTY_RETRIEVED` | `emc_search_eval` | 评测查询无相关暗室或检索结果集为空 |
