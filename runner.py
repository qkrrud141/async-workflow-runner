"""실행파일로 묶을 때 쓰는 시작 파일."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from workflow_runner.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
