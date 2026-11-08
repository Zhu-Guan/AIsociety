"""命令行一键切换世界模式（需要服务已经在运行）。

用法（在 backend 目录下）：
    ..\\Aisocial\\Scripts\\python.exe set_mode.py status      # 查看当前模式
    ..\\Aisocial\\Scripts\\python.exe set_mode.py survival    # 关闭餐厅/医院/武器库 → 纯生存博弈
    ..\\Aisocial\\Scripts\\python.exe set_mode.py civilized   # 全部开启 → 文明模式
    ..\\Aisocial\\Scripts\\python.exe set_mode.py survival --port 8000

三个设施全关时后端自动判定 game_mode=survival，AI 观察里会移除购买类工具，
并改为「采集维生 + 自动打造 + 结盟/背叛/攻击」的纯博弈玩法。
"""
import argparse
import json
import sys
import urllib.error
import urllib.request

# 三种设施与中文名，用于打印
FACILITIES = {
    "restaurant": "餐厅",
    "hospital": "医院",
    "weapon": "武器库",
}

PRESETS = {
    "survival": {"restaurant": False, "hospital": False, "weapon": False},
    "civilized": {"restaurant": True, "hospital": True, "weapon": True},
}


def _request(url: str, payload: dict | None = None, timeout: float = 8.0) -> dict:
    data = None
    headers = {}
    method = "GET"
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _describe(payload: dict) -> str:
    facs = payload.get("facilities") or {}
    parts = []
    for key, label in FACILITIES.items():
        on = facs.get(key, True)
        parts.append(f"{label}{'开启' if on else '关闭'}")
    mode = payload.get("game_mode", "?")
    mode_cn = "纯生存博弈" if mode == "survival" else "文明模式"
    return f"{mode_cn}（game_mode={mode}） | " + " / ".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser(description="切换世界模式（餐厅/医院/武器库开关）")
    ap.add_argument("mode", choices=["status", "survival", "civilized"],
                    help="status=查看；survival=纯生存博弈；civilized=文明模式")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--wait", type=float, default=0.0,
                    help="最多等待多少秒让服务就绪（配合启动脚本使用）")
    args = ap.parse_args()

    base = f"http://{args.host}:{args.port}"

    if args.wait > 0:
        import time
        deadline = time.time() + args.wait
        while time.time() < deadline:
            try:
                _request(f"{base}/api/facilities", timeout=2.0)
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.6)

    try:
        if args.mode == "status":
            payload = _request(f"{base}/api/facilities")
            print(_describe(payload))
            return 0

        payload = _request(f"{base}/api/facilities",
                           {"facilities": PRESETS[args.mode]})
        print("已切换：" + _describe(payload))
        if args.mode == "survival":
            print("AI 从下一回合起进入纯生存博弈：采集维生 / 材料够自动打造升级武器 / 无决斗 / 无药可买。")
        else:
            print("已恢复文明模式：可正常购买食物、药品与武器，决斗与城镇工作恢复。")
        return 0
    except urllib.error.URLError as exc:
        print(f"[错误] 连不上 {base}，请先启动服务（run.py 或 start.bat）。\n  详情：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"[错误] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
