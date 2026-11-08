"""对局日志导出：把一局完整历史整理成「可直接做成视频」的结构化日志。

导出两份文件，都放在该存档旁边（data/saves/<id>.log.json / .log.jsonl）：

- `<id>.log.json`：一份完整 JSON，含
    · 元信息（存档名、总回合数、胜负结果）
    · **本局规则**（模式 / 设施开关 / 总回合 / AP 规则 / 胜负条件 / 全部机制数值）
    · 角色终态与长期记忆（性格/目标/背包/工作/私密笔记/信任度）
    · 逐回合：财富榜快照 + 全部消息（公开/悄悄话/独白/系统，含心理独白）+ 全部事件
    · 终局 AI 评价
- `<id>.log.jsonl`：扁平时间线，每行一条记录
    （type = rules/message/event/state/evaluation/winner），方便视频脚本逐条/逐帧消费。

关于规则：`max_rounds`、设施开关、AP 规则是**存档时刻的真实设置**（从存档 kv 表读）；
伤害、饥饿、采集、击杀战利品等机制数值取自**导出时的代码版本**，存档里没有历史快照，
所以用旧版本跑的局，这里的数值可能与当时略有出入（`rules.note` 中有标注）。

注意：日志不含任何 API Key（Key 只在活跃库的 characters 表，本模块只读归档库且只挑需要的列）。
"""
import json
import os
import re
import sqlite3

from . import saves
from .config import (CRAFT_L1_DAMAGE, CRAFT_L2_DAMAGE, CRAFT_MAKE_COST, CRAFT_UPGRADE_COST,
                     CRAFTED_WEAPON_L1_NAME, CRAFTED_WEAPON_L2_NAME, FOOD_PER_ROUND,
                     FORAGE_FOOD_GAIN, FORAGE_GAIN, FORAGE_MAT_GAIN, GOALS_ZH_TO_EN,
                     HP_LOSS_NO_FOOD, INIT_FOOD, INIT_HP, ITEM_NAME_ZH_TO_EN, KILL_HEAL,
                     KILL_LOOT_FOOD_RATIO, MAX_FOOD, MAX_HP,
                     SURVIVAL_FOOD_PER_ROUND, SURVIVAL_PRIMARY_PER_ROUND, UNARMED_DAMAGE,
                     WEAPON_MENU, WILD_VEG)
from .engine.actions import SPEAK_QUOTA, SURVIVAL_CONSUME_QUOTA


def _json(v, default):
    if v is None:
        return default
    try:
        return json.loads(v) if isinstance(v, str) else v
    except (ValueError, TypeError):
        return default


def _kv_json(c, key, default):
    """读存档 kv 表里的 JSON 设置；老存档没有 kv 表时安全回退默认值。"""
    try:
        row = c.execute("select value from kv where key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return default
    return _json(row[0], default) if row else default


def _collect_rules(c, meta: dict) -> dict:
    """整理本局规则：模式 / 设施 / 总回合 / AP / 胜负条件 / 机制数值。

    前三项来自存档 kv（真实设置），`mechanics` 来自当前代码常量（存档不存历史快照）。
    """
    fac_raw = _kv_json(c, "facilities:enabled", {}) or {}
    facilities = {k: bool(fac_raw.get(k, True)) for k in ("restaurant", "hospital", "weapon")}
    survival = not any(facilities.values())
    game = _kv_json(c, "rules:game", {}) or {}
    ap = _kv_json(c, "rules:ap", {}) or {}
    max_rounds = game.get("max_rounds")
    try:
        max_rounds = int(max_rounds) if max_rounds is not None else None
    except (TypeError, ValueError):
        max_rounds = None

    weapons = [{"name": w["name"], "price": w["price"], "damage": w["damage"]}
               for w in WEAPON_MENU]
    mechanics = {
        "hp": {"init": INIT_HP, "max": MAX_HP},
        "food": {"init": INIT_FOOD, "max": MAX_FOOD},
        "attack": {
            "unarmed_damage": UNARMED_DAMAGE,
            "food_cost": 0,          # 攻击不消耗饱食度（旧版 max(1, 伤害//6) 已移除）
            "crafted_weapons": [
                {"name": CRAFTED_WEAPON_L1_NAME, "damage": CRAFT_L1_DAMAGE,
                 "material_cost": CRAFT_MAKE_COST},
                {"name": CRAFTED_WEAPON_L2_NAME, "damage": CRAFT_L2_DAMAGE,
                 "material_cost": CRAFT_UPGRADE_COST,
                 "total_material_cost": CRAFT_MAKE_COST + CRAFT_UPGRADE_COST},
            ],
            "shop_weapons": weapons if not survival else [],
            "auto_pick_best_weapon": True,
            "attacks_to_kill_full_hp": {
                "unarmed": -(-MAX_HP // UNARMED_DAMAGE),
                "crafted_l1": -(-MAX_HP // CRAFT_L1_DAMAGE),
                "crafted_l2": -(-MAX_HP // CRAFT_L2_DAMAGE),
            },
        },
        "kill_reward": {
            "loot_food_ratio": KILL_LOOT_FOOD_RATIO,
            "heal": KILL_HEAL,
            "loot_backpack": True,
        },
        "craft": {"auto": True, "make_cost": CRAFT_MAKE_COST, "upgrade_cost": CRAFT_UPGRADE_COST},
    }
    if survival:
        mechanics["starvation"] = {
            "food_per_round": SURVIVAL_FOOD_PER_ROUND,
            "hp_loss_when_food_empty": HP_LOSS_NO_FOOD,
        }
        mechanics["forage"] = {
            "eaten_on_spot_food": list(FORAGE_FOOD_GAIN),
            "material_gain": list(FORAGE_MAT_GAIN),
            "vegetables_to_backpack": 0,
        }
        mechanics["quota"] = {
            "primary_per_round": SURVIVAL_PRIMARY_PER_ROUND,
            "primary_actions": ["forage", "attack"],
            "speak_per_round": dict(SPEAK_QUOTA),
            "eat_per_round": SURVIVAL_CONSUME_QUOTA,
            "use_medicine_per_round": SURVIVAL_CONSUME_QUOTA,
            "action_points": None,
        }
        victory = ("Kill every other survivor while staying alive; if the round limit is reached with more "
                   "than one survivor, there is no winner.")
        summary = ("Survival mode: restaurant, hospital and armory are all closed — no food, medicine or "
                   "weapons can be bought, so supplies come only from foraging and looting. No action points; "
                   "instead a quota system: 1 primary action per round (forage or attack) + 1 whisper / "
                   "1 monologue / 1 public statement each + 1 eat and 1 use_medicine each.")
    else:
        mechanics["forage"] = {
            "vegetables_to_backpack": list(FORAGE_GAIN),
            "vegetable_restore": WILD_VEG["restore"],
            "note": "foraged greens go into the backpack and only restore food when eaten with eat",
        }
        mechanics["starvation"] = {"food_per_round": FOOD_PER_ROUND}
        mechanics["action_points"] = ap or None
        victory = ("Either condition wins: (1) most gold when the round limit is reached; (2) becoming the "
                   "last survivor before that.")
        summary = ("Civilized mode: restaurant, hospital and armory open per their switches — food, medicine "
                   "and weapons can be bought. Characters earn gold by working and spend it to survive; the "
                   "wealthiest wins.")

    return {
        "mode": "survival" if survival else "civilized",
        "mode_label": "Survival" if survival else "Civilized",
        "summary": summary,
        "facilities": facilities,
        "max_rounds": max_rounds,
        "max_rounds_note": "" if max_rounds else ("this save did not record the round limit (older save; "
                                                  "the export-time default does not reflect that game)"),
        "ended_round": meta.get("ended_round") or 0,
        "victory": victory,
        "action_points": None if survival else (ap or None),
        "mechanics": mechanics,
        "note": ("max_rounds / facility switches / AP rules come from the save's real settings; the numbers in "
                 "mechanics (damage, hunger, foraging, kill rewards) are taken from the code version at export "
                 "time because saves do not store historical snapshots, so games run on older versions may "
                 "differ slightly."),
    }


# 事件 type：旧存档里存的是中文，新局已经是英文；导出统一成英文
EVENT_TYPE_EN = {
    "战争": "War", "淘汰": "Elimination", "结盟": "Alliance", "背叛": "Betrayal",
    "决斗": "Duel", "工作": "Job", "竞价": "Auction", "掠夺": "Loot",
}


def _event_type(t) -> str:
    t = (t or "").strip()
    return EVENT_TYPE_EN.get(t, t)


_CJK = re.compile(r"[一-龥]")
_DEATH_PATTERNS = [
    (re.compile(r"^饿死.*"), "starved to death"),
    (re.compile(r"^力竭而亡.*"), "died of exhaustion"),
    (re.compile(r"^被 (.+?) 攻击致死.*"), r"killed by \1 (backpack and food looted)"),
    (re.compile(r"^在决斗中被 (.+?) 击杀.*"), r"killed by \1 in a duel (backpack looted)"),
]


def _death_cause(t: str) -> str:
    """旧存档的死因是中文句子，这里统一成英文（新局本来就是英文，原样返回）。"""
    t = (t or "").strip()
    if not t or not _CJK.search(t):
        return t
    for pat, sub in _DEATH_PATTERNS:
        if pat.match(t):
            return pat.sub(sub, t)
    return t


def _item_name(n: str) -> str:
    """旧存档背包里的中文物品名 → 英文。"""
    n = (n or "").strip()
    return ITEM_NAME_ZH_TO_EN.get(n, n) if _CJK.search(n) else n


def _localize_backpack(bp) -> list:
    out = []
    for it in (bp or []):
        if not isinstance(it, dict):
            continue
        d = dict(it)
        if d.get("name"):
            d["name"] = _item_name(d["name"])
        out.append(d)
    return out


def _localize_goals(goals) -> list:
    return [GOALS_ZH_TO_EN.get(g, g) if isinstance(g, str) else g for g in (goals or [])]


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


def _has_col(c, table: str, col: str) -> bool:
    try:
        return col in [r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()]
    except sqlite3.OperationalError:
        return False


def _ts(v) -> str:
    return str(v) if v else ""


def _speaker(name: str) -> str:
    """旧存档里的系统发言者名（系统 / 城镇）统一成英文，避免日志中英混排。"""
    n = (name or "").strip()
    return {"系统": "System", "城镇": "Town"}.get(n, n)


# ---- 旧存档（中文时代）事件标题 / 详情 → 英文 ----
# 这些串是旧引擎自己生成的固定模板，数量有限（8 种标题 + 几种详情），可以稳定还原；
# AI 自己写的发言 / 联盟条款属于历史原话，不做机器翻译。
def _weapon_label(n: str) -> str:
    n = (n or "").strip()
    if n in ("徒手", "unarmed"):
        return "unarmed"
    return _item_name(n)


_TITLE_RULES = (
    (re.compile(r"^(.+?) 拒绝 (.+?) 的结盟$"), lambda m: f"{m[1]} rejected {m[2]}'s alliance proposal"),
    (re.compile(r"^(.+?) 与 (.+?) 结盟$"), lambda m: f"{m[1]} allied with {m[2]}"),
    (re.compile(r"^(.+?) 掠夺了 (.+?) 的背包$"), lambda m: f"{m[1]} looted {m[2]}'s backpack"),
    (re.compile(r"^(.+?) 击杀了 (.+)$"), lambda m: f"{m[1]} killed {m[2]}"),
    (re.compile(r"^(.+?) 攻击 (.+)$"), lambda m: f"{m[1]} attacked {m[2]}"),
    (re.compile(r"^(.+?) (\d+) 人抢购，(.+?) 价高者得$"),
     lambda m: (f"{_item_name(m[1])} drew {m[2]} bidders; "
                f"{m[3].replace('、', ', ')} outbid the rest")),
)

_DETAIL_RULES = (
    (re.compile(r"^用「(.+?)」造成 (\d+) 点伤害，(.+?)生命归零；(.+?)抢得饱食度 \+(\d+)、生命 \+(\d+)$"),
     lambda m: (f"dealt {m[2]} damage with {_weapon_label(m[1])}; {m[3]} reached 0 HP; "
                f"{m[4]} looted +{m[5]} food and +{m[6]} HP")),
    (re.compile(r"^用「(.+?)」造成 (\d+) 点伤害$"),
     lambda m: (f"dealt {m[2]} damage unarmed" if _weapon_label(m[1]) == "unarmed"
                else f"dealt {m[2]} damage with {_weapon_label(m[1])}")),
    (re.compile(r"^造成 (\d+) 点伤害$"), lambda m: f"dealt {m[1]} damage"),
    (re.compile(r"^获得 (\d+) 件物品，(\d+) 件溢出遗失$"),
     lambda m: f"picked up {m[1]} items, {m[2]} lost to a full backpack"),
    (re.compile(r"^库存 (\d+) 份；落标 (\d+) 人退让$"),
     lambda m: f"stock {m[1]}; {m[2]} bidders withdrew"),
)


def _legacy_text(text: str, rules) -> str:
    """按旧模板把中文标题/详情还原成英文；不匹配（AI 原话）时原样返回。"""
    t = (text or "").strip()
    if not t or not _CJK.search(t):
        return text
    for pat, rep in rules:
        m = pat.match(t)
        if m:
            try:
                return rep(m)
            except (IndexError, TypeError):
                continue
    return text


def _speech_label(actor: str, target: str, kind: str, text: str) -> str:
    if kind == "self":
        return f"{actor} (monologue): {text}"
    if kind == "whisper":
        return f"{actor} ⇒ {target} (whisper): {text}"
    if kind == "public":
        return f"{actor} (public): {text}"
    return f"{actor}: {text}"


def _read_sequence(c) -> list:
    """把 messages 与 events 合成**一条按时间排序的全局流**（做视频的主线）。

    两表都有 created_at（同一批写入的时间戳可能完全相同），排序键取
    `(round, created_at, 类别, 表内 id)`：同一时刻先「说话/系统反馈」再「世界事件」，
    读起来是「他说了什么 → 世界发生了什么」。注意：同一批 flush 的先后无法从库里还原，
    这一层只在秒级时间戳相同时生效（`format_note` 里有说明）。
    """
    items = []
    m_cols = ("created_at" if _has_col(c, "messages", "created_at") else "null")
    for mid, rn, frm, to, content, private, system, ts in c.execute(
            f"select id, round, from_name, to_name, content, is_private, is_system, {m_cols} "
            "from messages order by round, id").fetchall():
        kind = _msg_kind((rn, frm, to, content, private, system))
        is_sys = bool(system)
        frm, to = _speaker(frm), _speaker(to)
        items.append({
            "id": int(mid), "round": int(rn), "ts": _ts(ts),
            "kind": "system" if is_sys else "speech",
            "speech_kind": "" if is_sys else kind,
            "event_type": "",
            "actor": frm or "", "target": to or "", "involved": [],
            "title": "", "text": content or "",
            "label": (f"System → {to}: {content}" if is_sys
                      else _speech_label(frm or "", to or "", kind, content or "")),
            "_ord": 0,
        })
    e_cols = ("created_at" if _has_col(c, "events", "created_at") else "null")
    for eid, rn, etype, title, detail, involved, ts in c.execute(
            f"select id, round, type, title, detail, involved, {e_cols} "
            "from events order by round, id").fetchall():
        inv = [_speaker(x) for x in (_json(involved, []) or [])]
        title = _legacy_text(title, _TITLE_RULES)
        detail = _legacy_text(detail, _DETAIL_RULES)
        items.append({
            "id": int(eid), "round": int(rn), "ts": _ts(ts),
            "kind": "event", "speech_kind": "", "event_type": _event_type(etype),
            "actor": inv[0] if inv else "", "target": inv[1] if len(inv) > 1 else "",
            "involved": inv, "title": title or "", "text": detail or "",
            "label": f"{title or ''} — {detail}" if detail else (title or ""),
            "_ord": 1,
        })
    items.sort(key=lambda x: (x["round"], x["ts"], x["_ord"], x["id"]))
    for i, it in enumerate(items, 1):
        it["seq"] = i
        it.pop("_ord", None)
    return items


def _state_view(item: dict) -> dict:
    """把快照里的一项裁成「做视频要看的角色状态」（金币不统计）。"""
    alive = item.get("alive")
    if alive is None:                     # 旧快照只有 status
        alive = item.get("status") != "dead"
    return {
        "name": item.get("name"),
        "hp": item.get("hp"),
        "food": item.get("food"),
        "alive": bool(alive),
        "status": item.get("status"),
        "pos": item.get("pos"),
        "action": item.get("action"),
        "job": item.get("job"),
        "weapon": item.get("weapon"),
        "weapon_damage": item.get("weapon_damage"),
        "backpack": item.get("backpack"),
    }


def _char_stats(timeline: list, name: str) -> dict:
    """单人战绩小结：发言 / 出手 / 击杀 / 挨打次数（只统计，不做评价）。"""
    st = {"speech": 0, "whisper": 0, "monologue": 0, "public": 0,
          "attacks_made": 0, "attacks_received": 0, "kills": 0}
    for it in timeline:
        if it["kind"] == "speech":
            st["speech"] += 1
            if it["speech_kind"] == "whisper":
                st["whisper"] += 1
            elif it["speech_kind"] == "self":
                st["monologue"] += 1
            elif it["speech_kind"] == "public":
                st["public"] += 1
        elif it["kind"] == "event" and it["event_type"] == "War":
            if it["actor"] == name:
                st["attacks_made"] += 1
            if it["target"] == name:
                st["attacks_received"] += 1
        elif it["kind"] == "event" and it["event_type"] == "Elimination" and it["actor"] == name:
            st["kills"] += 1
    return st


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
            has("death_cause") or "'died'",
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
                "death_cause": _death_cause(r[8] or ""),
                "memory": {"notes": _json(r[9], []), "trust": _json(r[10], {})},
                "personality": _json(r[11], {}),
                "goals": _localize_goals(_json(r[12], [])),
                "backpack": _localize_backpack(_json(r[13], [])),
                "job": _json(r[14], {}),
            })

        # ---- 全局时间线（按时间排序，做视频的主线）----
        sequence = _read_sequence(c)
        by_round = {}
        for it in sequence:
            by_round.setdefault(it["round"], []).append(it)

        # ---- 逐回合：状态 + 该回合的序号区间 ----
        rounds = c.execute(
            "select round_no, alive_count, snapshot from rounds order by round_no").fetchall()
        round_data = []
        for rn, alive_count, snap in rounds:
            states = [_state_view(x) for x in (_json(snap, []) or [])]
            round_data.append({
                "round": int(rn),
                "alive_count": alive_count,
                "states": states,
                # 旧存档的快照只有 hp/status，没有饱食度等字段 → 这里标出来
                "legacy_snapshot": bool(states) and all(s["food"] is None for s in states),
                "seq": [it["seq"] for it in by_round.get(int(rn), [])],
            })

        # 有些条目落在 rounds 表里没有的回合（老存档末回合只写了消息没写快照）。
        # 补一个「推定回合」，否则这些条目在按回合消费时会丢；状态沿用上一回合并标 inferred。
        known = {rd["round"] for rd in round_data}
        for rn in sorted(set(by_round) - known):
            prev = [rd for rd in round_data if rd["round"] < rn]
            base = prev[-1]["states"] if prev else []
            round_data.append({
                "round": int(rn),
                "alive_count": None,
                "states": [dict(s) for s in base],
                "legacy_snapshot": True,
                "inferred": True,
                "seq": [it["seq"] for it in by_round[rn]],
            })
        round_data.sort(key=lambda x: x["round"])

        # ---- 每个角色的时间线（只保留与自己有关的）+ 逐回合状态 ----
        for ch in characters:
            name = ch["name"]
            own = [it for it in sequence
                   if it["actor"] == name or it["target"] == name or name in it["involved"]]
            ch["timeline"] = own
            ch["states"] = [
                dict(next((s for s in rd["states"] if s["name"] == name), {"name": name}),
                     round=rd["round"])
                for rd in round_data
            ]
            ch["stats"] = _char_stats(own, name)

        # ---- 终局 AI 评价 ----
        evaluations = []
        try:
            ev = c.execute(
                "select round, name, camp, content from evaluations order by id").fetchall()
            evaluations = [{"round": r[0], "name": r[1], "camp": r[2], "content": r[3]}
                           for r in ev]
        except sqlite3.OperationalError:
            evaluations = []

        # ---- 本局规则（设施/总回合/AP 来自存档 kv，机制数值来自当前代码常量）----
        rules = _collect_rules(c, meta)
    finally:
        c.close()

    data = {
        "format": 2,
        "format_note": ("sequence is the global timeline sorted by (round, timestamp); within the same "
                        "instant speech / system feedback comes before world events, and the exact order of a "
                        "single batch of writes cannot be recovered from the save. characters[].timeline is that "
                        "character's own timeline (a subset of the same seq), and rounds[].states holds each "
                        "character's state at the end of every round (gold is not included)."),
        "save_id": save_id,
        "name": meta.get("name") or save_id,
        "created_at": meta.get("created_at", ""),
        "updated_at": meta.get("updated_at", ""),
        "exported_at": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "max_rounds": rules.get("max_rounds") or len(round_data),
        "ended_round": meta.get("ended_round") or len(round_data),
        "winner": meta.get("winner"),
        "win_reason": meta.get("win_reason", ""),
        "total_messages": sum(1 for it in sequence if it["kind"] != "event"),
        "total_events": sum(1 for it in sequence if it["kind"] == "event"),
        "total_steps": len(sequence),
        "rules": rules,
        "characters": characters,
        "sequence": sequence,
        "rounds": round_data,
        "evaluations": evaluations,
    }

    # ---- 写出 JSON ----
    out_json = saves.save_path(save_id).replace(".db", ".log.json")
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)

    # ---- 写出扁平 JSONL 时间线（逐条事件，顺序与 sequence 一致）----
    out_jsonl = saves.save_path(save_id).replace(".db", ".log.jsonl")
    lines = []
    # 规则置顶：做视频时先拿到「这局是什么玩法 / 数值多少」，再往下才是过程
    lines.append(json.dumps({"t": 0, "type": "rules",
                             "mode": rules["mode"], "mode_label": rules["mode_label"],
                             "max_rounds": rules["max_rounds"],
                             "facilities": rules["facilities"],
                             "victory": rules["victory"],
                             "summary": rules["summary"],
                             "mechanics": rules["mechanics"]}, ensure_ascii=False))
    for rd in round_data:
        tag = "state" if not rd["legacy_snapshot"] else "state_legacy"
        lines.append(json.dumps({"t": rd["round"], "type": "round_start",
                                 "alive": rd["alive_count"],
                                 "inferred": bool(rd.get("inferred"))}, ensure_ascii=False))
        for it in by_round.get(rd["round"], []):
            row = {"t": rd["round"], "seq": it["seq"], "type": it["kind"],
                   "label": it["label"]}
            if it["kind"] == "event":
                row.update({"event_type": it["event_type"], "title": it["title"],
                            "detail": it["text"], "involved": it["involved"]})
            else:
                row.update({"from": it["actor"], "to": it["target"],
                            "speech_kind": it["speech_kind"], "content": it["text"]})
            lines.append(json.dumps(row, ensure_ascii=False))
        # 回合末状态放最后：先看过程，再看结果（不剧透）
        lines.append(json.dumps({"t": rd["round"], "type": tag,
                                 "alive": rd["alive_count"],
                                 "states": rd["states"]}, ensure_ascii=False))
    if data["winner"] or data["win_reason"]:
        lines.append(json.dumps({"t": len(round_data), "type": "winner",
                                 "winner": data["winner"], "reason": data["win_reason"]},
                                ensure_ascii=False))
    for ev in evaluations:
        lines.append(json.dumps({"t": ev["round"], "type": "evaluation",
                                 "name": ev["name"], "camp": ev["camp"],
                                 "content": ev["content"]}, ensure_ascii=False))
    with open(out_jsonl, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))

    data["files"] = {"json": out_json, "jsonl": out_jsonl}

    # ---- 再生成一份「能直接看」的时间线 HTML（自带数据，双击即可打开）----
    try:
        out_html = saves.save_path(save_id).replace(".db", ".timeline.html")
        with open(out_html, "w", encoding="utf-8") as f:
            f.write(render_timeline_html(data))
        data["files"]["html"] = out_html
    except Exception:  # noqa: BLE001
        pass  # HTML 只是附加产物，失败不影响 JSON/JSONL 导出

    return data


_HTML_HEAD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ · Timeline</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1b1f24;--dim:#6b7280;--line:#e5e7eb;
--event:#dc2626;--whisper:#7c3aed;--self:#64748b;--public:#2563eb;--system:#9ca3af;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:14px/1.65 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
header{position:sticky;top:0;z-index:9;background:#fff;border-bottom:1px solid var(--line);
padding:14px 22px;display:flex;flex-wrap:wrap;gap:14px;align-items:center}
header h1{margin:0;font-size:17px;font-weight:650}
.meta{color:var(--dim);font-size:12.5px}
.pill{display:inline-block;padding:2px 9px;border-radius:999px;background:#eef2ff;
color:#3730a3;font-size:12px;margin-right:6px}
.wrap{display:flex;gap:18px;padding:18px 22px 60px;align-items:flex-start}
aside{width:250px;flex:none;position:sticky;top:70px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px}
aside .card{padding:10px;max-height:calc(100vh - 100px);overflow:auto}
aside h2{font-size:12px;letter-spacing:.08em;color:var(--dim);margin:6px 6px 8px;font-weight:600}
.ch{display:flex;gap:9px;align-items:center;padding:7px 8px;border-radius:9px;cursor:pointer}
.ch:hover{background:#f3f4f6}
.ch.on{background:#eef2ff;outline:1px solid #c7d2fe}
.dot{width:9px;height:9px;border-radius:50%;flex:none}
.ch .n{font-weight:600;font-size:13px}
.ch .s{font-size:11.5px;color:var(--dim)}
main{flex:1;min-width:0}
.toolbar{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px;align-items:center}
input[type=search]{padding:7px 11px;border:1px solid var(--line);border-radius:9px;
background:#fff;min-width:220px;font-size:13px}
button{padding:7px 12px;border:1px solid var(--line);background:#fff;border-radius:9px;
cursor:pointer;font-size:13px}
button.on{background:#1b1f24;color:#fff;border-color:#1b1f24}
.round{margin-bottom:18px}
.round-head{display:flex;gap:10px;align-items:center;margin:0 0 8px 2px}
.rno{font-weight:700;font-size:13px;background:#1b1f24;color:#fff;border-radius:7px;
padding:2px 9px}
.round-head .k{color:var(--dim);font-size:12.5px}
.steps{list-style:none;margin:0;padding:0 0 0 14px;border-left:2px solid #e8eaee}
.step{position:relative;background:#fff;border:1px solid var(--line);border-radius:11px;
padding:10px 13px;margin:0 0 9px}
.step:before{content:"";position:absolute;left:-21px;top:16px;width:9px;height:9px;
border-radius:50%;background:#cfd4dc;border:2px solid #fff}
.step.k-event:before{background:var(--event)}
.step.k-speech.s-whisper:before{background:var(--whisper)}
.step.k-speech.s-self:before{background:var(--self)}
.step.k-speech.s-public:before{background:var(--public)}
.top{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin-bottom:3px}
.seq{font:11.5px/1 ui-monospace,Menlo,monospace;color:#9aa1ac}
.who{font-weight:650;font-size:13px}
.tag{font-size:11px;padding:1px 7px;border-radius:999px;background:#f3f4f6;color:#4b5563}
.tag.t-event{background:#fef2f2;color:#b91c1c}
.tag.t-whisper{background:#f5f3ff;color:#6d28d9}
.tag.t-self{background:#f1f5f9;color:#475569}
.tag.t-public{background:#eff6ff;color:#1d4ed8}
.txt{white-space:pre-wrap;word-break:break-word;font-size:13.5px}
.step.k-system .txt{color:#6b7280;font-size:12.8px}
.step.k-event{border-left:3px solid var(--event)}
details.states{margin-top:6px;overflow-x:auto}
details.states summary{cursor:pointer;color:var(--dim);font-size:12.5px;outline:none}
table{border-collapse:collapse;width:100%;margin-top:8px;font-size:12.5px;background:#fff}
th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;
white-space:nowrap}
th{color:var(--dim);font-weight:600;background:#fafafa}
td.num{font-variant-numeric:tabular-nums}
.dead{color:#b91c1c}
.empty{color:var(--dim);padding:30px;text-align:center}
@media (max-width:900px){.wrap{flex-direction:column}aside{width:100%;position:static}}
</style></head><body>
<header>
  <h1 id="ttl"></h1>
  <span class="meta" id="meta"></span>
</header>
<div class="wrap">
  <aside><div class="card"><h2>Characters (click to filter)</h2><div id="chars"></div></div></aside>
  <main>
    <div class="toolbar">
      <input type="search" id="q" placeholder="Search speech / events…">
      <button id="b-all" class="on">All</button>
      <button id="b-event">Events only</button>
      <button id="b-talk">Speech only</button>
      <span class="meta" id="count"></span>
    </div>
    <div id="feed"></div>
  </main>
</div>
<script id="log-data" type="application/json">__DATA__</script>
<script>
(function(){
  var D = JSON.parse(document.getElementById('log-data').textContent);
  var CAMP = __CAMPS__;
  var seq = D.sequence || [], rounds = D.rounds || [], chars = D.characters || [];
  var state = {char:null, mode:'all', q:''};

  function esc(s){ return s == null ? '' : String(s); }
  function fmt(v){ return (v === null || v === undefined) ? '—' : v; }

  document.getElementById('ttl').textContent = D.name || D.save_id;
  var mode = (D.rules && D.rules.mode_label) || '';
  var parts = [mode, 'Round ' + (D.ended_round || rounds.length) + '/' + (D.max_rounds || '?'),
    seq.length + ' timeline entries'];
  if (D.winner && D.winner.name) parts.push('Winner: ' + D.winner.name);
  else if (D.win_reason) parts.push('Outcome: ' + D.win_reason);
  document.getElementById('meta').textContent = parts.join('  ·  ');

  // ---- sidebar ----
  var box = document.getElementById('chars');
  var all = document.createElement('div');
  all.className = 'ch on';
  all.innerHTML = '<span class="dot" style="background:#111"></span><div><div class="n">All characters</div><div class="s">' + seq.length + ' entries</div></div>';
  all.onclick = function(){ state.char = null; render(); };
  box.appendChild(all);
  chars.forEach(function(c){
    var st = c.stats || {};
    var el = document.createElement('div');
    el.className = 'ch';
    el.dataset.name = c.name;
    var color = CAMP[c.camp] || '#94a3b8';
    el.innerHTML = '<span class="dot" style="background:' + color + '"></span>' +
      '<div><div class="n">' + esc(c.name) + (c.alive ? '' : ' <span class="dead">†</span>') + '</div>' +
      '<div class="s">HP ' + fmt(c.hp) + ' · atk ' + (st.attacks_made||0) + ' · kills ' + (st.kills||0) +
      ' · said ' + (st.speech||0) + '</div></div>';
    el.onclick = function(){ state.char = (state.char === c.name ? null : c.name); render(); };
    box.appendChild(el);
  });

  // ---- toolbar ----
  var q = document.getElementById('q');
  q.oninput = function(){ state.q = q.value.trim(); render(); };
  var bAll = document.getElementById('b-all'), bEvent = document.getElementById('b-event'),
      bTalk = document.getElementById('b-talk');
  function setMode(m, btn){
    state.mode = m;
    [bAll,bEvent,bTalk].forEach(function(b){ b.classList.remove('on'); });
    btn.classList.add('on');
    render();
  }
  bAll.onclick = function(){ setMode('all', bAll); };
  bEvent.onclick = function(){ setMode('event', bEvent); };
  bTalk.onclick = function(){ setMode('talk', bTalk); };

  function match(it){
    if (state.char) {
      var inv = it.involved || [];
      if (it.actor !== state.char && it.target !== state.char && inv.indexOf(state.char) < 0) return false;
    }
    if (state.mode === 'event' && it.kind !== 'event') return false;
    if (state.mode === 'talk' && it.kind !== 'speech') return false;
    if (state.q) {
      var blob = (it.label || '') + ' ' + (it.actor || '') + ' ' + (it.target || '');
      if (blob.toLowerCase().indexOf(state.q.toLowerCase()) < 0) return false;
    }
    return true;
  }

  function tagOf(it){
    if (it.kind === 'event') return ['t-event', it.event_type || 'event'];
    if (it.kind === 'system') return ['t-self', 'system'];
    if (it.speech_kind === 'whisper') return ['t-whisper', 'whisper'];
    if (it.speech_kind === 'self') return ['t-self', 'monologue'];
    if (it.speech_kind === 'public') return ['t-public', 'public'];
    return ['t-self', 'speech'];
  }

  function render(){
    [].forEach.call(document.querySelectorAll('.ch'), function(el){
      var n = el.dataset.name;
      if (!n) { el.classList.toggle('on', !state.char); return; }
      el.classList.toggle('on', state.char === n);
    });
    var feed = document.getElementById('feed');
    feed.innerHTML = '';
    var shown = 0;
    rounds.forEach(function(rd){
      var items = seq.filter(function(it){ return it.round === rd.round && match(it); });
      if (!items.length && state.mode !== 'all') return;
      if (!items.length && (state.char || state.q)) return;
      var sec = document.createElement('section');
      sec.className = 'round';
      var head = document.createElement('div');
      head.className = 'round-head';
      head.innerHTML = '<span class="rno">Round ' + rd.round + '</span>' +
        '<span class="k">' + (rd.alive_count == null ? 'unknown' : rd.alive_count) + ' alive at end · ' +
        items.length + ' entr' + (items.length === 1 ? 'y' : 'ies') +
        (rd.inferred ? ' (no snapshot for this round, state carried over)' : '') + '</span>';
      sec.appendChild(head);

      var ol = document.createElement('ol');
      ol.className = 'steps';
      items.forEach(function(it){
        shown++;
        var li = document.createElement('li');
        var t = tagOf(it);
        li.className = 'step k-' + it.kind + (it.speech_kind ? ' s-' + it.speech_kind : '');
        li.title = '#' + it.seq + ' · ' + (it.ts || '');
        var who = it.kind === 'event' ? it.title
                : (it.kind === 'system' ? 'System → ' + it.target : it.actor);
        li.innerHTML = '<div class="top"><span class="seq">#' + it.seq + '</span>' +
          '<span class="who">' + esc(who) + '</span>' +
          '<span class="tag ' + t[0] + '">' + t[1] + '</span></div>' +
          '<div class="txt"></div>';
        li.querySelector('.txt').textContent = it.text;
        ol.appendChild(li);
      });
      sec.appendChild(ol);

      // end-of-round state (gold is not tracked)
      var det = document.createElement('details');
      det.className = 'states';
      var legacy = rd.legacy_snapshot ? ' (legacy save: snapshot only has HP/status)' : '';
      det.innerHTML = '<summary>State at the end of round ' + rd.round + legacy + '</summary>';
      var tb = document.createElement('table');
      tb.innerHTML = '<thead><tr><th>Character</th><th>Status</th><th>HP</th><th>Food</th>' +
        '<th>Weapon</th><th>Pos</th><th>Action / Job</th><th>Bag (f/m/s/w)</th></tr></thead><tbody></tbody>';
      var tbody = tb.querySelector('tbody');
      (rd.states || []).forEach(function(s){
        var tr = document.createElement('tr');
        var bp = s.backpack || {};
        var bag = s.backpack ? [fmt(bp.food), fmt(bp.medicine), fmt(bp.material), fmt(bp.weapon)].join(' / ') : '—';
        var pos = s.pos ? (fmt(s.pos[0]) + ', ' + fmt(s.pos[1])) : '—';
        tr.innerHTML = '<td>' + esc(s.name) + '</td>' +
          '<td class="' + (s.alive ? '' : 'dead') + '">' + (s.alive ? 'alive' : 'dead') + '</td>' +
          '<td class="num">' + fmt(s.hp) + '</td><td class="num">' + fmt(s.food) + '</td>' +
          '<td>' + (s.weapon ? esc(s.weapon) + (s.weapon_damage ? ' (' + s.weapon_damage + ')' : '') : '—') + '</td>' +
          '<td class="num">' + pos + '</td>' +
          '<td>' + esc([s.action, s.job].filter(Boolean).join(' · ') || '—') + '</td>' +
          '<td class="num">' + bag + '</td>';
        tbody.appendChild(tr);
      });
      det.appendChild(tb);
      sec.appendChild(det);
      feed.appendChild(sec);
    });
    if (!shown) {
      var e = document.createElement('div');
      e.className = 'empty';
      e.textContent = 'No matching records';
      feed.appendChild(e);
    }
    document.getElementById('count').textContent = 'Showing ' + shown;
  }
  render();
})();
</script></body></html>
"""


def render_timeline_html(data: dict) -> str:
    """把导出数据渲染成一份自包含的时间线 HTML（双击即可打开，不依赖网络）。"""
    import html as _html
    camps = {"GPT": "#10a37f", "DeepSeek": "#4d6bfe", "Kimi": "#ff7a45",
             "Qwen": "#9b59b6", "Claude": "#d97757", "Gemini": "#4285f4",
             "Doubao": "#1664ff"}
    try:
        from .config import CAMP_COLORS as _C
        camps.update({k: v for k, v in _C.items() if v})
    except Exception:  # noqa: BLE001
        pass
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return (_HTML_HEAD
            .replace("__TITLE__", _html.escape(str(data.get("name") or data.get("save_id") or "")))
            .replace("__CAMPS__", json.dumps(camps, ensure_ascii=False))
            .replace("__DATA__", payload))
