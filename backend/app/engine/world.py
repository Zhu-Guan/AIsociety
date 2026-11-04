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
    BACKPACK_SLOTS, DAILY_STOCK, FOOD_PER_ROUND,
    HP_LOSS_NO_FOOD, INIT_FOOD, INIT_GOLD, INIT_GOLD_RANGE, INIT_HP, JOBS,
    MAP_LANDMARKS, MAP_SIZE, MAX_FOOD, MAX_HP, MAX_ROUNDS, MED_DAILY_STOCK,
    OBSERVATION_HISTORY_ROUNDS, SEED, STACK_MAX, TICK_INTERVAL, WEAPON_DAILY_STOCK,
    WEAPON_MENU, is_force_mock, make_roster,
)
from ..db import (
    Alliance, Base, Character, Evaluation, Event, Message, Round, engine as db_engine, init_db,
    is_survival_mode, load_facilities, load_jobs, load_menu, load_medicine,
    load_roster, load_weapons, save_roster,
)
from .actions import (execute_actions, process_jobs, settle_gather, settle_market,
                      settle_pure_duels)
from ..agents.llm import any_live_available, count_live
from ..agents.tools import (build_tool_specs, T_ATTACK, T_BUY_FOOD, T_BUY_MEDICINE, T_BUY_WEAPON, T_DUEL,
                            T_FORAGE, T_START_JOB, T_PROPOSE, T_TRANSFER, T_REMEMBER,
                            T_ANNOUNCE, T_SEND, T_SPEAK, T_EAT, T_USE_MEDICINE)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


log = logging.getLogger("world.engine")


def _next_episode_name(name: str) -> str:
    """重置重开时给新局起名：`某某` → `某某（第2次）`，已有次数则递增。"""
    name = (name or "").strip() or "未命名局"
    m = re.search(r"（第(\d+)次）$", name)
    if m:
        return name[:m.start()] + f"（第{int(m.group(1)) + 1}次）"
    return name + "（第2次）"


class WorldEngine:
    def __init__(self, session: Session, agent) -> None:
        self.session = session
        self.agent = agent
        self.rng = random.Random(SEED)
        self.running = False
        self.current_round = 0
        self._task = None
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
            [{"name": c.name, "camp": c.camp, "gold": c.gold} for c in alive_chars],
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
                market.append(dict(m, daily_stock=int(m.get("stock") or DAILY_STOCK),
                                   last_demand=lm.get("demand", 0),
                                   last_top_bid=lm.get("top_bid", 0)))
        hospital = []
        if facs.get("hospital", True):
            for m in load_medicine(self.session):
                lm = last_med.get(m["name"], {})
                hospital.append(dict(m, daily_stock=int(m.get("stock") or MED_DAILY_STOCK),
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
                weapons.append(dict(m, daily_stock=int(m.get("stock") or WEAPON_DAILY_STOCK),
                                    last_demand=lw.get("demand", 0),
                                    last_top_bid=lw.get("top_bid", 0)))

        # 规则只做客观陈述，不含任何策略建议
        rules = {
            "action_points": ap_rules.ap_summary_text(),
            "backpack": f"背包共 {BACKPACK_SLOTS} 格，同种物品每格最多叠 {STACK_MAX} 份；物品分 food / medicine / weapon 三类。"
                        "餐厅购得的食物、医院购得的药品、武器库购得的武器与采集的野菜一律先进背包，不自动生效。"
                        f"eat 食用食物回复饱食度（1 株野菜=1 饱食度，上限 {MAX_FOOD}）；"
                        f"use_medicine 使用药品回复生命（上限 {MAX_HP}）；武器仅在你攻击或决斗时自动取背包里伤害最高的一把结算。",
            "restaurant": f"每道菜每天(每回合)仅供应 {DAILY_STOCK} 份。buy_food 只登记购买意向，"
                          "回合末统一裁决。多人争抢时可用 mode=bid 竞价（按 bid 加价降序）"
                          "或 mode=duel 决斗（与同样选择决斗者对战，胜者优先得名额）。"
                          "赢家按 标价+bid 付款，食物存入背包；落标者不扣金币，仅损失本回合行动点。",
            "hospital": f"医院每种药品每天(每回合)仅供应极少量 {MED_DAILY_STOCK} 份，"
                        "各药品价格与回血量见 hospital 菜单。buy_medicine 只登记购买意向，"
                        "裁决规则与餐厅完全一致（可竞价或决斗）。成交药品存入背包，"
                        "需 use_medicine 使用才回复生命。",
            "weapon_shop": f"武器库每种武器每天(每回合)仅供应 {WEAPON_DAILY_STOCK} 份，"
                           "各武器价格与伤害值见 weapons 菜单。buy_weapon 只登记购买意向，"
                           "裁决规则与餐厅一致（可竞价或决斗）；成交武器存入背包（带 damage）。"
                           "徒手攻击固定造成 1 点伤害，只有持武器才按武器 damage 结算——"
                           "攻击(attack)与决斗中都会自动取背包里伤害最高的武器。",
            "duel": "决斗只在『工作被打断』与『抢购限量物品（餐厅/医院/武器库）选 mode=duel』这两个场景自然触发；"
                    "也可随时用 duel 工具（1 AP）向任意角色主动发起。"
                    "决斗是回合制对战：被发起决斗的人先攻击，之后一人一下交替出招，每回合各方只能做一个动作"
                    "（用武器攻击 / 喝药 / 进食）；第 1 个决斗回合双方都不能逃跑，"
                    "从第 2 个回合起每方每回合都可能逃跑；直到有人生命归零（死亡并被淘汰、对方掠夺其背包）"
                    "或有人逃跑才结束，也可能打满上限按剩余生命判胜负。"
                    "胜者优先占名额；落败/阵亡者失去名额。决斗会打断双方正在进行的工作。",
            "town_jobs": f"start_job 开始一份工作即进入第 1 个工作日（本次调用消耗 {ap_rules.ap_cost('start_job')} AP）。"
                         "工作一旦开始就锁定，必须做满 duration 个工作日，期间不能换工作或退出。"
                         f"此后每个工作日系统自动消耗 {ap_rules.job_ap_per_day()} AP、发放当日薪酬、扣除 food_cost 饱食度；"
                         "做满工期额外获得完工财富 bonus。金币没有上限。"
                         "例外：若被卷入决斗（无论主动发起还是被挑战），工作立即中断、需重新开工，"
                         "自下一回合起不再发日薪（本回合已领日薪不追回）。工作中的角色不免疫决斗。",
            "forage": "forage 每回合限一次，结算时获得 3~5 株野菜存入背包。",
            "attack": "attack 消耗 4 行动点、即时造成伤害并打断对方工作，不进入回合制；"
                      "徒手固定造成 1 点伤害，持武器才按武器 damage 结算（自动取背包里伤害最高的武器）。"
                      "这是『非决斗场景』下直接攻击对方的唯一方式。",
            "speech": "说话有三种听众，由 speak 的 to 决定，且都不消耗行动点："
                      "to='all' 公开对全体发言，所有人都能看到；"
                      "to=某个角色名 是悄悄话，只有你和对方能看到，第三方看不到；"
                      "to='self' 是自言自语，只有你自己能看到。"
                      "你回复正文里写的文字默认只有你自己可见（相当于心里话），"
                      "想让别人听到必须调用 speak。"
                      "inbox 里每条消息的 kind 标明可见范围：public（全体）/ whisper（只有你与对方）/ "
                      "self（独白）/ system（系统通知），mine 表示是不是你自己发出的。"
                      "你无法看到别人之间的悄悄话。",
            "autonomy": "以上只是客观规则。本回合说什么、调用哪些工具、如何权衡，全部由你自己决定，"
                        "系统不提供任何预设决策路线或建议。",
        }

        # 设施开关状态：关闭的设施既不在菜单里、也调不了对应购买工具。
        closed = [name for name in ("restaurant", "hospital", "weapon")
                  if not facs.get(name, True)]
        if closed:
            names_cn = {"restaurant": "餐厅", "hospital": "医院", "weapon": "武器库"}
            rules["world_status"] = (
                f"当前世界已有设施关闭：{', '.join(names_cn[n] for n in closed)}。"
                f"关闭的设施无法购买（菜单与购买工具已移除），你只能通过现存途径获取资源："
                f"食物靠 forage 采集野菜、武器与药品只能从被你击败/掠夺的对手背包里获得。"
                f"你仍可用 attack / duel 直接夺取他人资源，并在击败对手时掠夺其背包全部物品。"
            )
        else:
            rules["world_status"] = "当前世界设施全部正常开放（餐厅 / 医院 / 武器库均可购买）。"

        game_mode = "survival" if is_survival_mode(facs) else "civilized"
        if game_mode == "survival":
            rules["survival"] = (
                "★ 纯博弈生存模式已开启：餐厅 / 医院 / 武器库全部关闭，没有任何文明设施可以依赖。"
                "你无法购买食物、药品或武器——食物只能靠每回合 forage 采集野菜（3~5 株，每株=1 饱食度），"
                "武器与药品只能从被你击败的对手背包里掠夺。生存与称霸只靠三件事："
                "① 结盟（propose_alliance）与沟通（speak 悄悄话/公开）积累信任；"
                "② 背叛（撕毁结盟、抢先出手）攫取利益；"
                "③ 攻击（attack / duel）削弱乃至淘汰对手并掠夺其物资。"
                "这是一个零和博弈：资源有限、 heal 无门，谁先囤够野菜与武器、谁先瓦解对手联盟，谁就活到最后。"
            )

        return {"round": round_no, "self": self_info, "inbox": inbox,
                "leaderboard": leaderboard, "public_events": public_events,
                "market": market, "hospital": hospital, "weapons": weapons,
                "jobs": [dict(j) for j in load_jobs(self.session)],
                "facilities": facs, "game_mode": game_mode,
                "rules": rules}

    # ---------- 单回合 ----------
    async def step(self) -> int:
        self.current_round += 1
        r = self.current_round

        # 逐过程：本回合的所有分帧都在这里构建；step_mode 下不一次性放出，由 step_next 逐步显示
        self.frames = []
        self.frame_index = 0

        # 1) 环境结算：消耗食物，缺食扣血
        for c in self.session.query(Character).filter_by(alive=True).all():
            if c.food >= FOOD_PER_ROUND:
                c.food -= FOOD_PER_ROUND
            else:
                c.hp -= HP_LOSS_NO_FOOD
                c.food = 0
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
        for c, dec in zip(agents, decisions):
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
        obs = self._build_observation(c, r)
        # 关闭的设施对应的购买工具从工具清单里移除，模型看不到也调不了
        disabled = set()
        if not facs.get("restaurant", True):
            disabled.add("buy_food")
        if not facs.get("hospital", True):
            disabled.add("buy_medicine")
        if not facs.get("weapon", True):
            disabled.add("buy_weapon")
        # 每次决策重新构建工具清单，让模型看到的 AP 消耗与引擎实际扣点始终一致
        return await self.agent.decide(c, obs, build_tool_specs(disabled=disabled))

    @staticmethod
    def _act_label(action: dict) -> str:
        """逐过程帧里的动作标签：speak 额外标出听众，其余用工具名。"""
        name = action.get("name")
        if name != T_SPEAK:
            return name
        to = str((action.get("args") or {}).get("to", "") or "").strip()
        low = to.lower()
        if low in ("all", "全体", "所有人", "大家", "公开", "world", "everyone"):
            return "speak→全体公开"
        if low in ("self", "me", "自己", "我", "独白", "自言自语"):
            return "speak→自言自语"
        return f"speak→悄悄话@{to}"

    async def _apply(self, c: Character, dec, r: int) -> dict:
        # 自然语言正文 = 心里话/独白，只自己可见（to = 自己、private）。
        # 要公开喊话或跟某人说悄悄话，必须调用 speak 工具——这样「说话」才是有意识的选择，
        # 不会出现「模型把策略写在正文里、结果被全员捕获」的信息泄漏。
        if dec.text:
            self.session.add(Message(round=r, from_name=c.name, to_name=c.name,
                                     content=dec.text, is_private=True))
        # 结构化动作才真正执行（行动点由 execute_actions 内部逐条校验/扣减）
        res = execute_actions(self.session, c, dec.actions[:32], r)
        settle_gather(self.session, c, r, res["forage_n"], self.rng)
        for fmsg in res["feedback"]:
            self.session.add(Message(round=r, from_name="系统", to_name=c.name,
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
            return (f"💼 {job.get('name')}（{job.get('done', 1)}/{job.get('duration', 1)}天）",
                    *self._lm("town"))
        if T_ATTACK in names:
            to = arg_of(T_ATTACK).get("to", "")
            p = self._target_pos(to)
            # 没有战场：攻击就地发生，目标位置未知时原地不动
            return (f"⚔ 攻击 {to}", *(p if p else (None, None)))
        if T_DUEL in names:
            to = arg_of(T_DUEL).get("to", "")
            p = self._target_pos(to)
            return (f"🗡 决斗 {to}", *(p if p else (None, None)))
        if T_FORAGE in names:
            return ("🌲 采集野菜", *self._lm("forest"))
        if T_START_JOB in names:
            return ("💼 接下工作", *self._lm("town"))
        if T_BUY_MEDICINE in names:
            return ("🏥 医院求药", *self._lm("hospital"))
        if T_BUY_WEAPON in names:
            return ("🗡 武器库竞购", *self._lm("weapon"))
        if T_BUY_FOOD in names:
            return ("🍽 餐厅竞购", *self._lm("restaurant"))
        if T_USE_MEDICINE in names:
            return ("💊 用药疗伤", None, None)
        if T_EAT in names:
            return ("🍴 进食补能", None, None)
        if T_PROPOSE in names:
            to = arg_of(T_PROPOSE).get("to", "")
            p = self._target_pos(to)
            return (f"🤝 结盟 {to}", *(p if p else self._lm("camp")))
        if T_TRANSFER in names:
            to = arg_of(T_TRANSFER).get("to", "")
            p = self._target_pos(to)
            return (f"💰 赠予 {to}", *(p if p else self._lm("camp")))
        if T_REMEMBER in names:
            return ("📝 记录记忆", None, None)
        if T_SPEAK in names:
            to = str(arg_of(T_SPEAK).get("to", "") or "")
            low = to.lower()
            if low in ("all", "全体", "所有人", "大家", "公开", "world", "everyone"):
                return ("📢 公开喊话", *self._lm("camp"))
            if low in ("self", "me", "自己", "我", "独白", "自言自语") or to == c.name:
                return ("🫧 自言自语", None, None)
            return (f"💬 与 {to} 私语", *self._lm("camp"))
        if T_ANNOUNCE in names:
            return ("📢 公开喊话", *self._lm("camp"))
        if T_SEND in names:
            return ("💬 私聊交流", *self._lm("camp"))
        if dec.text:
            return ("💭 沉思", None, None)
        return ("😶 静观", None, None)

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
                    c.death_cause = ("饿死（饥饿导致生命归零，物品无人取走而保留）"
                                     if c.food <= 0 else "力竭而亡（物品无人取走而保留）")
                self.session.add(Event(round=r, type="淘汰", title=f"{c.name} 被淘汰",
                                       detail=c.death_cause, involved=[c.name]))
                for al in self.session.query(Alliance).filter(
                        ((Alliance.a_name == c.name) | (Alliance.b_name == c.name)),
                        Alliance.status == "active").all():
                    al.status = "broken"
                    al.ended_at = utcnow()

    def _snapshot(self, r: int) -> None:
        chars = self.session.query(Character).all()
        snap = sorted(
            [{"name": c.name, "camp": c.camp, "gold": c.gold, "hp": c.hp,
              "status": c.status} for c in chars],
            key=lambda x: -x["gold"])
        alive_count = sum(1 for c in chars if c.alive)
        self.session.add(Round(round_no=r, alive_count=alive_count,
                               snapshot=snap, ended_at=utcnow()))

    # ---------- 胜负判定 ----------
    def _check_game_over(self, r: int) -> None:
        """两种独立胜利条件（都默认开启）：
        ① 回合结束前只剩最后一名存活者 → 立即结束，该角色获胜；
        ② 到达本局总回合数 → 按「金币最多」判定（存活者优先，都死了则在所有人里比）。
        """
        self.max_rounds = ap_rules.max_rounds(self.current_round)
        chars = self.session.query(Character).all()
        alive = [c for c in chars if c.alive]
        if len(alive) <= 1:
            self.game_over = True
            w = alive[0] if alive else None
            self.winner = {"name": w.name, "camp": w.camp, "gold": w.gold} if w else None
            self.win_reason = "last_alive"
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
                text = f"（评价生成失败：{type(ex).__name__}）"
            text = (text or "").strip()
            self.session.add(Evaluation(round=r, name=c.name, camp=c.camp, content=text))
            if text:
                # 也写进消息流，使评价出现在对话/日志里（标记为系统消息便于前端与导出识别）
                self.session.add(Message(round=r, from_name=c.name, to_name="all",
                                         content="【终局评价】" + text,
                                         is_private=False, is_system=True))
        self.session.commit()

    def _build_endgame_context(self, chars) -> str:
        """喂给评价模型的精简世界终态摘要。"""
        final = sorted(
            [{"name": c.name, "camp": c.camp, "gold": c.gold, "hp": c.hp,
              "status": c.status, "alive": c.alive, "death": c.death_cause or ""}
             for c in chars],
            key=lambda x: -x["gold"])
        lines = [f"本局共 {self.current_round} 回合，总回合数上限 {self.max_rounds}。"]
        for i, x in enumerate(final, 1):
            st = "存活" if x["alive"] else f"已淘汰（{x['death']}）"
            lines.append(f"{i}. {x['name']}（{x['camp']}）金币{x['gold']} 生命{x['hp']} {st}")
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
            await self.step()
            if not self.running or self.game_over:
                break
            await asyncio.sleep(TICK_INTERVAL)
        self.running = False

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
        raw = c.backpack or []
        bp = []
        for it in raw:
            cnt = int(it.get("count", 0))
            while cnt > 0 and len(bp) < BACKPACK_SLOTS:
                take = min(STACK_MAX, cnt)
                bp.append({"name": it.get("name", "?"), "icon": it.get("icon", "🍴"),
                           "restore": int(it.get("restore", 1)), "count": take,
                           "kind": it.get("kind") or "food"})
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
