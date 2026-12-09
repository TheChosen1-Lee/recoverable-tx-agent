#!/usr/bin/env bash
# ==============================================================================
# run_week4_server.sh
# Week 4 闭环一键脚本（RTX 3090 24GB，建议在 tmux 中运行）：
#   Stage 1: 环境与 Checkpoint 检查 + 安全安装 vLLM (严禁覆盖系统 torch 2.4.0+cu121)
#   Stage 2: 合并 Group D LoRA 权重 -> vLLM 部署压测与推理成本算账
#   Stage 3: 冻结 200 题全量终评 (Base + Prompt + Group A/B/C/D + 逐轨迹错误分类明细)
#   Stage 4: 官方 tau-bench Retail 洁净子集外部验证（严格分表，检验零退化）
#   Stage 5: (可选) 若设置了 DEEPSEEK_API_KEY，补充大模型 API 评测
#   Stage 6: 自动生成全部高清可视化曲线图 + 数据报告 + Bad Case 分析报告
#   Stage 7: 打包为 results_week4_final.tar.gz 供一键下载回本地
# ==============================================================================

set -euo pipefail

export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"
export HF_HUB_ENABLE_HF_TRANSFER=0
export PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True"
export TOKENIZERS_PARALLELISM="false"

if [ -d "/hy-tmp" ]; then
  export HF_HOME="/hy-tmp/hf_cache"
  MERGED_DIR="${MERGED_DIR:-/hy-tmp/group_d_merged}"
  VLLM_TMP_DIR="${VLLM_TMP_DIR:-/hy-tmp/vllm_eval_tmp}"
else
  export HF_HOME="${HF_HOME:-$HOME/.cache/huggingface}"
  MERGED_DIR="${MERGED_DIR:-checkpoints/group_d_merged}"
  VLLM_TMP_DIR="${VLLM_TMP_DIR:-/tmp/vllm_eval_tmp}"
fi
mkdir -p "$HF_HOME" outputs outputs/charts checkpoints

MODEL_NAME="${MODEL_NAME:-Qwen/Qwen2.5-1.5B-Instruct}"
FULL_EVAL_TASKS="${FULL_EVAL_TASKS:-200}"
EVAL_BACKEND="${EVAL_BACKEND:-vllm}"
BENCH_EPISODES="${BENCH_EPISODES:-8}"
GPU_HOURLY_CNY="${GPU_HOURLY_CNY:-2.0}"
API_MODEL="${API_MODEL:-deepseek-v4-pro}"

echo "=================================================================="
echo " [Week 4 Stage 0] 启动第 4 周终评、vLLM 部署压测与闭环报告 | $(date)"
echo " Model=$MODEL_NAME | FullEval=$FULL_EVAL_TASKS | GPU_CNY/hr=$GPU_HOURLY_CNY"
echo "=================================================================="

echo "--- [Stage 1/7] 校验 Checkpoints、显卡与安全安装 vLLM ---"
python3 - <<'PY'
import os, torch
print("PyTorch:", torch.__version__, "| CUDA:", torch.version.cuda, "| GPU:", torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU")
for ck in ["checkpoints/group_a_sft_lora", "checkpoints/group_b_grpo", "checkpoints/group_c_random_opd", "checkpoints/group_d_targeted_opd"]:
    ok = os.path.exists(os.path.join(ck, "adapter_config.json"))
    print(f"  Checkpoint {ck}: {'OK' if ok else 'MISSING'}")
PY

# Install matplotlib for chart generation if missing
python3 -c "import matplotlib" 2>/dev/null || pip install -q matplotlib

# Safe vLLM installation: check if already installed; if not, install vllm==0.6.3 pinned to torch==2.4.0!
if ! python3 -c "import vllm" 2>/dev/null; then
  echo "正在安全安装 vllm==0.6.3 (锁定 torch==2.4.0 防止覆盖 CUDA 12.1 驱动，走国内镜像并显示进度)..."
  TORCH_VER=$(python3 -c "import torch; print(torch.__version__.split('+')[0])")
  echo "torch==${TORCH_VER}" > /tmp/torch_constraint.txt
  export PIP_CACHE_DIR="${PIP_CACHE_DIR:-/hy-tmp/.pip_cache}"
  mkdir -p "$PIP_CACHE_DIR"
  pip install "vllm==0.6.3" -c /tmp/torch_constraint.txt --prefer-binary --only-binary=vllm -i https://pypi.tuna.tsinghua.edu.cn/simple \
    || echo "[WARN] vllm 安装失败，将自动降级为 Merged HF 基准测试（不影响后续终评）"
else
  echo "[Skip] vLLM 已安装: $(python3 -c 'import vllm; print(vllm.__version__)')"
fi

# Ensure official tau-bench retail data exists
if [ ! -d "external/tau-bench/tau_bench/envs/retail/data" ]; then
  mkdir -p external
  git clone --depth 1 https://ghfast.top/https://github.com/sierra-research/tau-bench.git external/tau-bench \
    || git clone --depth 1 https://gh-proxy.com/https://github.com/sierra-research/tau-bench.git external/tau-bench \
    || git clone --depth 1 https://github.com/sierra-research/tau-bench.git external/tau-bench
fi
if [ ! -f "data/tau_splits/paired_test.json" ]; then
  python3 scripts/prepare_data_splits.py \
    --retail-data-dir external/tau-bench/tau_bench/envs/retail/data \
    --out-dir data/tau_splits
fi

echo "--- [Stage 2/7] 合并 Group D LoRA 并执行 vLLM 部署压测与成本算账 ---"
if [ ! -f "outputs/deployment_benchmark.json" ] || [ "${FORCE_BENCH:-0}" = "1" ]; then
  python3 scripts/merge_lora_and_bench_vllm.py \
    --base-model "$MODEL_NAME" \
    --lora-path checkpoints/group_d_targeted_opd \
    --merged-dir "$MERGED_DIR" \
    --data-dir external/tau-bench/tau_bench/envs/retail/data \
    --tasks-file data/tau_splits/paired_test.json \
    --num-episodes "$BENCH_EPISODES" \
    --gpu-hourly-cny "$GPU_HOURLY_CNY" \
    --out-dir outputs
else
  echo "[Skip] outputs/deployment_benchmark.json 已存在，跳过重复压测（如需重测请设 FORCE_BENCH=1）。"
fi

echo "--- [Stage 3/7] 冻结 ${FULL_EVAL_TASKS} 题全量终评（独立子进程隔离防显存泄漏，支持 --resume 断点续评） ---"
python3 scripts/eval_all_groups.py \
  --backend "$EVAL_BACKEND" \
  --data-dir external/tau-bench/tau_bench/envs/retail/data \
  --tasks-file data/tau_splits/paired_test.json \
  --model-name-or-path "$MODEL_NAME" \
  --ckpt-root checkpoints \
  --tmp-merge-dir "$VLLM_TMP_DIR" \
  --eval-base \
  --resume \
  --max-tasks "$FULL_EVAL_TASKS" \
  --out-dir outputs/week4_full_200

# Copy 200-task final outputs to top-level outputs/ for unified charting
cp outputs/week4_full_200/final_main_table.md outputs/final_main_table_200.md
cp outputs/week4_full_200/final_main_table.json outputs/final_main_table_200.json
cp outputs/week4_full_200/final_paired_replays.md outputs/final_paired_replays_200.md
cp outputs/week4_full_200/eval_episode_details.json outputs/eval_episode_details.json

echo "--- [Stage 4/7] 官方 tau-bench Retail 洁净子集外部验证（严格分表，vLLM 加速） ---"
python3 scripts/eval_official_tau_retail.py \
  --backend "$EVAL_BACKEND" \
  --tau-repo-dir external/tau-bench \
  --model-name-or-path "$MODEL_NAME" \
  --ckpt-root checkpoints \
  --tmp-merge-dir "${VLLM_TMP_DIR}_tau" \
  --max-tasks 20 \
  --out-dir outputs

echo "--- [Stage 5/7] (可选) 大模型 API 零样本基线评测 ---"
if [ -n "${DEEPSEEK_API_KEY:-}" ]; then
  if [ ! -f "outputs/deepseek_api_metrics.json" ]; then
    python3 scripts/eval_api_baseline.py \
      --data-dir external/tau-bench/tau_bench/envs/retail/data \
      --tasks-file data/tau_splits/paired_test.json \
      --model "$API_MODEL" \
      --max-tasks 60 \
      --concurrency 6 \
      --out-dir outputs
  else
    echo "[Skip] outputs/deepseek_api_metrics.json 已存在，跳过重复 API 调用。"
  fi
else
  echo "[Skip] 未设置 DEEPSEEK_API_KEY，跳过服务端 API 评测（本地已完成或可随时补充）。"
fi

echo "--- [Stage 6/7] 刷新全部高清曲线图、错误分布图与闭环分析报告 ---"
python3 scripts/analyze_week4_results.py \
  --main-table-json outputs/final_main_table_200.json \
  --api-metrics-json outputs/deepseek_api_metrics.json \
  --episode-details-json outputs/eval_episode_details.json \
  --ckpt-root checkpoints \
  --out-dir outputs

echo "--- [Stage 7/7] 打包 Week 4 终版结果以便一键下载 ---"
tar -czf results_week4_final.tar.gz \
  outputs/ \
  checkpoints/group_a_sft_lora/train_summary.json \
  checkpoints/group_b_grpo/rl_train_summary.json \
  checkpoints/group_c_random_opd/rl_train_summary.json \
  checkpoints/group_d_targeted_opd/rl_train_summary.json

echo "=================================================================="
echo " [ALL DONE] 第 4 周全部闭环任务顺利完成！$(date)"
echo " 200 题终评主表   : outputs/final_main_table_200.md"
echo " 官方 tau 验证表  : outputs/official_tau_retail_eval.md"
echo " vLLM 成本对比表  : outputs/deployment_cost_comparison.md"
echo " 高清图表目录     : outputs/charts/"
echo " 一键下载包       : results_week4_final.tar.gz"
echo "=================================================================="
