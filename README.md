<h1 align="center">知页 · Knowledge Desk</h1>

<p align="center"><strong>本地部署的企业知识问答与工单协作 Agent</strong></p>
<p align="center">导入团队文档，上传故障截图或日志，在同一工作台查看带出处的回答、核对原文和办理工单。</p>

<p align="center">
  <img alt="Python 3.12" src="docs/demos/badges/python.png" width="93">
  <img alt="FastAPI" src="docs/demos/badges/fastapi.png" width="92">
  <img alt="DeepAgents" src="docs/demos/badges/deepagents.png" width="142">
  <img alt="LangGraph" src="docs/demos/badges/langgraph.png" width="146">
  <img alt="Haystack" src="docs/demos/badges/haystack.png" width="108">
  <img alt="SQLite" src="docs/demos/badges/sqlite.png" width="112">
  <img alt="Tesseract OCR" src="docs/demos/badges/tesseract.png" width="111">
</p>

<p align="center">
  <a href="#功能">功能</a> · <a href="#快速开始">快速开始</a> · <a href="#使用示例">使用示例</a> · <a href="docs/demos/README.md">操作演示</a>
</p>

[![知页工作台实拍，从 VPN 故障截图得到排查建议并打开知识库引用](docs/demos/teaser.png)](docs/demos/01-native-service-workflow.mp4)

<p align="center"><a href="docs/demos/01-native-service-workflow.mp4"><strong>观看完整操作录屏</strong></a> · 1 分 56 秒</p>

## 功能

- **文档问答与原文引用**。导入文本型 PDF、DOCX、Markdown、TXT 或 CSV，按知识库访问权限检索。点击答案出处可查看知识库原文。
- **截图与日志取证**。在对话里上传故障材料，系统用 OCR 和日志解析提取错误码、环境与现象，保留对应来源。
- **多 Agent 工单协作**。主管分派资料核验和服务办理，Agent 准备带故障事实的草稿，员工核对后提交。管理员可接单并登记处理结果，员工可以继续追问进度。
- **可配置的检索与执行**。支持意图融合、多查询召回、RRF 和重排。具名工单的状态查询可直接读取授权记录，`compact` 可压缩历史工具结果并按引用回读。

| 查看引用原文 | 核对工单草稿 |
| :---: | :---: |
| [![原文预览窗口](docs/demos/source-preview.png)](docs/demos/source-preview.png) | [![待确认的 VPN 故障工单](docs/demos/ticket-preview.png)](docs/demos/ticket-preview.png) |

## 快速开始

准备 Python 3.12 和 Bash。将下例中的数据目录换成你机器上可写的位置，应用会在其中保存资料、数据库和运行日志。

```bash
git clone https://github.com/yeruoxiangchen/enterprise_agent.git
cd enterprise_agent

export KB_DATA_DIR=/data/zjr/enterprise_kb_agent_demo
export KB_MODE=extractive KB_AGENT_POLICY=fixed_rag_v1
mkdir -p "$KB_DATA_DIR/tmp"
export TMPDIR="$KB_DATA_DIR/tmp" PIP_CACHE_DIR="$KB_DATA_DIR/cache/pip"
python3.12 -m venv "$KB_DATA_DIR/venv"
"$KB_DATA_DIR/venv/bin/python" -m pip install '.[incident]'
bash scripts/run.sh init
bash scripts/run.sh demo
bash scripts/run.sh serve
```

打开 [http://127.0.0.1:8768](http://127.0.0.1:8768)。用 `init` 写到 `$KB_DATA_DIR/credentials.txt` 的管理员账号登录，在 **知识问答** 输入 `出差住宿报销标准是多少？`，然后点击回答中的「来源与过程」查看出处。这个文档检索模式可以直接使用示例数据。

### 启用多 Agent 服务

停止前台服务，在同一个数据目录下配置支持工具调用的 OpenAI 兼容模型，再启动网页。按实际情况填写模型别名；有鉴权的端点通过 `KB_LLM_API_KEY` 提供密钥。

```bash
"$KB_DATA_DIR/venv/bin/python" -m pip install -r requirements.harness.lock
export KB_MODE=agent KB_AGENT_POLICY=business_native_v1
export KB_LLM_BASE_URL=http://127.0.0.1:8000/v1 KB_LLM_MODEL=qwen3-8b
export KB_ADAPTIVE_EXECUTION=1 KB_HARNESS_CONTEXT_MODE=compact
bash scripts/run.sh serve
```

截图识别需要配置 Tesseract 或已有 OCR 后端。意图融合和多查询检索所需的 BGE 服务及开关见[完整配置](docs/releases/20261205_context_intent/README.md#启用网页策略)。

## 使用示例

1. 在 **文档资料** 上传团队手册并等待入库。在 **知识问答** 添加一张报错截图，提问「请根据截图和知识库给我 VPN 登录失败的排查建议」。
2. 点击 **来源与过程**，打开引用原文。然后在同一会话追问「把这个故障整理成工单草稿，保留系统、错误码和故障描述」。
3. 进入 **服务工单** 检查并确认提交。管理员接单并登记结果后，员工可以回到对话中查询工单状态。

[逐步演示与更多界面截图](docs/demos/README.md)

## 文档

- [完整配置与模型接入](docs/releases/20261205_context_intent/README.md#启用网页策略) · [Go 模型网关](docs/model-gateway.md)
- [意图检索](docs/intent_rag.md) · [任务路径](docs/adaptive_execution.md) · [上下文压缩](docs/context_optimization.md)
- [版本记录与评测](docs/versions.md)
