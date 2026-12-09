"""单元测试包（stdlib unittest，临时库，不触碰真实 survey_data.db）。

单测默认关闭文件日志（``FG_NO_FILE_LOG=1``）：``collector.cli.main()``
会初始化根日志，若不禁用就会把用例日志写进现场的 ``logs/collector.log``。
需要验证文件日志的用例用 ``unittest.mock.patch.dict`` 自行打开。
"""

import os

os.environ.setdefault("FG_NO_FILE_LOG", "1")
