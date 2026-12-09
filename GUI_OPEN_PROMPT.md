# 给 AI 助手的提示词：打开 4G 采集工具 GUI

把下面整段内容复制给你的 AI 助手：

---

你在 Windows 本机上工作，项目目录是 `G:\4Gtest`。请帮我打开这个项目的 PyQt5 图形界面（GUI），不要修改任何代码、数据库或配置文件，也不要运行测试套件。

## 环境信息

- 操作系统：Windows
- 项目根目录：`G:\4Gtest`
- Python：3.14.5
- PyQt5：已安装，启动模块为 `gui`
- GUI 入口：`G:\4Gtest\gui\__main__.py`，实际调用 `gui/app.py` 的 `run()`
- 数据库：`G:\4Gtest\survey_data.db`
- adb 默认位置：`G:\4Gtest\tools\platform-tools\adb.exe`
- 首次实际启动后会生成 `G:\4Gtest\gui.ini`

## 任务

1. 确认当前目录是 `G:\4Gtest`。
2. 确认 PyQt5 可用：
   ```powershell
   python -c "import PyQt5; print('PyQt5 OK')"
   ```
   如果报 `No module named PyQt5`，再执行：
   ```powershell
   python -m pip install -r requirements.txt
   ```
3. **不要设置** `QT_QPA_PLATFORM=offscreen`。如果当前终端已有这个环境变量，先清除：
   ```powershell
   Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
   ```
4. 用「非阻塞」方式启动 GUI，避免终端一直卡住，同时保留启动日志：
   ```powershell
   Set-Location 'G:\4Gtest'
   $p = Start-Process -FilePath 'python' `
       -ArgumentList '-m','gui' `
       -WorkingDirectory 'G:\4Gtest' `
       -RedirectStandardOutput 'G:\4Gtest\gui_stdout.log' `
       -RedirectStandardError 'G:\4Gtest\gui_stderr.log' `
       -PassThru
   $p.Id | Set-Content 'G:\4Gtest\gui_pid.txt'
   $p.Id
   ```
5. 等待 3~5 秒后确认窗口已出现（PID 已写入 `gui_pid.txt`，可以在下一个命令中使用）：
   ```powershell
   Start-Sleep -Seconds 3
   $guiPid = Get-Content 'G:\4Gtest\gui_pid.txt'
   Get-Process -Id $guiPid -ErrorAction SilentlyContinue |
       Select-Object Id, ProcessName, MainWindowTitle
   ```
   如果窗口标题查不到，也可以检查是否有新启动的 Python 进程：
   ```powershell
   Get-Process python -ErrorAction SilentlyContinue |
       Sort-Object StartTime -Descending |
       Select-Object -First 3 Id, StartTime, MainWindowTitle
   ```
   如果进程已退出，请查看：
   ```powershell
   Get-Content 'G:\4Gtest\gui_stderr.log' -Tail 80
   ```

## 成功标准

- GUI 窗口标题包含「4G 射频信号全量采集工具」。
- 左侧能看到 6 个导航页：设备管理、工程管理、采样点管理、执行测试、实时分析、结果与报告。
- 不需要连接手机也能打开界面；连接设备是后续操作。

## 如果启动失败

请用带控制台的方式再启动一次，并读取错误日志：

```powershell
Set-Location 'G:\4Gtest'
python -m gui *> gui_start_error.log
```

注意：这条命令会阻塞到 GUI 关闭，请在可见的 PowerShell 窗口中执行。然后查看：

```powershell
Get-Content 'G:\4Gtest\gui_start_error.log' -Tail 80
```

把完整报错贴给我，不要自行改动业务代码。

## 请不要做

- 不要运行 `python -m unittest`。
- 不要删除或重建 `survey_data.db`。
- 不要修改 `gui.ini`、源码、数据库。
- 不要把 `QT_QPA_PLATFORM` 设为 `offscreen`。
- 不要用阻塞命令启动 GUI 后一直等待。

完成后请告诉我：是否成功打开、进程 PID、窗口标题，以及是否出现报错。
