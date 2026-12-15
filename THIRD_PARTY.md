# Python dependencies

Only project sources and a version list are included in the source archive. The following license identifiers are taken from installed package metadata. Preserve each package’s own copyright and license files when distributing dependencies. Container base image and external PBX, firmware and client applications are separate.

|Package|Version|Declared license|
|---|---|---|
|annotated-doc|0.0.7|MIT|
|annotated-types|0.8.0|MIT|
|anyio|4.16.0|MIT|
|Authlib|1.9.11|BSD-3-Clause|
|certifi|2026.11.20|MPL-2.0|
|cffi|2.1.1|MIT-0|
|click|8.5.1|BSD-3-Clause|
|cryptography|51.0.1|Apache-2.0 OR BSD-3-Clause|
|fastapi|0.168.0|MIT|
|h2|4.4.1|MIT|
|hpack|4.2.0|MIT|
|hyperframe|6.1.0|MIT|
|h11|0.16.0|MIT|
|httpcore|1.0.9|BSD-3-Clause|
|httpx|0.29.0|BSD-3-Clause|
|idna|3.22|BSD-3-Clause|
|itsdangerous|2.2.0|BSD License|
|joserfc|1.8.0|BSD-3-Clause|
|opentelemetry-api|1.46.1|Apache-2.0|
|pycparser|3.12|BSD-3-Clause|
|pydantic|2.14.4|MIT|
|pydantic_core|2.50.5|MIT|
|pyserial|3.5|BSD|
|PyYAML|6.0.5|MIT|
|starlette|1.10.0|BSD-3-Clause|
|typing-inspection|0.4.5|MIT|
|typing_extensions|4.16.0|PSF-2.0|
|uvicorn|0.56.0|BSD-3-Clause|
|websockets|16.1.1|BSD-3-Clause|

## YakPhone 推送组件

`tools/install_yakphone.py` 校验并安装 [HaoQiUK/yakphone-push](https://github.com/HaoQiUK/yakphone-push/tree/e03d45d7d6c02a68369a6b572f7c9845497ac836) 中的 Python 消息构造、签名及证书信任模块，调整为包内导入。MIT 许可及原版权声明随组件保存在 `_yakphone/LICENSE`。上游组件不随本仓库源码分发。

## 界面图标

static/icons.js 使用 Lucide 图标，包含 Feather 衍生图形。ISC 和 MIT 许可及版权声明随包提供，见 [图标许可](static/lucide-LICENSE.txt)。
