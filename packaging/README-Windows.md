# 4Gtest 1.37 Windows 安装与使用说明

## 1. 系统要求

- Windows 10 / Windows 11，64 位（x64）
- 建议 4 GB 以上内存；安装后约占 300–500 MB 磁盘空间
- 显示分辨率 1920×1080 及以上；支持 Windows 125% / 150% 缩放。14 寸 1080P 在 150% 缩放下（逻辑约 1280×672）会自动收紧窗口，内容超出时页面可滚动
- 手机 USB 驱动由手机厂商提供，安装程序不会自动安装或替换 USB 驱动
- 不需要预装 Python、PyQt5、adb 或 PDF 阅读器

## 2. 安装

1. 双击 `4Gtest-Setup-1.37.exe`。
2. 阅读并接受《最终用户许可协议》（EULA）。
3. 安装程序默认按“当前用户”安装到：

   ```text
   %LOCALAPPDATA%\Programs\4Gtest
   ```

   不需要管理员权限；也可以选择其它当前用户可写目录。
4. 可勾选“创建桌面快捷方式”；开始菜单会创建程序快捷方式和协议文档入口。
5. 安装完成后可直接启动，或以后从开始菜单 / 桌面快捷方式启动 `4Gtest.exe`。

安装包不包含 `survey_data.db`、`logs`、`photos`、`gui.ini`，首次启动时在程序目录自动生成空数据库和运行目录。

## 3. 首次启动

- 程序会在 `4Gtest.exe` 同目录创建：
  - `survey_data.db`：空数据库（schema v5）
  - `logs\`：GUI / 采集日志
  - `photos\`：点位四周照片（使用拍照功能时）
  - `gui.ini`：窗口状态、手机号、导出路径等本机配置
- 数据库只包含表结构，不包含任何示例工程或真实勘察数据。
- 日志默认 2 MB × 3 份轮转；设置环境变量 `FG_LOG_DIR` 可改到其它可写目录。

## 4. 手机连接与辅助 APK

1. 在手机上开启“开发者选项”和“USB 调试”。
2. 用数据线连接电脑，手机弹出“允许 USB 调试”时选择允许。
3. 安装程序已自带 Android Platform-Tools，`adb.exe` 位于：

   ```text
   <安装目录>\_internal\tools\platform-tools\adb.exe
   ```

   程序会优先使用该副本，不需要把 adb 加入系统 PATH。
4. 安装包自带辅助 APK `cellprobe-1.4.0.apk`，位于：

   ```text
   <安装目录>\_internal\apk\cellprobe-1.4.0.apk
   ```

   连接设备后按界面提示安装；vivo / OPPO 等机型可能需要在开发者选项中开启“USB 安装”。
5. 如果电脑识别不到手机，请先安装手机厂商的 USB 驱动；这不是本软件能替代的步骤。

## 5. 数据、升级与卸载

- **升级**：直接运行新版本安装包覆盖安装即可。安装程序只替换程序文件，不会删除数据库、日志、照片或 `gui.ini`。
- **备份**：退出程序后，复制 `survey_data.db`（以及需要保留的 `photos\`）即可；数据库使用 WAL 模式，复制前请确保程序已退出。
- **卸载**：通过 Windows“设置 → 应用”卸载。卸载程序默认保留 `survey_data.db`、`logs\`、`photos\`、`gui.ini`，避免误删现场数据。
- **彻底清理**：先备份需要保留的数据，再手动删除整个安装目录（默认 `%LOCALAPPDATA%\Programs\4Gtest`）。

## 6. 常见问题

### 启动后闪退

查看安装目录下：

```text
logs\gui_start_error.log
logs\gui.log
```

也可以运行 `4Gtest.exe --selftest` 做一次不打开主窗口的自检；结果写入
`logs\selftest.log`，可用于判断 Qt 插件、PDFium、adb/APK 和工程包功能是否正常。

若日志目录不可写，请把程序安装到当前用户有写权限的目录，或以当前用户身份重新安装。

### PDF 平面图无法渲染

安装包已包含 PDFium DLL。若仍提示缺少 pypdfium2，请确认 `_internal\pypdfium2_raw\pdfium.dll` 未被杀毒软件隔离，并重新安装。

### 找不到 adb / 找不到设备

- 确认 `_internal\tools\platform-tools\adb.exe` 存在；
- 在命令行执行 `adb devices`，确认手机已授权；
- 检查手机 USB 驱动、数据线是否支持数据传输；
- 可设置环境变量 `ADB_PATH` 指向其它 adb.exe。

### 杀毒软件误报

PyInstaller 打包的程序可能被个别杀毒软件误判。请将安装目录加入信任列表，或使用官方发布的 SHA-256 校验值核对安装包。

## 7. 文档与许可

安装目录下 `docs\` 包含：

- `EULA.txt`：最终用户许可协议
- `LICENSE`：GNU General Public License v3
- `COPYRIGHT`、`THIRD_PARTY_NOTICES.md`：版权与第三方组件声明
- `DISCLAIMER.md`：免责声明与合规使用提示

本项目按 GPLv3 分发；PyQt5 / Qt 5 采用 GPLv3 或商业许可，pypdfium2 / PDFium 采用 Apache-2.0 / BSD-3-Clause 等许可，Android Platform-Tools 采用 Android SDK 许可。详见 `THIRD_PARTY_NOTICES.md`。
