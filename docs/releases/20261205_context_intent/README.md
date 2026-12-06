# 企业知识问答与服务 Agent · 2026-12-05

本版将知识接入、附件取证、意图路由和检索策略接入同一个 `business_native_v1` 网页入口。运行时可分别启用任务路径选择与 `compact` 上下文压缩。

## 功能与实现

| 简历中的能力 | 从这里核对 |
|---|---|
| 知识接入与多模态取证 | [文档解析及分块](../../../kb/extract.py)、[知识索引](../../../kb/ingestion.py)、[OCR 与日志字段定位](../../../kb/incidents.py)、[授权引用与草稿证据](../../../kb/harness/ports.py) |
| 细粒度意图识别 | [三路分类融合、原文实体核验](../../../kb/intent_rag.py)、[初次委派和业务入口](../../../kb/harness/native_application.py)、[评测与接口修复记录](../../intent_rag.md) |
| 复杂查询与 RAG 优化 | [查询拆解与改写、并行召回、RRF 及 LLM 精排](../../../kb/intent_rag.py)、[CPU BGE 重排](../../../kb/reranking.py)、[Pro Git 同题检索成绩](../../intent_rag.md#pro-git-同题对照) |
| 按任务选择执行路径 | [工单直查、有序复合请求、重复检索检查](../../../kb/harness/adaptive_execution.py)、[已有试点](../../adaptive_execution.md) |
| `compact` 上下文压缩 | [历史工具回执与引用投影](../../../kb/harness/context_projection.py)、[策略与配对结果](../../context_optimization.md) |

## 启用网页策略

在 Python 3.12 环境安装已有的 Agent 依赖和 Haystack。提供支持工具调用的 OpenAI 兼容模型服务。意图分类模型的 BGE 向量由兼容的 embeddings 服务提供，应用默认请求的模型名为 `bge-small-zh-v1.5`。仓库提供 [CPU 向量服务入口](../../../scripts/intent_embedding_service.py) 和 [CPU BGE 重排入口](../../../scripts/reranker_worker.py)。如需截图 OCR，安装 Tesseract 和所需语言包，或配置已有 OCR 后端。

```bash
export KB_DATA_DIR=/data/zjr/enterprise_kb_agent
mkdir -p "$KB_DATA_DIR/tmp" "$KB_DATA_DIR/cache/pip"
export TMPDIR="$KB_DATA_DIR/tmp" PIP_CACHE_DIR="$KB_DATA_DIR/cache/pip"
export TORCH_HOME="$KB_DATA_DIR/cache/torch" HF_HOME="$KB_DATA_DIR/cache/huggingface"
export HF_HUB_CACHE="$HF_HOME/hub" TORCH_EXTENSIONS_DIR="$KB_DATA_DIR/cache/torch_extensions"
export MPLCONFIGDIR="$KB_DATA_DIR/cache/matplotlib"
python3.12 -m venv "$KB_DATA_DIR/venv-web"
source "$KB_DATA_DIR/venv-web/bin/activate"
python -m pip install '.[incident]' -r requirements.harness.lock 'haystack-ai==3.4.1'
export KB_MODE=agent KB_AGENT_POLICY=business_native_v1
export KB_LLM_BASE_URL=http://127.0.0.1:8000/v1 KB_LLM_MODEL=qwen3-8b
export KB_INTENT_EMBED_BASE_URL=http://127.0.0.1:18881/v1
export KB_RERANKER_PATH="$KB_DATA_DIR/models/bge-reranker-base"
export KB_RERANK_PYTHON="$KB_DATA_DIR/venv-rerank/bin/python"
export KB_INCIDENT_OCR_BIN="$(command -v tesseract)"
export KB_INTENT_RAG=1 KB_ADAPTIVE_EXECUTION=1 KB_HARNESS_CONTEXT_MODE=compact
python -B -m uvicorn kb.app:app --host 127.0.0.1 --port 8768
```

上面的模型服务地址、别名、重排权重位置与解释器应对应实际环境。CPU 向量和重排进程所在的 Python 需要 PyTorch 和 Transformers。独立比较时分别控制三个开关。`role_scoped` 可在研究交接策略时启用，`compact` 是本轮推荐用于降低输入成本的设置。

## 实验记录

| 核对项 | 来源与结果 |
|---|---|
| 检索排序 | 2026-11-22 Pro Git 同题对照。单查询＋BGE 对比多查询＋RRF＋BGE＋LLM，Recall@5 91.67% → 92.86%，MRR@10 74.96% → 85.65%。同轮问答自动评分 90/100 → 88/100。 |
| 历史 93% 技术问答 | 2026-10-29 的 100 道开发题，固定 RAG＋BGE 由统一 v4.1 自动评审得到 93/100。 |
| 历史 80.3% ITSM 与 GraphAgent 72.7% | 2026-11-13 同轮公开 ITSM66 本地协议，业务版 53/66，GraphAgent 参考版 48/66。见[当时的原始记录](../../../CURRENT_STATUS_AND_NEXT_STEPS_20261113.md)。 |
| 新意图主管 ITSM66 | 2026-11-22 r3 原版和候选各 56/66，候选 2 条评测异常计入分母。同轮使用相同任务、用户模拟和判分。 |
| 路径选择 | 2026-12-03 同批 11 道 Web 开发题 5/11 → 9/11。定向复测 3 道复合请求，候选 3/3。单独的具名状态查询可通过授权读库完成。 |
| 上下文压缩 | 2026-12-05，原策略和 `compact` 在固定 16 道 ITSM 开发题上通过 13/16 → 14/16，总输入 Token 265,841 → 222,353。两组网页请求均 4/4，输入 Token 52,651 → 48,143。另测的 `role_scoped` 在 ITSM 上为 11/16。 |

各项数字来自表中标明的独立同题对照。发布候选通过 144 项 CPU 功能回归，组合开关用例覆盖网页调用入口、并行召回和单会话文档引用回读。其他回归覆盖附件权限、文档更新后的引用校验和工单恢复。模型评测脚本使用预先准备的评测语料、任务环境和本地权重。入口包括[意图与检索](../../../scripts/run_intent_rag.sh)、[路径选择](../../../scripts/adaptive_execution_pilot.py)和[上下文对照](../../../scripts/context_optimization_pilot.py)。
