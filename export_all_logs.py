"""批量导出对局日志。

用法：
    python export_all_logs.py              # 导出 data/saves 下全部存档
    python export_all_logs.py <save_id>    # 只导出某一局（可传多个）

每局生成三个文件，与存档 .db 同目录（backend/app/data/saves/）：
    <id>.log.json        完整结构化日志（规则 / 角色 / 按时间排序的 sequence / 每回合状态 / 评价）
    <id>.log.jsonl       扁平时间线，每行一条记录（带 seq），方便做视频脚本
    <id>.timeline.html   可直接双击打开的时间线页面（按回合看谁做了什么 + 回合末状态）
"""
import sys

sys.path.insert(0, "backend")

from app import export_log, saves


def main(argv: list) -> int:
    targets = argv[1:] or [s["id"] for s in saves.list_saves().get("saves", [])]
    if not targets:
        print("没有找到任何存档")
        return 1

    ok = 0
    for sid in targets:
        try:
            d = export_log.export_game_log(sid)
        except FileNotFoundError:
            print(f"✗ {sid}：存档文件不存在")
            continue
        except Exception as ex:  # noqa: BLE001 - 单局失败不该中断整批
            print(f"✗ {sid}：{ex}")
            continue
        ok += 1
        print(f"✓ {d['name']}（{sid}）  回合 {d['ended_round']} · "
              f"时间线 {d.get('total_steps', 0)} 条（发言 {d['total_messages']} / 事件 {d['total_events']}）"
              f" · 评价 {len(d['evaluations'])}")
        print(f"    {d['files']['json']}")
        print(f"    {d['files']['jsonl']}")
        if d["files"].get("html"):
            print(f"    {d['files']['html']}")

    print(f"\n共导出 {ok}/{len(targets)} 局 → {saves.SAVE_DIR}")
    return 0 if ok == len(targets) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
