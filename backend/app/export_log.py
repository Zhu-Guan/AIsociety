"""对局日志导出：把一局完整历史整理成「可直接做成视频」的结构化日志。

导出两份文件，都放在该存档旁边（data/saves/<id>.log.json / .log.jsonl）：

- `<id>.log.json`：一份完整 JSON，含
    · 元信息（存档名、总回合数、胜负结果）
    · 角色终态与长期记忆（性格/目标/背包/工作/私密笔记/信任度）
    · 逐回合：财富榜快照 + 全部消息（公开/悄悄话/独白/系统，含心理独白）+ 全部事件
    · 终局 AI 评价
- `<id>.log.jsonl`：扁平时间线，每行一条记录（type = message/event/state/evaluation/winner），
    方便视频脚本逐条/逐帧消费。

注意：日志不含任何 API Key（Key 只在活跃库的 characters 表，本模块只读归档库且只挑需要的列）。
"""
import json
import os
import sqlite3

from . import saves


def _json(v, default):
    if v is None:
        return default
    try:
        return json.loads(v) if isinstance(v, str) else v
    except (ValueError, TypeError):
        return default


def _msg_kind(m) -> str:
    """m = (round, from, to, content, private, system)"""
    private, system = bool(m[4]), bool(m[5])
    if system:
        return "system"
    if m[2] == "all":
        return "public"
    if m[1] == m[2]:
        return "self"          # 自己对自己说 = 内心独白/心理活动
    return "whisper"           # 悄悄话（仅双方可见）


def export_game_log(save_id: str) -> dict:
    """读取存档，写出 .log.json 与 .log.jsonl，返回结构化的 dict（同时供 API 直接返回）。"""
    p = saves.save_path(save_id)
    if not os.path.isfile(p):
        raise FileNotFoundError(save_id)
    meta = saves.get_meta(save_id)
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        cols = [r[1] for r in c.execute("PRAGMA table_info(characters)").fetchall()]
        has = lambda n: n if n in cols else None

        # ---- 角色终态 + 长期记忆 ----
        sel = [
            "name", "camp", "model", "gold", "hp", "food", "status", "alive",
            has("death_cause") or "'死亡'",
            has("notes") or "'[]'",
            has("trust") or "'{}'",
            has("personality") or "'{}'",
            has("goals") or "'[]'",
            has("backpack") or "'[]'",
            has("job") or "'{}'",
        ]
        rows = c.execute(
            f"select {', '.join(sel)} from characters order by id").fetchall()
        characters = []
        for r in rows:
            characters.append({
                "name": r[0], "camp": r[1], "model": r[2], "gold": r[3], "hp": r[4],
                "food": r[5], "status": r[6], "alive": bool(r[7]),
                "death_cause": r[8] or "",
                "memory": {"notes": _json(r[9], []), "trust": _json(r[10], {})},
                "personality": _json(r[11], {}),
                "goals": _json(r[12], []),
                "backpack": _json(r[13], []),
                "job": _json(r[14], {}),
            })

        # ---- 逐回合 ----
        rounds = c.execute(
            "select round_no, alive_count, snapshot from rounds order by round_no").fetchall()
        round_data = []
        for rn, alive_count, snap in rounds:
            snaps = _json(snap, [])
            msgs = c.execute(
                "select round, from_name, to_name, content, is_private, is_system "
                "from messages where round=? order by id", (rn,)).fetchall()
            evs = c.execute(
                "select round, type, title, detail, involved from events where round=? order by id",
                (rn,)).fetchall()
            round_data.append({
                "round": rn,
                "alive_count": alive_count,
                "snapshot": snaps,
                "messages": [{
                    "round": m[0], "from": m[1], "to": m[2], "content": m[3],
                    "private": bool(m[4]), "system": bool(m[5]), "kind": _msg_kind(m),
                } for m in msgs],
                "events": [{
                    "round": e[0], "type": e[1], "title": e[2], "detail": e[3] or "",
                    "involved": _json(e[4], []),
                } for e in evs],
            })

        # ---- 终局 AI 评价 ----
        evaluations = []
        try:
            ev = c.execute(
                "select round, name, camp, content from evaluations order by id").fetchall()
            evaluations = [{"round": r[0], "name": r[1], "camp": r[2], "content": r[3]}
                           for r in ev]
        except sqlite3.OperationalError:
            evaluations = []
    finally:
        c.close()

    data = {
        "save_id": save_id,
        "name": meta.get("name") or save_id,
        "created_at": meta.get("created_at", ""),
        "updated_at": meta.get("updated_at", ""),
        "exported_at": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "max_rounds": meta.get("round") or len(round_data),
        "ended_round": meta.get("ended_round") or len(round_data),
        "winner": meta.get("winner"),
        "win_reason": meta.get("win_reason", ""),
        "total_messages": sum(len(r["messages"]) for r in round_data),
        "total_events": sum(len(r["events"]) for r in round_data),
        "characters": characters,
        "rounds": round_data,
        "evaluations": evaluations,
    }

    # ---- 写出 JSON ----
    out_json = saves.save_path(save_id).replace(".db", ".log.json")
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)

    # ---- 写出扁平 JSONL 时间线 ----
    out_jsonl = saves.save_path(save_id).replace(".db", ".log.jsonl")
    lines = []
    if data["winner"] or data["win_reason"]:
        lines.append(json.dumps({"t": 0, "type": "winner",
                                 "winner": data["winner"], "reason": data["win_reason"]},
                                ensure_ascii=False))
    for rd in round_data:
        lines.append(json.dumps({"t": rd["round"], "type": "state",
                                 "alive": rd["alive_count"], "snapshot": rd["snapshot"]},
                                ensure_ascii=False))
        for e in rd["events"]:
            lines.append(json.dumps({"t": rd["round"], "type": "event",
                                     "kind": e["type"], "title": e["title"],
                                     "detail": e["detail"], "involved": e["involved"]},
                                    ensure_ascii=False))
        for m in rd["messages"]:
            lines.append(json.dumps({"t": rd["round"], "type": "message",
                                     "from": m["from"], "to": m["to"], "kind": m["kind"],
                                     "content": m["content"]}, ensure_ascii=False))
    for ev in evaluations:
        lines.append(json.dumps({"t": ev["round"], "type": "evaluation",
                                 "name": ev["name"], "camp": ev["camp"],
                                 "content": ev["content"]}, ensure_ascii=False))
    with open(out_jsonl, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))

    data["files"] = {"json": out_json, "jsonl": out_jsonl}
    return data
