# 离线依赖目录（可选）

现场没有网络时，把 `requirements.txt` 里需要的 wheel 放进本目录，再运行 `启动GUI.bat`。

1. 在一台能上网、Windows 位数与 Python 版本都相同的机器上执行：

   ```powershell
   python -m pip download -r ..\..\requirements.txt -d .
   ```

2. 把整个 `tools\wheels` 目录一起拷到现场软件目录；
3. `启动GUI.bat` 会先尝试
   `python -m pip install --no-index --find-links tools\wheels -r requirements.txt`，
   失败后才回退到公网安装。

注意：wheel 必须与现场 Python 版本 / 架构匹配（例如 `cp314` + `win_amd64`），
否则 pip 会跳过它并报“找不到匹配版本”。
