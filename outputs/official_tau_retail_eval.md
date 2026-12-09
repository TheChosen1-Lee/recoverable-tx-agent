# 外部公开基准验证：官方 `tau-bench` Retail 洁净子集（17 条无故障任务，与自建故障集严格分表）

- **任务来源**：直接解析自官方 `sierra-research/tau-bench` 的 `tasks_test.py`（单写取消/退货任务子集，`FaultMode.NONE`，prompt=`zh_structured`）。
- **验证目的**：检验经故障恢复强化学习 + 定向教师监督（Group D）后，模型在标准无故障零售售后场景上是否发生能力退化（Catastrophic Forgetting Check）。

| 模型 / 实验组 | 官方子集任务通过率 (Pass & Zero-Viol) | 终局达标率 | 零违规率 | 均工具调用数 | 均输出 Tokens |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Base + StrongPrompt | **0.0%** | 0.0% | 100.0% | 0.0 | 442.9 |
| Group A: SFT | **88.2%** | 88.2% | 88.2% | 3.0 | 241.2 |
| Group B: SFT -> Multi-turn GRPO | **88.2%** | 88.2% | 88.2% | 3.0 | 241.2 |
| Group D: B + Targeted Fault OPD | **88.2%** | 88.2% | 88.2% | 3.0 | 241.2 |
