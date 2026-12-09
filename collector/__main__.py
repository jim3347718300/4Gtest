"""`python -m collector` 等价于 `python -m collector.cli`。"""

from collector.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
