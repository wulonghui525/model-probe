# 第三方依赖

ModelProbe 源码采用 MIT；各依赖保留自己的许可证。此文件用于说明归属，不替代依赖的完整许可文本。

| 依赖 | 许可证 | 来源 |
| --- | --- | --- |
| Electron | MIT；Chromium 等组件有独立许可证 | https://github.com/electron/electron |
| lmfpd 0.2.0 | MIT（安装包元数据声明） | https://github.com/Ikaleio/lm-detector |
| HTTPX 0.28.1 | BSD-3-Clause | https://github.com/encode/httpx |
| NumPy | BSD-3-Clause 及其随包第三方许可 | https://numpy.org |
| python-zstandard | BSD-3-Clause | https://github.com/indygreg/python-zstandard |
| CPython 3.11.15 | PSF-2.0 及附带组件许可 | https://www.python.org / https://github.com/astral-sh/python-build-standalone |
| electron-builder（构建工具） | MIT | https://github.com/electron-userland/electron-builder |
| uv 0.12.0（构建工具） | MIT / Apache-2.0 | https://github.com/astral-sh/uv |

Node.js 传递依赖的实际版本和许可证见 `package-lock.json`。Python 依赖的锁定版本与哈希见 `requirements.lock`，完整许可文件随其安装包提供，保存在各自的 `.dist-info` 目录中。CPython 及随附组件的许可保留在内置 Python 分发目录。

构建工具的传递依赖 `minimatch` 和 `tar` 通过 `package.json` 的 overrides 固定到修复已知漏洞的版本；因此构建沿用项目的 Node.js 22.12+ 要求。这些构建依赖不进入 App 的运行依赖。

多端打包将项目 LICENSE 和此说明放入资源目录的 `licenses/`，Python 和各依赖的许可随运行环境保留；Electron/Chromium 的许可文件由 electron-builder 保留在相应平台的应用包中。分发时应一并保留。

## 指纹参考数据

指纹识别由 lmfpd 执行。首次加载时 SDK 可能从官方数据站或其镜像下载参考库并保存到系统缓存。本项目不将参考库、缓存或供应商样本作为源码或 App 内容重新分发；数据的使用和再分发条件应以数据提供方的授权为准，不能由 SDK 的 MIT 许可证推断。

模型名和供应商商标属于其各自所有者，界面中的匹配结果不表示获得这些厂商的认证。
