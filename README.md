> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# anechoic_lab_index · 汽车 EMC 微波暗室测试档期增量索引与功放故障撤排回滚系统

面向整车及零部件实验室测试工程师的纯 Python 3.11 标准库后端引擎，用于处理汽车 EMC 微波暗室排期增量流、26MHz–40GHz 频段屏蔽位图与转台载重倒排段、功放（PA）故障/校准过期墓碑撤排、多路 RRF 召回与在线 Welford 适配评分，以及基于 SQLite WAL 世代快照的原子发布与故障回滚台账。

## 核心能力

- **增量流解析与频段归并**（`emc_delta_stream`）：空值哨兵清洗、幂等事件去重与冲突归因、基于等价类代表元规则的频段别名确定性归并。
- **频段屏蔽位图与载重倒排段**（`band_shield_bitmap`）：26MHz–40GHz 12 个汽车 EMC 标准子频段整数位图编码、转台载重/静区倒排分段构建与合并。
- **功放故障墓碑与半开窗口过滤**（`amp_fault_revoker`）：PA 功放故障与校准过期墓碑状态管理，采用严格半开区间 `[start, end)` 判定档期冲突，消除相邻排期误拦截。
- **多路召回与 RRF 融合**（`chamber_slot_search`）：位图结构匹配与暗室工况向量余弦检索两路召回，经 RRF（Reciprocal Rank Fusion）及 IPS 倾向加权融合后过滤故障时段。
- **稳健适配评分与 OOD 拒识**（`test_fit_calibrator`）：单趟 Welford 在线均值/方差归一化防止零方差与大偏置相消，保证单条与拼批推理结果严格一致，并对超界频段或畸变工况触发 OOD 拒识。
- **世代快照控制与配置广播失效**（`chamber_gen_vault`）：SQLite WAL `BEGIN IMMEDIATE` 乐观锁版本提交与回滚，配置变更时通过 `config_hash` 广播失效下游索引、搜索与台账缓存。
- **错误撤排纠正与范围裁决**（`withdrawal_correction`）：撤排批次生成 `WD-FP` 指纹并写入发版台账；按受影响档期/暗室/频段别名等价类范围与别名映射漂移，自动在**局部修补**（仅移除错误墓碑、按生效别名表重建索引）与**整版回退+谱系重放**（回退到撤排前世代后重放后来的正常增量，作为新单调世代发版）之间裁决；回滚后再发版只分配 `MAX(generation)+1` 新世代，绝不覆盖历史代次与历史档期。
- **跨重启增量幂等与别名版本召回**：`delta_dedup_log` 持久化事件摘要，重启后重试同一增量只生效一次，同 `event_id` 异内容隔离为 `CONFLICTING_PAYLOAD`；每个世代持久化频段别名表，检索按生效版别名召回，纠正前后输出受影响窗口的召回对齐探针。
- **凭证台账与原子导出**（`emc_publish_ledger`）：记录发布、撤排、回滚凭证序列并通过临时文件加 `os.replace` 原子导出 JSON 凭证包。
- **离线检索评测**（`emc_search_eval`）：计算 Recall@K 与 NDCG@K，显式区分零相关集、空命中集与全零增益边界。

## 目录结构

```text
configs/                    EMC 频段策略与暗室初始配置
docs/                       工程设计文档与模块契约规范
sample_data/                含脏数据与故障场景的真实示例数据集
src/anechoic_lab_index/     纯标准库核心包、WAL 存储、编排器、HTTP API 与 CLI
tests/                      各模块独立单元测试与端到端回归测试
```

## 快速运行

```bash
# 运行完整单元测试（Python 3.11 纯标准库，零第三方依赖）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行标准业务演示链路（增量构建 -> 召回评分 -> 提交世代）
PYTHONPATH=src python3 -m anechoic_lab_index.cli demo --json

# 运行脏数据、功放故障撤排与世代回滚演示
PYTHONPATH=src python3 -m anechoic_lab_index.cli degraded --json

# 错误撤排纠正：先看裁决计划，再凭撤排指纹执行（自动选择局部修补或回滚+重放）
PYTHONPATH=src python3 -m anechoic_lab_index.cli --db-path data/anechoic_index.sqlite correct-withdrawal \
  --fingerprint WD-FP-xxxxxxxxxxxxxxxx --strategy auto --json
# 仅预览裁决（不写世代）：POST /api/correction/plan
# 执行纠正：          POST /api/correction/withdrawal  {"withdrawal_fingerprint":"WD-FP-...","strategy":"auto"}

# 启动纯标准库 HTTP JSON 服务（默认 0.0.0.0:8000）
PYTHONPATH=src python3 -m anechoic_lab_index.http_server --host 0.0.0.0 --port 8000
```

## 容器化部署

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19406/healthz
curl -s http://127.0.0.1:19406/routes
```
