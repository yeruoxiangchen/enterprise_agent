# 从 VPN 报错到提交工单

员工上传一张 VPN 登录失败的截图。助手根据截图和知识库给出排查建议。若需要 IT 介入，员工可以在同一会话里请助手整理工单。

[观看操作录屏](vpn-workflow.mp4)

## 核对回答引用的手册

点回答下方的 **来源与过程**，再点右侧的 **VPN认证故障.md**。弹窗展示被引用的手册原文，这里可以看到 HTTP 401 的第一步排查要求是核对账户有效期和访问权限。

[![知识问答页中，橙框分别标出回答下方的「来源与过程」和右侧的 VPN 手册](source-entry.png)](source-entry.png)

[打开后的手册原文](source-preview.png)

## 把待确认草稿提交给 IT

在同一个问答里说「把这个故障整理成工单草稿」。打开左侧的 **服务工单**，找到状态为 **待确认** 的「VPN登录故障」，检查操作系统、错误码和故障描述，点击 **确认提交**。状态变成 **已提交** 后，IT 管理员可以接单并记录处理结果，员工可以回到对话查询进度。

[![服务工单页显示待确认的 VPN 登录故障、截图提取出的信息和确认提交按钮](ticket-preview.png)](ticket-preview.png)

界面和录屏使用合成 VPN 故障材料，复用了一次实际执行的问答与工单记录。录屏展示在工作台打开文档原文并确认提交草稿的过程。

[历史端到端录屏](https://github.com/yeruoxiangchen/enterprise_agent/blob/6c05b5b99d30b5001e35fb464ae260baa6231e83/docs/demos/01-native-service-workflow.mp4) · [浏览器业务检查](../releases/20261116/browser-checks.json) · [运行与配置](../../README.md#快速开始)
