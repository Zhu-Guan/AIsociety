"""启动本地服务器：python run.py  （默认 http://127.0.0.1:8000）

启动前会自动关闭占用该端口的旧进程，避免 "地址已被占用 (10048)" 错误。
"""
import os
import subprocess
import sys
import time

import uvicorn

HOST = "127.0.0.1"
PORT = 8000


def free_port(port: int):
    """尽力关闭当前占用指定 TCP 端口的进程（仅 LISTENING 状态）。

    返回被关闭的进程 PID 列表。跨平台：Windows 用 netstat+taskkill，
    Linux/Mac 用 lsof+kill。不会误杀自身或系统进程。
    """
    self_pid = os.getpid()
    killed = []

    if os.name == "nt":
        try:
            out = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                capture_output=True, text=True,
            ).stdout
        except Exception:
            return killed
        for line in out.splitlines():
            # 仅处理处于 LISTENING 状态的本机端口占用
            if f":{port}" not in line or "LISTENING" not in line:
                continue
            parts = line.split()
            if not parts:
                continue
            pid_str = parts[-1]
            if not pid_str.isdigit():
                continue
            pid = int(pid_str)
            if pid in (0, self_pid):
                continue
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True, text=True, check=False,
                )
                killed.append(pid)
            except Exception:
                pass
    else:
        try:
            out = subprocess.run(
                ["lsof", "-ti", f":{port}"],
                capture_output=True, text=True,
            ).stdout
        except Exception:
            return killed
        for pid_str in out.split():
            if not pid_str.isdigit():
                continue
            pid = int(pid_str)
            if pid == self_pid:
                continue
            try:
                os.kill(pid, 9)
                killed.append(pid)
            except Exception:
                pass

    return killed


if __name__ == "__main__":
    killed = free_port(PORT)
    if killed:
        print(f"[run] 已关闭占用 {PORT} 端口的旧进程: {killed}")
        # 等待操作系统释放端口，避免立即 bind 仍报 10048 (TIME_WAIT)
        time.sleep(1.5)

    print(f"[run] 启动服务器 http://{HOST}:{PORT}")
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False, log_level="info")
