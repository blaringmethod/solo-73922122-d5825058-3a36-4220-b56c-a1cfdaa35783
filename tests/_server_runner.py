"""测试辅助：在子线程里跑 uvicorn，靠停止文件优雅退出（不依赖进程信号）。"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path


def main() -> None:
    stop_file = Path(sys.argv[1])
    port = int(sys.argv[2])
    db_path = sys.argv[3]
    max_lifetime = float(sys.argv[4]) if len(sys.argv) > 4 else 180.0

    os.environ["REGROUND_DB_PATH"] = db_path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    import uvicorn

    config = uvicorn.Config(
        "app.main:app", host="127.0.0.1", port=port, log_level="warning"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + max_lifetime
    while thread.is_alive() and not stop_file.exists() and time.time() < deadline:
        time.sleep(0.05)
    server.should_exit = True
    thread.join(timeout=10)
    os._exit(0)


if __name__ == "__main__":
    main()
