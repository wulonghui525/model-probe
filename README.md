# ModelProbe · 模型探针

**把每家供应商的数字指纹、鹈鹕作品和本轮用量，放在一起看。**

[![License: MIT](https://img.shields.io/badge/License-MIT-207b63.svg)](LICENSE)
![Platform](https://img.shields.io/badge/Platform-macOS%20%7C%20Windows%20Preview-526b5b.svg)

ModelProbe 是本地运行的多供应商模型监测工具。你可以手工添加 API 供应商，或从 CCSwitch 单向读取配置，按供应商选择模型与思考强度，手动或定时执行检测，回看每轮结果的变化。

[下载与平台](#下载与平台) · [功能预览](#功能预览) · [快速上手](#快速上手) · [使用文档](docs/USAGE.md) · [开发与构建](docs/DEVELOPMENT.md)

![ModelProbe 监测总览：并排查看三家示例供应商的指纹、鹈鹕、模型、时间和用量](docs/images/monitor.png)

*以上及下文截图均由真实界面加载模拟数据生成。供应商、API 地址、检测结果和鹈鹕作品均为演示内容，不代表实际供应商的测评。*

## 能做什么

| 功能 | 说明 |
| --- | --- |
| 一轮一卡片 | 将数字指纹、鹈鹕图片、请求模型、思考强度、检测时间、耗时和 Token 放在同一张卡片中 |
| 两种检测方式 | 使用 lmfpd 数字指纹进行参考库匹配；通过鹈鹕 HTML/SVG 作品观察生成表现 |
| 按供应商选择参数 | 单家监测时选择该家的模型与思考强度，默认记住上一次选择；批量使用各家自己的选择 |
| 手动与定时监测 | 支持单家、所选、全部已启用，以及每日或按间隔执行；可随时停用某家供应商 |
| 历史与统计 | 按供应商、类型、状态和日期查询；每页 20 轮，同轮结果不拆页，统计覆盖全部筛选结果 |
| 两种配置来源 | 手工创建供应商，或只读同步 CCSwitch Codex API Key 配置；手工配置不写回 CCSwitch |

## 下载与平台

当前版本：**v0.4.1**。安装包内置 Python 和检测依赖，用户无需另装 Python、Node.js 或 uv。CCSwitch 为可选接入，未安装也能手工创建供应商。

| 平台 | 安装包 | 验证状态 |
| --- | --- | --- |
| macOS · Apple Silicon（M 系列） | `ModelProbe-0.4.1-mac-arm64.dmg` / `.zip` | 已通过本机打包资源集成检查 |
| Windows 10/11 · x64 | `ModelProbe-0.4.1-win-x64.zip` | 已生成测试包，尚待 Windows 实机验收 |

安装包发布入口为本仓库的 [Releases](https://github.com/wulonghui525/model-probe/releases)。**当前安装包已在本地构建，尚未上传 GitHub Releases**；未发布时可按[开发文档](docs/DEVELOPMENT.md#从源码运行)运行源码。

macOS 打开 DMG 后将应用拖入“应用程序”；Windows 请完整解压 ZIP 后运行 `ModelProbe.exe`。本版暂不提供 macOS Intel、Windows ARM 和 Linux 安装包。签名、构建方式和平台验收详情见[构建说明](docs/DEVELOPMENT.md#构建多端-app)。

## 快速上手

1. **接入供应商**：点击“新增供应商”填写名称、API 地址、协议、Key 和默认模型；也可以点击“同步 CCSwitch”。
2. **启用监测**：新供应商默认停用，主动启用后才进入批量和定时监测范围。
3. **选择检测**：勾选数字指纹、鹈鹕动画或两者，点击该家“监测”，确认模型与思考强度后开始。
4. **查看结果**：在总览比较各家卡片，点击图片查看原始动画，在“任务历史”查询历次结果与用量。

首次打开、刷新、保存供应商和查看已保存的动画不发送模型生成请求。开始检测会调用供应商 API：每家数字指纹基础 **3 次请求**，鹈鹕 **1 次请求**；可恢复的请求失败最多额外尝试一次，可能产生供应商费用。

## 功能预览

<details>
<summary>按供应商选择模型与思考强度</summary>

从该家的模型目录选择，或手工填写模型名；默认使用该家上一次确认的选择。

![供应商监测弹窗：选择模型、参考类别与思考强度](docs/images/model-selection.png)

</details>

<details>
<summary>按轮次查询历史与 Token 用量</summary>

数字指纹与鹈鹕一起展示，支持筛选和分页，统计覆盖全部筛选结果。

![任务历史：轮次卡片、筛选条件、请求用量和分页信息](docs/images/history.png)

</details>

<details>
<summary>每日或按间隔执行监测计划</summary>

选择全部已启用供应商或固定名单，使用各家上次选择，也可为计划统一指定参数。

![定时计划：每日巡检、间隔监测及启用暂停开关](docs/images/schedules.png)

</details>

## 如何理解结果

- **数字指纹**反映本次输出与参考库类别的统计匹配。合并类别无法区分组内模型；未收录模型仍可采样，身份需要复核。
- **降智风险参考分**是应用的筛查规则，不是经过验证的真实降智概率。一次不符结果应结合重复检测、原始回复和上游错误判断。
- **鹈鹕作品**用于观察生成表现，不能单独证明模型身份。
- **Token 用量**按供应商返回的 usage 汇总，包含失败和重试的已报告用量；未返回或部分返回会明确标注。

三份完整数字回复原样交给 `lmfpd==0.2.0`，不会因数字数量或格式差异在 App 中拦截、补数或删数。详细规则见[使用与结果说明](docs/USAGE.md#请求和结果规则)。

## 接口与数据

支持 **OpenAI 兼容 Responses、Chat Completions**，可处理流式和完整 JSON 返回。符合这些协议的不同厂商或中转服务可以接入；原生 Anthropic Messages、Gemini、OAuth、网页登录及自定义认证头暂未适配。

指纹评分在本机完成，参考库由 SDK 下载，启动后及运行期间每小时自动检查更新，也可在设置中立即更新。更新失败保留本地库；已开始的检测和历史结果使用原来的版本。模型请求只发给所选供应商，Key 和回复不上传到指纹网站评分。手工 Key 由系统 safeStorage 加密保存，CCSwitch 配置只读同步，鹈鹕 HTML 在隔离窗口中预览。

检测记录保存在本机，仍可能包含私人地址和原始回复。隐私边界与问题报告方式见 [SECURITY.md](SECURITY.md)。

## 开发与参与

采用 Electron、Python 和 SQLite。源码运行、两端打包、离线检查、更新截图和开源检查均见[开发文档](docs/DEVELOPMENT.md)。

欢迎通过本仓库 Issues 提交问题或建议，通过 Pull Request 贡献修复。报告兼容性问题时，请附版本、操作系统、协议、脱敏后的错误和复现步骤，使用虚构配置；不要粘贴真实 Key 或上传数据库。

项目源码采用 [MIT 许可证](LICENSE)。感谢 [lm-detector / lmfpd](https://github.com/Ikaleio/lm-detector) 提供数字指纹能力，以及 [CC Switch](https://github.com/farion1231/cc-switch) 的本地供应商配置能力。依赖与参考数据的许可范围见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
