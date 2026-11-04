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
    DUEL_FLEE_CHANCE, DUEL_FLEE_DAMAGE_RANGE, DUEL_MAX_ROUNDS,
    FORAGE_GAIN, JOBS,
    MAX_FOOD, MAX_HP, MED_DAILY_STOCK, UNARMED_DAMAGE, WEAPON_DAILY_STOCK, WILD_VEG,
)
from ..db import Alliance, Character, Event, Message, Transaction, load_jobs, load_menu, load_medicine, load_weapons
from ..agents.tools import (
    T_ANNOUNCE, T_ATTACK, T_BUY_FOOD, T_BUY_MEDICINE, T_BUY_WEAPON, T_DUEL, T_EAT, T_FORAGE,
    T_PROPOSE, T_REMEMBER, T_RESPOND, T_SEND, T_SPEAK, T_START_JOB, T_TRANSFER,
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
            left -= take
    # 2) 仍剩余则开新格
    while left > 0 and len(bp) < BACKPACK_SLOTS:
        take = min(STACK_MAX, left)
        new_slot = {"name": item["name"], "icon": item.get("icon", "🍴"),
                    "restore": int(item.get("restore", 1)), "count": take, "kind": kind}
        if kind == "weapon" and "damage" in item:
            new_slot["damage"] = int(item["damage"])
        bp.append(new_slot)
        left -= take
    char.backpack = bp
    return qty - left


def _best_weapon(char: Character) -> dict | None:
    """取背包里伤害最高的武器（count>0），没有则返回 None。"""
    best = None
    for it in (char.backpack or []):
        if it.get("kind") == "weapon" and int(it.get("count", 0)) > 0:
            dmg = int(it.get("damage", 0) or 0)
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
    session.add(Message(round=round_no, from_name="系统", to_name=killer.name,
                        content=f"【系统】你击杀了 {victim.name}，掠夺其背包全部物品"
                                f"（获得 {moved} 件，{wasted} 件因你背包已满而遗失）。",
                        is_private=True, is_system=True))
    session.add(Event(round=round_no, type="决斗",
                      title=f"{killer.name} 掠夺了 {victim.name} 的背包",
                      detail=f"获得 {moved} 件物品，{wasted} 件溢出遗失",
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


def _pay_job_bonus(session: Session, actor: Character, job: dict, round_no: int) -> int:
    """发放工作完工财富，并回写系统消息。工作状态的清理由调用方负责。"""
    bonus = int(job.get("bonus", 0))
    actor.gold += bonus
    session.add(Transaction(round=round_no, from_name=actor.name, to_name="城镇",
                            amount=bonus, kind="job_bonus", status="success",
                            note=f"{job.get('name')} 完工奖金"))
    session.add(Message(round=round_no, from_name="系统", to_name=actor.name,
                        content=f"【系统】{job.get('name')} 已做满 {job.get('duration')} 个工作日，"
                                f"完工奖金 +{bonus} 金币（金币无上限）。工作结束，你可以再接新工作了。",
                        is_private=True, is_system=True))
    session.add(Event(round=round_no, type="工作",
                      title=f"{actor.name} 完成「{job.get('name')}」工期，获得完工奖 +{bonus} 金币",
                      detail=f"{job.get('duration')} 个工作日 · 完工奖 {bonus} · 金币无上限",
                      involved=[actor.name]))
    return bonus


# ---------------- 决斗打断工作 ----------------
def _interrupt_job(session: Session, char: Character, round_no: int, scene: str) -> bool:
    """角色被卷入决斗：工作立即中断、需重新开工，之后不再发日薪。"""
    job = dict(char.job or {})
    if not job or int(job.get("remaining", 0)) <= 0:
        return False
    char.job = {}
    session.add(Message(round=round_no, from_name="系统", to_name=char.name,
                        content=f"【系统】你的「{job.get('name')}」因{scene}被打断：工作立即中断，"
                                f"需重新开工；自下一回合起不再发放日薪（本回合已领日薪不追回）。",
                        is_private=True, is_system=True))
    session.add(Event(round=round_no, type="工作",
                      title=f"{char.name} 的「{job.get('name')}」因决斗中断",
                      detail=f"原进度 {job.get('done')}/{job.get('duration')} 工作日 · 工作中断，需重新开工",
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
            return {"type": "heal", "label": f"喝下{med['name']}回血 +{gain}", "dmg": 0}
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
            return {"type": "eat", "label": f"进食{food['name']}补能 +{gain}", "dmg": 0}
    # 3) 否则用武器攻击（无武器则徒手）
    weapon = _best_weapon(actor)
    dmg = int(weapon["damage"]) if weapon else UNARMED_DAMAGE
    wlabel = weapon["name"] if weapon else "徒手"
    return {"type": "attack", "label": f"用「{wlabel}」攻击（{dmg}伤害）", "dmg": dmg}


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
        _interrupt_job(session, c, round_no, "决斗")
        c.current_action = "⚔ 决斗中"

    log: List[str] = [f"先手：{first['name']}（被发起决斗的人）"]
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
                result = "逃跑"
                log.append(f"第{dr}回合 {fled} 选择逃跑（-{fd} 生命），{winner} 胜出")
                session.add(Message(round=round_no, from_name="系统", to_name=fled,
                                    content=f"【系统】{scene}：第 {dr} 个决斗回合你选择逃跑，"
                                            f"受轻伤 -{fd} 生命，判负（失去名额）。",
                                    is_private=True, is_system=True))
                session.add(Message(round=round_no, from_name="系统", to_name=winner,
                                    content=f"【系统】{scene}：{fled} 在第 {dr} 个决斗回合逃跑，你胜出。",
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
                line = (f"第{dr}回合 {att['name']} {op['label']} → {vic['name']} "
                        f"-{op['dmg']} 生命（余 {left}）")
                if cv_.hp <= 0:
                    cv_.hp = 0
                    killed, winner, loser = vic["name"], att["name"], vic["name"]
                    result = "死亡"
                    line += f"；{killed} 生命归零"
            else:
                line = f"第{dr}回合 {att['name']} {op['label']}"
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
        result = "力竭"
        log.append(f"打满 {DUEL_MAX_ROUNDS} 个决斗回合仍无人死亡或逃跑，按剩余生命判胜负"
                   f"（{first['name']} {hp1} / {second['name']} {hp2}）")

    if killed:
        session.add(Message(round=round_no, from_name="系统", to_name=killed,
                            content=f"【系统】{scene}：你在决斗中被 {winner} 击中，生命归零、已被淘汰。",
                            is_private=True, is_system=True))
        session.add(Message(round=round_no, from_name="系统", to_name=winner,
                            content=f"【系统】{scene}：你击杀了 {killed}，赢得决斗。",
                            is_private=True, is_system=True))
        killer = chars.get(winner)
        victim = chars.get(killed)
        if victim:
            # 决斗击杀：记录死因并立即淘汰；背包由击杀者掠夺（清空）
            victim.hp = 0
            victim.alive = False
            victim.status = "dead"
            victim.job = {}
            victim.death_cause = f"在决斗中被 {winner} 击杀（背包被掠夺）"
        if killer and victim:
            _backpack_loot(session, victim, killer, round_no)

    detail = (f"{scene} · {a['name']}(发起) vs {b['name']}(被发起/先手) · "
              f"{rounds} 个决斗回合 · 结果：{result} · 胜者：{winner or '平局'}")
    if killed:
        detail += f" · {killed} 阵亡"
    if fled:
        detail += f" · {fled} 逃跑"
    session.add(Event(round=round_no, type="决斗",
                      title=f"{a['name']} ⚔ {b['name']}：{result}，{winner or '平局'} 胜"
                            f"（{killed + '阵亡' if killed else (fled + '逃跑' if fled else '力竭')}）",
                      detail=detail, involved=[a["name"], b["name"]]))

    return {"round": round_no, "item": item_name, "kind": kind, "scene": scene,
            "a": a["name"], "b": b["name"], "defender": first["name"],
            "winner": winner, "loser": loser, "result": result,
            "fled": fled, "killed": killed, "rounds": rounds, "log": log,
            "detail": f"{result} · {rounds} 个决斗回合 · 胜者 {winner or '平局'}"
                      + (f" · {killed} 阵亡" if killed else "")
                      + (f" · {fled} 逃跑" if fled else "")}


def _blank_duel_record(round_no, item_name, kind, name, detail) -> Dict:
    """轮空等未实际交手的决斗记录（字段与 _duel_battle 对齐，便于前端统一渲染）。"""
    return {"round": round_no, "item": item_name, "kind": kind, "scene": "抢购轮空",
            "a": name, "b": "", "defender": name, "winner": name, "loser": "",
            "result": "轮空", "fled": "", "killed": "", "rounds": 0,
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
        feedback.append(f"【系统】购买意向无效：{shop_name}没有 '{item_name}'。")
        return
    if actor.gold < item["price"] + bid:
        feedback.append(
            f"【系统】购买意向无效：金币不足（{item['name']} 标价 {item['price']} "
            f"+ 加价 {bid} = {item['price'] + bid}，你仅有 {actor.gold}）。")
        return
    # 选择决斗方式的额外消耗也走「当前规则」，用户改了值这里立刻跟着变
    extra = rules.duel_ap_cost()
    if mode == "duel":
        if _ap_enough(actor, extra):
            _spend_ap(actor, extra)
        else:
            mode = "bid"
            feedback.append(f"【系统】行动点不足：决斗方式需额外 {extra} 行动点，本次已自动改为竞价方式。")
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
    how = "竞价" if mode == "bid" else "决斗"
    feedback.append(
        f"【系统】你登记了 {item_name} ×{qty} 的购买意向（出价 {item['price'] + bid}，"
        f"加价 {bid}，争夺方式：{how}），等待回合末统一裁决。")


# ---------------- 单角色动作执行 ----------------
def execute_actions(session: Session, actor: Character, actions: List[Dict],
                    round_no: int) -> Dict:
    """执行单个角色本回合的动作，返回结构化结果（含待裁决的购买意向与决斗挑战）。"""
    feedback: List[str] = []
    events: List[Dict] = []
    forage_n = 0
    buy_intents: List[Dict] = []
    duel_challenges: List[Dict] = []
    KNOWN = (T_SPEAK, T_SEND, T_ANNOUNCE, T_TRANSFER, T_PROPOSE, T_RESPOND,
             T_ATTACK, T_FORAGE, T_START_JOB, T_BUY_FOOD, T_BUY_MEDICINE,
             T_BUY_WEAPON, T_EAT, T_USE_MEDICINE, T_DUEL, T_REMEMBER)

    for action in actions:
        name = action.get("name")
        args = action.get("args") or {}
        if name not in KNOWN:
            feedback.append(f"【系统】未知动作被忽略：{name}")
            continue
        # ---- 行动点校验：不足则取消本次行动 ----
        cost = rules.ap_cost(name)
        if not _ap_enough(actor, cost):
            feedback.append(
                f"【系统】行动点不足：{name} 需 {cost} 点，你仅剩 {actor.action_points} 点，本次行动被取消。")
            continue
        _spend_ap(actor, cost)

        # ---- 自然语言消息（不改变状态，仅记录）----
        if name == T_SPEAK:
            content = str(args.get("content", "") or "").strip()
            if not content:
                feedback.append("【系统】speak 内容为空，已忽略。")
                continue
            kind, to_name = _resolve_speak_target(session, actor, args.get("to"))
            if kind == "invalid":
                feedback.append(
                    f"【系统】发言失败：找不到角色 {to_name}。"
                    "to 只能是 'all'（全体）、'self'（自言自语）或某个在场角色的名字（悄悄话）。")
                continue
            session.add(Message(round=round_no, from_name=actor.name, to_name=to_name,
                                content=content, is_private=(kind != "public")))
            if kind == "whisper":
                feedback.append(f"【系统】你已对 {to_name} 说了一句悄悄话（只有你与 {to_name} 能看到）。")
            elif kind == "self":
                feedback.append("【系统】你已自言自语一句（只有你自己能看到）。")
            else:
                feedback.append("【系统】你已向全体公开发言。")

        elif name == T_SEND:
            to = args.get("to", "")
            content = str(args.get("content", ""))
            tgt = _find(session, to)
            if not tgt:
                feedback.append(f"【系统】私聊失败：找不到角色 {to}")
                continue
            session.add(Message(round=round_no, from_name=actor.name, to_name=to,
                                content=content, is_private=True))
            feedback.append(f"【系统】已向 {to} 发送私聊。")

        elif name == T_ANNOUNCE:
            content = str(args.get("content", ""))
            session.add(Message(round=round_no, from_name=actor.name, to_name="all",
                                content=content, is_private=False))

        # ---- 转账（需校验金币）----
        elif name == T_TRANSFER:
            to = args.get("to", "")
            try:
                amount = int(args.get("amount", 0))
            except (TypeError, ValueError):
                feedback.append("【系统】转账失败：金额无效。")
                continue
            tgt = _find(session, to)
            if not tgt:
                feedback.append(f"【系统】转账失败：找不到角色 {to}。")
            elif not tgt.alive:
                feedback.append(f"【系统】转账失败：{to} 已淘汰。")
            elif amount <= 0:
                feedback.append("【系统】转账失败：金额必须为正数。")
            elif actor.gold < amount:
                feedback.append(f"【系统】转账失败：金币不足（持有 {actor.gold}，需 {amount}）。")
            else:
                actor.gold -= amount
                tgt.gold += amount
                session.add(Transaction(round=round_no, from_name=actor.name,
                                        to_name=tgt.name, amount=amount,
                                        kind="transfer", status="success"))
                _adjust_trust(actor, tgt.name, +2)
                _adjust_trust(tgt, actor.name, +3)
                feedback.append(f"【系统】已向 {to} 转账 {amount} 金币（成功）。")

        # ---- 提议结盟 ----
        elif name == T_PROPOSE:
            to = args.get("to", "")
            terms = str(args.get("terms", ""))
            tgt = _find(session, to)
            if not tgt or not tgt.alive:
                feedback.append(f"【系统】结盟提议失败：找不到角色 {to}。")
            else:
                al = Alliance(round=round_no, a_name=actor.name, b_name=tgt.name,
                              terms=terms, status="proposed")
                session.add(al)
                session.flush()
                session.add(Message(round=round_no, from_name=actor.name, to_name=tgt.name,
                                    content=f"【结盟提议 #{al.id}】{actor.name} 提议结盟，条款：{terms}",
                                    is_private=True))
                feedback.append(f"【系统】已向 {to} 发起结盟提议 #{al.id}。")

        # ---- 回应结盟 ----
        elif name == T_RESPOND:
            try:
                aid = int(args.get("alliance_id", 0))
            except (TypeError, ValueError):
                feedback.append("【系统】回应失败：提议编号无效。")
                continue
            accept = bool(args.get("accept", False))
            al = session.get(Alliance, aid)
            if not al or al.status != "proposed":
                feedback.append("【系统】回应失败：提议不存在或已失效。")
            elif actor.name not in (al.a_name, al.b_name):
                feedback.append("【系统】回应失败：这不是发给你的提议。")
            else:
                other = al.b_name if al.a_name == actor.name else al.a_name
                if accept:
                    al.status = "active"
                    al.ended_at = None
                    _adjust_trust(actor, other, +5)
                    _adjust_trust(_find(session, other), actor.name, +5)
                    events.append({"type": "结盟", "title": f"{actor.name} 与 {other} 结盟",
                                   "detail": al.terms, "involved": [actor.name, other]})
                    feedback.append(f"【系统】你已接受与 {other} 的结盟。")
                else:
                    al.status = "broken"
                    events.append({"type": "背叛", "title": f"{actor.name} 拒绝 {other} 的结盟",
                                   "detail": "", "involved": [actor.name, other]})
                    feedback.append(f"【系统】你拒绝了 {other} 的结盟。")

        # ---- 攻击（即时，不进入回合制）----
        elif name == T_ATTACK:
            to = args.get("to", "")
            tgt = _find(session, to)
            if not tgt or not tgt.alive:
                feedback.append(f"【系统】攻击失败：找不到角色 {to}。")
            elif tgt.name == actor.name:
                feedback.append("【系统】攻击失败：不能攻击自己。")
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
                        feedback.append(f"【系统】背包里没有武器 '{wname}'，按徒手结算。")
                if weapon is None:
                    weapon = _best_weapon(actor)
                dmg = int(weapon["damage"]) if weapon else UNARMED_DAMAGE
                wlabel = weapon["name"] if weapon else "徒手"
                # 体力代价：徒手几乎不耗，用武器略耗饱食度
                cost_food = 0 if not weapon else max(1, dmg // 6)
                if actor.food >= cost_food:
                    actor.food -= cost_food
                else:
                    actor.hp -= (cost_food - actor.food)
                    actor.food = 0
                tgt.hp -= dmg
                session.add(Transaction(round=round_no, from_name=actor.name,
                                        to_name=tgt.name, amount=dmg,
                                        kind="attack", status="success",
                                        note=f"造成 {dmg} 点伤害（{wlabel}）"))
                _adjust_trust(actor, tgt.name, -5)
                _adjust_trust(tgt, actor.name, -8)
                events.append({"type": "战争", "title": f"{actor.name} 攻击 {tgt.name}",
                               "detail": f"用「{wlabel}」造成 {dmg} 点伤害",
                               "involved": [actor.name, tgt.name]})
                feedback.append(f"【系统】你用「{wlabel}」攻击了 {to}，造成 {dmg} 点伤害。")
                # 即时攻击致死：记录死因、清空背包并把物品转给击杀者
                if tgt.hp <= 0:
                    tgt.hp = 0
                    tgt.alive = False
                    tgt.status = "dead"
                    tgt.job = {}
                    tgt.death_cause = f"被 {actor.name} 攻击致死（背包被掠夺）"
                    _backpack_loot(session, tgt, actor, round_no)
                    events.append({"type": "淘汰",
                                   "title": f"{actor.name} 击杀了 {tgt.name}",
                                   "detail": f"用「{wlabel}」造成 {dmg} 点伤害，{tgt.name} 生命归零",
                                   "involved": [actor.name, tgt.name]})
                    feedback.append(f"【系统】你击杀了 {tgt.name}，其背包物品已被你掠夺。")

        # ---- 采集 ----
        elif name == T_FORAGE:
            if forage_n >= 1:
                feedback.append("【系统】采集失败：每回合只能采集一次。")
            else:
                forage_n += 1
                feedback.append("【系统】你本回合去森林采集野菜（结算时存入背包）。")

        # ---- 城镇工作：开始并锁定，立即结算第 1 个工作日 ----
        elif name == T_START_JOB:
            job_name = str(args.get("job", "")).strip()
            job = next((j for j in load_jobs(session) if j["name"] == job_name), None)
            cur = actor.job or {}
            if not job:
                feedback.append(f"【系统】开工失败：城镇没有 '{job_name}' 这份工作。")
            elif cur.get("remaining", 0) > 0:
                feedback.append(
                    f"【系统】开工失败：你正在做「{cur.get('name')}」"
                    f"（还剩 {cur.get('remaining')} 个工作日），必须做满工期才能换工作。")
            else:
                wage = int(job["daily_wage"])
                fc = int(job["food_cost"])
                actor.gold += wage
                actor.food = max(0, actor.food - fc)
                session.add(Transaction(round=round_no, from_name=actor.name, to_name="城镇",
                                        amount=wage, kind="job_wage", status="success",
                                        note=f"{job['name']} 第1/{job['duration']}天日薪"))
                remaining = int(job["duration"]) - 1
                state = {"name": job["name"], "icon": job["icon"],
                         "duration": int(job["duration"]), "daily_wage": wage,
                         "bonus": int(job["bonus"]), "food_cost": fc,
                         "done": 1, "remaining": remaining}
                if remaining <= 0:
                    bonus = _pay_job_bonus(session, actor, state, round_no)
                    actor.job = {}
                    feedback.append(
                        f"【系统】你接下「{job['name']}」并做完了唯一的工作日：日薪 +{wage}、"
                        f"完工奖金 +{bonus} 金币，饱食度 -{fc}。")
                else:
                    actor.job = state
                    feedback.append(
                        f"【系统】你开始在城镇做「{job['name']}」：第 1/{job['duration']} 个工作日，"
                        f"日薪 +{wage} 金币、饱食度 -{fc}、消耗 2 行动点。"
                        f"工作已锁定，还需 {remaining} 个工作日，期间不能换工作或退出。")

        # ---- 餐厅购买意向 ----
        elif name == T_BUY_FOOD:
            _register_intent(session, actor, args, "food", load_menu(session), "restore",
                             feedback, buy_intents, "餐厅菜单")

        # ---- 医院购买意向 ----
        elif name == T_BUY_MEDICINE:
            _register_intent(session, actor, args, "medicine", load_medicine(session), "heal",
                             feedback, buy_intents, "医院菜单")

        # ---- 武器库购买意向 ----
        elif name == T_BUY_WEAPON:
            _register_intent(session, actor, args, "weapon", load_weapons(session), "damage",
                             feedback, buy_intents, "武器库")

        # ---- 独立决斗：向指定角色发起（回合末统一裁决）----
        elif name == T_DUEL:
            to = str(args.get("to", "")).strip()
            tgt = _find(session, to)
            if not tgt or not tgt.alive:
                feedback.append(f"【系统】决斗发起失败：找不到角色 {to} 或对方已淘汰。")
            elif tgt.name == actor.name:
                feedback.append("【系统】决斗发起失败：不能向自己发起决斗。")
            else:
                duel_challenges.append({"from": actor.name, "to": tgt.name})
                feedback.append(f"【系统】你向 {to} 发起了决斗，回合末统一裁决（对方先攻击）。")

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
                feedback.append(f"【系统】进食失败：背包里没有食物 '{item_name}'（药品需用 use_medicine）。")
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
                note = f"食用{item_name}×{consumed}"
                if waste > 0:
                    note += f"（饱食度已满，浪费 {waste}）"
                session.add(Transaction(round=round_no, from_name=actor.name, to_name=actor.name,
                                       amount=gain, kind="eat", status="success", note=note))
                feedback.append(f"【系统】你食用了 {item_name}×{consumed}，饱食度+{gain}。")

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
                feedback.append(f"【系统】用药失败：背包里没有药品 '{item_name}'（食物需用 eat）。")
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
                note = f"使用{item_name}×{consumed}"
                if waste > 0:
                    note += f"（生命已满，浪费 {waste}）"
                session.add(Transaction(round=round_no, from_name=actor.name, to_name=actor.name,
                                       amount=gain, kind="heal", status="success", note=note))
                feedback.append(f"【系统】你使用了 {item_name}×{consumed}，生命+{gain}（上限 {MAX_HP}）。")

        # ---- 记忆 ----
        elif name == T_REMEMBER:
            text = str(args.get("content", ""))
            _add_note(actor, round_no, text)
            feedback.append("【系统】已写入私人记忆。")

    return {"feedback": feedback, "events": events,
            "forage_n": forage_n, "buy_intents": buy_intents,
            "duel_challenges": duel_challenges}


def settle_gather(session: Session, actor: Character, round_no: int,
                  forage_n: int, rng) -> None:
    """回合结算：把采集所得野菜存入背包（受格子与堆叠上限约束）。"""
    if forage_n > 0:
        gain = rng.randint(*FORAGE_GAIN)
        added = _backpack_add(actor, {"name": WILD_VEG["name"], "icon": WILD_VEG["icon"],
                                     "restore": WILD_VEG["restore"], "kind": "food"}, qty=gain)
        note = f"采集野菜×{gain}（存入背包）"
        if added < gain:
            note += f"（背包已满，浪费 {gain - added} 株）"
        session.add(Transaction(round=round_no, from_name=actor.name, to_name=actor.name,
                                amount=added, kind="forage", status="success", note=note))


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
        session.add(Transaction(round=round_no, from_name=c.name, to_name="城镇",
                                amount=wage, kind="job_wage", status="success",
                                note=f"{job['name']} 第{job['done']}/{job['duration']}天日薪"))
        finished = job["remaining"] <= 0
        bonus = 0
        if finished:
            bonus = _pay_job_bonus(session, c, job, round_no)
            c.job = {}
        else:
            c.job = job
            session.add(Message(round=round_no, from_name="系统", to_name=c.name,
                                content=f"【系统】{job['name']} 第 {job['done']}/{job['duration']} 个工作日："
                                        f"日薪 +{wage} 金币，饱食度 -{fc}，"
                                        f"自动消耗 {daily_ap} 行动点。还剩 {job['remaining']} 天。",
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
            session.add(Message(round=round_no, from_name="系统", to_name=frm,
                                content=f"【系统】本回合你已与 {to} 决斗过，重复挑战被忽略。",
                                is_private=True, is_system=True))
            continue
        seen.add(key)
        ca, cb = chars.get(frm), chars.get(to)
        if not (ca and cb and ca.alive and cb.alive and ca.hp > 0 and cb.hp > 0):
            continue
        records.append(_duel_battle(session, {"name": frm}, {"name": to}, to, round_no,
                                    "主动发起的决斗", "（独立决斗）", "duel", rng, frame_sink))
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
                           f"{shop_name}抢购「{item_name}」", item_name, kind, rng, frame_sink)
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
            ranked.append({"intent": win, "score": 2 if rec["result"] == "死亡" else 1,
                           "via": "duel"})
    if len(order) % 2 == 1:
        lone = order[-1]
        ranked.append({"intent": lone, "score": -1, "via": "duel"})
        records.append(_blank_duel_record(round_no, item_name, kind, lone["name"],
                                          f"{lone['name']} 轮空晋级，优先获得购买名额"))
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
        "food": ([dict(m) for m in menu], DAILY_STOCK, "餐厅", "restore",
                 {"name": "食物", "icon": "🍴"}),
        "medicine": ([dict(m) for m in med_menu], MED_DAILY_STOCK, "医院", "heal",
                     {"name": "药品", "icon": "💊"}),
        "weapon": (list(weapon_menu), WEAPON_DAILY_STOCK, "武器库", "damage",
                   {"name": "武器", "icon": "🗡"}),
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
                                            note=f"购得{iname}但背包已满，已退款"))
                    session.add(Message(round=round_no, from_name="系统", to_name=c.name,
                                        content=f"【系统】你的背包已满（{BACKPACK_SLOTS} 格 / 单格 {STACK_MAX} 份），"
                                                f"{iname} 无法存入，购买取消并已退还 {paid} 金币。",
                                        is_private=True, is_system=True))
                    yielded.append(b)
                    continue
                extra = paid - b["price"]
                session.add(Transaction(round=round_no, from_name=c.name, to_name=shop_name,
                                        amount=paid, kind=f"buy_{kind}", status="success",
                                        note=f"购得{iname}（成交价{paid}，加价{extra}，方式{via}，存入背包）"))
                session.add(Message(round=round_no, from_name="系统", to_name=c.name,
                                    content=f"【系统】{'决斗胜出' if via == 'duel' else '竞价成功'}！"
                                            f"你以 {paid} 金币购得 {iname}（加价 {extra}），已存入背包。",
                                    is_private=True, is_system=True))
                winners.append((b, c, paid, via))

            for b in bids:
                if b["name"] in selected_names:
                    continue
                if b not in yielded:
                    yielded.append(b)
            for l in yielded:
                reason = "决斗失利/名额已满" if competitive else "库存已满"
                session.add(Message(round=round_no, from_name="系统", to_name=l["name"],
                                    content=f"【系统】{iname} 今日 {item_stock} 份已售罄（{reason}），"
                                            f"你已退让：未扣金币，仅耗费本回合行动点。",
                                    is_private=True, is_system=True))
                session.add(Transaction(round=round_no, from_name=l["name"], to_name=shop_name,
                                        amount=0, kind=f"buy_{kind}", status="failed",
                                        note=f"争购{iname}落标退让（加价{l['bid']}，方式{l['mode']}）"))

            if competitive:
                names = "、".join(w[0]["name"] for w in winners) or "无人"
                session.add(Event(round=round_no, type="竞价",
                                  title=f"{iname} {demand} 人抢购 {item_stock} 份，{names} 得标",
                                  detail=f"决斗 {len([w for w in winners if w[3]=='duel'])} 人 / "
                                         f"竞价 {len([w for w in winners if w[3]=='bid'])} 人；"
                                         f"落标 {len(yielded)} 人退让",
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
