# 企业服务 Agent 的执行路径选择

在 `KB_AGENT_POLICY=business_native_v1` 下设置 `KB_ADAPTIVE_EXECUTION=1`，新网页任务就会启用这套策略。开关默认关闭。正在恢复的任务使用已记录的策略设置。

| 用户请求或执行观测 | 处理方式 |
|---|---|
| 首轮给出完整工单号，只问当前状态 | 主管通过工具节点执行 `get_my_ticket`。按当前登录用户读库，以回执和最新状态生成答复，模型调用为零。无访问权时返回统一提示。 |
| 首轮只说“处理一下这些逾期工单” | 直接询问工单范围和预期操作。 |
| 首轮明确“先查指定工单的状态，再……” | 执行只读查询，主管继续处理余下诉求。提交答复时，应用按当前用户可见的工单回执拼入第一问的结果。即使查工单被拒，仍可交付第二问有权读取的制度依据。 |
| 可从资料作答的普通问题 | 主管可以直接检索和引用。带附件的请求由核验 Agent 读取材料；建单仍须专业 Agent 获得相应的写入权限。 |
| 同一子任务连续两次检索都没有带回新的索引片段或更新的正文 | 根据实际工具回执撤下本步检索工具，提示利用已有证据、使用其他授权工具或请用户补充资料。新子任务或新业务观测可重新开放检索。 |

首轮和用户范围都经过应用数据库核对。无法确定范围的复杂句、条件句及跨轮请求交给原生主管。缺资料只在明确要求按资料回答、当前全部观测均为成功但查空的检索时输出。工具失败和实际查空分别处理。事件 `adaptive_execution_route`、`tool_effect`、`model_response`、`adaptive_search_paused` 可用于回看每个决定及实际成本。

项目复用 DeepAgents 0.7.38 的主管与专业 Agent、LangChain 1.5.0 的模型和工具中间件，以及 LangGraph 1.2.22 的检查点。按任务选择计算量的思路参考 Adaptive-RAG。本项目自行实现带权限的业务查询、复合请求的只读首步和基于工具回执的检索停止条件。选择器使用显式规则。 [Adaptive-RAG 论文](https://aclanthology.org/2024.naacl-long.389/) · [LangChain 中间件](https://docs.langchain.com/oss/python/langchain/middleware/custom) · [LangGraph 持久化](https://docs.langchain.com/oss/python/langgraph/persistence)

## 复现实验

在项目根目录执行。选择一张空闲 GPU 和一个新输出目录，权重、数据库、日志及检查点均存放在项目的数据盘。也可传入本地 vLLM 端点和模型别名。

```bash
bash scripts/harness.sh run scripts/adaptive_execution_pilot.py --gpu 0 --output /data/zjr/enterprise_kb_agent/artifacts/adaptive_execution_local_01
```

每道题的两组请求都经过登录、聊天 API、真实 worker、工具和回答 API。原策略和新策略共用模型及检索配置，分别从相同的工单、文档快照开始。评估读取回答正文、引用和数据库结果，token 统计读取推理服务实际返回的用量。运行目录中的 `protocol.json`、`summary.json`、`report.md` 分别保存协议、逐题结果和对照表。附加 `--cases mixed ordered_variant ordered_private` 可复测三种复合请求。仅复核已有结果可以将 `--gpu 0` 替换为 `--summarize`。

2026-12-03 的 11 题主对照中，候选通过 9 题，原策略通过 5 题。修复复合请求漏答首步后，另取两道原失败题和一道跨权限新题重测，候选通过 3/3。[发布评测记录](releases/20261205_context_intent/README.md#实验记录)
