#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# 第 2 周 + 第 3 周 全自动通宵一键流水线 (适合在 tmux 中挂机跑完睡觉)
# 流程：装依赖+单测 -> 拉取tau-bench切分数据 -> 合成SFT -> 组A(SFT)
#       -> 吞吐测速 -> 组B(GRPO) -> 组C(随机OPD) -> 组D(定向OPD)
#       -> 六组统一大考出表 -> 打包 results_week2_week3.tar.gz
# ==============================================================================

MODEL_NAME="${MODEL_NAME:-Qwen/Qwen2.5-1.5B-Instruct}"
RL_STEPS="${RL_STEPS:-45}"
GROUP_SIZE="${GROUP_SIZE:-4}"
TEACHER_BUDGET="${TEACHER_BUDGET:-45}"
TEACHER_MODE="${TEACHER_MODE:-oracle}"
MAX_EVAL_TASKS="${MAX_EVAL_TASKS:-80}"
FORCE_RERUN="${FORCE_RERUN:-0}"

export PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}"
export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"
if [ -d "/hy-tmp" ]; then
  export HF_HOME="/hy-tmp/hf_cache"
  mkdir -p "$HF_HOME"
fi

mkdir -p outputs checkpoints data

# 把全部终端输出实时保存一份到 outputs/overnight_full.log
exec > >(tee -a outputs/overnight_full.log) 2>&1

echo "=================================================================="
echo " [Stage 0] 启动第 2 + 3 周通宵全流程 | $(date)"
echo " MODEL=$MODEL_NAME | RL_STEPS=$RL_STEPS | G=$GROUP_SIZE | BUDGET=$TEACHER_BUDGET"
echo "=================================================================="

echo "--- [Stage 1/9] 安装依赖、校验显卡与运行单元测试 ---"
pip install -r requirements_server.txt --upgrade-strategy only-if-needed
python -c "import torch; print('torch:', torch.__version__, 'cuda:', torch.cuda.is_available(), 'gpu:', torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU', 'bf16:', torch.cuda.is_bf16_supported() if torch.cuda.is_available() else False)"
python -m unittest discover -s tests -v

echo "--- [Stage 2/9] 准备官方 tau-bench 数据与防泄露切分 ---"
mkdir -p external
if [ ! -d "external/tau-bench" ]; then
  git clone --depth 1 https://ghfast.top/https://github.com/sierra-research/tau-bench.git external/tau-bench \
    || git clone --depth 1 https://gh-proxy.com/https://github.com/sierra-research/tau-bench.git external/tau-bench \
    || git clone --depth 1 https://github.com/sierra-research/tau-bench.git external/tau-bench
fi

TAU_DATA_DIR="external/tau-bench/tau_bench/envs/retail/data"
if [ -d "$TAU_DATA_DIR" ]; then
  DATA_DIR="$TAU_DATA_DIR"
  SPLITS_DIR="data/tau_splits"
  if [ ! -f "$SPLITS_DIR/paired_train.json" ] || [ "$FORCE_RERUN" = "1" ]; then
    python scripts/prepare_data_splits.py \
      --retail-data-dir "$DATA_DIR" \
      --out-dir "$SPLITS_DIR" \
      --max-pairs-per-split 200
  fi
  TRAIN_TASKS="$SPLITS_DIR/paired_train.json"
  TEST_TASKS="$SPLITS_DIR/paired_test.json"
else
  echo "[Warn] 未找到官方 tau-bench 数据，回退使用内置 data/mock_retail。"
  DATA_DIR="data/mock_retail"
  SPLITS_DIR="data/generated_splits"
  TRAIN_TASKS="$SPLITS_DIR/paired_train.json"
  TEST_TASKS="data/mock_retail/paired_tasks_sample.json"
fi

echo "--- [Stage 3/9] 合成环境校验过的 SFT 训练集 ---"
if [ ! -f "data/sft/sft_train.jsonl" ] || [ "$FORCE_RERUN" = "1" ]; then
  python scripts/generate_sft_data.py \
    --data-dir "$DATA_DIR" \
    --splits-dir "$SPLITS_DIR" \
    --out-dir data/sft \
    --max-basic-fault-ratio 0.15
fi

echo "--- [Stage 4/9] Week 2 组 A: 1.7B LoRA SFT 训练 ---"
if [ ! -f "checkpoints/group_a_sft_lora/adapter_config.json" ] || [ "$FORCE_RERUN" = "1" ]; then
  python scripts/train_sft_lora.py \
    --model-name-or-path "$MODEL_NAME" \
    --train-file data/sft/sft_train.jsonl \
    --val-file data/sft/sft_val.jsonl \
    --output-dir checkpoints/group_a_sft_lora \
    --epochs 2 \
    --batch-size 1 \
    --grad-accum 16
else
  echo "[Skip] checkpoints/group_a_sft_lora 已存在，跳过重训。"
fi

echo "--- [Stage 5/9] Week 3 多轮交互吞吐基准测速 (4 episodes) ---"
python scripts/train_grpo_opd.py \
  --mode grpo \
  --model-name-or-path "$MODEL_NAME" \
  --sft-lora-path checkpoints/group_a_sft_lora \
  --data-dir "$DATA_DIR" \
  --train-tasks-file "$TRAIN_TASKS" \
  --benchmark-only

echo "--- [Stage 6/9] Week 3 组 B: SFT -> 多轮 GRPO (无教师) ---"
if [ ! -f "checkpoints/group_b_grpo/adapter_config.json" ] || [ "$FORCE_RERUN" = "1" ]; then
  python scripts/train_grpo_opd.py \
    --mode grpo \
    --model-name-or-path "$MODEL_NAME" \
    --sft-lora-path checkpoints/group_a_sft_lora \
    --data-dir "$DATA_DIR" \
    --train-tasks-file "$TRAIN_TASKS" \
    --output-dir checkpoints/group_b_grpo \
    --num-steps "$RL_STEPS" \
    --group-size "$GROUP_SIZE" \
    --focus-hard-faults \
    --teacher-budget 0
else
  echo "[Skip] checkpoints/group_b_grpo 已存在，跳过重训。"
fi

echo "--- [Stage 7/9] Week 3 组 C: GRPO + 随机回合教师监督 (Budget=$TEACHER_BUDGET) ---"
if [ ! -f "checkpoints/group_c_random_opd/adapter_config.json" ] || [ "$FORCE_RERUN" = "1" ]; then
  python scripts/train_grpo_opd.py \
    --mode random_opd \
    --model-name-or-path "$MODEL_NAME" \
    --sft-lora-path checkpoints/group_a_sft_lora \
    --data-dir "$DATA_DIR" \
    --train-tasks-file "$TRAIN_TASKS" \
    --output-dir checkpoints/group_c_random_opd \
    --num-steps "$RL_STEPS" \
    --group-size "$GROUP_SIZE" \
    --focus-hard-faults \
    --teacher-mode "$TEACHER_MODE" \
    --teacher-budget "$TEACHER_BUDGET"
else
  echo "[Skip] checkpoints/group_c_random_opd 已存在，跳过重训。"
fi

echo "--- [Stage 8/9] Week 3 组 D: GRPO + 定向故障回合教师监督 (Budget=$TEACHER_BUDGET) ---"
if [ ! -f "checkpoints/group_d_targeted_opd/adapter_config.json" ] || [ "$FORCE_RERUN" = "1" ]; then
  python scripts/train_grpo_opd.py \
    --mode targeted_opd \
    --model-name-or-path "$MODEL_NAME" \
    --sft-lora-path checkpoints/group_a_sft_lora \
    --data-dir "$DATA_DIR" \
    --train-tasks-file "$TRAIN_TASKS" \
    --output-dir checkpoints/group_d_targeted_opd \
    --num-steps "$RL_STEPS" \
    --group-size "$GROUP_SIZE" \
    --focus-hard-faults \
    --teacher-mode "$TEACHER_MODE" \
    --teacher-budget "$TEACHER_BUDGET"
else
  echo "[Skip] checkpoints/group_d_targeted_opd 已存在，跳过重训。"
fi

echo "--- [Stage 9/9] 六组模型统一大考评测 + 打包结果 ---"
python scripts/eval_all_groups.py \
  --backend hf \
  --data-dir "$DATA_DIR" \
  --tasks-file "$TEST_TASKS" \
  --model-name-or-path "$MODEL_NAME" \
  --ckpt-root checkpoints \
  --eval-base \
  --max-tasks "$MAX_EVAL_TASKS" \
  --out-dir outputs

ARCHIVE_NAME="results_week2_week3.tar.gz"
PACK_TARGETS=("outputs" "checkpoints" "data/sft")
if [ -f "$SPLITS_DIR/heldout_leakage_guard.json" ]; then
  PACK_TARGETS+=("$SPLITS_DIR/heldout_leakage_guard.json")
fi

if [ -d "/hy-tmp" ]; then
  tar -czf "/hy-tmp/$ARCHIVE_NAME" "${PACK_TARGETS[@]}"
  cp -f "/hy-tmp/$ARCHIVE_NAME" "./$ARCHIVE_NAME"
else
  tar -czf "./$ARCHIVE_NAME" "${PACK_TARGETS[@]}"
fi

echo "=================================================================="
echo " [ALL DONE] 第 2 + 3 周全部实验顺利完成！$(date)"
echo " 主实验对比表: outputs/final_main_table.md"
echo " 一键下载包  : $ARCHIVE_NAME"
echo " 睡醒后下载回本地即可关机释放实例！"
echo "=================================================================="
