# 开发与构建

[返回项目首页](../README.md) · [使用与结果说明](USAGE.md)

所有命令均在仓库根目录执行。安装包用户无需安装这些开发工具。

```sh
git clone https://github.com/wulonghui525/model-probe.git
cd model-probe
```

旧版本方案与审查记录保存在 [history/](history/)，当前使用方式以项目首页和本文件为准。

## 从源码运行

源码开发需要 Python 3.11+、Node.js 22.12+（推荐 Node.js 24）。macOS 可在源码目录运行：

```sh
./安装依赖.command
./启动监测台.command
```

也可以手动安装：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.lock
npm ci
npm start
```

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements.lock
npm ci
npm start
```

安装脚本先检查版本，Python 依赖放在项目 `.venv`，启动不依赖 Codex 或个人 skill 环境。如果默认 `python3` 版本过旧，可通过 `LM_MONITOR_PYTHON` 指定 Python 3.11+ 解释器。

`npm ci` 的项目安装步骤会显式执行 `install-electron`，下载锁定版本的桌面运行程序；Electron 45 不再替项目自动下载。不要使用 `--ignore-scripts` 安装后直接启动或打包。构建命令明确禁止自动发布，GitHub 安装包仅由工作流上传为 Actions 产物。

首次打开只读取配置与历史，不发送模型生成请求。数字监测首次使用可能先下载官方指纹参考库；该步骤失败时不会开始付费采样。

## 构建多端 App

构建者额外安装 `uv==0.12.0`，用户不需要安装。以下命令在目标系统上构建本机架构：

```sh
python -m pip install uv==0.12.0
npm run build:local
npm run test:packaged
```

构建产物位于 `dist/packages/`：macOS 为 DMG/ZIP，Windows x64 为 ZIP。内置可迁移的 CPython 3.11.15，按 `requirements.lock` 校验哈希并安装对应平台的 wheel。Python、后端和原生库放在应用资源目录，检测记录与密钥不写入安装目录。打包前检查运行环境的平台、架构和依赖锁；不复制本机虚拟环境、CCSwitch 配置或真实数据。

`npm run build:mac`、`npm run build:win` 可显式选择平台。macOS 可以组装 Windows ZIP，但跨平台产物仍须在 Windows 上执行测试；构建成功不等于已经在目标系统运行验证。首版优先 macOS 当前已验证架构和 Windows x64；Linux、Windows ARM、自动更新暂不提供。

`npm run test:packaged` 使用实际打包资源、内置 Python、临时数据目录和本机模拟上游，验证密钥保存与重启解密、两种协议、历史、用量和 HTML 缩略图，不接触真实配置、不调用收费模型。

当前验收状态：macOS Apple Silicon 已通过本机打包资源集成检查；Windows ZIP 已能组装，尚未完成 Windows 实机验收。跨平台 ZIP 不标记为 Windows 已验证版。

GitHub 的 `Desktop packages` 工作流可手动触发，也可由 `v*` 标签触发，在 macOS/Windows 各自构建、测试，再上传 Actions 下载产物；不会自动公开 GitHub Release。当前 Windows 版本须以该工作流的实际执行结果及 Windows 实机验收为准。

当前包未使用发行证书。macOS 使用本机开发签名；Windows ZIP 未做代码签名。源码公开、打包测试与正式签名发行分别验收。旧 `dist/ModelProbe.app` 和其独立运行环境不受新构建目录影响；旧 `--app-runtime` 脚本仅保留旧版兼容用途。

| 环境变量 | 用途 |
| --- | --- |
| `LM_MONITOR_PYTHON` | 显式指定兼容 Python 解释器 |
| `LM_MONITOR_DATA_DIR` | 指定本地运行数据目录（旧版独立 runtime 同样随此目录） |
| `LM_MONITOR_SOURCE_DB` | 指定只读 CCSwitch 数据库路径 |
| `LM_MONITOR_REFERENCE_AUTO_UPDATE=0` | 禁止后台自动联网更新参考库，供离线运行与集成验证使用；手动更新仍可用 |

## 开发检查与发布准备

```sh
.venv/bin/python -m unittest discover -s tests
npm run check
npm test
python3 scripts/check_public_files.py
```

检查程序使用虚构凭据、MockTransport 和本机回环测试服务，不调用收费模型。CI 配置覆盖 macOS 和 Windows 的源码检查，另在 macOS 进行 Gitleaks 源码扫描，所用 Actions 固定到提交版本。

参考库更新复用锁定版本 `lmfpd==0.2.0` 的版本比较与原子缓存写入；SDK 升级时须同步检查 `_data` 适配。启动和每小时在后台检查，不阻塞 JSONL 命令；检测轮次持有自己的引擎引用，更新不会改变运行中的分析或重算历史。

本机还可运行源码桌面集成检查，使用临时工作区和系统密钥保护，只有回环服务请求：

```sh
npm run test:desktop
```

提交前检查实际暂存内容：

```sh
python3 scripts/check_public_files.py --staged
gitleaks git --pre-commit --staged --redact --no-banner
```

`check_public_files.py --export <尚不存在的目录>` 可导出通过基础隐私检查的源码，再用 `gitleaks dir <目录> --redact` 扫描。图片仍需逐张人工确认，不将真实历史作为演示数据提交。

项目许可见 [LICENSE](../LICENSE)，依赖归属及参考数据范围见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。

## 更新公开截图

```sh
npm run docs:screenshots
```

截图由真实界面加载虚构供应商、保留域名 `.invalid`、模拟结果和计划生成。脚本不启动检测后端，并阻止 HTTP/HTTPS 请求；运行后逐张检查 `docs/images/` 的显示效果再提交。不要使用真实数据库或供应商 Key 制作公开截图。
