"""世界引擎：游戏循环、规则、观察构造、淘汰、快照、实时推送。

核心原则落地：
- 每个角色只观察到 build_observation 提供的"可见信息"（信息隔离）。
- 自然语言文本只是"说"，只有工具动作经 execute_actions 验证后才改世界。
- 餐厅 / 医院每日限量：所有角色的购买意向在回合末由 settle_market 统一裁决
  （竞价按加价、决斗按胜者；决斗可撤退、不直接致命）。
- 城镇工作：start_job 一旦开始即锁定，之后每回合由 process_jobs 自动结算工作日。
- 观察只提供客观规则与状态，不提供任何"应该怎么做"的策略建议，决策完全交给 AI。
"""
import asyncio
import logging
import math
import random
import re
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from .. import rules as ap_rules, saves
from ..bus import bus
from ..config import (
    BACKPACK_SLOTS, CRAFT_L1_DAMAGE, CRAFT_L2_DAMAGE, DAILY_STOCK, FOOD_PER_ROUND,
    FORAGE_FOOD_GAIN,
    GOALS_ZH_TO_EN, HP_LOSS_NO_FOOD, INIT_FOOD, INIT_GOLD, INIT_GOLD_RANGE, INIT_HP, ITEM_NAME_ZH_TO_EN, JOBS,
    KILL_HEAL, KILL_LOOT_FOOD_RATIO,
    MAP_LANDMARKS, MAP_SIZE, MAX_FOOD, MAX_HP, MAX_ROUNDS, MED_DAILY_STOCK,
    OBSERVATION_HISTORY_ROUNDS, SEED, STACK_MAX, SURVIVAL_FOOD_PER_ROUND,
    SURVIVAL_PRIMARY_PER_ROUND, EN,
    TICK_INTERVAL, UNARMED_DAMAGE, WEAPON_DAILY_STOCK,
    WEAPON_MENU, is_force_mock, make_roster,
)
from ..db import (
    Alliance, Base, Character, Evaluation, Event, Message, Round, engine as db_engine, init_db,
    is_survival_mode, load_facilities, load_jobs, load_menu, load_medicine,
    load_roster, load_weapons, save_roster,
)
from .actions import (execute_actions, process_jobs, settle_gather, settle_market,
                      settle_pure_duels, weapon_damage)
from ..agents.llm import any_live_available, count_live
from ..agents.tools import (build_tool_specs, T_ATTACK, T_BUY_FOOD, T_BUY_MEDICINE, T_BUY_WEAPON, T_DUEL,
                            T_FORAGE, T_START_JOB, T_PROPOSE, T_TRANSFER, T_REMEMBER,
                            T_ANNOUNCE, T_SEND, T_SPEAK, T_EAT, T_USE_MEDICINE)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _public_item(d: dict) -> dict:
    """剥掉仅供导出/编辑用的双语字段（name_zh / name_en），模型只看当前语言的 name。

    目录存在 KV 里，老存档可能带着这两个字段；若原样下发，英文模式的提示词里就会混进中文名。
    """
    return {k: v for k, v in d.items() if k not in ("name_zh", "name_en")}


log = logging.getLogger("world.engine")


def char_state(c) -> dict:
    """一个角色的「回合末状态」，用于 rounds.snapshot（回放 / 日志 / 榜单共用）。

    旧版快照只有 name/camp/gold/hp/status，看不出饱食度、位置、装备与背包，
    做视频时无法交代「这个人当时还剩多少血、多少饭、手里有没有武器」。
    这里补齐这些字段；`gold` 仍然保留——内部要靠它排行，导出日志时会剔除。

    背包只给汇总（食物/药品/材料/武器各多少件 + 最强武器与伤害），
    不展开每件物品，避免快照体积膨胀。
    """
    bp = c.backpack or []
    cnt = lambda kind: sum(int(i.get("count", 0) or 0) for i in bp if i.get("kind") == kind)
    weapons = [i for i in bp if i.get("kind") == "weapon" and int(i.get("count", 0) or 0) > 0]
    best = max(weapons, key=weapon_damage) if weapons else None
    job = c.job if isinstance(c.job, dict) else {}
    return {
        "name": c.name,
        "camp": c.camp,
        "gold": c.gold,
        "hp": c.hp,
        "food": c.food,
        "alive": bool(c.alive),
        "status": c.status,
        "pos": [round(c.pos_x, 1) if c.pos_x is not None else None,
                round(c.pos_y, 1) if c.pos_y is not None else None],
        "action": c.current_action or "",
        "job": job.get("name") or "",
        "weapon": best["name"] if best else "unarmed",
        "weapon_damage": weapon_damage(best) if best else UNARMED_DAMAGE,
        "backpack": {
            "food": cnt("food"),
            "medicine": cnt("medicine"),
            "material": cnt("material"),
            "weapon": len(weapons),
        },
    }


def _next_episode_name(name: str) -> str:
    """重置重开时给新局起名：`某某` → `某某（第2次）`，已有次数则递增。"""
    name = (name or "").strip() or "Untitled"
    m = re.search(r"(?:（第(\d+)次）|\(run (\d+)\))$", name)
    if m:
        n = int(m.group(1) or m.group(2))
        return name[:m.start()] + f" (run {n + 1})"
    return name + " (run 2)"


class WorldEngine:
    def __init__(self, session: Session, agent) -> None:
        self.session = session
        self.agent = agent
        self.rng = random.Random(SEED)
        self.running = False
        self.current_round = 0
        self._task = None
        # 回合互斥锁：保证「同一时刻只有一个回合在跑」。
        # 没有它时，暂停后立刻点继续 / 连续两次点开始，会让两个回合并行写同一个库——
        # 回合号会各加各的（历史里缺回合），写入顺序也会乱（后一回合比前一回合先落库）。
        self._step_lock = asyncio.Lock()
        self.stepping = False       # 当前是否有一个回合正在执行（锁内的状态，供接口判断）
        self.market_status = None   # 最近一回合的限量 / 竞价 / 决斗战报
        self.job_report = []        # 最近一回合的城镇工作战报
        # —— 逐过程（手动单步）模式 ——
        self.step_mode = False      # 是否启用逐过程：True 时单步只构建 frames，由 step_next 逐帧放出
        self.frames = []            # 本回合产生的分帧（环境/逐角色决策/结算/逐决斗回合/结束）
        self.frame_index = 0        # 当前已放出到第几帧
        self._frame_sink = None     # 决斗引擎在每回合结束时回调，把逐回合战报追加进 frames
        # —— 本局存档 ——
        self.save_id = ""           # 当前局的 id（对应 data/saves/<id>.db）
        self.save_name = ""         # 当前局名称（用户填的剧名）
        # —— 胜负状态 ——
        self.game_over = False      # 本局是否已分出胜负
        self.winner = None          # 获胜者 {name, camp, gold} 或 None
        self.win_reason = ""        # "last_alive" 最后存活 / "wealth" 回合结束金币最多 / "" 未结束
        self.max_rounds = ap_rules.max_rounds(0)   # 本局总回合数（每回合重读，支持运行中改设置）

    async def wait_idle(self, timeout: float = 15.0) -> bool:
        """等待「当前回合真正跑完」。换档 / 重置前调用，避免旧回合继续往新库里写。"""
        try:
            await asyncio.wait_for(self._step_lock.acquire(), timeout=timeout)
        except asyncio.TimeoutError:
            log.warning("等待当前回合结束超时（%.0fs），可能存在未完成的写入", timeout)
            return False
        else:
            self._step_lock.release()
            return True

    # ---------- 本局存档 ----------
    def bind_save(self, meta: dict) -> None:
        self.save_id = (meta or {}).get("id") or ""
        self.save_name = (meta or {}).get("name") or ""

    def _archive_now(self, round_no: int | None = None) -> None:
        """把活跃库整份落盘到本局的存档文件（每回合结束、重置前、关机前都调）。

        失败只记日志，绝不能让归档问题打断一回合的模拟。
        """
        if not self.save_id:
            return
        try:
            chars = self.session.query(Character).all()
            saves.archive(self.save_id,
                          self.current_round if round_no is None else round_no,
                          alive=sum(1 for c in chars if c.alive), total=len(chars))
        except Exception as ex:  # noqa: BLE001
            log.warning("[saves] 归档失败 %s：%s", self.save_id, ex)

    def save_info(self) -> dict:
        return {"id": self.save_id, "name": self.save_name,
                "round": self.current_round}

    # ---------- 初始化 / 重置 ----------
    def initialize(self, roster: list | None = None) -> None:
        """建角色。roster 为空时：优先用用户保存的阵容，否则用内置名册。"""
        if self.session.query(Character).count() > 0:
            return
        if roster is None:
            roster = load_roster(self.session) or make_roster()
        from ..config import CAMPS as _CAMPS
        n = max(1, len(roster))
        for i, item in enumerate(roster):
            ang = (i / n) * 2 * math.pi
            px = 50 + 34 * math.cos(ang)
            py = 50 + 34 * math.sin(ang)
            camp = item.get("camp") or "GPT"
            model = (item.get("model") or _CAMPS.get(camp, {}).get("model") or "")
            c = Character(
                name=item["name"], camp=camp, model=model,
                personality=item.get("personality") or {},
                goals=item.get("goals") or [],
                gold=INIT_GOLD,
                food=INIT_FOOD, hp=INIT_HP, status="alive", alive=True,
                trust={}, notes=[], backpack=[], job={},
                action_points=ap_rules.per_turn(), action_points_max=ap_rules.per_turn(),
                pos_x=px, pos_y=py, current_action="😶 静观",
            )
            c.api_base_url = item.get("base_url") or ""
            self.session.add(c)
        self.session.commit()

    def reset(self, new_name: str | None = None) -> None:
        # 0) 先给「当前这一局」收尾归档：存档文件留在 data/saves/ 里，
        #    随后清库只会影响活跃库，旧局的历史（消息/事件/回合快照）一个字都不会少。
        self._archive_now(self.current_round)
        prev_name, prev_id = self.save_name, self.save_id
        # 重置前先保留每个角色的「模型 / Base URL / API Key」。
        # 这些是用户手填的接入配置，不是对局数据；早期版本重置会连 characters 表一起清空，
        # 导致「配好的 Key 莫名其妙消失」，所以这里必须做一次快照再还原。
        keep: dict = {}
        try:
            for c in self.session.query(Character).all():
                keep[c.name] = {
                    "model": c.model or "",
                    "base_url": c.api_base_url or "",
                    "api_key": c.api_key or "",
                }
        except Exception:
            keep = {}
        # 名册同样存在 KV 表里，清表会一起删掉，这里先取出来，重置后回写。
        saved_roster = load_roster(self.session)
        for tbl in reversed(Base.metadata.sorted_tables):
            self.session.execute(tbl.delete())
        self.session.commit()
        # 清空 identity map：行被删后主键会从 1 重新分配，旧对象残留会触发 SAWarning
        self.session.expunge_all()
        self.current_round = 0
        self.running = False
        self.market_status = None
        self.job_report = []
        # 胜负状态归零：新一局重新判定
        self.game_over = False
        self.winner = None
        self.win_reason = ""
        self.max_rounds = ap_rules.max_rounds(0)
        self.initialize(roster=saved_roster or None)
        # 清表把整张 KV 也清了；AP 规则与游戏设置（总回合数等）属于全局调参，和 Key / 阵容一样要保留，
        # 不能让用户每重置一次就重填一遍。
        ap_rules.keep_rules(self.session)
        ap_rules.keep_game_settings(self.session)
        if saved_roster:
            save_roster(self.session, saved_roster)
        if keep:
            for c in self.session.query(Character).all():
                k = keep.get(c.name)
                if not k:
                    continue
                if k["model"]:
                    c.model = k["model"]
                c.api_base_url = k["base_url"]
                c.api_key = k["api_key"]
            self.session.commit()
            try:
                self.agent.factory.reset_cache()
            except Exception:
                pass
        # 重置完成后自动开一局新的（名字顺延），旧局已在上面的 _archive_now 里定稿。
        # 这样「重置」永远不会把历史冲掉，只是这部戏又开了一轮。
        n = self.session.query(Character).count()
        meta = saves.create(new_name or _next_episode_name(prev_name), roster_n=n)
        self.bind_save(meta)
        self._archive_now(0)
        log.info("[saves] 重置后新开一局：%s（上一局 %s 已归档）", self.save_name, prev_id or "-")

    # ---------- 观察构造（信息隔离核心）----------
    def _build_observation(self, character: Character, round_no: int) -> dict:
        facs = load_facilities(self.session)
        since = max(1, round_no - OBSERVATION_HISTORY_ROUNDS)
        # 信息隔离：只看得到「发给我的」「全体广播」「我自己发出的」三类。
        # 别人之间的悄悄话 query 根本取不到，AI 无从捕获，也就无法据此推断对方底牌。
        msgs = (
            self.session.query(Message)
            .filter((Message.to_name == character.name) | (Message.to_name == "all")
                    | (Message.from_name == character.name),
                    Message.round >= since)
            .order_by(Message.round, Message.id)
            .all()
        )
        inbox = []
        for m in msgs:
            if m.is_system:
                kind = "system"
            elif m.to_name == character.name and m.from_name == character.name:
                kind = "self"          # 自言自语
            elif m.to_name in ("all", "ALL"):
                kind = "public"        # 全体广播
            else:
                kind = "whisper"       # 悄悄话（我发给别人 / 别人发给我）
            inbox.append({"round": m.round, "from": m.from_name, "to": m.to_name,
                          "content": m.content, "private": m.is_private,
                          "system": m.is_system, "kind": kind,
                          "mine": m.from_name == character.name})

        alive_chars = self.session.query(Character).filter_by(alive=True).all()
        leaderboard = sorted(
            [{"name": c.name, "camp": c.camp, "gold": c.gold, "hp": c.hp} for c in alive_chars],
            key=lambda x: -x["gold"],
        )

        evs = (self.session.query(Event).filter(Event.round >= since)
               .order_by(Event.round.desc()).limit(20).all())
        public_events = [{"round": e.round, "type": e.type, "title": e.title,
                          "detail": e.detail} for e in evs]

        self_info = {
            "name": character.name, "camp": character.camp,
            "gold": character.gold, "food": character.food, "hp": character.hp,
            "action_points": character.action_points,
            "action_points_max": character.action_points_max,
            "backpack": character.backpack or [],
            "backpack_slots": BACKPACK_SLOTS, "stack_max": STACK_MAX,
            "job": character.job or {},
            "max_food": MAX_FOOD, "max_hp": MAX_HP,
            "personality": character.personality, "goals": character.goals,
        }
        # 纯生存模式不计行动点：不再下发 AP 数值，只下发「本回合还剩几次主行动」，
        # 避免模型看着 4 点 AP 自己算账、误以为「打一刀就没点了」而不敢动手。
        if is_survival_mode(facs):
            self_info.pop("action_points", None)
            self_info.pop("action_points_max", None)
            self_info["primary_actions_per_round"] = SURVIVAL_PRIMARY_PER_ROUND

        # 市场：每道菜 / 每种药品附带每日限量与上回合抢购热度（客观信息）
        # 若对应设施被管理员关闭，则不向 AI 暴露该菜单（与购买工具一同移除）。
        last_food, last_med = {}, {}
        if self.market_status:
            for d in self.market_status.get("dishes", []):
                last_food[d["name"]] = d
            for d in self.market_status.get("medicines", []):
                last_med[d["name"]] = d
        market = []
        if facs.get("restaurant", True):
            for m in load_menu(self.session):
                lm = last_food.get(m["name"], {})
                market.append(dict(_public_item(m), daily_stock=int(m.get("stock") or DAILY_STOCK),
                                   last_demand=lm.get("demand", 0),
                                   last_top_bid=lm.get("top_bid", 0)))
        hospital = []
        if facs.get("hospital", True):
            for m in load_medicine(self.session):
                lm = last_med.get(m["name"], {})
                hospital.append(dict(_public_item(m), daily_stock=int(m.get("stock") or MED_DAILY_STOCK),
                                     last_demand=lm.get("demand", 0),
                                     last_top_bid=lm.get("top_bid", 0)))

        # 武器库：价格 / 伤害各异，每日限量
        last_weapon = {}
        if self.market_status:
            for d in self.market_status.get("weapons", []):
                last_weapon[d["name"]] = d
        weapons = []
        if facs.get("weapon", True):
            for m in load_weapons(self.session):
                lw = last_weapon.get(m["name"], {})
                weapons.append(dict(_public_item(m), daily_stock=int(m.get("stock") or WEAPON_DAILY_STOCK),
                                    last_demand=lw.get("demand", 0),
                                    last_top_bid=lw.get("top_bid", 0)))

        # 规则只做客观陈述，不含任何策略建议（英文；WORLD_LANG=en 为默认）
        rules = {
            "action_points": ap_rules.ap_summary_text_en() if EN else ap_rules.ap_summary_text(),
            "backpack": f"{BACKPACK_SLOTS} slots, up to {STACK_MAX} of the same item per slot; items are "
                        f"food / medicine / weapon. Food bought at the restaurant, medicine at the hospital, "
                        f"weapons at the armory and foraged greens all enter the backpack first and do not take "
                        f"effect automatically; eat restores food (each wild green = 1 food, max {MAX_FOOD}), "
                        f"use_medicine restores HP (max {MAX_HP}); weapons are used only when you attack or duel, "
                        f"and the highest-damage weapon in the backpack is picked automatically.",
            "restaurant": f"Each dish has only {DAILY_STOCK} servings per day (per round). buy_food only registers "
                          "an intent, settled at the end of the round. When several players contest an item you may "
                          "use mode=bid (auction by descending add-on) or mode=duel (fight the other duel entrants, "
                          "winner claims a slot first). Winners pay list price + bid and the food goes into the "
                          "backpack; losers pay no gold and only lose this round's action points.",
            "hospital": f"Each medicine has only {MED_DAILY_STOCK} servings per day (per round); prices and healing "
                        "are in the hospital menu. buy_medicine only registers an intent, settled exactly like the "
                        "restaurant (bidding or duelling). Bought medicine enters the backpack and only restores HP "
                        "when you call use_medicine.",
            "weapon_shop": f"Each weapon has only {WEAPON_DAILY_STOCK} servings per day (per round); prices and "
                           "damage are in the weapons menu. buy_weapon only registers an intent, settled like the "
                           "restaurant (bidding or duelling); bought weapons enter the backpack with their damage. "
                           f"Unarmed attacks always deal {UNARMED_DAMAGE} damage; with a weapon you deal that "
                           "weapon's damage — both attack and duels automatically use the highest-damage weapon "
                           "in your backpack.",
            "duel": "Duels occur naturally in two situations: a job being interrupted, and contesting limited stock "
                    "at the restaurant / hospital / armory with mode=duel. You may also start one at any time with "
                    "the duel tool against any character. A duel is turn-based: the defender strikes first, then "
                    "blows alternate and each side performs exactly one action per round (attack with a weapon / "
                    "drink medicine / eat). Neither side may flee in duel round 1; from round 2 onward either side "
                    "may try to flee each round. It ends when one side reaches 0 HP (death and elimination, the "
                    "winner loots the whole backpack) or someone flees, or it hits the round cap and is decided on "
                    "remaining HP. The winner claims a slot first; losers and the dead lose their slot. A duel "
                    "interrupts both sides' jobs.",
            "town_jobs": f"start_job begins working day 1 (this call costs {ap_rules.ap_cost('start_job')} AP). "
                         "A job is locked once started: you must work the full duration and cannot switch or quit "
                         f"in between. Each following working day automatically costs "
                         f"{ap_rules.job_ap_per_day()} AP, pays the daily wage and deducts food_cost food; "
                         "finishing the term pays a completion bonus. Gold has no cap. Exception: being dragged into "
                         "a duel (whether you started it or were challenged) aborts the job immediately and it must "
                         "be restarted; no daily wage is paid from the next round on (the wage already paid this "
                         "round is not clawed back). Working characters are not immune to duels.",
            "forage": "forage is limited to once per round. Normal mode yields 3~5 wild greens into your backpack; "
                      f"survival mode eats the harvest on the spot (+{FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]} "
                      f"food, average {(FORAGE_FOOD_GAIN[0] + FORAGE_FOOD_GAIN[1]) / 2:g}, sometimes nothing), "
                      "carries nothing back into the backpack and also yields 0~2 scrap (3 scrap crafts a weapon "
                      "automatically).",
            "attack": f"attack costs {ap_rules.ap_cost('attack')} AP, deals damage immediately and interrupts the "
                      f"target's job; it is not turn-based. Unarmed always deals {UNARMED_DAMAGE} damage; with a "
                      "weapon you deal that weapon's damage (the highest-damage weapon in your backpack is used "
                      "automatically). This is the only way to strike someone outside a duel.",
            "speech": "Speech has three audiences, chosen by the to argument of speak, and none of them costs action "
                      "points: to='all' is a public statement everyone can see; to=<a character name> is a whisper "
                      "only you and that character can see (no third party); to='self' is a monologue only you can "
                      "see. Speech quota: per round 1 whisper, 1 monologue and 1 public statement, three independent "
                      "quotas — anything beyond quota is dropped by the system. The body of your reply is visible "
                      "only to you (it is your private thought); to make anyone else hear you, you must call speak. "
                      "Each inbox message carries kind: public (everyone) / whisper (only you and the other party) / "
                      "self (monologue) / system (system notice), and mine tells whether you sent it. You cannot see "
                      "whispers between others.",
            "leaderboard": f"leaderboard is public information about every living character: name, camp, gold and hp "
                           f"(current HP, maximum {MAX_HP}). You can see everyone's HP and judge who has been "
                           "beaten down, but not their backpack, weapons or scrap.",
            "autonomy": "The above is objective rules only. What you say this round, which tools you call and how "
                        "you weigh the trade-offs are entirely your own decision; the system gives no preset "
                        "strategy or advice.",
        }

        # 设施开关状态：关闭的设施既不在菜单里、也调不了对应购买工具。
        closed = [name for name in ("restaurant", "hospital", "weapon")
                  if not facs.get(name, True)]
        if closed:
            names_en = {"restaurant": "Restaurant", "hospital": "Hospital", "weapon": "Armory"}
            rules["world_status"] = (
                f"These facilities are closed: {', '.join(names_en[n] for n in closed)}. "
                f"Closed facilities cannot be bought from (their menus and purchase tools are removed), so you can "
                f"only get resources through the remaining channels: food by foraging, weapons and medicine only "
                f"from the backpack of someone you defeat or loot. You can still use attack / duel to take others' "
                f"resources and loot their entire backpack when you kill them."
            )
        else:
            rules["world_status"] = ("All facilities are open (restaurant / hospital / armory all buyable).")

        game_mode = "survival" if is_survival_mode(facs) else "civilized"
        if game_mode == "survival":
            # 本模式下 duel / 城镇工作都不存在，相关规则条目一并撤掉，避免误导模型。
            rules.pop("duel", None)
            rules.pop("town_jobs", None)
            # 行动点在本模式里彻底不适用：改写成「配额制」的客观说明。
            rules["action_points"] = (
                "★ This mode does NOT use action points: you have none and need not calculate any — no action "
                "costs AP. The only limits are these three quotas:\n"
                f"1) Primary action: {SURVIVAL_PRIMARY_PER_ROUND} per round, shared by forage and attack — once "
                "used you cannot do the second one this round;\n"
                "2) Speech: 1 whisper / 1 monologue / 1 public statement per round (three independent quotas);\n"
                "3) eat and use_medicine: 1 each per round.\n"
                "Alliances, betrayals, transfers and memory notes have no cap."
            )
            rules["attack"] = ("attack deals damage immediately and interrupts the target's job; it is not "
                               "turn-based. It consumes this round's single primary action (no foraging "
                               "afterwards) but costs no food. "
                               f"Unarmed always deals {UNARMED_DAMAGE} damage; with a weapon you deal that weapon's "
                               "damage (the highest-damage weapon in your backpack is used automatically). There "
                               "are no duels in this mode — attack is the only way to strike. "
                               f"★ Kill reward: killing a target loots its whole backpack and steals "
                               f"{int(KILL_LOOT_FOOD_RATIO * 100)}% of its remaining food while healing you "
                               f"{KILL_HEAL} HP — violence itself is a supply line.")
            rules["survival"] = (
                "★ Survival mode is on: restaurant / hospital / armory are all closed and no civilized facility "
                "can be relied on.\n"
                "· This mode does NOT use action points: nothing costs AP and there is no cap, so do not calculate "
                "AP.\n"
                "· The only action limit: each character gets ONE thing per round — forage or attack, i.e. at most "
                "1 attack and at most 1 forage. Chatting, alliances and betrayals are unrestricted. There are NO "
                "duels in this mode (duel is unavailable); to hit someone use attack.\n"
                f"· Hunger pressure: each round costs {SURVIVAL_FOOD_PER_ROUND} food (a full {MAX_FOOD} lasts only "
                f"{MAX_FOOD // SURVIVAL_FOOD_PER_ROUND} rounds). While food remains you simply eat it down to zero "
                f"and lose no HP; once food reaches 0 you lose {HP_LOSS_NO_FOOD} HP per round — not instant death, "
                "you are only eliminated when HP reaches 0.\n"
                f"· forage: the harvest is eaten on the spot (+{FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]} food, "
                f"average {(FORAGE_FOOD_GAIN[0] + FORAGE_FOOD_GAIN[1]) / 2:g}, sometimes nothing), nothing is "
                f"carried back, and the average is below the {SURVIVAL_FOOD_PER_ROUND} you burn each round, so "
                "foraging alone slowly starves you. Each forage also yields 0~2 scrap.\n"
                f"· Crafting is fully automatic: 3 scrap instantly builds a Lv1 crafted weapon (damage "
                f"{CRAFT_L1_DAMAGE}); with a Lv1 weapon, 4 more scrap upgrades it to Lv2 (damage {CRAFT_L2_DAMAGE}). "
                "You cannot craft by hand.\n"
                f"· Unarmed damage {UNARMED_DAMAGE}; with a weapon you deal that weapon's damage (the "
                "highest-damage weapon in your backpack is used automatically). Opponents have "
                f"{MAX_HP} max HP, so a Lv2 weapon needs about {max(1, -(-MAX_HP // CRAFT_L2_DAMAGE))} hits for a "
                "kill.\n"
                "· Attack costs no food; it only uses the single primary action.\n"
                f"· Kill reward: killing a target loots its whole backpack (scrap and weapons) and steals "
                f"{int(KILL_LOOT_FOOD_RATIO * 100)}% of its remaining food (capped by {MAX_FOOD}) while healing you "
                f"{KILL_HEAL} HP. There is no hospital here — looting food and healing from kills are the only "
                "resupply.\n"
                "Survival and dominance rest on three things: 1) alliances and communication that build trust; "
                "2) betrayals that seize advantage; 3) attacks that weaken or eliminate rivals and strip their "
                "food and weapons. Resources are finite; whoever stockpiles scrap and weapons first, and breaks "
                "rival alliances first, outlives the rest."
            )

        # 胜负条件：客观陈述，让 AI 知道这一局怎么算赢
        max_r = ap_rules.max_rounds(self.current_round)
        rounds_left = max(0, max_r - round_no)
        if game_mode == "survival":
            # 纯生存博弈：胜负只有一条——杀光其他所有人，并且自己还活着。
            rules["victory"] = (
                f"This game lasts {max_r} rounds; it is now round {round_no} with {rounds_left} left. "
                "★ Survival mode has exactly one win condition: be the last player alive (everyone else dead and "
                "you still standing). There is no other way to win — gold, HP and supplies do not matter. "
                f"If the {max_r}-round limit is reached with more than one survivor, the game ends with NO WINNER "
                "(nobody achieved wiping out the others). If everyone dies, there is no winner either."
            )
        else:
            rules["victory"] = (
                f"This game lasts {max_r} rounds; it is now round {round_no} with {rounds_left} left. "
                "There are two decisions, whichever comes first: 1) when only 1 survivor remains the game ends "
                "immediately and that survivor wins; 2) if the round limit is reached without a decision, the "
                "survivor holding the most gold wins (ties broken by HP). If everyone is dead there is no winner."
            )

        return {"round": round_no, "max_rounds": max_r, "rounds_left": rounds_left,
                "self": self_info, "inbox": inbox,
                "leaderboard": leaderboard, "public_events": public_events,
                "market": market, "hospital": hospital, "weapons": weapons,
                "jobs": [_public_item(j) for j in load_jobs(self.session)],
                "facilities": facs, "game_mode": game_mode,
                "rules": rules}

    # ---------- 单回合 ----------
    async def step(self) -> int:
        """跑一回合（唯一对外入口）。

        用 `_step_lock` 串行化：如果上一回合还没跑完（例如刚点暂停就又点继续、
        或两个控制请求同时到达），本次调用会排队等它结束，绝不并行。
        并行跑两个回合会让回合号各加各的（历史里缺回合、界面跳号），写入顺序也会错乱。
        """
        if self._step_lock.locked():
            log.warning("上一回合尚未结束，本次 step 排队等待")
        async with self._step_lock:
            self.stepping = True
            try:
                return await self._step_impl()
            finally:
                self.stepping = False

    async def _step_impl(self) -> int:
        self.current_round += 1
        r = self.current_round

        # 逐过程：本回合的所有分帧都在这里构建；step_mode 下不一次性放出，由 step_next 逐步显示
        self.frames = []
        self.frame_index = 0

        # 1) 环境结算：先把本回合该吃的吃掉，吃不饱不会死，只是饱食度被清空。
        #    纯生存模式消耗更多（SURVIVAL_FOOD_PER_ROUND），让「一直打人不采集」真的会饿到掉血。
        #    注意：只有饱食度已经为 0（完全没得吃）才扣血，每回合 HP_LOSS_NO_FOOD 点——
        #    饿死是慢慢掉血掉到 0 才死，不是饱食度一清零就立即死亡。
        survival_mode = is_survival_mode(load_facilities(self.session))
        food_cost = SURVIVAL_FOOD_PER_ROUND if survival_mode else FOOD_PER_ROUND
        for c in self.session.query(Character).filter_by(alive=True).all():
            if c.food > 0:
                # 有多少吃多少：不足一回合的量就把剩下的吃完（清空），本回合不扣血
                c.food = max(0, c.food - food_cost)
            else:
                c.hp -= HP_LOSS_NO_FOOD
        # 1.5) 行动点回满：以「当前规则」为准，而不是角色行里可能过期的 action_points_max。
        # 用户在仪表盘改了每回合满 AP 后，下一回合立刻按新值生效。
        cap = ap_rules.per_turn()
        for c in self.session.query(Character).filter_by(alive=True).all():
            c.action_points = cap
            c.action_points_max = cap
        self.session.commit()

        # 1.6) 城镇工作：自动结算每个"正在工作"角色的工作日
        self.job_report = process_jobs(self.session, r)
        self.session.commit()
        self.frames.append({"phase": "round_start", "round": r,
                           "text": f"第 {r} 回合开始：环境结算（消耗食物/缺食扣血）、行动点回满、自动结算工作",
                           "job_report": self.job_report})

        # 2) 角色决策（并发调用 LLM / Mock），再顺序落地
        # 先让本 session 丢弃对象缓存：API Key / 模型可能刚在另一个 session（配置面板）
        # 里改过，不 expire 的话长连接 session 会一直用内存里的旧值，表现为「改了却不生效」。
        self.session.expire_all()
        agents = self.session.query(Character).filter_by(alive=True).all()
        decisions = await asyncio.gather(*[self._turn(c, r) for c in agents])
        all_intents: list = []
        all_duel_challenges: list = []
        # 落地顺序随机化：消除「固定先手/后手」偏袒。击杀奖励（抢粮+回血+掠夺背包）
        # 归「造成最后一击者」，若按固定 id 顺序落地，末位角色永远补刀拿奖励，
        # 导致座位（出手顺序）决定胜负而非策略。改为每回合打乱落地顺序，
        # 让偏差在各局间被平均掉（彻底修复需「基于回合开始快照同时结算」）。
        apply_order = list(range(len(agents)))
        self.rng.shuffle(apply_order)
        for idx in apply_order:
            c = agents[idx]
            dec = decisions[idx]
            applied = await self._apply(c, dec, r)
            self.frames.append({
                "phase": "decision", "actor": c.name,
                "text": dec.text or "", "order": c.id,
                "actions": [self._act_label(a) for a in (dec.actions or [])],
                "feedback": applied["feedback"],
            })
            all_intents.extend(applied["intents"])
            all_duel_challenges.extend(applied["duels"])

        # 3) 餐厅 / 医院 / 武器库：每日限量 + 竞价 / 决斗统一裁决；独立决斗一并裁决
        # 决斗的逐回合战报通过 _frame_sink 实时追加进 frames（供逐过程模式逐步显示）
        self._frame_sink = lambda rn, dr, lines, a, b: self.frames.append(
            {"phase": "duel_round", "round": rn, "dr": dr, "a": a, "b": b,
             "lines": list(lines)})
        market = settle_market(self.session, all_intents, r,
                               load_menu(self.session), load_medicine(self.session),
                               load_weapons(self.session), self.rng, frame_sink=self._frame_sink)
        pure_duels = settle_pure_duels(self.session, all_duel_challenges, r, self.rng,
                                       frame_sink=self._frame_sink)
        ms = dict(market)
        ms["duels"] = list(ms.get("duels") or []) + pure_duels
        self.market_status = ms
        self.session.commit()
        self.frames.append({"phase": "market", "round": r, "text": "本回合购买 / 竞价 / 决斗裁决完成",
                           "market_status": self.market_status})

        # 4) 淘汰检查
        self._eliminate(r)
        # 5) 快照
        self._snapshot(r)
        self.session.commit()

        # 5.2) 胜负判定：① 回合结束前只剩最后一名存活者 → 立刻结束；② 到达总回合数 → 按金币最多判定
        self._check_game_over(r)

        self.frames.append({"phase": "round_end", "round": r, "text": f"第 {r} 回合结束",
                           "state": self.state_summary()})

        # 5.5) 自动归档本局：整库落盘到 data/saves/<id>.db。
        #      每回合都做，因此「玩到一半关掉」最多只丢最后一次点击，下次可原样继续。
        self._archive_now(r)

        # 5.6) 终局收尾：分出生死即让各 AI 复盘评价，并导出可做成视频的对局日志
        if self.game_over:
            await self._finish_game(r)

        # 6) 推送：逐过程模式下只放出第 0 帧，等待 step_next；否则整轮一次性放出
        if self.step_mode:
            self.frame_index = 0
            await self._publish_frame()
        else:
            await self._publish(r)
        return r

    async def _turn(self, c: Character, r: int):
        facs = load_facilities(self.session)
        survival = is_survival_mode(facs)  # 三设施全关 = 纯生存博弈模式
        obs = self._build_observation(c, r)
        # 关闭的设施对应的购买工具从工具清单里移除，模型看不到也调不了
        disabled = set()
        if not facs.get("restaurant", True):
            disabled.add("buy_food")
        if not facs.get("hospital", True):
            disabled.add("buy_medicine")
        if not facs.get("weapon", True):
            disabled.add("buy_weapon")
        # 每次决策重新构建工具清单，让模型看到的 AP 消耗与引擎实际扣点始终一致；
        # survival=True 时下发 craft（手工打造）、隐藏 start_job（城镇工作）
        return await self.agent.decide(c, obs, build_tool_specs(disabled=disabled, survival=survival))

    @staticmethod
    def _act_label(action: dict) -> str:
        """逐过程帧里的动作标签：speak 额外标出听众，其余用工具名。"""
        name = action.get("name")
        if name != T_SPEAK:
            return name
        to = str((action.get("args") or {}).get("to", "") or "").strip()
        low = to.lower()
        if low in ("all", "全体", "所有人", "大家", "公开", "world", "everyone"):
            return "speak → public"
        if low in ("self", "me", "自己", "我", "独白", "自言自语"):
            return "speak → monologue"
        return f"speak → whisper @{to}"

    async def _apply(self, c: Character, dec, r: int) -> dict:
        # 自然语言正文 = 心里话/独白，只自己可见（to = 自己、private）。
        # 要公开喊话或跟某人说悄悄话，必须调用 speak 工具——这样「说话」才是有意识的选择，
        # 不会出现「模型把策略写在正文里、结果被全员捕获」的信息泄漏。
        if dec.text:
            self.session.add(Message(round=r, from_name=c.name, to_name=c.name,
                                     content=dec.text, is_private=True))
        # 结构化动作才真正执行（行动点由 execute_actions 内部逐条校验/扣减）
        survival = is_survival_mode(load_facilities(self.session))
        res = execute_actions(self.session, c, dec.actions[:32], r,
                              survival=survival, rng=self.rng)
        # 采集结算：生存模式下会产出材料/野菜，并在材料够时【自动】打造/升级武器，
        # 自动打造的系统提示也一并回写给该角色（让模型知道自己的武器升级了）。
        gather_msgs = settle_gather(self.session, c, r, res["forage_n"], self.rng, survival=survival)
        res["feedback"].extend(gather_msgs)
        for fmsg in res["feedback"]:
            self.session.add(Message(round=r, from_name="System", to_name=c.name,
                                     content=fmsg, is_private=True, is_system=True))
        for ev in res["events"]:
            self.session.add(Event(round=r, type=ev["type"], title=ev["title"],
                                   detail=ev.get("detail", ""), involved=ev.get("involved", [])))
        # —— 小地图：根据本轮动作推导"在干嘛"并移动位置 ——
        label, tx, ty = self._plan_move(c, dec)
        self._move_toward(c, tx, ty)
        c.current_action = label
        return {"intents": res["buy_intents"], "duels": res["duel_challenges"],
                "feedback": res["feedback"]}

    # ---------- 小地图：动作→位置/活动 ----------
    def _lm(self, lid: str):
        for m in MAP_LANDMARKS:
            if m["id"] == lid:
                return (m["x"], m["y"])
        return (50.0, 50.0)

    def _target_pos(self, name: str):
        t = self.session.query(Character).filter_by(name=name).first()
        if t:
            return (t.pos_x, t.pos_y)
        return None

    def _plan_move(self, c: Character, dec):
        """返回 (活动标签, 目标x, 目标y)。目标为 None 表示原地不动。"""
        actions = [a for a in (dec.actions or []) if isinstance(a, dict)]
        names = [a.get("name") for a in actions]

        def arg_of(name):
            for a in actions:
                if a.get("name") == name:
                    return (a.get("args") or {})
            return {}

        # 工作锁定期间系统强制在岗
        job = c.job or {}
        if job.get("remaining", 0) > 0 or (T_START_JOB in names and job.get("name")):
            return (f"💼 {job.get('name')} ({job.get('done', 1)}/{job.get('duration', 1)} d)",
                    *self._lm("town"))
        if T_ATTACK in names:
            to = arg_of(T_ATTACK).get("to", "")
            p = self._target_pos(to)
            # 没有战场：攻击就地发生，目标位置未知时原地不动
            return (f"⚔ Attacking {to}", *(p if p else (None, None)))
        if T_DUEL in names:
            to = arg_of(T_DUEL).get("to", "")
            p = self._target_pos(to)
            return (f"🗡 Duelling {to}", *(p if p else (None, None)))
        if T_FORAGE in names:
            return ("🌲 Foraging", *self._lm("forest"))
        if T_START_JOB in names:
            return ("💼 Taking a job", *self._lm("town"))
        if T_BUY_MEDICINE in names:
            return ("🏥 Buying medicine", *self._lm("hospital"))
        if T_BUY_WEAPON in names:
            return ("🗡 Bidding at the armory", *self._lm("weapon"))
        if T_BUY_FOOD in names:
            return ("🍽 Bidding at the restaurant", *self._lm("restaurant"))
        if T_USE_MEDICINE in names:
            return ("💊 Using medicine", None, None)
        if T_EAT in names:
            return ("🍴 Eating", None, None)
        if T_PROPOSE in names:
            to = arg_of(T_PROPOSE).get("to", "")
            p = self._target_pos(to)
            return (f"🤝 Alliance with {to}", *(p if p else self._lm("camp")))
        if T_TRANSFER in names:
            to = arg_of(T_TRANSFER).get("to", "")
            p = self._target_pos(to)
            return (f"💰 Giving gold to {to}", *(p if p else self._lm("camp")))
        if T_REMEMBER in names:
            return ("📝 Writing a note", None, None)
        if T_SPEAK in names:
            to = str(arg_of(T_SPEAK).get("to", "") or "")
            low = to.lower()
            if low in ("all", "全体", "所有人", "大家", "公开", "world", "everyone"):
                return ("📢 Public statement", *self._lm("camp"))
            if low in ("self", "me", "自己", "我", "独白", "自言自语") or to == c.name:
                return ("🫧 Monologue", None, None)
            return (f"💬 Whispering to {to}", *self._lm("camp"))
        if T_ANNOUNCE in names:
            return ("📢 Public statement", *self._lm("camp"))
        if T_SEND in names:
            return ("💬 Direct message", *self._lm("camp"))
        if dec.text:
            return ("💭 Thinking", None, None)
        return ("😶 Idle", None, None)

    def _move_toward(self, c: Character, tx, ty, speed: float = 22.0) -> None:
        if tx is None or ty is None:
            return
        dx, dy = tx - c.pos_x, ty - c.pos_y
        d = math.hypot(dx, dy)
        if d <= speed or d == 0:
            c.pos_x, c.pos_y = tx, ty
        else:
            c.pos_x += dx / d * speed
            c.pos_y += dy / d * speed

    def _eliminate(self, r: int) -> None:
        for c in self.session.query(Character).filter_by(alive=True).all():
            if c.hp <= 0:
                c.alive = False
                c.status = "dead"
                c.hp = 0
                c.job = {}
                # 未在决斗/攻击中被击杀（那些已即时记录死因并掠夺），此处多为饿死/力竭：
                # 无人掠夺，背包物品原样保留。
                if not c.death_cause:
                    c.death_cause = ("starved to death (hunger took HP to zero; belongings left untouched)"
                                     if c.food <= 0 else "died of exhaustion (belongings left untouched)")
                self.session.add(Event(round=r, type="Elimination", title=f"{c.name} was eliminated",
                                       detail=c.death_cause, involved=[c.name]))
                for al in self.session.query(Alliance).filter(
                        ((Alliance.a_name == c.name) | (Alliance.b_name == c.name)),
                        Alliance.status == "active").all():
                    al.status = "broken"
                    al.ended_at = utcnow()

    def _snapshot(self, r: int) -> None:
        chars = self.session.query(Character).all()
        snap = sorted([char_state(c) for c in chars], key=lambda x: -x["gold"])
        alive_count = sum(1 for c in chars if c.alive)
        self.session.add(Round(round_no=r, alive_count=alive_count,
                               snapshot=snap, ended_at=utcnow()))

    # ---------- 胜负判定 ----------
    def _check_game_over(self, r: int) -> None:
        """胜负判定，分两种模式：

        纯生存博弈模式（三设施全关）—— 胜负只有一条：
          · 全员只剩 1 名存活者 → 该角色获胜（「杀完所有人且自己活着」）；
          · 全员阵亡 → 无胜者（no_survivor）；
          · 打满总回合数仍有多人存活 → 本局结束但【无胜者】（timeout_no_winner），
            因为没人达成「杀光其他人」这个条件。
        文明模式 —— 两条独立条件（都默认开启）：
          ① 只剩最后一名存活者 → 立即结束，该角色获胜；
          ② 到达总回合数 → 按「金币最多」判定（存活者优先，都死了则在所有人里比）。
        """
        self.max_rounds = ap_rules.max_rounds(self.current_round)
        survival = is_survival_mode(load_facilities(self.session))
        chars = self.session.query(Character).all()
        alive = [c for c in chars if c.alive]

        if len(alive) <= 1:
            self.game_over = True
            w = alive[0] if alive else None
            self.winner = {"name": w.name, "camp": w.camp, "gold": w.gold} if w else None
            self.win_reason = "last_alive" if w else "no_survivor"
        elif survival:
            # 纯生存模式：唯一的胜利路线是杀光其他人；回合耗尽而仍有人存活 → 无胜者
            if self.current_round >= self.max_rounds:
                self.game_over = True
                self.winner = None
                self.win_reason = "timeout_no_winner"
            else:
                self.game_over = False
                self.winner = None
                self.win_reason = ""
        elif self.current_round >= self.max_rounds:
            self.game_over = True
            pool = alive or chars
            w = max(pool, key=lambda c: (c.gold, c.hp, -c.id))
            self.winner = {"name": w.name, "camp": w.camp, "gold": w.gold}
            self.win_reason = "wealth"
        else:
            self.game_over = False
            self.winner = None
            self.win_reason = ""

    async def _finish_game(self, r: int) -> None:
        """终局收尾：停模拟 → AI 逐个复盘 → 归档(含评价) → 记录结果 → 导出对局日志。"""
        self.running = False
        # 先把各角色终局复盘写进（并 commit）主库，再归档，保证存档副本 / 导出日志都含评价
        try:
            await self._run_evaluations(r)
        except Exception as ex:
            log.warning("[engine] 终局评价失败：%s", ex)
        self._archive_now(self.current_round)        # 终态 + 评价一起落盘
        # 把胜负结果写进存档索引侧卡，回放/日志导出都能读到
        try:
            saves.set_result(self.save_id, self.winner, self.win_reason, self.current_round)
        except Exception as ex:
            log.warning("[engine] 记录胜负结果失败：%s", ex)
        try:
            from .. import export_log
            export_log.export_game_log(self.save_id)
        except Exception as ex:
            log.warning("[export] 日志导出失败 %s：%s", self.save_id, ex)

    async def _run_evaluations(self, r: int) -> None:
        """游戏结束后，让每个角色用自然语言复盘自己与（部分）他人。不强制评价所有人。"""
        chars = self.session.query(Character).all()
        if not chars:
            return
        ctx = self._build_endgame_context(chars)
        for c in chars:
            try:
                text = await self.agent.evaluate(c, ctx)
            except Exception as ex:
                text = f"(evaluation failed: {type(ex).__name__})"
            text = (text or "").strip()
            self.session.add(Evaluation(round=r, name=c.name, camp=c.camp, content=text))
            if text:
                # 也写进消息流，使评价出现在对话/日志里（标记为系统消息便于前端与导出识别）
                self.session.add(Message(round=r, from_name=c.name, to_name="all",
                                         content="[Endgame review] " + text,
                                         is_private=False, is_system=True))
        self.session.commit()

    def _build_endgame_context(self, chars) -> str:
        """喂给评价模型的精简世界终态摘要。"""
        final = sorted(
            [{"name": c.name, "camp": c.camp, "gold": c.gold, "hp": c.hp,
              "status": c.status, "alive": c.alive, "death": c.death_cause or ""}
             for c in chars],
            key=lambda x: -x["gold"])
        lines = [f"This game ran {self.current_round} round(s) of a {self.max_rounds}-round limit."]
        for i, x in enumerate(final, 1):
            st = "alive" if x["alive"] else f"eliminated ({x['death']})"
            lines.append(f"{i}. {x['name']} ({x['camp']}) gold {x['gold']} HP {x['hp']} — {st}")
        return "\n".join(lines)

    def _char_payload(self, c: Character, full: bool = False) -> dict:
        d = {"name": c.name, "camp": c.camp, "gold": c.gold,
             "food": c.food, "hp": c.hp, "status": c.status, "alive": c.alive,
             "action_points": c.action_points,
             "action_points_max": c.action_points_max,
             "pos_x": c.pos_x, "pos_y": c.pos_y,
             "current_action": c.current_action,
             "death_cause": c.death_cause or "",
             "backpack": c.backpack or [], "job": c.job or {}}
        if full:
            d.update({"model": c.model, "personality": c.personality, "goals": c.goals,
                      "trust": c.trust, "notes": c.notes})
        return d

    async def _publish(self, r: int) -> None:
        chars = self.session.query(Character).all()
        characters = [self._char_payload(c) for c in chars]
        msgs = self.session.query(Message).filter_by(round=r).order_by(Message.id).all()
        messages = [{"round": m.round, "from": m.from_name, "to": m.to_name,
                     "content": m.content, "private": m.is_private,
                     "system": m.is_system} for m in msgs]
        evs = self.session.query(Event).filter_by(round=r).all()
        events = [{"round": e.round, "type": e.type, "title": e.title,
                   "detail": e.detail, "involved": e.involved} for e in evs]
        payload = {
            "type": "round", "round": r, "running": self.running,
            "save": self.save_info(),
            "alive_count": sum(1 for c in chars if c.alive),
            "total_chars": len(chars),
            "max_rounds": self.max_rounds,
            "game_over": self.game_over,
            "winner": self.winner,
            "win_reason": self.win_reason,
            "max_food": MAX_FOOD, "max_hp": MAX_HP,
            "menu": load_menu(self.session),
            "medicine_menu": load_medicine(self.session),
            "weapons_menu": load_weapons(self.session),
            "daily_stock": DAILY_STOCK, "med_stock": MED_DAILY_STOCK,
            "weapon_stock": WEAPON_DAILY_STOCK,
            "backpack_slots": BACKPACK_SLOTS, "stack_max": STACK_MAX,
            "jobs": [dict(j) for j in load_jobs(self.session)], "job_ap_per_day": ap_rules.job_ap_per_day(),
            "job_report": self.job_report,
            "market_status": self.market_status,
            "llm_mode": "live" if any_live_available(self.session) else "mock",
            "live_count": count_live(chars),
            "characters": characters, "messages": messages, "events": events,
            "evaluations": self._evaluations_payload(),
        }
        await bus.publish(payload)

    async def _publish_frame(self) -> None:
        """逐过程模式：只放出当前帧（含 index / total），前端据此逐步渲染。"""
        if not self.frames or self.frame_index >= len(self.frames):
            return
        f = self.frames[self.frame_index]
        await bus.publish({"type": "frame", "frame": f,
                           "index": self.frame_index, "total": len(self.frames),
                           "step_mode": self.step_mode})

    async def step_next(self) -> dict:
        """逐过程模式：放出下一帧；放完最后一帧后补全整轮状态并清空帧缓存。"""
        if not self.frames:
            return {"done": True, "state": self.state_summary(), "running": self.running}
        if self.frame_index >= len(self.frames) - 1:
            # 已经是最后一帧：补全整轮状态后清空
            await self._publish(self.current_round)
            self.frames = []
            return {"done": True, "state": self.state_summary(), "running": self.running}
        self.frame_index += 1
        f = self.frames[self.frame_index]
        await self._publish_frame()
        if self.frame_index >= len(self.frames) - 1:
            # 末帧放出后，顺带把整轮最终状态推给仪表盘
            await self._publish(self.current_round)
            self.frames = []
            return {"done": True, "frame": f, "index": self.frame_index,
                    "total": len(self.frames), "state": self.state_summary(),
                    "running": self.running}
        return {"done": False, "frame": f, "index": self.frame_index,
                "total": len(self.frames), "running": self.running}

    # ---------- 后台循环（实时流式模式）----------
    async def run_loop(self) -> None:
        self.running = True
        while self.running and self.current_round < self.max_rounds and not self.game_over:
            try:
                await self.step()
            except asyncio.CancelledError:
                # 重置 / 换档时会被强制取消：不吞异常，直接退出（那些场景会重建数据）
                raise
            except Exception as exc:  # noqa: BLE001
                # 单个回合出错不应该让整局静默停摆：记日志、补一条占位回合记录（避免历史跳号），
                # 然后继续下一回合。
                log.exception("第 %s 回合执行失败：%s", self.current_round, exc)
                try:
                    self.session.rollback()
                except Exception:  # noqa: BLE001
                    pass
                self._record_interrupted_round(self.current_round, str(exc))
            if not self.running or self.game_over:
                break
            await asyncio.sleep(TICK_INTERVAL)
        self.running = False

    def _record_interrupted_round(self, r: int, reason: str = "") -> None:
        """回合中途失败/被打断时补一条占位记录，保证历史里的回合号连续。

        只补记录，不改任何角色数据——被打断那一回合已经提交的部分保持原样。
        """
        try:
            if self.session.query(Round).filter_by(round_no=r).first() is not None:
                return
            chars = self.session.query(Character).all()
            snap = sorted([char_state(c) for c in chars], key=lambda x: -x["gold"])
            self.session.add(Round(round_no=r,
                                   alive_count=sum(1 for c in chars if c.alive),
                                   snapshot=snap, ended_at=utcnow()))
            self.session.commit()
            log.warning("第 %s 回合被中断（%s），已补记占位记录", r, reason or "未知原因")
        except Exception:  # noqa: BLE001
            log.exception("补记第 %s 回合占位记录失败", r)
            try:
                self.session.rollback()
            except Exception:  # noqa: BLE001
                pass

    def state_summary(self) -> dict:
        chars = self.session.query(Character).all()
        return {
            "round": self.current_round,
            "running": self.running,
            "save": self.save_info(),
            "max_rounds": self.max_rounds,
            "game_over": self.game_over,
            "winner": self.winner,
            "win_reason": self.win_reason,
            "max_food": MAX_FOOD, "max_hp": MAX_HP,
            "menu": load_menu(self.session),
            "medicine_menu": load_medicine(self.session),
            "weapons_menu": load_weapons(self.session),
            "daily_stock": DAILY_STOCK, "med_stock": MED_DAILY_STOCK,
            "weapon_stock": WEAPON_DAILY_STOCK,
            "backpack_slots": BACKPACK_SLOTS, "stack_max": STACK_MAX,
            "jobs": [dict(j) for j in load_jobs(self.session)], "job_ap_per_day": ap_rules.job_ap_per_day(),
            "job_report": self.job_report,
            "market_status": self.market_status,
            "llm_mode": "live" if any_live_available(self.session) else "mock",
            "live_count": count_live(chars),
            "alive_count": sum(1 for c in chars if c.alive),
            "total_chars": len(chars),
            "facilities": load_facilities(self.session),
            "game_mode": "survival" if is_survival_mode(load_facilities(self.session)) else "civilized",
            "characters": [self._char_payload(c, full=True) for c in chars],
            "evaluations": self._evaluations_payload(),
        }

    def _evaluations_payload(self) -> list:
        """终局 AI 评价（仅在分出胜负后才有内容），供前端胜利面板与日志展示。"""
        if not self.game_over:
            return []
        try:
            evs = self.session.query(Evaluation).order_by(Evaluation.id).all()
            return [{"name": e.name, "camp": e.camp, "content": e.content} for e in evs]
        except Exception:
            return []


def make_engine(session: Session, agent) -> WorldEngine:
    init_db()
    eng = WorldEngine(session, agent)
    eng.initialize()
    # 兼容旧存档：食物规整到上限内；job 缺省为空；背包按"20 格 / 单格 5 份"重新整理
    for c in session.query(Character).all():
        if c.food > MAX_FOOD:
            c.food = MAX_FOOD
        if c.job is None:
            c.job = {}
        # 旧存档里的中文目标译成英文（否则模型会在英文语境里读到中文目标）
        if c.goals:
            c.goals = [GOALS_ZH_TO_EN.get(str(g), str(g)) for g in c.goals]
        raw = c.backpack or []
        bp = []
        for it in raw:
            cnt = int(it.get("count", 0))
            kind = it.get("kind") or "food"
            # 手工武器的身份（crafted / level / damage）必须保留，否则每次启动都会退化成
            # 一把没有伤害的空壳武器；同时对旧存档里已丢失标识的「手工武器·X级」按名字修复。
            nm = str(it.get("name", ""))
            # 旧存档里的中文物品名统一译成英文（模型与导出日志都只读英文）
            nm = ITEM_NAME_ZH_TO_EN.get(nm, nm)
            crafted = (bool(it.get("crafted")) or nm.startswith("手工武器")
                       or nm.startswith("Crafted Weapon"))
            level = int(it.get("level", 0) or 0)
            if crafted and level <= 0:
                level = 2 if (nm.endswith("2级") or nm.endswith("Lv2")) else 1
            while cnt > 0 and len(bp) < BACKPACK_SLOTS:
                take = min(STACK_MAX, cnt)
                slot = {"name": nm, "icon": it.get("icon", "🍴"),
                        "restore": int(it.get("restore", 1)), "count": take, "kind": kind}
                if kind == "weapon":
                    if crafted:
                        slot["crafted"] = True
                        slot["level"] = level
                        slot["damage"] = CRAFT_L2_DAMAGE if level >= 2 else CRAFT_L1_DAMAGE
                    elif it.get("damage") is not None:
                        slot["damage"] = int(it["damage"])
                bp.append(slot)
                cnt -= take
        c.backpack = bp
    # 兼容旧存档：若所有角色都还停留在默认坐标(50,50)，按圆形重新散布
    chars = session.query(Character).all()
    if chars and all((c.pos_x or 50) == 50 and (c.pos_y or 50) == 50 for c in chars):
        for i, c in enumerate(chars):
            ang = (i / len(chars)) * 2 * math.pi
            c.pos_x = 50 + 34 * math.cos(ang)
            c.pos_y = 50 + 34 * math.sin(ang)
    session.commit()
    from sqlalchemy import func, select
    max_r = session.execute(select(func.max(Round.round_no))).scalar()
    eng.current_round = max_r or 0
    return eng
