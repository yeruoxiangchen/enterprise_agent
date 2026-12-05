#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
KB_STRATEGY_ROOT=/data/zjr/enterprise_kb_agent
export KB_DATA_DIR="$KB_STRATEGY_ROOT"
export TMPDIR="$KB_STRATEGY_ROOT/tmp"
export TORCH_HOME="$KB_STRATEGY_ROOT/cache/torch"
export HF_HOME="$KB_STRATEGY_ROOT/cache/huggingface"
export HF_HUB_CACHE="$HF_HOME/hub"
export TORCH_EXTENSIONS_DIR="$KB_STRATEGY_ROOT/cache/torch_extensions"
export MPLCONFIGDIR="$KB_STRATEGY_ROOT/cache/matplotlib"
export XDG_CACHE_HOME="$KB_STRATEGY_ROOT/cache"
export VLLM_CACHE_ROOT="$KB_STRATEGY_ROOT/cache/vllm"
export TRITON_CACHE_DIR="$KB_STRATEGY_ROOT/cache/triton"
export TORCHINDUCTOR_CACHE_DIR="$KB_STRATEGY_ROOT/cache/torchinductor"
export CUDA_CACHE_PATH="$KB_STRATEGY_ROOT/cache/cuda"
export PYTHONDONTWRITEBYTECODE=1 HAYSTACK_TELEMETRY_ENABLED=false HAYSTACK_CONTENT_TRACING_ENABLED=false
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 TOKENIZERS_PARALLELISM=false
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 LANGSMITH_TRACING=false
export NO_PROXY="127.0.0.1,localhost,::1${NO_PROXY:+,$NO_PROXY}"
export no_proxy="$NO_PROXY"
export PYTHONPATH="$PROJECT_DIR:$PROJECT_DIR/scripts:$KB_STRATEGY_ROOT/benchmarks/crm-agent-bench/src"
cd "$PROJECT_DIR"
exec "$KB_STRATEGY_ROOT/venv-intent-rag/bin/python" -B -u scripts/intent_rag_eval.py "$@"
