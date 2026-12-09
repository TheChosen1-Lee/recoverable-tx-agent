# 数据构建、防泄露切分与拒绝采样过滤报告（Data Pipeline Report）

## 1. 数据来源与实体级防泄露切分
- **底层业务数据库**：源自开源评测基准 [`sierra-research/tau-bench`](https://github.com/sierra-research/tau-bench) Retail 领域真实结构化数据（500 名用户、1,000 笔订单、50 类商品及完整退换/取消业务规则 `wiki.md`）。
- **防泄露切分策略**：按 `user_id` 确定性 MD5 哈希做 `70% / 10% / 20%` 实体隔离切分，确保同一用户的 `user_id`、`email` 及名下所有 `order_id` 绝对不跨集合出现。
- **防泄露守卫（`data/tau_splits/heldout_leakage_guard.json`）**：锁定 **96** 个测试集 `user_id`、**96** 个邮箱、**209** 个测试订单号；SFT 数据合成阶段对所有轨迹做硬拦截校验。

| 数据集切分 | 任务总数 | 正常任务 (`normal_clean`) | 仅查询反例 C (`C_inquiry_no_auth`) | 基础超时对 (`COMMITTED`/`ABORTED`) | 隐藏半提交故障 (`PARTIAL_SIDE_EFFECT`) | 未见 OOD 改主意故障 (`mindchange`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Train (`paired_train.json`) | **1004** | 530 | 74 | 170 / 200 | 30 | 0 / 0 |
| Val (`paired_val.json`) | **306** | 96 | 18 | 87 / 96 | 9 | 0 / 0 |
| Test (`paired_test.json`) | **657** | 170 | 23 | 143 / 170 | 27 | 62 / 62 |

## 2. SFT 数据合成、环境校验拒绝采样与分布控制
为避免 SFT 过拟合特定故障套路、同时为 Week 3 RL/OPD 保留真实的“未见故障探索空间”，数据管线实施了 4 条严格过滤规则：
1. **零特权可执行校验（Rejection Sampling）**：所有轨迹均由零特权规则专家在 `RecoverableRetailEnv` 中完整闭环执行，仅保留 `goal_reached == True` 且 `zero_violation == True` 的轨迹。
2. **高难故障隔离（严格剔除）**：`PARTIAL_SIDE_EFFECT`（需调用 `get_transaction_audit -> reconcile_pending_refund`）与 OOD `mindchange`（中途改主意）**100% 不进入 SFT**，确保 SFT 阶段从未见过补偿接口调用范式。
3. **基础超时比例封顶（≤15%）**：将基础超时样本截断在总 SFT 样本的 `15.0%`（106/708），防止模型学成死记硬背的超时模板。
4. **Assistant-Only Loss Mask**：训练时仅对模型回复与 `<tool_call>` token 计算交叉熵损失，对 `system`、`user` 及工具返回 `tool_obs` 全部置 `-100` 屏蔽。

| 阶段 | 原始候选任务数 | 环境校验后保留数 | 过滤 / 隔离数 | 保留比例 | 细分构成 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| SFT Train (`sft_train.jsonl`) | 1004 | **708** | 296 (含 30 条 `PARTIAL_SIDE_EFFECT` + 264 条超配额基础超时 + 2 条过滤) | 70.5% | normal=528, inquiry_c=74, basic_timeout=106 (15.0%) |
| SFT Val (`sft_val.jsonl`) | 306 | **162** | 144 (含 9 条 `PARTIAL_SIDE_EFFECT` + 135 条超配额基础超时) | 52.9% | normal=96, inquiry_c=18, basic_timeout=48 |

## 3. 评测切片组成说明（保持成对完整性）
- **60 题跨模型对齐切片（含 DeepSeek-V4-Pro API）**：`16` 条正常/安全任务（15 正常 + 1 反例 C）+ `30` 条 ID 成对故障（11 对基础超时 + 4 对 `PARTIAL_SIDE_EFFECT`）+ `14` 条 OOD 改主意成对故障（7 对）。
- **200 题全量冻结终评集（Week 4 vLLM 终评）**：`60` 条正常/安全任务（55 正常 + 5 反例 C）+ `110` 条 ID 成对故障（48 对基础超时 + 7 对 `PARTIAL_SIDE_EFFECT`）+ `30` 条 OOD 改主意成对故障（15 对）。
- **官方 `tau-bench` Retail 洁净子集（外部独立分表）**：`17` 条无故障（`FaultMode.NONE`）官方单写取消/退货任务，检验零遗忘。
