# 第三方组件与许可（THIRD PARTY NOTICES）

本软件自身代码版权归项目贡献者所有，按 GPL-3.0-only 授权；下面这些第三方组件随软件一起分发（或按需安装）。
把软件拷贝给现场 / 客户时请保留本文件，不要删除。

## 本项目许可

本项目自身代码版权归项目贡献者所有，按 **GNU General Public License v3.0 only（GPL-3.0-only）** 发布。完整许可文本见 [LICENSE](LICENSE)，项目版权声明见 [COPYRIGHT](COPYRIGHT)。

选择 GPL-3.0-only 的原因：GUI 依赖 PyQt5，而 PyQt5 以 GPL v3 分发；将本项目以 GPLv3 兼容方式发布，才能合法分发 GUI。若需闭源分发，请向 Riverbank 购买 PyQt 商业许可，并重新评估 Qt 的许可条款。

## 1. Python

- 组件：CPython 运行时（如随安装包分发）
- 许可：PSF License Agreement
- 说明：采集器与业务逻辑只依赖 Python 标准库。

## 2. PyQt5 / Qt 5

- 组件：`PyQt5`（Riverbank Computing）、`Qt 5`（The Qt Company）
- 许可：PyQt5 为 **GPL v3**；Qt 5 为 LGPL v3 / GPL v3 / 商业许可三选一
- 说明：本软件按 GPL v3 方式使用 PyQt5。若要闭源分发，请向 Riverbank 购买
  PyQt 商业许可，并按 Qt 的 LGPL/商业条款处理 Qt 库。

## 3. pypdfium2 + PDFium

- 组件：`pypdfium2`（https://github.com/pypdfium2-team/pypdfium2）、`PDFium`（Google / PDFium Authors）
- 许可：pypdfium2 为 **BSD-3-Clause / Apache-2.0**；PDFium 为 **BSD-3-Clause**
- 用途：地图布点里把 PDF 平面图渲染成位图（`gui/map_image.py`）。未安装时只是
  无法导入 PDF，图片平面图不受影响。
- 说明：分发时请随包保留 pypdfium2 与 PDFium 的版权与许可声明
  （安装目录 `pypdfium2-*.dist-info/` 与 pypdfium2 包内 LICENSE 文件）。

## 4. Android SDK Platform-Tools（adb）

- 组件：`adb.exe` 及同目录 DLL（放在 `tools/platform-tools/`）
- 许可：Apache License 2.0（Android Open Source Project）
- 用途：与 Android 终端通信，采集 / 控制手机端 APK。

## 5. 手机端 APK

- 组件：`apk/` 目录下的采集 APK（本项目自建，若内含第三方库请以其许可为准）
- 说明：APK 内的第三方依赖许可见对应库的 LICENSE 文件。

---

如需重新生成完整许可清单，可执行：

```powershell
python -m pip install pip-licenses
pip-licenses --format=markdown --with-urls
```
