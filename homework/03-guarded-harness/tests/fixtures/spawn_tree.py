"""生成"父进程 + 忽略 SIGTERM 的子进程"的进程树，用来验证超时与取消是否真的终止了整组进程。

用法（测试把它复制到工作区的 tools/ 目录，经 Sandbox 的命令白名单执行）：
    python tools/spawn_tree.py <输出目录，相对工作区>
输出目录里写 parent.pid / child.pid；子进程持续向 heartbeat 追加时间戳，进程组被终止后心跳应当停止增长。
父进程收到 SIGTERM 会直接退出；子进程忽略 SIGTERM，只有整组 SIGKILL 才能结束它——
所以"只 kill 直接子进程"或"只发一次 SIGTERM"都过不了这个夹具。
"""

import os
import pathlib
import signal
import subprocess
import sys
import time


def child(out: pathlib.Path) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (out / "child.pid").write_text(str(os.getpid()), encoding="utf-8")
    while True:
        with open(out / "heartbeat", "a", encoding="utf-8") as handle:
            handle.write(f"{time.time():.3f}\n")
        time.sleep(0.05)


def main(out: pathlib.Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "parent.pid").write_text(str(os.getpid()), encoding="utf-8")
    # 子进程继承当前的进程组与会话：终止整组时它也会被波及
    subprocess.Popen([sys.executable, str(pathlib.Path(__file__).resolve()), "--child", str(out)])
    while True:
        time.sleep(1)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--child":
        child(pathlib.Path(sys.argv[2]))
    else:
        main(pathlib.Path(sys.argv[1]))
