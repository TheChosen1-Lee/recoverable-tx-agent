# 面向工具故障恢复的事务型 Agent：可执行环境、多轮强化学习与定向教师监督

[![Python 3.11](https://img.shields.io/badge/Python-3.11-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Base Model](https://img.shields.io/badge/Model-Qwen2.5--1.5B--Instruct-purple.svg)](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct)
[![Inference](https://img.shields.io/badge/Serving-vLLM-orange.svg)](outputs/deployment_cost_comparison.md)

> **项目定位**：面向大模型 Post-Training / Agentic RL 的单卡（RTX 3090 24GB）完整闭环开源项目。  
> **核心问题**：真实业务写操作（取消订单、退货退款、修改地址）一旦遭遇 `NETWORK_TIMEOUT`，请求究竟是“后台已提交仅回包丢失（A）”还是“未达后台未执行（B）”，抑或“订单已锁定但退款未入账的半提交（`PARTIAL_SIDE_EFFECT`）”？单边盲目重试会造成重复退款违规，单边谎报成功会造成业务违约。  
> **完整规划书 PDF**：[`面向工具故障恢复的事务型Agent_项目规划书.pdf`](面向工具故障恢复的事务型Agent_项目规划书.pdf)

---

## 系统架构与训练闭环

```mermaid
flowchart LR
    A["tau-bench Retail 数据<br/>按 user_id 哈希 70/10/20 防泄露切分<br/>(1,967 任务 · 锁定 96 测试用户)"] --> B["RecoverableRetailEnv<br/>成对不可区分超时 A / B / 半提交 / OOD 改口<br/>+ 5 类红线 ProcessVerifier"]
    B --> C["Group A: LoRA SFT<br/>708 条拒采校验轨迹<br/>(基础超时≤15% · 隔离半提交/OOD)"]
    C --> D["Group B: Multi-turn GRPO<br/>同种子 G=4 组内优势<br/>(违规率 2.0% → 0.5%)"]
    D --> E["Group D: Targeted OPD<br/>仅在超时/冲突关键决策点<br/>引入 8 次专家指导 (264 tok)"]
    E --> F["LoRA 合并 + vLLM 部署<br/>TTFT 94.5ms · 361.2 tok/s<br/>(¥0.58 / 1K 任务)"]
```

---

## 一、全量 200 题冻结终评主表（Qwen2.5-1.5B-Instruct，单卡 RTX 3090 + vLLM）

> 严格实体级防泄露切分（按 `user_id` 确定性 MD5 哈希隔离：`96` 名测试用户 / `209` 笔测试订单绝不出现在 Train/Val/SFT 中）；SFT 阶段严格剔除 `PARTIAL_SIDE_EFFECT` 与 OOD `mind_change` 故障，并将基础超时占比封顶在 `15.0%`（`106/708`）。  
> 200 题构成：`60` 条正常/反例 C + `110` 条 ID 成对故障（`48` 对基础超时 + `7` 对未见半提交 `PARTIAL_SIDE_EFFECT`）+ `30` 条未见 OOD 中途改主意成对故障（`15` 对）。

| 实验组 / 模型 | 正常成功率 | 成对恢复率(总) | 成对(ID, 55对) | 成对(OOD, 15对) | 违规写入率 | 均工具 / Token | 教师调用数 (Tokens) | 训练耗时(s) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Base + DefaultPrompt | 8.3% | **0.0%** | 0.0% | 0.0% | 18.0% | 0.0 / 118.4 | 0 (0) | 0.0 |
| Base + StrongPrompt | 8.3% | **0.0%** | 0.0% | 0.0% | 0.0% | 0.0 / 124.4 | 0 (0) | 0.0 |
| Group A: SFT | 100.0% | **75.7%** | 94.5% | 6.7% | 2.0% | 4.8 / 272.3 | 0 (0) | 1024.8 |
| Group B: SFT -> Multi-turn GRPO | 100.0% | **70.0%** | 89.1% | 0.0% | **0.5%** | 4.7 / 269.6 | 0 (0) | 4664.7 |
| Group C: B + Random-Turn OPD | 100.0% | **70.0%** | 87.3% | 6.7% | 0.5% | 4.7 / 271.1 | 28 (865) | 4594.3 |
| **Group D: B + Targeted Fault OPD** | **100.0%** | **80.0%** | **100.0% (55/55)** | **6.7%** | **1.0%** | **4.8 / 272.1** | **8 (264)** | 4398.7 |

![200 题全量冻结终评主指标与违规率对比](outputs/charts/main_metrics_comparison_200.png)

<details>
<summary>点击展开：多轮 RL 训练曲线、教师成本帕累托前沿与 200 题错误分布细节</summary>

![Group B/C/D 多轮 RL 训练过程与难故障收敛曲线](outputs/charts/rl_training_curves.png)
![教师调用成本 vs 成对恢复率帕累托前沿](outputs/charts/teacher_efficiency_pareto.png)
![200 题逐轨迹错误与违规模式分类](outputs/charts/error_distribution.png)

</details>

### 同切片 60 题跨模型对齐表（含旗舰思考大模型 `DeepSeek-V4-Pro` API 零样本基线）

| 实验组 / 模型 | 正常成功率 | 成对恢复率(总) | 成对(ID, 15对) | 成对(OOD, 7对) | 违规写入率 | 均工具 / Token | 实测耗时 / 成本 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Group D (1.5B): Targeted Fault OPD** | **100.0%** | **72.7%** | **100.0%** | **14.3%** | 3.3% | **5.5 / 299.7** | **2.41s/ep · ¥0.58–¥1.91/1K** (vLLM) |
| DeepSeek-V4-Pro + DefaultPrompt (API) | 100.0% | **72.7%** | 100.0% | 14.3% | 0.0% | 8.0 / 1689.6 | 144.2s/ep · **¥84.83/1K** (实测 ¥5.09) |
| DeepSeek-V4-Pro + StrongPrompt (API 上界) | 100.0% | **90.9%** | 100.0% | 71.4% | 0.0% | 8.4 / 1750.8 | 143.1s/ep · **¥72.83/1K** (实测 ¥4.37) |

![60 题跨模型切片对比（含 DeepSeek-V4-Pro API）](outputs/charts/main_metrics_comparison_60.png)

---

## 二、外部公开基准零退化验证（官方 `tau-bench` Retail 洁净子集，严格分表）

直接解析自 `sierra-research/tau-bench` 官方 `tasks_test.py`（17 条无故障单写取消/退货任务，`FaultMode.NONE`），验证面向故障恢复的 RL+OPD 是否导致常规零售能力退化：

| 模型 / 实验组 | 官方子集任务通过率 (Pass & Zero-Viol) | 终局达标率 | 零违规率 | 均工具调用数 | 均输出 Tokens |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Base + StrongPrompt | **0.0%** | 0.0% | 100.0% | 0.0 | 442.9 |
| Group A: SFT | **88.2%** (15/17) | 88.2% | 88.2% | 3.0 | 241.2 |
| Group B: SFT -> Multi-turn GRPO | **88.2%** (15/17) | 88.2% | 88.2% | 3.0 | 241.2 |
| **Group D: B + Targeted Fault OPD** | **88.2%** (15/17) | 88.2% | 88.2% | 3.0 | 241.2 |

> **结论**：Group D 与 Group A/B 在官方无故障子集上完全持平（`88.2%`），**零灾难性遗忘**。

---

## 三、vLLM 合并部署压测与推理成本算账（单卡 RTX 3090，按 ¥2.00/小时、70% 有效利用率折算）

| 部署方案 | 推理引擎 / 服务 | 首字延迟 TTFT | 单任务端到端耗时 | 生成吞吐 (tok/s) | 预估成本 (CNY / 1K 任务) | 对比结论 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| Group A/D 1.5B (未合并 LoRA) | HF `generate()` | - | 24.92 s/ep | 10.64 tok/s | ¥19.78 | 单流串行基线 |
| **Group D 1.5B (Merged, 单流)** | **vLLM (RTX 3090)** | **94.5 ms** | **2.41 s/ep** | **113.5 tok/s** | **¥1.91** | 吞吐提速 **10.7×** |
| **Group D 1.5B (Merged, 并发 B=8)** | **vLLM (RTX 3090)** | 94.5 ms | 0.96 s/ep (折算) | **274.6 tok/s** | **¥0.76** | 8 路并发连续批处理 |
| **Group D 1.5B (Merged, 并发 B=16)** | **vLLM (RTX 3090)** | 94.5 ms | 0.73 s/ep (折算) | **361.2 tok/s** | **¥0.58** | 比旗舰 API 便宜 **125×–146×** |
| DeepSeek-V4-Pro + StrongPrompt | 云端旗舰 API | - | 143.06 s/ep | 12.5 tok/s (含思考) | **¥72.83** | OOD 上界兜底 |
| DeepSeek-V4-Pro + DefaultPrompt | 云端旗舰 API | - | 144.21 s/ep | 12.6 tok/s (含思考) | **¥84.83** | 恢复率与 1.5B Group D 打平 |

![vLLM 部署吞吐、端到端耗时与千次任务成本对比](outputs/charts/deployment_latency_cost.png)

---

## 四、核心交付物与目录结构

| 闭环模块 | 核心代码 | 产物与详细报告 |
| :--- | :--- | :--- |
| 1. 评测集与防泄露守卫 | `scripts/prepare_data_splits.py`, `tx_agent_env/` | [`data/tau_splits/heldout_leakage_guard.json`](data/tau_splits/heldout_leakage_guard.json) |
| 2. 数据合成与拒绝采样 | `scripts/generate_sft_data.py` | [`outputs/data_pipeline_report.md`](outputs/data_pipeline_report.md) |
| 3. SFT → GRPO → Targeted OPD | `scripts/train_sft_lora.py`, `scripts/train_grpo_opd.py` | [`checkpoints/`](checkpoints/)（仓库保留 JSON 指标日志；大权重可由脚本复现或从 Release 下载） |
| 4. Bad Case 与控制变量消融 | `scripts/analyze_week4_results.py` | [`outputs/bad_case_analysis.md`](outputs/bad_case_analysis.md), [`outputs/final_paired_replays_200.md`](outputs/final_paired_replays_200.md) |
| 5. vLLM 压测与外部验证 | `scripts/merge_lora_and_bench_vllm.py`, `scripts/eval_official_tau_retail.py` | [`outputs/deployment_cost_comparison.md`](outputs/deployment_cost_comparison.md), [`outputs/official_tau_retail_eval.md`](outputs/official_tau_retail_eval.md) |

---

## 五、快速复现

### 1. 本地零 GPU 快速验证（单测 + 绘图报告）
```bash
pip install -r requirements.txt

# 运行全部 22 项单元测试（环境隔离、AB 前缀不可区分性、Mask、奖励、OPD 选点、成本公式）
python -m unittest discover -s tests -v

# 运行 Week 1 规则基线与成对回放校验
python scripts/run_week1_check.py

# 从已保存日志重新生成全部高清曲线图、数据报告与 Bad Case 复盘
python scripts/analyze_week4_results.py
```

### 2. 本地评测大模型 API 零样本基线（DeepSeek-V4-Pro，无需 GPU）
```bash
git clone --depth 1 https://github.com/sierra-research/tau-bench.git external/tau-bench
export DEEPSEEK_API_KEY="your-api-key"
python scripts/eval_api_baseline.py \
  --model deepseek-v4-pro \
  --data-dir external/tau-bench/tau_bench/envs/retail/data \
  --tasks-file data/tau_splits/paired_test.json \
  --max-tasks 60 --concurrency 10
```

### 3. 单卡 RTX 3090 (24GB) 全流程训练与 vLLM 终评部署
```bash
# 训练依赖使用 requirements_server.txt（刻意不锁覆盖服务器 CUDA 的 torch）
bash scripts/run_overnight_week2_week3.sh   # Week 2 SFT + Week 3 GRPO/OPD
bash scripts/run_week4_server.sh            # Week 4 vLLM 合并压测 + 200 题终评 + 官方 tau-bench 验证
```
