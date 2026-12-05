# 企业服务 Agent 的上下文优化

`business_native_v1` 支持三种 `KB_HARNESS_CONTEXT_MODE` 配置。`full` 是默认配置，`compact` 启用历史观测压缩与回执去重，`role_scoped` 进一步按角色组织上下文。本轮实测推荐 `compact`。每次调用产生一份临时模型输入，原始对话、委派合同、工具结果和写入回执由现有 DeepAgents、LangGraph 和业务日志持久化。

|环节|实际行为|
|---|---|
|委派|把当前用户原话与主管提出的子任务分别呈现。旧的用户消息在可见对话中按顺序保留。如果上游已把它们移出模型视野，就从原始请求记录补回。当前请求的结构化批准或拒绝随业务上下文提供。|
|资料核验|保留本轮检索正文和原始附件读取结果。历史文档正文折叠为原始引用编号，历史附件保留带行号和置信度的提取字段与原始材料编号。|
|服务办理|接收工单状态、历史回执和截取的核验字段。长日志和文档正文可由相关资料工具读取。写入和不确定状态的回执完整保留。|
|回读|`read_saved_document` 在当前会话的实际检索回执里解析引用编号，通过原知识库接口校验访问权限并比对正文。`read_incident` 使用原有的附件授权与读取流程。网页答案引用使用重新核对的证据。|

`context_projection` 事件记录各角色压缩的工具结果和去掉的重复回执数量。减少的是模型输入里的重复内容，调用次数和整体耗时由真实对照测量。

项目复用 DeepAgents 0.7.38 的委派与压缩、LangChain 1.5.0 的每次模型请求覆写和 LangGraph 的检查点。历史工具结果处理参考《The Complexity Trap》的 observation masking，回读引用参考 Anthropic 的按需加载方法。角色字段、业务回执选择和引用权限检查由本项目实现。[论文](https://arxiv.org/abs/2508.21433) · [Anthropic 上下文工程](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) · [LangChain 上下文工程](https://docs.langchain.com/oss/python/langchain/context-engineering)

## 2026-12-05 对照结果

同一 Qwen3-8B 服务完成 51 项评测。每组执行相同的 16 道固定 ITSM 开发题与一套 4 步网页验收，每项运行一次。工单按实际调用、参数、顺序和数据库状态判分。输入 Token 使用模型服务的用量回执。队列保存 `summary.json` 逐题记录、`report.md` 及 `source.sha256` 源码摘要。[发布评测记录](releases/20261205_context_intent/README.md#实验记录)

|策略|ITSM 通过|ITSM 输入 Token|每道通过题输入 Token|ITSM 耗时 p50|网页请求通过|网页输入 Token|
|---|---:|---:|---:|---:|---:|---:|
|`full`|13/16|265,841|20,449|12.56 秒|4/4|52,651|
|`compact`|14/16|222,353|15,882|13.32 秒|4/4|48,143|
|`role_scoped`|11/16|206,609|18,783|12.91 秒|4/4|46,271|

`compact` 在 ITSM 上少用 **16.36%** 输入 Token，每道通过题的输入成本下降 **22.33%**。两组共同通过的 13 道题也节省 **15.55%**，多通过的一题是「已关闭工单保持原状」。网页三组均调用模型 16 次，`compact` 节省 **8.56%** 输入 Token，覆盖截图排查、跨轮草稿、确认提交、处理状态查询及取消草稿。权限撤回、引用版本变更和历史正文回读由专项回归覆盖。

`role_scoped` 有三道基线通过题退化。两道分派题停在主管尝试调用未开放的写工具，后续未实际委派。管理员删除题在依赖检查之后缺少一次有效的权限校验，删除被业务层拒绝。三组共同失败的两题分别涉及转派未分配工单和删除有未完成依赖的工单，均出现禁止操作尝试，均无对应写入提交。

## 复现

从项目目录运行。GPU 需满足模型服务的显存预留。验收在独立 SQLite 和浏览器工作区运行，使用既有截图、工单及 ITSM 开发对话。每种策略共用模型权重、预算与测试条件。报告里的每成功题输入 Token 将同组失败任务的消耗计入分子。

```bash
bash scripts/harness.sh run scripts/context_optimization_pilot.py \
  --gpu 5 --suite expanded16 \
  --output /data/zjr/enterprise_kb_agent/artifacts/context_optimization_local_01
```
