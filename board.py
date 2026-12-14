#!/usr/bin/env python3
"""LLM 棋盘命令行入口。用法: python board.py --help  (详见 README.md)"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from llmboard.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
