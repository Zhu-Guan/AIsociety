"""动作执行层：校验并真正改变世界状态（说话 ≠ 行动）。

所有"行动"都必须经过这里验证后才会落地；非法动作会被拒绝，
并把失败原因作为系统消息回写角色收件箱。

- 餐厅/医院购买只登记购买意向，回合末由 settle_market 统一做
  "每日限量 + 竞价 / 决斗"裁决（价高者得、决斗胜者优先，其余退让）。
- 决斗是回合制对战，适用于所有决斗场景（餐厅/医院抢购、独立 duel 工具）：
  被发起决斗的人先攻击，一人一下交替；第 1 决斗回合双方都不能逃跑，
  从第 2 回合起每方每回合都可能逃跑；直到有人死亡(HP<=0)或逃跑才结束。
  主动发起/选择决斗额外消耗「当前规则」的决斗附加 AP；决斗会打断双方工作。
- 城镇工作(start_job)一旦开始就锁定，之后每个工作日由 process_jobs 自动结算；
  若被卷入决斗则立即中断，需重新开工。
- 背包是格子模型：总 BACKPACK_SLOTS 格，同种物品每格最多叠 STACK_MAX 份；
  物品用 kind 区分 food / medicine。
"""
import random
from typing import Dict, List

from sqlalchemy.orm import Session

from .. import rules
from ..config import (
    BACKPACK_SLOTS, STACK_MAX, DAILY_STOCK,
    CRAFT_L1_DAMAGE, CRAFT_L2_DAMAGE, CRAFT_MAKE_COST, CRAFT_UPGRADE_COST,
    CRAFTED_WEAPON_L1_NAME, CRAFTED_WEAPON_L2_NAME,
    DUEL_FLEE_CHANCE, DUEL_FLEE_DAMAGE_RANGE, DUEL_MAX_ROUNDS,
    FORAGE_FOOD_GAIN, FORAGE_GAIN, FORAGE_MAT_GAIN, JOBS, KILL_HEAL,
    KILL_LOOT_FOOD_RATIO, MATERIAL,
    MAX_FOOD, MAX_HP, MED_DAILY_STOCK, UNARMED_DAMAGE, WEAPON_DAILY_STOCK, WILD_VEG,
)
from ..db import Alliance, Character, Event, Message, Transaction, load_jobs, load_menu, load_medicine, load_weapons
from ..agents.tools import (
    T_ANNOUNCE, T_ATTACK, T_BUY_FOOD, T_BUY_MEDICINE, T_BUY_WEAPON, T_CRAFT, T_DUEL, T_EAT,
    T_FORAGE, T_PROPOSE, T_REMEMBER, T_RESPOND, T_SEND, T_SPEAK, T_START_JOB, T_TRANSFER,
    T_USE_MEDICINE,
)


def _find(session: Session, name: str) -> Character | None:
    return session.query(Character).filter_by(name=name).first()


# ---------------- 行动点（AP）：小数分度下的浮点安全扣减 ----------------
_AP_EPS = 1e-9


def _ap_enough(actor: Character, cost: float) -> bool:
    """AP 是否够用。小数相减会产生 0.6-0.2=0.39999999999999997，
    若直接比较会把「正好够」误判成不足，故加一个极小容差。"""
    return float(actor.action_points or 0) + _AP_EPS >= float(cost)


def _spend_ap(actor: Character, cost: float) -> None:
    """扣 AP 并吸附回 0.2 档位，避免逐次扣减累积出 1.2000000000000002 这类脏值。"""
    left = max(0.0, float(actor.action_points or 0) - float(cost))
    actor.action_points = rules.snap_ap(left)


# speak 的听众归一：模型可能写 'all' / '全体' / 角色名 / 'self' / 自己的名字，这里统一解析
_ALL_ALIASES = {"all", "全体", "所有人", "大家", "公开", "全世界", "world", "everyone"}
_SELF_ALIASES = {"self", "me", "自己", "我", "独白", "自言自语", "内心"}


# 发言配额：每回合三种听众各限一次（悄悄话 / 独白 / 公开说话）。
# 这是「说话」本身的额度，与行动点无关——说话不耗 AP，但不能靠刷屏套话。
SPEAK_QUOTA = {"whisper": 1, "self": 1, "public": 1}
SPEAK_LABEL = {"whisper": "whisper", "self": "monologue", "public": "public statement"}

# 纯生存模式没有行动点，但「即时回饱食 / 回血」必须单独限量：
# 否则一次回复里连吃一堆囤粮就能回满，饥饿压力会被彻底抹掉。
SURVIVAL_CONSUME_QUOTA = 1


def _resolve_speak_target(session: Session, actor: Character, to) -> tuple:
    """返回 (kind, to_name)，kind ∈ public / whisper / self / invalid。"""
    raw = str(to or "").strip()
    low = raw.lower()
    if not raw or low in _ALL_ALIASES:
        return ("public", "all")
    if low in _SELF_ALIASES or raw == actor.name:
        return ("self", actor.name)
    tgt = _find(session, raw)
    if tgt:
        return ("whisper", tgt.name)
    return ("invalid", raw)


def _adjust_trust(char: Character, other: str, delta: int) -> None:
    t = dict(char.trust)
    t[other] = t.get(other, 0) + delta
    char.trust = t


def _add_note(char: Character, round_no: int, text: str) -> None:
    char.notes = char.notes + [{"round": round_no, "text": text}]


# ---------------- 背包：20 格，每格同种物品最多叠 5 份 ----------------
def _backpack_add(char: Character, item: dict, qty: int = 1) -> int:
    """向背包加入 qty 份 item，返回实际放入数量（放不下的部分浪费）。

    优先填入同种且未满的格子；仍剩余则新开格子（不超过 BACKPACK_SLOTS 格）。
    item: {name, icon, restore, kind, damage?}；武器类带 damage 字段会透传。
    """
    bp = [dict(it) for it in (char.backpack or [])]
    kind = item.get("kind", "food")
    left = qty
    # 1) 先填同种、未满的格子
    for slot in bp:
        if left <= 0:
            break
        if (slot.get("name") == item["name"] and (slot.get("kind") or "food") == kind
                and int(slot.get("count", 0)) < STACK_MAX):
            take = min(STACK_MAX - int(slot.get("count", 0)), left)
            slot["count"] = int(slot.get("count", 0)) + take
            if kind == "weapon" and "damage" in item:
                slot["damage"] = int(item["damage"])
                if item.get("crafted"):
                    slot["crafted"] = True
                    slot["level"] = int(item.get("level", 1))
            left -= take
    # 2) 仍剩余则开新格
    while left > 0 and len(bp) < BACKPACK_SLOTS:
        take = min(STACK_MAX, left)
        new_slot = {"name": item["name"], "icon": item.get("icon", "🍴"),
                    "restore": int(item.get("restore", 1)), "count": take, "kind": kind}
        if kind == "weapon" and "damage" in item:
            new_slot["damage"] = int(item["damage"])
            if item.get("crafted"):
                new_slot["crafted"] = True
                new_slot["level"] = int(item.get("level", 1))
        bp.append(new_slot)
        left -= take
    char.backpack = bp
    return qty - left


def weapon_damage(it: dict) -> int:
    """武器的实际伤害。

    手工打造（crafted=True）的武器伤害按【当前配置】实时计算，而不是读背包里存的快照值——
    这样管理员调高/调低 CRAFT_L1_DAMAGE / CRAFT_L2_DAMAGE 后，存档里已有的旧武器
    会立刻按新数值结算，不会出现「背包显示 7 伤、配置已改 11 伤」的错位。
    商店购买的武器仍按购买时写入的 damage 结算。
    """
    if it.get("crafted"):
        lvl = int(it.get("level", 1) or 1)
        return CRAFT_L2_DAMAGE if lvl >= 2 else CRAFT_L1_DAMAGE
    return int(it.get("damage", 0) or 0)


def _best_weapon(char: Character) -> dict | None:
    """取背包里伤害最高的武器（count>0），没有则返回 None。"""
    best = None
    for it in (char.backpack or []):
        if it.get("kind") == "weapon" and int(it.get("count", 0)) > 0:
            dmg = weapon_damage(it)
            if best is None or dmg > best["damage"]:
                best = {"name": it["name"], "icon": it.get("icon", "🗡"), "damage": dmg}
    return best


def _backpack_loot(session: Session, victim: Character, killer: Character, round_no: int) -> None:
    """击杀掠夺：把受害者背包全部物品并入击杀者背包（受背包格/堆叠上限约束，溢出浪费）。"""
    victim_bp = victim.backpack or []
    if not victim_bp:
        return
    moved, wasted = 0, 0
    for it in victim_bp:
        cnt = int(it.get("count", 0))
        if cnt <= 0:
            continue
        got = _backpack_add(killer, it, cnt)
        moved += got
        wasted += (cnt - got)
    victim.backpack = []
    session.add(Message(round=round_no, from_name="System", to_name=killer.name,
                        content=f"[System] You killed {victim.name} and looted their entire backpack "
                                f"({moved} item(s) gained, {wasted} lost because your backpack was full).",
                        is_private=True, is_system=True))
    session.add(Event(round=round_no, type="Loot",
                      title=f"{killer.name} looted {victim.name}'s backpack",
                      detail=f"{moved} item(s) gained, {wasted} lost to overflow",
                      involved=[killer.name, victim.name]))


def _backpack_take(char: Character, item_name: str, qty: int, kind: str | None = None) -> int:
    """从背包取走 qty 份指定物品，返回实际取走数量；空格子会被移除。"""
    bp = [dict(it) for it in (char.backpack or [])]
    left = qty
    for slot in bp:
        if left <= 0:
            break
        if slot.get("name") != item_name:
            continue
        if kind is not None and (slot.get("kind") or "food") != kind:
            continue
        take = min(int(slot.get("count", 0)), left)
        slot["count"] = int(slot.get("count", 0)) - take
        left -= take
    bp = [s for s in bp if int(s.get("count", 0)) > 0]
    char.backpack = bp
    return qty - left


def _material_qty(char: Character) -> int:
    """背包内「材料」的总数量。"""
    return sum(int(it.get("count", 0)) for it in (char.backpack or [])
               if it.get("kind") == "material" and it.get("name") == MATERIAL["name"])


def _auto_craft(char: Character) -> List[str]:
    """纯生存模式：材料足够时【自动】打造 / 升级手工武器，AI 无需也不能手动 craft。

    3 个材料 → 1 级手工武器（伤害 7）；已有 1 级武器再 4 个材料 → 升为 2 级（伤害 10）。
    一次结算可连续触发（材料一次够 7 个就当场造出并升满）。返回系统提示文案。
    """
    notes: List[str] = []
    while True:
        bp = [dict(it) for it in (char.backpack or [])]
        weapon = next((it for it in bp if it.get("kind") == "weapon" and it.get("crafted")), None)
        if weapon is None:
            if _material_qty(char) < CRAFT_MAKE_COST:
                break
            _backpack_take(char, MATERIAL["name"], CRAFT_MAKE_COST, kind="material")
            added = _backpack_add(char, {"name": CRAFTED_WEAPON_L1_NAME, "icon": "🗡",
                                         "kind": "weapon", "damage": CRAFT_L1_DAMAGE,
                                         "crafted": True, "level": 1, "restore": 0}, qty=1)
            if added <= 0:
                # 背包已满：退回材料，避免凭空消耗
                _backpack_add(char, {"name": MATERIAL["name"], "icon": MATERIAL["icon"],
                                     "kind": "material"}, qty=CRAFT_MAKE_COST)
                break
            notes.append(f"[System] Enough scrap — you automatically crafted "
                         f"{CRAFTED_WEAPON_L1_NAME} (damage {CRAFT_L1_DAMAGE}).")
            continue
        if int(weapon.get("level", 1)) >= 2:
            break
        if _material_qty(char) < CRAFT_UPGRADE_COST:
            break
        _backpack_take(char, MATERIAL["name"], CRAFT_UPGRADE_COST, kind="material")
        bp2 = [dict(it) for it in (char.backpack or [])]
        for it in bp2:
            if it.get("kind") == "weapon" and it.get("crafted"):
                it["name"] = CRAFTED_WEAPON_L2_NAME
                it["damage"] = CRAFT_L2_DAMAGE
                it["level"] = 2
        char.backpack = bp2
        notes.append(f"[System] Enough scrap — your weapon was automatically upgraded to "
                     f"{CRAFTED_WEAPON_L2_NAME} (damage {CRAFT_L2_DAMAGE}).")
    return notes


def _pay_job_bonus(session: Session, actor: Character, job: dict, round_no: int) -> int:
    """发放工作完工财富，并回写系统消息。工作状态的清理由调用方负责。"""
    bonus = int(job.get("bonus", 0))
    actor.gold += bonus
    session.add(Transaction(round=round_no, from_name=actor.name, to_name="Town",
                            amount=bonus, kind="job_bonus", status="success",
                            note=f"{job.get('name')} completion bonus"))
    session.add(Message(round=round_no, from_name="System", to_name=actor.name,
                        content=f"[System] {job.get('name')} finished all {job.get('duration')} working day(s); "
                                f"completion bonus +{bonus} gold (gold has no cap). "
                                f"The job is over and you may take a new one.",
                        is_private=True, is_system=True))
    session.add(Event(round=round_no, type="Job",
                      title=f"{actor.name} completed the {job.get('name')} term, bonus +{bonus} gold",
                      detail=f"{job.get('duration')} working day(s) · completion bonus {bonus} · gold uncapped",
                      involved=[actor.name]))
    return bonus


# ---------------- 决斗打断工作 ----------------
def _interrupt_job(session: Session, char: Character, round_no: int, scene: str) -> bool:
    """角色被卷入决斗：工作立即中断、需重新开工，之后不再发日薪。"""
    job = dict(char.job or {})
    if not job or int(job.get("remaining", 0)) <= 0:
        return False
    char.job = {}
    session.add(Message(round=round_no, from_name="System", to_name=char.name,
                        content=f"[System] Your {job.get('name')} job was interrupted by a {scene}: the job is "
                                f"aborted immediately and must be restarted; no daily wage is paid from the next "
                                f"round on (the wage already paid this round is not clawed back).",
                        is_private=True, is_system=True))
    session.add(Event(round=round_no, type="Job",
                      title=f"{char.name}'s {job.get('name')} job was interrupted by a duel",
                      detail=f"progress was {job.get('done')}/{job.get('duration')} working day(s) · job aborted, "
                             f"must be restarted",
                      involved=[char.name]))
    return True


# ---------------- 回合制决斗引擎（所有决斗场景共用）----------------
def _duel_operation(session: Session, actor: Character, rng) -> Dict:
    """决定决斗中该角色本回合的一个动作，并直接作用于数据库对象。

    优先级：受伤较重且有药 → 喝药回血；饥饿且有食物 → 进食补能；否则 → 用武器攻击（无武器则徒手）。
    返回 {"type":..., "label":..., "dmg"?:...} 供战报记录。
    """
    # 1) 受伤过半且有药 → 喝药
    if actor.hp < MAX_HP * 0.5:
        med = next((it for it in (actor.backpack or [])
                    if it.get("kind") == "medicine" and int(it.get("count", 0)) > 0), None)
        if med:
            heal = int(med.get("restore", 1))
            before = actor.hp
            actor.hp = min(MAX_HP, actor.hp + heal)
            gain = actor.hp - before
            _backpack_take(actor, med["name"], 1, kind="medicine")
            return {"type": "heal", "label": f"drank {med['name']} (+{gain} HP)", "dmg": 0}
    # 2) 饥饿且有食物 → 进食
    if actor.food < MAX_FOOD * 0.3:
        food = next((it for it in (actor.backpack or [])
                     if (it.get("kind") or "food") == "food" and int(it.get("count", 0)) > 0), None)
        if food:
            restore = int(food.get("restore", 1))
            before = actor.food
            actor.food = min(MAX_FOOD, actor.food + restore)
            gain = actor.food - before
            _backpack_take(actor, food["name"], 1, kind="food")
            return {"type": "eat", "label": f"ate {food['name']} (+{gain} food)", "dmg": 0}
    # 3) 否则用武器攻击（无武器则徒手）
    weapon = _best_weapon(actor)
    dmg = int(weapon["damage"]) if weapon else UNARMED_DAMAGE
    wlabel = weapon["name"] if weapon else "unarmed"
    return {"type": "attack", "label": f"attacked with {wlabel} ({dmg} dmg)", "dmg": dmg}


def _duel_battle(session: Session, a: Dict, b: Dict, defender: str, round_no: int,
                 scene: str, item_name: str, kind: str, rng, frame_sink=None) -> Dict:
    """一场回合制决斗。

    a = 发起者；b = 由 defender 指定的『被发起决斗的人』（先攻击）。
    规则：被发起者先攻击，之后一人一下交替；每回合各方只能做一个动作
    （用武器攻击 / 喝药 / 进食）；第 1 决斗回合双方都不能逃跑，
    从第 2 回合起每方每回合各有 DUEL_FLEE_CHANCE 概率逃跑；
    直到有人 HP<=0（死亡，会被淘汰并被掠夺背包）或有人逃跑；
    到 DUEL_MAX_ROUNDS 上限按剩余生命判胜/平局。决斗会打断双方正在进行的工作。
    frame_sink(round_no, dr, lines, first_name, second_name) 在每回合结束时回调，供逐过程模式递进显示。
    """
    chars = {c.name: c for c in session.query(Character).all()}
    if defender == b["name"]:
        first, second = b, a          # first = 被发起者（先手）
    else:
        first, second = a, b
    cf, cs = chars.get(first["name"]), chars.get(second["name"])

    # 决斗打断双方工作；地图显示"决斗中"。没有固定战场——双方各自停在原地开打。
    for c in (cf, cs):
        if c is None:
            continue
        _interrupt_job(session, c, round_no, "duel")
        c.current_action = "⚔ In a duel"

    log: List[str] = [f"First strike: {first['name']} (the defender)"]
    winner, loser, fled, killed, result = "", "", "", "", ""
    rounds = 0

    def _emit(dr, lines):
        if frame_sink:
            frame_sink(round_no, dr, lines, first["name"], second["name"])

    for dr in range(1, DUEL_MAX_ROUNDS + 1):
        rounds = dr
        start = len(log)
        # 逃跑判定：第 1 决斗回合禁止逃跑
        if dr >= 2:
            wants = [x for x in (first, second)
                     if (chars.get(x["name"]) is not None
                         and chars[x["name"]].hp > 0
                         and rng.random() < DUEL_FLEE_CHANCE)]
            if wants:
                flee = rng.choice(wants)
                other = second if flee is first else first
                cflee = chars.get(flee["name"])
                fd = rng.randint(*DUEL_FLEE_DAMAGE_RANGE)
                cflee.hp = max(1, cflee.hp - fd)     # 逃跑者只受轻伤，不会因此致死
                fled, winner, loser = flee["name"], other["name"], flee["name"]
                result = "Fled"
                log.append(f"Duel round {dr}: {fled} fled (-{fd} HP), {winner} wins")
                session.add(Message(round=round_no, from_name="System", to_name=fled,
                                    content=f"[System] {scene}: in duel round {dr} you fled, took -{fd} HP of "
                                            f"light damage and lost the slot.",
                                    is_private=True, is_system=True))
                session.add(Message(round=round_no, from_name="System", to_name=winner,
                                    content=f"[System] {scene}: {fled} fled in duel round {dr} — you win.",
                                    is_private=True, is_system=True))
                _emit(dr, log[start:])
                break

        # 一人一下：被发起者先攻击，然后对方还击（每回合各做一个动作）
        for att, vic in ((first, second), (second, first)):
            ca_, cv_ = chars.get(att["name"]), chars.get(vic["name"])
            if ca_ is None or cv_ is None or ca_.hp <= 0 or cv_.hp <= 0:
                break
            op = _duel_operation(session, ca_, rng)
            if op["type"] == "attack":
                cv_.hp -= op["dmg"]
                left = max(0, cv_.hp)
                line = (f"Duel round {dr}: {att['name']} {op['label']} → {vic['name']} "
                        f"-{op['dmg']} HP ({left} left)")
                if cv_.hp <= 0:
                    cv_.hp = 0
                    killed, winner, loser = vic["name"], att["name"], vic["name"]
                    result = "Killed"
                    line += f"; {killed} reached 0 HP"
            else:
                line = f"Duel round {dr}: {att['name']} {op['label']}"
            log.append(line)
            if result:
                break
        _emit(dr, log[start:])
        if result:
            break
        if cf is None or cs is None or cf.hp <= 0 or cs.hp <= 0:
            break

    if not winner:
        # 打满上限 / 异常收场：按剩余生命判胜，生命相同则平局
        hp1, hp2 = (cf.hp if cf else 0), (cs.hp if cs else 0)
        if hp1 > hp2:
            winner, loser = first["name"], second["name"]
        elif hp2 > hp1:
            winner, loser = second["name"], first["name"]
        result = "Exhausted"
        log.append(f"After {DUEL_MAX_ROUNDS} duel rounds nobody died or fled; decided on remaining HP "
                   f"({first['name']} {hp1} / {second['name']} {hp2})")

    if killed:
        session.add(Message(round=round_no, from_name="System", to_name=killed,
                            content=f"[System] {scene}: {winner} struck you down in the duel — 0 HP, eliminated.",
                            is_private=True, is_system=True))
        session.add(Message(round=round_no, from_name="System", to_name=winner,
                            content=f"[System] {scene}: you killed {killed} and won the duel.",
                            is_private=True, is_system=True))
        killer = chars.get(winner)
        victim = chars.get(killed)
        if victim:
            # 决斗击杀：记录死因并立即淘汰；背包由击杀者掠夺（清空）
            victim.hp = 0
            victim.alive = False
            victim.status = "dead"
            victim.job = {}
            victim.death_cause = f"killed by {winner} in a duel (backpack looted)"
        if killer and victim:
            _backpack_loot(session, victim, killer, round_no)

    detail = (f"{scene} · {a['name']} (initiator) vs {b['name']} (defender / first strike) · "
              f"{rounds} duel round(s) · result: {result} · winner: {winner or 'draw'}")
    if killed:
        detail += f" · {killed} killed"
    if fled:
        detail += f" · {fled} fled"
    session.add(Event(round=round_no, type="Duel",
                      title=f"{a['name']} ⚔ {b['name']}: {result}, {winner or 'draw'} wins"
                            f" ({'killed ' + killed if killed else ('fled ' + fled if fled else 'exhausted')})",
                      detail=detail, involved=[a["name"], b["name"]]))

    return {"round": round_no, "item": item_name, "kind": kind, "scene": scene,
            "a": a["name"], "b": b["name"], "defender": first["name"],
            "winner": winner, "loser": loser, "result": result,
            "fled": fled, "killed": killed, "rounds": rounds, "log": log,
            "detail": f"{result} · {rounds} duel round(s) · winner {winner or 'draw'}"
                      + (f" · {killed} killed" if killed else "")
                      + (f" · {fled} fled" if fled else "")}


def _blank_duel_record(round_no, item_name, kind, name, detail) -> Dict:
    """轮空等未实际交手的决斗记录（字段与 _duel_battle 对齐，便于前端统一渲染）。"""
    return {"round": round_no, "item": item_name, "kind": kind, "scene": "purchase bye",
            "a": name, "b": "", "defender": name, "winner": name, "loser": "",
            "result": "Bye", "fled": "", "killed": "", "rounds": 0,
            "log": [detail], "detail": detail}


# ---------------- 购买意向登记（餐厅 / 医院 / 武器库通用）----------------
def _register_intent(session: Session, actor: Character, args: dict, kind: str,
                     catalog: List[Dict], val_key: str, feedback: List[str],
                     intents: List[Dict], shop_name: str) -> None:
    item_name = str(args.get("item", "")).strip()
    try:
        bid = int(args.get("bid", 0) or 0)
    except (TypeError, ValueError):
        bid = 0
    bid = max(0, bid)
    try:
        qty = int(args.get("qty", 1) or 1)
    except (TypeError, ValueError):
        qty = 1
    qty = max(1, qty)
    mode = str(args.get("mode", "bid") or "bid").strip().lower()
    if mode not in ("bid", "duel"):
        mode = "bid"
    item = next((m for m in catalog if m["name"] == item_name), None)
    if not item:
        feedback.append(f"[System] Purchase intent rejected: {shop_name} does not carry '{item_name}'.")
        return
    if actor.gold < item["price"] + bid:
        feedback.append(
            f"[System] Purchase intent rejected: not enough gold ({item['name']} lists at {item['price']} "
            f"+ bid {bid} = {item['price'] + bid}, you only hold {actor.gold}).")
        return
    # 选择决斗方式的额外消耗也走「当前规则」，用户改了值这里立刻跟着变
    extra = rules.duel_ap_cost()
    if mode == "duel":
        if _ap_enough(actor, extra):
            _spend_ap(actor, extra)
        else:
            mode = "bid"
            feedback.append(f"[System] Not enough action points: duelling needs {extra:g} extra, "
                            f"so this intent was switched to bidding automatically.")
    # qty 展开成 qty 条独立意向：库存需求、竞价名额、逐件付款、逐件入背包才能对得上。
    # 早期只 append 一条带 qty 的意向，而 settle_market 按「条」计需求、每件只入 1 份，
    # 结果「一次买 3 把武器」只有 1 把进背包。上限按背包格数兜底，防异常入参撑爆结算。
    qty = min(qty, 20)
    row = {
        "name": actor.name, "item": item_name, "bid": bid, "qty": 1,
        "price": int(item["price"]), "mode": mode, "kind": kind,
        "icon": item.get("icon", "🍴"),
        "restore": int(item.get(val_key, item.get("heal", 1))),
        "damage": int(item.get("damage", 0)) if kind == "weapon" else 0,
    }
    for _ in range(qty):
        intents.append(dict(row))
    how = "bidding" if mode == "bid" else "duel"
    feedback.append(
        f"[System] You registered a purchase intent for {item_name} ×{qty} "
        f"(offer {item['price'] + bid}, bid add-on {bid}, method: {how}). "
        f"It is settled at the end of the round.")


# ---------------- 单角色动作执行 ----------------
def execute_actions(session: Session, actor: Character, actions: List[Dict],
                    round_no: int, survival: bool = False, rng=None,
                    speech_used: Dict[str, int] | None = None) -> Dict:
    """执行单个角色本回合的动作，返回结构化结果（含待裁决的购买意向与决斗挑战）。

    survival=True 时进入纯生存博弈模式：
      · 每人每回合只能做一件"主要动作"（采集 / 打人），聊天结盟背叛不受限；
      · forage 采集到的野菜当场吃掉（不进背包，+4~11 饱食度），只额外获得材料（结算时入背包）；
      · 打造是自动的：材料够了系统立刻自动打造 / 升级武器，没有 craft 动作；
      · 没有决斗（duel 不可用），只能用 attack 即时攻击。
    speech_used：本回合已用掉的发言额度 {whisper/self/public: 次数}，
                 由调用方传入（跨多次 execute_actions 累积）；缺省视为全部未用。
    rng：用于采集掉落的随机源，缺省回退到模块级 random。
    """
    feedback: List[str] = []
    events: List[Dict] = []
    forage_n = 0
    buy_intents: List[Dict] = []
    duel_challenges: List[Dict] = []
    primary_done = False
    # 发言配额：悄悄话 / 独白 / 公开说话 每回合各限一次
    used = {"whisper": 0, "self": 0, "public": 0}
    if speech_used:
        for k in used:
            used[k] = int(speech_used.get(k, 0) or 0)
    # 摄食 / 用药配额（仅纯生存模式生效）：本回合已成功执行几次
    consume_used: Dict[str, int] = {}
    # 纯生存模式下「每回合只能做一件」的主要动作集合（说话/结盟/转账/记忆不计入）
    PRIMARY = {T_ATTACK, T_FORAGE, T_START_JOB}
    KNOWN = (T_SPEAK, T_SEND, T_ANNOUNCE, T_TRANSFER, T_PROPOSE, T_RESPOND,
             T_ATTACK, T_FORAGE, T_CRAFT, T_START_JOB, T_BUY_FOOD, T_BUY_MEDICINE,
             T_BUY_WEAPON, T_EAT, T_USE_MEDICINE, T_DUEL, T_REMEMBER)

    for action in actions:
        name = action.get("name")
        args = action.get("args") or {}
        if name not in KNOWN:
            feedback.append(f"[System] Unknown action ignored: {name}")
            continue
        # ---- 纯生存模式：每人每回合只能做一件主要动作（聊天/结盟/背叛不受限）----
        if survival and name in PRIMARY and primary_done:
            feedback.append("[System] In survival mode each character gets ONE primary action per round "
                            "(forage or attack) and you already used it, so this one was cancelled. "
                            "Chatting, alliances and betrayals are not limited by this.")
            continue
        # ---- 打造是全自动的（材料够了立刻生效，没有手动 craft 动作），纯生存模式也没有决斗 ----
        if name == T_CRAFT:
            feedback.append("[System] Crafting is automatic: once you have enough scrap the system crafts or "
                            "upgrades weapons for you; no manual action is needed.")
            continue
        if survival and name == T_DUEL:
            feedback.append("[System] There are no duels in survival mode; use attack to strike someone directly.")
            continue
        # ---- 发言配额预检：悄悄话 / 独白 / 公开说话 每回合各限 1 次 ----
        # 放在扣 AP 之前，保证超额的那条不会白白吃掉行动点。
        if name in (T_SPEAK, T_SEND, T_ANNOUNCE):
            if name == T_SEND:
                pre_kind = "whisper"
            elif name == T_ANNOUNCE:
                pre_kind = "public"
            else:
                pre_kind, _ = _resolve_speak_target(session, actor, args.get("to"))
            if pre_kind in used and used[pre_kind] >= SPEAK_QUOTA[pre_kind]:
                feedback.append(
                    f"[System] Your {SPEAK_LABEL[pre_kind]} quota for this round is used up "
                    f"(1 per round), so this message was not sent.")
                continue
        # ---- 纯生存模式：摄食 / 用药每回合各限 1 次 ----
        # 本模式不再扣行动点，若不设限，一次回复里连吃一堆囤粮就能瞬间回满，
        # 饥饿压力会被完全抵消，所以这两类「即时回血/回饱食」动作单独限量。
        if survival and name in (T_EAT, T_USE_MEDICINE):
            if consume_used.get(name, 0) >= SURVIVAL_CONSUME_QUOTA:
                label = "eating" if name == T_EAT else "using medicine"
                feedback.append(
                    f"[System] Your {label} quota for this round is used up (survival mode allows "
                    f"{SURVIVAL_CONSUME_QUOTA} per round), so this did nothing.")
                continue
        # ---- 行动点校验：不足则取消本次行动 ----
        # 纯生存模式完全不看行动点：约束只有「每回合 1 次主行动 + 发言/摄食配额」，
        # 所以这里整段跳过，既不校验也不扣点。
        if not survival:
            cost = rules.ap_cost(name)
            if not _ap_enough(actor, cost):
                feedback.append(
                    f"[System] Not enough action points: {name} needs {cost:g}, you only have "
                    f"{actor.action_points:g} left, so this action was cancelled.")
                continue
            _spend_ap(actor, cost)
        if survival and name in PRIMARY:
            primary_done = True

        # ---- 自然语言消息（不改变状态，仅记录）----
        if name == T_SPEAK:
            content = str(args.get("content", "") or "").strip()
            if not content:
                feedback.append("[System] speak content was empty and was ignored.")
                continue
            kind, to_name = _resolve_speak_target(session, actor, args.get("to"))
            if kind == "invalid":
                feedback.append(
                    f"[System] Speech failed: no character named {to_name}. "
                    "to must be 'all' (public), 'self' (monologue) or the name of a character present (whisper).")
                continue
            session.add(Message(round=round_no, from_name=actor.name, to_name=to_name,
                                content=content, is_private=(kind != "public")))
            used[kind] = used.get(kind, 0) + 1
            if kind == "whisper":
                feedback.append(f"[System] You whispered to {to_name} (only you and {to_name} can see it).")
            elif kind == "self":
                feedback.append("[System] You said a monologue (only you can see it).")
            else:
                feedback.append("[System] You made a public statement to everyone.")

        elif name == T_SEND:
            to = args.get("to", "")
            content = str(args.get("content", ""))
            tgt = _find(session, to)
            if not tgt:
                feedback.append(f"[System] Direct message failed: no character named {to}")
                continue
            session.add(Message(round=round_no, from_name=actor.name, to_name=to,
                                content=content, is_private=True))
            used["whisper"] = used.get("whisper", 0) + 1
            feedback.append(f"[System] Direct message sent to {to}.")

        elif name == T_ANNOUNCE:
            content = str(args.get("content", ""))
            session.add(Message(round=round_no, from_name=actor.name, to_name="all",
                                content=content, is_private=False))
            used["public"] = used.get("public", 0) + 1

        # ---- 转账（需校验金币）----
        elif name == T_TRANSFER:
            to = args.get("to", "")
            try:
                amount = int(args.get("amount", 0))
            except (TypeError, ValueError):
                feedback.append("[System] Transfer failed: invalid amount.")
                continue
            tgt = _find(session, to)
            if not tgt:
                feedback.append(f"[System] Transfer failed: no character named {to}.")
            elif not tgt.alive:
                feedback.append(f"[System] Transfer failed: {to} has been eliminated.")
            elif amount <= 0:
                feedback.append("[System] Transfer failed: the amount must be positive.")
            elif actor.gold < amount:
                feedback.append(f"[System] Transfer failed: not enough gold (holding {actor.gold}, "
                                f"need {amount}).")
            else:
                actor.gold -= amount
                tgt.gold += amount
                session.add(Transaction(round=round_no, from_name=actor.name,
                                        to_name=tgt.name, amount=amount,
                                        kind="transfer", status="success"))
                _adjust_trust(actor, tgt.name, +2)
                _adjust_trust(tgt, actor.name, +3)
                feedback.append(f"[System] Transferred {amount} gold to {to} (success).")

        # ---- 提议结盟 ----
        elif name == T_PROPOSE:
            to = args.get("to", "")
            terms = str(args.get("terms", ""))
            tgt = _find(session, to)
            if not tgt or not tgt.alive:
                feedback.append(f"[System] Alliance proposal failed: no character named {to}.")
            else:
                al = Alliance(round=round_no, a_name=actor.name, b_name=tgt.name,
                              terms=terms, status="proposed")
                session.add(al)
                session.flush()
                session.add(Message(round=round_no, from_name=actor.name, to_name=tgt.name,
                                    content=f"[Alliance proposal #{al.id}] {actor.name} proposes an alliance. "
                                            f"Terms: {terms}",
                                    is_private=True))
                feedback.append(f"[System] Alliance proposal #{al.id} sent to {to}.")

        # ---- 回应结盟 ----
        elif name == T_RESPOND:
            try:
                aid = int(args.get("alliance_id", 0))
            except (TypeError, ValueError):
                feedback.append("[System] Response failed: invalid proposal id.")
                continue
            accept = bool(args.get("accept", False))
            al = session.get(Alliance, aid)
            if not al or al.status != "proposed":
                feedback.append("[System] Response failed: the proposal does not exist or has expired.")
            elif actor.name not in (al.a_name, al.b_name):
                feedback.append("[System] Response failed: this proposal was not addressed to you.")
            else:
                other = al.b_name if al.a_name == actor.name else al.a_name
                if accept:
                    al.status = "active"
                    al.ended_at = None
                    _adjust_trust(actor, other, +5)
                    _adjust_trust(_find(session, other), actor.name, +5)
                    events.append({"type": "Alliance", "title": f"{actor.name} formed an alliance with {other}",
                                   "detail": al.terms, "involved": [actor.name, other]})
                    feedback.append(f"[System] You accepted the alliance with {other}.")
                else:
                    al.status = "broken"
                    events.append({"type": "Betrayal", "title": f"{actor.name} rejected {other}'s alliance",
                                   "detail": "", "involved": [actor.name, other]})
                    feedback.append(f"[System] You rejected the alliance with {other}.")

        # ---- 攻击（即时，不进入回合制）----
        elif name == T_ATTACK:
            to = args.get("to", "")
            tgt = _find(session, to)
            if not tgt or not tgt.alive:
                feedback.append(f"[System] Attack failed: no character named {to}.")
            elif tgt.name == actor.name:
                feedback.append("[System] Attack failed: you cannot attack yourself.")
            else:
                wname = args.get("weapon")
                weapon = None
                if wname:
                    for it in (actor.backpack or []):
                        if it.get("kind") == "weapon" and it.get("name") == wname \
                                and int(it.get("count", 0)) > 0:
                            weapon = it
                            break
                    if weapon is None:
                        feedback.append(f"[System] No weapon '{wname}' in your backpack; resolving as unarmed.")
                if weapon is None:
                    weapon = _best_weapon(actor)
                dmg = weapon_damage(weapon) if weapon else UNARMED_DAMAGE
                wlabel = weapon["name"] if weapon else "unarmed"
                # 攻击不再消耗饱食度：旧版「体力代价」在每回合只掉 10 饱食的生存模式里
                # 等于用命换伤害，理性 AI 宁可一直采集也不动手（实测 9 回合 0 次攻击）。
                tgt.hp -= dmg
                session.add(Transaction(round=round_no, from_name=actor.name,
                                        to_name=tgt.name, amount=dmg,
                                        kind="attack", status="success",
                                        note=f"dealt {dmg} damage ({wlabel})"))
                _adjust_trust(actor, tgt.name, -5)
                _adjust_trust(tgt, actor.name, -8)
                events.append({"type": "War", "title": f"{actor.name} attacked {tgt.name}",
                               "detail": f"dealt {dmg} damage with {wlabel}",
                               "involved": [actor.name, tgt.name]})
                feedback.append(f"[System] You attacked {to} with {wlabel} for {dmg} damage.")
                # 即时攻击致死：记录死因、清空背包并把物品转给击杀者
                if tgt.hp <= 0:
                    tgt.hp = 0
                    tgt.alive = False
                    tgt.status = "dead"
                    tgt.job = {}
                    tgt.death_cause = f"killed by {actor.name} (backpack and food looted)"
                    # 战利品①：抢粮——吞掉对方剩余饱食度的一部分。这是生存模式唯一的
                    # 「以战养战」途径，让「打人」直接等价于「吃饭」，饥饿压力变成进攻动机。
                    loot_food = int(float(tgt.food or 0) * KILL_LOOT_FOOD_RATIO)
                    f_before = actor.food
                    actor.food = min(MAX_FOOD, actor.food + loot_food)
                    got_food = actor.food - f_before
                    tgt.food = 0
                    # 战利品②：回血——本模式没有医院，击杀是唯一的止血阀，
                    # 否则先动手的人血最少，必然被第三人补刀（先手必死）。
                    h_before = actor.hp
                    actor.hp = min(MAX_HP, actor.hp + KILL_HEAL)
                    got_hp = actor.hp - h_before
                    _backpack_loot(session, tgt, actor, round_no)
                    events.append({"type": "Elimination",
                                   "title": f"{actor.name} killed {tgt.name}",
                                   "detail": f"{dmg} damage with {wlabel}; {tgt.name} reached 0 HP. "
                                             f"{actor.name} looted +{got_food} food and +{got_hp} HP",
                                   "involved": [actor.name, tgt.name]})
                    feedback.append(
                        f"[System] You killed {tgt.name}: their whole backpack was looted, "
                        f"you took +{got_food} food and +{got_hp} HP "
                        f"(now {actor.food} food, {actor.hp} HP).")

        # ---- 采集 ----
        elif name == T_FORAGE:
            if forage_n >= 1:
                feedback.append("[System] Forage failed: only once per round.")
            else:
                forage_n += 1
                if survival:
                    _rng = rng if rng is not None else random
                    fg = _rng.randint(*FORAGE_FOOD_GAIN)
                    before = actor.food
                    actor.food = min(MAX_FOOD, actor.food + fg)
                    got = actor.food - before
                    if got > 0:
                        feedback.append(
                            f"[System] You foraged and ate the harvest on the spot: +{got} food "
                            f"(scrap goes into your backpack at settlement; 3 scrap crafts a weapon "
                            f"automatically).")
                    else:
                        feedback.append(
                            "[System] You foraged and ate on the spot, but the harvest was terrible "
                            "(or you were already full): +0 food (scrap goes into your backpack at "
                            "settlement).")
                else:
                    feedback.append("[System] You spent the round foraging in the forest "
                                    "(the greens go into your backpack at settlement).")

        # ---- 城镇工作：开始并锁定，立即结算第 1 个工作日 ----
        elif name == T_START_JOB:
            if survival:
                feedback.append("[System] There are no town jobs in survival mode; this action does nothing.")
                continue
            job_name = str(args.get("job", "")).strip()
            job = next((j for j in load_jobs(session) if j["name"] == job_name), None)
            cur = actor.job or {}
            if not job:
                feedback.append(f"[System] Cannot start the job: the town has no '{job_name}'.")
            elif cur.get("remaining", 0) > 0:
                feedback.append(
                    f"[System] Cannot start a job: you are working as {cur.get('name')} "
                    f"({cur.get('remaining')} working day(s) left) and must finish the term before switching.")
            else:
                wage = int(job["daily_wage"])
                fc = int(job["food_cost"])
                actor.gold += wage
                actor.food = max(0, actor.food - fc)
                session.add(Transaction(round=round_no, from_name=actor.name, to_name="Town",
                                        amount=wage, kind="job_wage", status="success",
                                        note=f"{job['name']} day 1/{job['duration']} wage"))
                remaining = int(job["duration"]) - 1
                state = {"name": job["name"], "icon": job["icon"],
                         "duration": int(job["duration"]), "daily_wage": wage,
                         "bonus": int(job["bonus"]), "food_cost": fc,
                         "done": 1, "remaining": remaining}
                if remaining <= 0:
                    bonus = _pay_job_bonus(session, actor, state, round_no)
                    actor.job = {}
                    feedback.append(
                        f"[System] You took the {job['name']} job and finished its only working day: "
                        f"daily wage +{wage}, completion bonus +{bonus} gold, food -{fc}.")
                else:
                    actor.job = state
                    feedback.append(
                        f"[System] You started working as {job['name']}: day 1/{job['duration']}, "
                        f"daily wage +{wage} gold, food -{fc}. The job is locked; "
                        f"{remaining} working day(s) remain and you cannot switch or quit in between.")

        # ---- 餐厅购买意向 ----
        elif name == T_BUY_FOOD:
            _register_intent(session, actor, args, "food", load_menu(session), "restore",
                             feedback, buy_intents, "the restaurant menu")

        # ---- 医院购买意向 ----
        elif name == T_BUY_MEDICINE:
            _register_intent(session, actor, args, "medicine", load_medicine(session), "heal",
                             feedback, buy_intents, "the hospital menu")

        # ---- 武器库购买意向 ----
        elif name == T_BUY_WEAPON:
            _register_intent(session, actor, args, "weapon", load_weapons(session), "damage",
                             feedback, buy_intents, "the armory")

        # ---- 独立决斗：向指定角色发起（回合末统一裁决）----
        elif name == T_DUEL:
            to = str(args.get("to", "")).strip()
            tgt = _find(session, to)
            if not tgt or not tgt.alive:
                feedback.append(f"[System] Duel failed: no character named {to}, or they are already eliminated.")
            elif tgt.name == actor.name:
                feedback.append("[System] Duel failed: you cannot duel yourself.")
            else:
                duel_challenges.append({"from": actor.name, "to": tgt.name})
                feedback.append(f"[System] You challenged {to} to a duel; it is settled at the end of the round "
                                f"(the defender strikes first).")

        # ---- 进食（消耗背包食物，回复饱食度）----
        elif name == T_EAT:
            item_name = str(args.get("item", "")).strip()
            try:
                qty = int(args.get("qty", 1))
            except (TypeError, ValueError):
                qty = 1
            qty = max(1, qty)
            bp = [dict(it) for it in (actor.backpack or [])]
            foods = [s for s in bp if s.get("name") == item_name
                     and (s.get("kind") or "food") == "food"]
            avail = sum(int(s.get("count", 0)) for s in foods)
            restore_each = int(foods[0].get("restore", 1)) if foods else 1
            if avail <= 0:
                feedback.append(f"[System] Cannot eat: no food '{item_name}' in your backpack "
                                f"(medicine needs use_medicine).")
            else:
                before = actor.food
                consumed = 0
                for _ in range(min(qty, avail)):
                    if actor.food >= MAX_FOOD:
                        break
                    actor.food = min(MAX_FOOD, actor.food + restore_each)
                    consumed += 1
                gain = actor.food - before
                _backpack_take(actor, item_name, consumed, kind="food")
                waste = consumed * restore_each - gain
                note = f"ate {item_name} x{consumed}"
                if waste > 0:
                    note += f" (food full, {waste} wasted)"
                session.add(Transaction(round=round_no, from_name=actor.name, to_name=actor.name,
                                       amount=gain, kind="eat", status="success", note=note))
                feedback.append(f"[System] You ate {item_name} x{consumed}: food +{gain}.")
                if survival:
                    consume_used[T_EAT] = consume_used.get(T_EAT, 0) + 1

        # ---- 用药（消耗背包药品，回复生命）----
        elif name == T_USE_MEDICINE:
            item_name = str(args.get("item", "")).strip()
            try:
                qty = int(args.get("qty", 1))
            except (TypeError, ValueError):
                qty = 1
            qty = max(1, qty)
            bp = [dict(it) for it in (actor.backpack or [])]
            meds = [s for s in bp if s.get("name") == item_name
                    and s.get("kind") == "medicine"]
            avail = sum(int(s.get("count", 0)) for s in meds)
            heal_each = int(meds[0].get("restore", 1)) if meds else 1
            if avail <= 0:
                feedback.append(f"[System] Cannot use medicine: no medicine '{item_name}' in your backpack "
                                f"(food needs eat).")
            else:
                before = actor.hp
                consumed = 0
                for _ in range(min(qty, avail)):
                    if actor.hp >= MAX_HP:
                        break
                    actor.hp = min(MAX_HP, actor.hp + heal_each)
                    consumed += 1
                gain = actor.hp - before
                _backpack_take(actor, item_name, consumed, kind="medicine")
                waste = consumed * heal_each - gain
                note = f"used {item_name} x{consumed}"
                if waste > 0:
                    note += f" (HP full, {waste} wasted)"
                session.add(Transaction(round=round_no, from_name=actor.name, to_name=actor.name,
                                       amount=gain, kind="heal", status="success", note=note))
                feedback.append(f"[System] You used {item_name} x{consumed}: HP +{gain} (max {MAX_HP}).")
                if survival:
                    consume_used[T_USE_MEDICINE] = consume_used.get(T_USE_MEDICINE, 0) + 1

        # ---- 记忆 ----
        elif name == T_REMEMBER:
            text = str(args.get("content", ""))
            _add_note(actor, round_no, text)
            feedback.append("[System] Written to your private memory.")

    # 纯生存模式：动作结束后统一检查一次材料（掠夺来的材料也会立刻变成武器），
    # 采集新得的材料在 settle_gather 里还会再检查一次。
    if survival:
        feedback.extend(_auto_craft(actor))

    return {"feedback": feedback, "events": events,
            "forage_n": forage_n, "buy_intents": buy_intents,
            "duel_challenges": duel_challenges, "speech_used": dict(used)}


def settle_gather(session: Session, actor: Character, round_no: int,
                  forage_n: int, rng, survival: bool = False) -> List[str]:
    """回合结算采集产物（受格子与堆叠上限约束）。返回要回写给该角色的系统提示。

    survival=True：食物已在执行动作时当场吃掉（+4~11 饱食度），这里只产出「材料」(0~2)，
    不再带回野菜；随后【自动】打造/升级武器（材料够就立刻生效）。
    否则：把采集所得野菜存入背包（普通模式原行为）。
    """
    if forage_n <= 0:
        return []
    msgs: List[str] = []
    if survival:
        mat_gain = rng.randint(*FORAGE_MAT_GAIN)
        if mat_gain > 0:
            added = _backpack_add(actor, {"name": MATERIAL["name"], "icon": MATERIAL["icon"],
                                          "kind": "material"}, qty=mat_gain)
            note = f"foraged scrap x{mat_gain} (into backpack)"
            if added < mat_gain:
                note += f" (backpack full, {mat_gain - added} wasted)"
            session.add(Transaction(round=round_no, from_name=actor.name, to_name=actor.name,
                                    amount=added, kind="forage_material", status="success", note=note))
            if added > 0:
                msgs.append(f"[System] You picked up scrap x{added} from the forage "
                            f"(into your backpack; 3 scrap crafts a weapon automatically).")
        # 材料够了 → 自动打造 / 自动升级（无需 AI 自己操作）
        msgs.extend(_auto_craft(actor))
    else:
        gain = rng.randint(*FORAGE_GAIN)
        added = _backpack_add(actor, {"name": WILD_VEG["name"], "icon": WILD_VEG["icon"],
                                     "restore": WILD_VEG["restore"], "kind": "food"}, qty=gain)
        note = f"foraged wild greens x{gain} (into backpack)"
        if added < gain:
            note += f" (backpack full, {gain - added} wasted)"
        session.add(Transaction(round=round_no, from_name=actor.name, to_name=actor.name,
                                amount=added, kind="forage", status="success", note=note))
    return msgs


def process_jobs(session: Session, round_no: int) -> List[Dict]:
    """每回合开始时，为所有"正在工作"的角色自动结算一个工作日。

    每个工作日：自动消耗 rules.job_ap_per_day() 行动点、发放当日薪酬、扣除 food_cost 饱食度；
    做满工期则额外发放完工财富并解锁（job 清空）。金币无上限。
    """
    daily_ap = rules.job_ap_per_day()
    report: List[Dict] = []
    for c in session.query(Character).filter_by(alive=True).all():
        job = dict(c.job or {})
        if not job or int(job.get("remaining", 0)) <= 0:
            continue
        _spend_ap(c, daily_ap)
        wage = int(job.get("daily_wage", 0))
        fc = int(job.get("food_cost", 0))
        c.gold += wage
        c.food = max(0, c.food - fc)
        job["done"] = int(job.get("done", 0)) + 1
        job["remaining"] = int(job.get("remaining", 0)) - 1
        session.add(Transaction(round=round_no, from_name=c.name, to_name="Town",
                                amount=wage, kind="job_wage", status="success",
                                note=f"{job['name']} day {job['done']}/{job['duration']} wage"))
        finished = job["remaining"] <= 0
        bonus = 0
        if finished:
            bonus = _pay_job_bonus(session, c, job, round_no)
            c.job = {}
        else:
            c.job = job
            session.add(Message(round=round_no, from_name="System", to_name=c.name,
                                content=f"[System] {job['name']} working day {job['done']}/{job['duration']}: "
                                        f"daily wage +{wage} gold, food -{fc}. "
                                        f"{job['remaining']} day(s) remaining.",
                                is_private=True, is_system=True))
        report.append({"name": c.name, "job": job.get("name"), "day": job["done"],
                       "duration": job.get("duration"), "wage": wage, "food_cost": fc,
                       "finished": finished, "bonus": bonus})
    return report


# ---------------- 独立发起的决斗（回合末统一裁决）----------------
def settle_pure_duels(session: Session, challenges: List[Dict], round_no: int, rng,
                      frame_sink=None) -> List[Dict]:
    """处理 duel 工具发起的挑战：被挑战者是『被发起决斗的人』，先攻击。frame_sink 透传给 _duel_battle。"""
    chars = {c.name: c for c in session.query(Character).all()}
    records: List[Dict] = []
    seen = set()
    for ch in challenges:
        frm, to = ch.get("from"), ch.get("to")
        key = frozenset((frm, to))
        if key in seen:
            session.add(Message(round=round_no, from_name="System", to_name=frm,
                                content=f"[System] You already duelled {to} this round; the repeated "
                                        f"challenge was ignored.",
                                is_private=True, is_system=True))
            continue
        seen.add(key)
        ca, cb = chars.get(frm), chars.get(to)
        if not (ca and cb and ca.alive and cb.alive and ca.hp > 0 and cb.hp > 0):
            continue
        records.append(_duel_battle(session, {"name": frm}, {"name": to}, to, round_no,
                                    "a duel you initiated", "(standalone duel)", "duel", rng, frame_sink))
    return records


# ---------------- 抢购决斗：两两对战，共用回合制引擎 ----------------
def _resolve_duels(session: Session, group: List[Dict], round_no: int, item_name: str,
                   kind: str, shop_name: str, rng, frame_sink=None) -> (List[Dict], List[Dict]):
    """对同一商品的决斗组两两对战，返回 (按表现排序的胜者 intent 列表, 决斗记录列表)。

    每对随机指定谁是被发起决斗的人（先手），保持中性；胜者优先占名额。
    奇数人时最后一人轮空晋级。frame_sink 透传给 _duel_battle 供逐过程模式逐回合显示。
    """
    ranked: List[Dict] = []
    records: List[Dict] = []
    order = list(group)
    pairs = [(order[i], order[i + 1]) for i in range(0, len(order) - 1, 2)]
    for a, b in pairs:
        defender = rng.choice([a["name"], b["name"]])
        rec = _duel_battle(session, a, b, defender, round_no,
                           f"{shop_name} contested purchase of {item_name}", item_name, kind, rng, frame_sink)
        records.append(rec)
        if rec["winner"] == a["name"]:
            win = a
        elif rec["winner"] == b["name"]:
            win = b
        else:                       # 平局按加价高者
            win = a if a["bid"] >= b["bid"] else b
        # 决斗致死者不能占名额
        if rec["killed"] == win["name"]:
            win = None
        if win is not None:
            ranked.append({"intent": win, "score": 2 if rec["result"] == "Killed" else 1,
                           "via": "duel"})
    if len(order) % 2 == 1:
        lone = order[-1]
        ranked.append({"intent": lone, "score": -1, "via": "duel"})
        records.append(_blank_duel_record(round_no, item_name, kind, lone["name"],
                                          f"{lone['name']} advanced with a bye and gets a purchase slot first"))
    ranked.sort(key=lambda x: -x["score"])
    return [r["intent"] for r in ranked], records


# ---------------- 回合末统一裁决：限量 + 竞价 / 决斗 ----------------
def settle_market(session: Session, intents: List[Dict], round_no: int,
                  menu: List[Dict] | None = None, med_menu: List[Dict] | None = None,
                  weapon_menu: List[Dict] | None = None, rng=None,
                  frame_sink=None) -> Dict:
    """餐厅与医院共用：每日限量供应，多人争抢时可竞价或决斗。

    - 每道菜 / 每种药品每天(每回合)只供应 DAILY_STOCK / MED_DAILY_STOCK 份，库存每回合重置。
    - 需求 <= 库存：全部按标价成交（加价不收，等于退还），不会发生决斗。
    - 需求 > 库存：mode=duel 者两两决斗，胜者优先占名额；剩余名额由 mode=bid 者按加价降序递补。
      赢家按「标价 + 自己加价」付款；落标/决斗失利者不扣金币，仅损失本回合行动点。
    - 成交物品一律进入背包（不自动吃掉/使用）；背包已满或决斗阵亡则退款/失去名额。
    """
    rng = rng or random
    menu = menu or []
    med_menu = med_menu or []
    weapon_menu = weapon_menu or []
    catalogs = {
        "food": ([dict(m) for m in menu], DAILY_STOCK, "Restaurant", "restore",
                 {"name": "food", "icon": "🍴"}),
        "medicine": ([dict(m) for m in med_menu], MED_DAILY_STOCK, "Hospital", "heal",
                     {"name": "medicine", "icon": "💊"}),
        "weapon": (list(weapon_menu), WEAPON_DAILY_STOCK, "Armory", "damage",
                   {"name": "weapon", "icon": "🗡"}),
    }
    groups: Dict[tuple, List[Dict]] = {}
    for it in intents:
        groups.setdefault((it["kind"], it["item"]), []).append(it)

    chars = {c.name: c for c in session.query(Character).all()}
    all_duels: List[Dict] = []
    result_by_kind: Dict[str, List[Dict]] = {"food": [], "medicine": [], "weapon": []}

    for kind, (catalog, stock, shop_name, val_key, _) in catalogs.items():
        for dish in catalog:
            iname = dish["name"]
            # 今日库存：条目可单独设置 stock，缺省则回退该目录的全局默认
            try:
                item_stock = max(0, int(dish.get("stock", stock)))
            except (TypeError, ValueError):
                item_stock = stock
            bids = groups.get((kind, iname), [])
            demand = len(bids)
            competitive = demand > item_stock

            if not competitive:
                selected = [(b, "bid") for b in bids]
                duel_records = []
            else:
                duel_group = [b for b in bids if b["mode"] == "duel"]
                bid_group = [b for b in bids if b["mode"] != "duel"]
                duel_winners, duel_records = _resolve_duels(
                    session, duel_group, round_no, iname, kind, shop_name, rng,
                    frame_sink) if duel_group else ([], [])
                all_duels.extend(duel_records)
                selected = [(w, "duel") for w in duel_winners[:item_stock]]
                remain = item_stock - len(selected)
                for b in sorted(bid_group, key=lambda x: -x["bid"])[:remain]:
                    selected.append((b, "bid"))

            winners, yielded = [], []
            selected_names = {b["name"] for b, _ in selected}
            for b, via in selected:
                c = chars.get(b["name"])
                paid = b["price"] + b["bid"] if competitive else b["price"]
                # 决斗/其它致死者（HP<=0）不能成交，名额作废
                if not (c and c.alive and c.hp > 0 and c.gold >= paid):
                    yielded.append(b)
                    continue
                c.gold -= paid
                added = _backpack_add(c, {"name": iname, "icon": dish.get("icon", "🍴"),
                                          "restore": int(dish.get(val_key, 1)),
                                          "damage": int(dish.get("damage", 0)) if kind == "weapon" else 0,
                                          "kind": kind})
                if added <= 0:
                    c.gold += paid
                    session.add(Transaction(round=round_no, from_name=c.name, to_name=shop_name,
                                            amount=0, kind=f"buy_{kind}", status="failed",
                                            note=f"bought {iname} but backpack was full, refunded"))
                    session.add(Message(round=round_no, from_name="System", to_name=c.name,
                                        content=f"[System] Your backpack is full ({BACKPACK_SLOTS} slots / "
                                                f"{STACK_MAX} per slot), so {iname} could not be stored. "
                                                f"The purchase was cancelled and {paid} gold refunded.",
                                        is_private=True, is_system=True))
                    yielded.append(b)
                    continue
                extra = paid - b["price"]
                session.add(Transaction(round=round_no, from_name=c.name, to_name=shop_name,
                                        amount=paid, kind=f"buy_{kind}", status="success",
                                        note=f"bought {iname} (price {paid}, add-on {extra}, via {via}, into backpack)"))
                session.add(Message(round=round_no, from_name="System", to_name=c.name,
                                    content=f"[System] {'Won the duel' if via == 'duel' else 'Winning bid'}! "
                                            f"You bought {iname} for {paid} gold (add-on {extra}) and it is "
                                            f"now in your backpack.",
                                    is_private=True, is_system=True))
                winners.append((b, c, paid, via))

            for b in bids:
                if b["name"] in selected_names:
                    continue
                if b not in yielded:
                    yielded.append(b)
            for l in yielded:
                reason = "you lost the duel or the slots ran out" if competitive else "stock was exhausted"
                session.add(Message(round=round_no, from_name="System", to_name=l["name"],
                                    content=f"[System] {iname} sold out today ({item_stock} serving(s); {reason}). "
                                            f"You yielded: no gold was charged, only this round's action "
                                            f"points were spent.",
                                    is_private=True, is_system=True))
                session.add(Transaction(round=round_no, from_name=l["name"], to_name=shop_name,
                                        amount=0, kind=f"buy_{kind}", status="failed",
                                        note=f"lost the contest for {iname} (add-on {l['bid']}, method {l['mode']})"))

            if competitive:
                names = ", ".join(w[0]["name"] for w in winners) or "nobody"
                session.add(Event(round=round_no, type="Auction",
                                  title=f"{iname}: {demand} players contested {item_stock} serving(s), "
                                        f"{names} won",
                                  detail=f"{len([w for w in winners if w[3] == 'duel'])} via duel / "
                                         f"{len([w for w in winners if w[3] == 'bid'])} via bidding; "
                                         f"{len(yielded)} yielded",
                                  involved=[w[0]["name"] for w in winners] + [l["name"] for l in yielded]))

            result_by_kind[kind].append({
                "name": iname, "icon": dish.get("icon", "🍴"),
                "price": dish["price"], "restore": int(dish.get(val_key, 1)),
                "stock": item_stock, "demand": demand,
                "sold": len(winners), "left": max(0, item_stock - len(winners)),
                "top_bid": max((b["bid"] for b in bids), default=0),
                "winners": [{"name": w[0]["name"], "bid": w[0]["bid"],
                             "paid": w[2], "mode": w[3]} for w in winners],
                "yielded": [l["name"] for l in yielded],
                "duels": [r for r in duel_records if r["item"] == iname],
            })

    return {"round": round_no, "stock": DAILY_STOCK, "med_stock": MED_DAILY_STOCK,
            "weapon_stock": WEAPON_DAILY_STOCK,
            "dishes": result_by_kind["food"], "medicines": result_by_kind["medicine"],
            "weapons": result_by_kind["weapon"],
            "duels": all_duels}
