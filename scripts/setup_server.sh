#!/usr/bin/env bash
set -euo pipefail

echo "=========================================="
echo " 1. 配置国内 HuggingFace 镜像与缓存目录并安装依赖"
echo "=========================================="
export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"
if [ -d "/hy-tmp" ]; then
  export HF_HOME="/hy-tmp/hf_cache"
  mkdir -p "$HF_HOME"
  echo "[OK] 检测到 /hy-tmp，HuggingFace 缓存将存放在: $HF_HOME"
fi
pip install -r requirements_server.txt --upgrade-strategy only-if-needed

echo "=========================================="
echo " 2. 运行环境与 Week 1/2 单元测试"
echo "=========================================="
python -m unittest discover -s tests -v

echo "=========================================="
echo " 3. 克隆官方 tau-bench 并切分防泄露数据"
echo "=========================================="
mkdir -p external
if [ ! -d "external/tau-bench" ]; then
  git clone --depth 1 https://ghfast.top/https://github.com/sierra-research/tau-bench.git external/tau-bench \
    || git clone --depth 1 https://gh-proxy.com/https://github.com/sierra-research/tau-bench.git external/tau-bench \
    || git clone --depth 1 https://github.com/sierra-research/tau-bench.git external/tau-bench
fi

TAU_DATA_DIR="external/tau-bench/tau_bench/envs/retail/data"
if [ -d "$TAU_DATA_DIR" ]; then
  echo "[OK] 找到官方 tau-bench retail 数据目录: $TAU_DATA_DIR"
  python scripts/prepare_data_splits.py \
    --retail-data-dir "$TAU_DATA_DIR" \
    --out-dir data/tau_splits \
    --max-pairs-per-split 200
else
  echo "[WARN] 未找到 $TAU_DATA_DIR，请检查 tau-bench 目录结构。"
fi

echo "[DONE] 服务器环境初始化完成！"
