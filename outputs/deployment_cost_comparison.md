# 部署压测与推理成本对比报告（Deployment & Cost Accounting）

- **评测硬件**：单卡 RTX 3090 (24GB VRAM)，云端按量租金按 `¥2.00 / 小时`、生产有效利用率 `70%` 折算。
- **推理引擎**：`vllm`（合并 LoRA 权重后独立部署：`/hy-tmp/group_d_merged`，显存占用 `16.61 GB`）。
- **成本公式**：自托管单千次任务成本 = `(GPU每小时租金 / (3600 / 单任务有效耗时 × 0.70)) × 1000`；大模型 API 成本按实测 Token 消耗（区分 Cache Hit/Miss 与 Output）直接结算。

## 1. 延迟、吞吐与千次任务成本对比表

| 部署方案 | 推理引擎 / 服务 | 首字延迟 TTFT | 单任务端到端耗时 | 生成吞吐 (tok/s) | 预估成本 (CNY / 1,000 任务) | 备注 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| Group A/D 1.5B (未合并 LoRA) | HF `generate()` (Week 3) | - | 24.92 s/ep | 10.64 tok/s | ¥19.78 | 单请求串行基线（无 PagedAttention） |
| **Group D 1.5B (Merged, 单流)** | **vllm (RTX 3090)** | **94.5 ms** | **2.41 s/ep** | **113.5 tok/s** | **¥1.91** | 相对 HF 提速 **10.7×** |
| **Group D 1.5B (Merged, 并发 B=8)** | **vllm (RTX 3090)** | 94.5 ms | 0.96 s/ep (折算) | **274.6 tok/s** | **¥0.76** | 8 路并发连续批处理 |
| **Group D 1.5B (Merged, 并发 B=16)** | **vllm (RTX 3090)** | 94.5 ms | 0.73 s/ep (折算) | **361.2 tok/s** | **¥0.58** | 16 路并发高吞吐生产态 |
| DeepSeek-V4-Pro + StrongPrompt | 云端大模型 API (`deepseek-v4-pro`) | - | 143.06 s/ep | 12.5 tok/s | **¥72.83** | 成对恢复率 90.9% |
| DeepSeek-V4-Pro + DefaultPrompt | 云端大模型 API (`deepseek-v4-pro`) | - | 144.21 s/ep | 12.6 tok/s | **¥84.83** | 成对恢复率 72.7% |

## 2. 工程落地选型结论（面试算账话术）
1. **合并 LoRA + vLLM 收益显著**：消除 Adapter 运行时计算开销并启用 PagedAttention / Continuous Batching 后，1.5B 小模型单卡即可支撑高并发事务工单，首字延迟控制在百毫秒级。
2. **高频确定性场景自托管更优，长尾复杂 OOD 场景路由至大模型 API**：1.5B Group D 在 ID 故障（含半提交补偿）上已达到 `100.0%` 成对恢复率且并发成本极低；生产中可采用 **“1.5B 本地主路由 + 置信度/重复查单检测触发 DeepSeek 兜底”** 的分级架构，兼顾低延迟、低成本与未见 OOD 改主意场景的鲁棒性。
