# 服务器部署与第 2 + 3 周挂机运行手册（新手直达版）

## 1. 该上传哪个包到服务器？

- **压缩包（推荐 Web 拖拽上传）**：`upload_to_server.zip`
- **文件夹**：`upload_to_server/`
*(已自动剔除本地 PDF 与缓存，且将所有 `.sh` 脚本转为 Linux LF 换行符)*

---

## 2. 推荐租用配置

- **GPU**：**1 张 24GB 显存显卡**，首选 **`RTX 3090 (24G)`** 或 **`RTX 4090 (24G)`**（不要再租 `P40 / P100 / V100` 等老卡）。
- **基础镜像**：PyTorch 2.4+ / CUDA 12.1 或 12.4 / Ubuntu 22.04。

---

## 3. 在 `tmux` 里一键挂机跑完第 2 + 3 周（跑完就能睡觉）

上传 `upload_to_server.zip` 到服务器后，打开终端执行：

```bash
unzip -o upload_to_server.zip
cd upload_to_server

# 1. 创建一个名为 agent_run 的 tmux 后台会话（如果系统没装 tmux，可先 apt-get update && apt-get install -y tmux）
tmux new -s agent_run

# 2. 在 tmux 里直接启动第 2 + 3 周全自动通宵脚本：
MODEL_NAME="Qwen/Qwen2.5-1.5B-Instruct" bash scripts/run_overnight_week2_week3.sh
```

### 如何安全断开去睡觉（程序继续在服务器后台跑）？
- 先按键盘组合键 **`Ctrl + B`**，松开后紧接着按一下 **`D`**（Detach）；
- 屏幕提示 `[detached (from session agent_run)]` 后，就可以放心关闭网页或电脑去睡觉了！

### 睡醒后怎么看进度和拿结果？
1. 重新连上服务器，在终端输入下面命令回到窗口查看进度或结果：
   ```bash
   tmux attach -t agent_run
   ```
   *(如果已经跑完，屏幕上会看到 `[ALL DONE] 第 2 + 3 周全部实验顺利完成！`)*
2. 直接在右侧或 JupyterLab 文件栏下载这 **1 个压缩包**回你自己的电脑即可：
   - **`results_week2_week3.tar.gz`**（里面已打包好 `outputs/final_main_table.md`、`outputs/final_paired_replays.md`、`checkpoints/` 四组 LoRA 权重和 `data/sft/`）
3. 下载完毕后，**记得回控制台关机并释放服务器实例**省钱！

---

## 4. 进阶可选参数（默认已经调好，一般不用改）
- 如果你想用真实在线大模型 API 当组 C/D 的老师（需要先设置好 `OPENAI_API_KEY`）：
  ```bash
  export OPENAI_API_KEY="你的key"
  export OPENAI_BASE_URL="https://api.siliconflow.cn/v1"
  TEACHER_MODE="api" bash scripts/run_overnight_week2_week3.sh
  ```
- 如果中途不小心中断过，直接重新跑同一条命令，已完成的组（A/B/C/D）会自动跳过断点续跑；想全部强制重跑可加 `FORCE_RERUN=1`。

---

## 5. 第 4 周：vLLM 合并部署压测 + 200 题全量终评 + 官方 `tau-bench` 外部验证

如果服务器实例还在（`checkpoints/` 里已有 A/B/C/D 四组权重），直接上传最新 `upload_to_server.zip` 并解压覆盖代码即可：

```bash
cd /root
unzip -o upload_to_server.zip
cd upload_to_server

# 如果换了一台新 3090 实例，请先上传之前下载的 results_week2_week3.tar.gz 到 upload_to_server/ 并解压恢复权重：
# tar -xzf results_week2_week3.tar.gz

tmux new -s week4_run
bash scripts/run_week4_server.sh
```

跑完后（屏幕上出现 `[ALL DONE] 第 4 周全部闭环任务顺利完成！`），下载 **`results_week4_final.tar.gz`** 回本地即可关机释放实例！
里面包含：
- `outputs/final_main_table_200.md` & `eval_episode_details.json`（200 题冻结全量终评 + 逐轨迹错误分类）
- `outputs/official_tau_retail_eval.md`（官方 `tau-bench` 无故障子集严格分表外部验证）
- `outputs/deployment_cost_comparison.md`（LoRA 合并 + vLLM TTFT / 吞吐 / 并发单千次成本 vs DeepSeek API）
- `outputs/charts/`（全部高清训练曲线、帕累托图与错误分布图）
