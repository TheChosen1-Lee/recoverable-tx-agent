#!/usr/bin/env bash
set -euo pipefail

# 可按需替换为 Qwen/Qwen3-1.7B 或本地下载好的模型路径
MODEL_NAME="${MODEL_NAME:-Qwen/Qwen2.5-1.5B-Instruct}"
export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"
if [ -d "/hy-tmp" ]; then
  export HF_HOME="/hy-tmp/hf_cache"
  mkdir -p "$HF_HOME"
fi

# 自动选择数据目录：优先使用已切分的官方 tau-bench 数据，否则退回样例库
if [ -d "external/tau-bench/tau_bench/envs/retail/data" ] && [ -d "data/tau_splits" ]; then
  DATA_DIR="external/tau-bench/tau_bench/envs/retail/data"
  SPLITS_DIR="data/tau_splits"
  EVAL_TASKS="data/tau_splits/paired_val.json"
  MAX_EVAL_TASKS=60
else
  DATA_DIR="data/mock_retail"
  SPLITS_DIR="data/generated_splits"
  EVAL_TASKS="data/mock_retail/paired_tasks_sample.json"
  MAX_EVAL_TASKS=0
fi

echo "=========================================="
echo " Week 2 Step 1: 合成经环境验证的 SFT 数据"
echo "=========================================="
# 若要混合 HuggingFace APIGen-MT-5k 通用多轮数据，可在末尾加上 --mix-apigen-mt
python scripts/generate_sft_data.py \
  --data-dir "$DATA_DIR" \
  --splits-dir "$SPLITS_DIR" \
  --out-dir data/sft \
  --max-basic-fault-ratio 0.15

echo "=========================================="
echo " Week 2 Step 2: 1.7B LoRA SFT 训练 (组 A)"
echo "=========================================="
python scripts/train_sft_lora.py \
  --model-name-or-path "$MODEL_NAME" \
  --train-file data/sft/sft_train.jsonl \
  --val-file data/sft/sft_val.jsonl \
  --output-dir checkpoints/group_a_sft_lora \
  --epochs 2 \
  --batch-size 1 \
  --grad-accum 16

echo "=========================================="
echo " Week 2 Step 3: 对比 Base Prompt vs Strong Prompt vs 组 A SFT"
echo "=========================================="
python scripts/eval_week2.py \
  --backend hf \
  --data-dir "$DATA_DIR" \
  --tasks-file "$EVAL_TASKS" \
  --model-name-or-path "$MODEL_NAME" \
  --lora-path checkpoints/group_a_sft_lora \
  --eval-base \
  --max-tasks "$MAX_EVAL_TASKS" \
  --out-dir outputs

echo "[DONE] 第 2 周全流程运行完毕！请查看 outputs/week2_metrics.json 和 outputs/week2_paired_replay.md"
