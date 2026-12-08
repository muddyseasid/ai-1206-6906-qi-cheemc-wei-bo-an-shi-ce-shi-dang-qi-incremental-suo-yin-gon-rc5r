# 汽车 EMC 微波暗室测试档期增量索引与功放故障撤排回滚系统 · 设计文档

## 1. 项目定位与核心目标

- **应用领域**：AI/ML - 搜索与推荐（面向工业测试资源检索与在线索引管理）。
- **工程定位**：采用 Python 3.11 纯标准库实现的汽车 EMC 微波暗室档期增量索引、多路检索召回、稳健适配校准与世代快照回滚后端系统，配套 SQLite WAL 事务持久化与 `ThreadingHTTPServer` JSON API。
- **目标场景**：车企 EMC 测试工程师提交整车或高压部件测试排期请求与暗室增量流，系统构建 26MHz–40GHz 频段屏蔽位图与转台载重倒排段，在功放（PA）故障或校准过期时即时施加半开窗口墓碑撤排并支持世代指针原子回滚，最终输出一致性可预约暗室世代快照与撤排回滚凭证。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `emc_delta_stream` | 增量流解析、空值哨兵清洗、幂等去重与频段别名代表元归并 | `CLI ingest` / `POST /api/delta/ingest` | `src/anechoic_lab_index/emc_delta_stream/service.py` | `tests/test_emc_delta_stream.py` |
| `band_shield_bitmap` | 26MHz–40GHz 屏蔽位图与转台载重倒排增量段构建、合并与失效 | `POST /api/bitmap/build` | `src/anechoic_lab_index/band_shield_bitmap/service.py` | `tests/test_band_shield_bitmap.py` |
| `amp_fault_revoker` | 功放故障/校准过期撤排墓碑管理与严格半开区间 `[start, end)` 过滤 | `CLI revoke` / `POST /api/revoker/apply` | `src/anechoic_lab_index/amp_fault_revoker/service.py` | `tests/test_amp_fault_revoker.py` |
| `chamber_slot_search` | 位图结构匹配与暗室工况向量多路召回、RRF/IPS 融合与冲突过滤 | `CLI search` / `POST /api/search/query` | `src/anechoic_lab_index/chamber_slot_search/service.py` | `tests/test_chamber_slot_search.py` |
| `test_fit_calibrator` | Welford 在线稳健打分、单条与拼批一致性评分及非法频段 OOD 拒识 | `POST /api/calibrator/score` | `src/anechoic_lab_index/test_fit_calibrator/service.py` | `tests/test_test_fit_calibrator.py` |
| `chamber_gen_vault` | 世代指针推进/回退、SQLite WAL 乐观锁提交与配置哈希广播失效 | `CLI rollback` / `POST /api/vault/commit` | `src/anechoic_lab_index/chamber_gen_vault/service.py` | `tests/test_chamber_gen_vault.py` |
| `emc_publish_ledger` | 发布/撤排/回滚凭证台账记录与 `os.replace` 原子 JSON 导出 | `GET /api/ledger/receipts` / `POST /api/ledger/export` | `src/anechoic_lab_index/emc_publish_ledger/service.py` | `tests/test_emc_publish_ledger.py` |
| `emc_search_eval` | Recall@K / NDCG@K 离线评测与零相关集/空命中除零安全处理 | `CLI eval` / `POST /api/eval/run` | `src/anechoic_lab_index/emc_search_eval/service.py` | `tests/test_emc_search_eval.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 同一频段多别名乱序传入 | 插入顺序不同导致规范频段归并分裂或丢失 | 并查集构建等价类并按词典序/中心频率最小标准码选举唯一代表元 | `src/anechoic_lab_index/emc_delta_stream/service.py` | `tests/test_emc_delta_stream.py::TestEmcDeltaStream::test_alias_canonicalization_order_invariant` |
| 相邻测试档期与维修窗衔接 | 闭区间判定将 `[10:00, 12:00)` 与 `[12:00, 14:00)` 误判为冲突 | 全链路统一采用半开区间 `[start, end)` 与 `a.start < b.end and b.start < a.end` 判定 | `src/anechoic_lab_index/amp_fault_revoker/service.py` | `tests/test_amp_fault_revoker.py::TestAmpFaultRevoker::test_half_open_adjacent_windows_do_not_conflict` |
| 并发请求提交陈旧世代号 | 旧版本增量覆盖已生效的撤排或新世代快照 | SQLite WAL `BEGIN IMMEDIATE` 事务核对 `expected_generation` 并拒绝过期写入 | `src/anechoic_lab_index/chamber_gen_vault/service.py` | `tests/test_chamber_gen_vault.py::TestChamberGenVault::test_stale_generation_commit_rejected` |
| 暗室大偏置或零方差特征评分 | `E[x^2]-E[x]^2` 相消出现负方差或常数特征除零 | 单趟 Welford 在线累积均值与 `M2`，并在 `sqrt(var + eps)` 内部加入稳定项 | `src/anechoic_lab_index/test_fit_calibrator/service.py` | `tests/test_test_fit_calibrator.py::TestTestFitCalibrator::test_welford_zero_variance_and_large_offset` |
| 多路召回分数量纲悬殊 | 规则分（0–100）与余弦相似度（-1–1）直接相加导致单路垄断 | 采用 RRF 秩倒数融合并支持 IPS 位置倾向纠偏，屏蔽单路线性放缩影响 | `src/anechoic_lab_index/chamber_slot_search/service.py` | `tests/test_chamber_slot_search.py::TestChamberSlotSearch::test_rrf_scale_invariance` |
| 动态拼批填充污染单条得分 | 批内统计或填充行改变目标暗室的适配分 | 推理阶段锁定校准基线统计量并按有效掩码逐条独立计算 | `src/anechoic_lab_index/test_fit_calibrator/service.py` | `tests/test_test_fit_calibrator.py::TestTestFitCalibrator::test_batch_invariance_with_padding` |
| 配置变更后沿用旧索引与台账缓存 | 策略更新后仍返回陈旧世代位图、搜索计划或台账摘要 | 世代与策略变更时计算 SHA-256 `config_hash` 并广播失效三个下游模块缓存 | `src/anechoic_lab_index/chamber_gen_vault/service.py` | `tests/test_chamber_gen_vault.py::TestChamberGenVault::test_config_hash_broadcast_invalidation` |
| 查询无相关暗室或检索返回空集 | `Recall@K` 与 `NDCG@K` 计算出现 `0/0` 异常中断 | 显式区分零相关集、空命中与全零增益状态码，安全返回 `0.0` 并计入空桶统计 | `src/anechoic_lab_index/emc_search_eval/service.py` | `tests/test_emc_search_eval.py::TestEmcSearchEval::test_zero_division_empty_relevant_and_empty_hits` |

## 4. 核心一致性与工程不变式

- **世代单调与事务原子性**：所有世代推进（commit）与故障回退（rollback）均经由 SQLite WAL `BEGIN IMMEDIATE` 事务完成，仅当 `expected_generation == active_generation` 时允许变更指针，并同步递增 `tx_seq`。
- **配置指纹传播一致性**：策略参数、频段掩码权重或活动墓碑变化均触发 `config_hash` 重算，并即时通知 `band_shield_bitmap`、`chamber_slot_search` 与 `emc_publish_ledger` 清除过期缓存。
- **批不变性与顺序不变性**：无论单条请求还是含填充的混合批次，同一暗室候选在相同校准基线下输出分数严格一致；增量流中的别名等价归并结果与输入事件排列顺序无关。
- **幂等重放与凭证不可抵赖**：重复投递相同 `event_id` 与负载摘要的增量事件不会重复修改位图或台账；台账导出先写入同目录临时文件并执行 `fsync` + `os.replace`，防止半截 JSON 文件出现。

## 5. 当前范围与运行边界

- 全系统基于 Python 3.11 标准库构建与运行，不依赖第三方包、外网服务或外部向量数据库。
- 已知非目标范围：不包含硬件频谱仪实时 GPIB/SCPI 驱动通信，亦不涵盖多人排班审批流权限系统；所有暗室档期与 PA 状态均通过结构化 JSON 事件与 HTTP/CLI 接口输入。
