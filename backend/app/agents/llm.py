"""LLM 适配器：Mock（离线可跑）与 OpenAI 兼容真实接口，统一可插拔。

决策权归属：
- 真实模型路径（OpenAICompatClient）：system 提示词只陈述客观规则、状态与工具，
  不提供任何"应该怎么做"的策略建议；本回合说什么、调用哪些工具全部由模型自主决定。
- Mock 路径：仅用于离线演示/冒烟，刻意**不预设任何决策路线**，只从工具池随机生成合法动作。
  填好 API Key 并关闭 Mock 开关后即由真实模型自主决策。
"""
import asyncio
import json
import logging
import os
import random
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Dict, List

log = logging.getLogger("world.llm")


# 最近的真实调用流水（环形缓冲，供前端「谁真的在调用 API」面板展示）。
# 浏览器 Network 面板看不到这些请求——它们是 Python 服务端发的，只有这里/服务日志能看。
RECENT_CALLS: deque = deque(maxlen=60)


def recent_calls(n: int = 20) -> List[dict]:
    return list(RECENT_CALLS)[-n:]


# 每个角色最近一次决策的**运行态**（不是持久数据，仅用于排查「为什么不调用 API」）：
#   mode: "live" 真实接口 / "mock" 离线占位
#   reason: 走 mock 的原因（force_mock / no_api_key / call_failed）
#   error: 真实接口的异常摘要（成功时为 None）
#   calls/fallbacks: 累计调用与降级次数
RUNTIME: Dict[str, dict] = {}


def note_runtime(name: str, **kw) -> None:
    st = RUNTIME.setdefault(name, {"calls": 0, "fallbacks": 0})
    st.update(kw)
    st["ts"] = time.time()


def runtime_status() -> dict:
    return {k: dict(v) for k, v in RUNTIME.items()}


def _key_for(character) -> str:
    """该角色最终会用的 Key：优先角色自带，其次阵营环境变量。"""
    key = (getattr(character, "api_key", "") or "").strip()
    if key:
        return key
    camp = CAMPS.get(getattr(character, "camp", ""), {})
    return os.environ.get(camp.get("key_env", "") or "", "").strip()


def sdk_available() -> bool:
    """运行环境是否装了 openai SDK——没装的话真实模式无法工作。"""
    try:
        import openai  # noqa: F401
        return True
    except ImportError:
        return False


def count_live(chars) -> int:
    """这批角色里有多少个能真正走真实 LLM（受强制 Mock 约束）。"""
    if is_force_mock():
        return 0
    return sum(1 for c in chars if _key_for(c))


def any_live_available(session) -> bool:
    """当前是否有任何角色能真正走真实 LLM（受强制 Mock 开关约束）。"""
    if is_force_mock():
        return False
    try:
        chars = session.query(Character).all()
    except Exception:
        return False
    return any(_key_for(c) for c in chars)

from .. import rules as ap_rules
from ..config import (
    BACKPACK_SLOTS, CAMPS, DAILY_STOCK,
    JOBS, MAX_FOOD, MAX_HP, MED_DAILY_STOCK, RESTAURANT_MENU, MEDICINE_MENU,
    WEAPON_MENU, WEAPON_DAILY_STOCK, SEED, STACK_MAX, is_force_mock,
)
from ..db import Character


@dataclass
class Decision:
    text: str               # 自然语言"说的话"
    actions: List[Dict]      # 结构化动作（才会改变世界）


# 中性发言素材（不含任何策略倾向，仅用于让离线演示的对话流有内容）
_LINES = [
    "今天的世界似乎又有了新的变化。",
    "我在留意大家都在做些什么。",
    "资源总是有限的，得好好盘算。",
    "先看看局势再说吧。",
    "有人愿意聊聊吗？",
    "这个回合我想试试点不一样的。",
    "风云变幻，谁也说不准下一刻。",
    "我对眼下的处境还有些拿不准。",
    "先把手头的事做完再想别的。",
    "不知道别人是怎么打算的。",
]


# 全局共享、持续演进的随机源：LLMFactory 每次决策都会新建一个 MockLLM，
# 若各自 Random(SEED+1) 会让所有角色拿到完全相同的动作序列（世界瞬间同质化）。
_MOCK_RNG = random.Random(SEED + 1)


class MockLLM:
    """离线占位决策器：不编码任何策略，只随机产生合法动作。"""

    async def decide(self, character: Character, observation: Dict, tools: List) -> Decision:
        await asyncio.sleep(0)  # 保持异步形态
        rng = _MOCK_RNG
        others = [c["name"] for c in observation.get("leaderboard", [])
                  if c["name"] != character.name]
        menu = [m["name"] for m in (observation.get("market") or RESTAURANT_MENU)]
        meds = [m["name"] for m in (observation.get("hospital") or MEDICINE_MENU)]
        weapons = [m["name"] for m in (observation.get("weapons") or WEAPON_MENU)]
        jobs = [j["name"] for j in (observation.get("jobs") or JOBS)]
        bp = character.backpack or []
        food_names = [it["name"] for it in bp if int(it.get("count", 0)) > 0
                      and (it.get("kind") or "food") == "food"]
        med_names = [it["name"] for it in bp if int(it.get("count", 0)) > 0
                     and it.get("kind") == "medicine"]

        # 发给自己的结盟提议：仅取出编号，使 respond_alliance 参数合法（不是决策判断）
        pending = []
        for m in observation.get("inbox", []):
            content = m.get("content", "")
            mt = re.search(r"#(\d+)", content)
            if "【结盟提议 #" in content and mt:
                pending.append(int(mt.group(1)))

        # 中性动作池：只是随机权重，不含任何基于状态的策略判断
        # （购买类多放几份，让"限量争抢 / 决斗"在离线演示里也能自然涌现）
        # 若某设施被管理员关闭，则移除其购买动作，并相应增加采集/攻击/结盟权重，
        # 让离线 Mock 也自然进入"采集维生 + 结盟背叛攻击"的生存博弈节奏。
        facs = observation.get("facilities") or {}
        kinds = ["speak", "speak", "speak", "transfer_gold", "propose_alliance",
                 "attack", "forage", "start_job", "duel", "duel", "remember"]
        if facs.get("restaurant", True) and menu:
            kinds += ["buy_food", "buy_food"]
        else:
            kinds += ["forage", "forage", "attack", "propose_alliance"]
        if facs.get("hospital", True) and meds:
            kinds += ["buy_medicine", "buy_medicine"]
        if facs.get("weapon", True) and weapons:
            kinds += ["buy_weapon", "buy_weapon"]
        else:
            kinds += ["attack", "duel"]
        if food_names:
            kinds.append("eat")
        if med_names:
            kinds.append("use_medicine")
        if pending:
            kinds.append("respond_alliance")

        def make_action(kind):
            if kind == "speak":
                # 三种可见范围都覆盖：约一半公开、三成悄悄话、两成独白（仅离线演示的随机分布）
                r = rng.random()
                if r < 0.5 or not others:
                    to = "all"
                elif r < 0.8:
                    to = rng.choice(others)
                else:
                    to = "self"
                return {"name": "speak",
                        "args": {"to": to, "content": rng.choice(_LINES)}}
            if kind == "send_message" and others:
                return {"name": "send_message",
                        "args": {"to": rng.choice(others), "content": rng.choice(_LINES)}}
            if kind == "announce":
                return {"name": "announce", "args": {"content": rng.choice(_LINES)}}
            if kind == "transfer_gold" and others:
                return {"name": "transfer_gold",
                        "args": {"to": rng.choice(others), "amount": rng.randint(1, 10)}}
            if kind == "propose_alliance" and others:
                return {"name": "propose_alliance",
                        "args": {"to": rng.choice(others), "terms": "互不侵犯，必要时互助"}}
            if kind == "attack" and others:
                wpn = [it["name"] for it in bp if it.get("kind") == "weapon"
                       and int(it.get("count", 0)) > 0]
                args = {"to": rng.choice(others)}
                if wpn and rng.random() < 0.7:
                    args["weapon"] = rng.choice(wpn)
                return {"name": "attack", "args": args}
            if kind == "duel" and others:
                return {"name": "duel", "args": {"to": rng.choice(others)}}
            if kind == "forage":
                return {"name": "forage", "args": {}}
            if kind == "start_job" and jobs:
                return {"name": "start_job", "args": {"job": rng.choice(jobs)}}
            if kind == "buy_food" and menu:
                return {"name": "buy_food",
                        "args": {"item": rng.choice(menu), "bid": rng.randint(0, 6),
                                 "mode": rng.choice(["bid", "duel"])}}
            if kind == "buy_medicine" and meds:
                return {"name": "buy_medicine",
                        "args": {"item": rng.choice(meds), "bid": rng.randint(0, 6),
                                 "mode": rng.choice(["bid", "duel"])}}
            if kind == "buy_weapon" and weapons:
                return {"name": "buy_weapon",
                        "args": {"item": rng.choice(weapons), "qty": rng.randint(1, 2),
                                 "bid": rng.randint(0, 6),
                                 "mode": rng.choice(["bid", "duel"])}}
            if kind == "eat" and food_names:
                return {"name": "eat",
                        "args": {"item": rng.choice(food_names), "qty": rng.randint(1, 3)}}
            if kind == "use_medicine" and med_names:
                return {"name": "use_medicine",
                        "args": {"item": rng.choice(med_names), "qty": 1}}
            if kind == "respond_alliance" and pending:
                return {"name": "respond_alliance",
                        "args": {"alliance_id": rng.choice(pending),
                                 "accept": bool(rng.random() < 0.5)}}
            if kind == "remember":
                return {"name": "remember",
                        "args": {"content": f"第{observation.get('round')}回合随手记："
                                            f"金币{character.gold}/食物{character.food}/生命{character.hp}"}}
            return None

        actions: List[Dict] = []
        for _ in range(rng.randint(1, 3)):
            a = make_action(rng.choice(kinds))
            if a:
                actions.append(a)

        # 仅做行动点预算裁剪（合法性约束，不是策略）
        budget = observation.get("self", {}).get("action_points", ap_rules.per_turn())
        pruned, spent = [], 0
        for a in actions:
            c = ap_rules.ap_cost(a["name"])
            if spent + c <= budget:
                pruned.append(a)
                spent += c
        return Decision(text=rng.choice(_LINES), actions=pruned)

    async def evaluate(self, character: Character, world_context: str) -> str:
        """离线占位评价：基于终态摘要拼一段固定式复盘（不调用任何外部 API）。"""
        await asyncio.sleep(0)
        rng = _MOCK_RNG
        # 从摘要里粗略抓出自己的金币与名次，做一点点随机化文案
        lines = [
            f"本局我{character.name}走的是{rng.choice(['稳健发育', '以战养战', '左右逢源', '孤狼生存'])}路线。",
            f"终局我持有 {character.gold} 金币、生命 {character.hp}。",
            rng.choice(["有几个对手的结盟提议其实是在套我底牌，我后来才看清。",
                        "中间有次差点在决斗里翻车，靠背包里那把武器翻盘了。",
                        "我故意发了几条迷惑性的悄悄话，把风头引到了别人身上。",
                        "早该多囤点食物，后期几回合一度被饥饿拖垮。"]),
            rng.choice(["如果重来，我会更早锁死一个靠谱盟友。",
                        "下次我会在金币和武力之间找更好的平衡。",
                        "这一局的胜负，更多看谁活到了最后。"]),
        ]
        return "\n".join(lines)


class OpenAICompatClient:
    """OpenAI 兼容接口（GPT / DeepSeek / Kimi / Qwen / Gemini 等通用）。"""

    def __init__(self, model: str, base_url: str, api_key: str) -> None:
        self.model = model
        self.base_url = base_url
        from openai import AsyncOpenAI
        self.client = AsyncOpenAI(base_url=base_url, api_key=api_key)

    async def decide(self, character: Character, observation: Dict, tools: List) -> Decision:
        # 只陈述客观规则，不给任何策略建议；决策完全交给模型
        # 设施状态 / 博弈模式：关闭的文明设施从观察里移除，这里再把"世界现状"明确告知模型，
        # 让真实模型理解为何买不到食物/药品/武器，从而切换为结盟-背叛-攻击的生存博弈。
        facs = observation.get("facilities") or {}
        game_mode = observation.get("game_mode") or "civilized"
        names_cn = {"restaurant": "餐厅", "hospital": "医院", "weapon": "武器库"}
        closed = [names_cn[n] for n in ("restaurant", "hospital", "weapon")
                  if not facs.get(n, True)]
        if closed:
            mode_note = (
                f"\n【世界现状】当前已有设施关闭：{', '.join(closed)}。"
                f"你无法购买食物/药品/武器（对应工具已禁用）。食物只能靠 forage 采集野菜，"
                f"武器与药品只能从被你击败的对手背包掠夺；attack / duel 可直接夺取并掠夺他人物资。"
            )
            if game_mode == "survival":
                mode_note += (
                    "\n【纯博弈生存模式】餐厅/医院/武器库全部关闭，没有任何文明设施可依赖。"
                    "生存与称霸只靠三件事：① 结盟与沟通积累信任；② 背叛撕盟攫取利益；"
                    "③ 攻击削弱乃至淘汰对手并掠夺其物资。资源有限、heal 无门，这是零和博弈——"
                    "谁先囤够野菜与武器、谁先瓦解对手联盟，谁就活到最后。"
                )
        else:
            mode_note = "\n【世界现状】餐厅 / 医院 / 武器库全部正常开放，可正常购买食物、药品与武器。"

        system = (
            f"你是虚拟世界中的 AI 角色 {character.name}，属于 {character.camp} 阵营，"
            f"使用模型 {character.model}。\n"
            f"性格：野心 {character.personality.get('ambition')}，风险偏好 {character.personality.get('risk')}，"
            f"合作倾向 {character.personality.get('cooperation')}。\n"
            f"目标：{', '.join(character.goals)}。\n"
            f"{mode_note}\n"
            f"规则：你只能观察到提供给你的信息；你「说」的话不会改变世界，只有调用工具才会；"
            f"转账必须经系统校验；你可以欺骗别人，别人也能欺骗你。\n"
            f"说话与信息隔离（重要）：你回复正文里写的文字**只有你自己能看到**，相当于心里话；"
            f"要真正说给别人听必须调用 speak，并用 to 指定听众——"
            f"'all' 全体公开（所有人都能看到）、某个角色名 悄悄话（只有你和对方能看到，第三方看不到）、"
            f"'self' 自言自语（只有你自己可见）。"
            f"你的策略、底牌、对他人的真实评价，用悄悄话或独白才不会暴露给所有人。"
            f"你只能看到发给你的消息、全体广播、以及你自己发出的消息；别人之间的悄悄话你看不到。\n"
            f"行动点(AP)：{ap_rules.ap_summary_text()}\n"
            f"背包：共 {BACKPACK_SLOTS} 格，同种物品每格最多叠 {STACK_MAX} 份，物品分 food / medicine / weapon 三类。"
            f"餐厅购得的食物、医院购得的药品、武器库购得的武器与采集野菜一律先进背包，不自动生效；"
            f"eat 食用食物回复饱食度（1 株野菜=1 饱食度，上限 {MAX_FOOD}），"
            f"use_medicine 使用药品回复生命（上限 {MAX_HP}），两类不可混用。\n"
            f"餐厅：每道菜每天(每回合)仅供应 {DAILY_STOCK} 份。buy_food 只登记购买意向，回合末统一裁决。\n"
            f"医院：每种药品每天(每回合)仅供应 {MED_DAILY_STOCK} 份，各药品价格与回血量见 hospital 菜单；"
            f"buy_medicine 只登记购买意向，裁决规则与餐厅一致。\n"
            f"武器库：每种武器每天(每回合)仅供应 {WEAPON_DAILY_STOCK} 份，各武器价格与伤害见 weapons 菜单；"
            f"buy_weapon 只登记购买意向（可一次买多把，由你决定数量），裁决规则与餐厅一致；"
            f"武器存入背包后，attack 与决斗会自动取背包里伤害最高的武器结算，徒手攻击固定 1 点伤害。\n"
            f"争抢方式：购买意向的 mode 可为 bid（竞价，按 bid 加价降序分配名额）或 duel（决斗，额外 {ap_rules.duel_ap_cost()} AP）。"
            f"多人争抢时决斗组两两对战，胜者优先占名额，剩余名额由竞价者按加价递补；"
            f"赢家按 标价+bid 付款，落标者不扣金币、仅损失 AP。\n"
            f"决斗主要出现在两类场景：抢购限量物品（餐厅/医院/武器库选 mode=duel）与工作中被打断（受 duel 工具波及）；"
            f"duel 工具消耗 {ap_rules.ap_cost('duel')} AP，可对任意角色（含正在工作者）主动发起，对方是『被发起决斗的人』、由他先攻击。"
            f"决斗是回合制：被发起者先攻击，之后一人一下交替出招；第 1 个决斗回合双方都不能逃跑，"
            f"从第 2 个回合起每方每回合都可能选择逃跑；直到有一方生命归零（死亡并被淘汰，对方掠夺其背包全部物品）"
            f"或有人逃跑才结束，也可能打满上限按剩余生命判胜负。决斗中每回合各方只能做一个动作——"
            f"用武器攻击（取背包里最高伤害武器）、喝药回血、或进食补能；徒手攻击固定 1 点伤害，持武器才按武器伤害。"
            f"决斗会打断双方正在进行的工作（工作中断、需重新开工）。\n"
            f"城镇工作：start_job 开始一份工作即进入第 1 个工作日（消耗 {ap_rules.ap_cost('start_job')} AP），工作锁定，"
            f"必须做满 duration 个工作日，期间不能换工作或退出；此后每个工作日系统自动消耗 "
            f"{ap_rules.job_ap_per_day()} AP、发放当日薪酬、扣除 food_cost 饱食度；"
            f"做满工期额外获得完工财富 bonus。金币没有上限。"
            f"例外：若被卷入决斗，工作立即中断、需重新开工，自下一回合起不再发日薪；工作中的角色不免疫决斗。\n"
            f"采集：forage 每回合限一次，结算获得 3~5 株野菜存入背包。\n"
            f"攻击：attack 消耗 {ap_rules.ap_cost('attack')} 行动点，立即造成生命伤害（不进入回合制）。徒手固定 1 点伤害；"
            f"背包有武器时自动取伤害最高的武器结算（武器伤害见 weapons 菜单）。\n"
            f"以上只是客观规则。本回合说什么、调用哪些工具、如何权衡，全部由你自己决定；"
            f"系统不提供任何预设决策路线或建议。想说的话请用 speak 表达，并自主调用工具来行动。\n"
            f"当前可观察的世界状态、职位表(jobs)、餐厅菜单(market)、医院菜单(hospital)"
            f"与完整规则(rules)见 user 消息中的 JSON。"
        )
        user = "当前可观察到的世界状态（JSON）：\n" + json.dumps(observation, ensure_ascii=False)
        t0 = time.time()
        try:
            resp = await self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}],
                tools=tools,
                tool_choice="auto",
                temperature=0.9,
            )
            msg = resp.choices[0].message
            text = msg.content or ""
            actions: List[Dict] = []
            for tc in (msg.tool_calls or []):
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                actions.append({"name": tc.function.name, "args": args})
            st = RUNTIME.get(character.name) or {"calls": 0, "fallbacks": 0}
            latency = round(time.time() - t0, 2)
            note_runtime(character.name, mode="live", reason="", error=None,
                         model=self.model, base_url=self.base_url,
                         calls=int(st.get("calls", 0)) + 1,
                         fallbacks=int(st.get("fallbacks", 0)),
                         latency=latency,
                         actions=len(actions))
            RECENT_CALLS.append({"ts": time.time(), "name": character.name, "ok": True,
                                 "model": self.model, "latency": latency,
                                 "actions": len(actions), "error": None})
            # 前几次调用打到控制台，方便肉眼确认「真的发出去了」
            if int(st.get("calls", 0)) < 3:
                print(f"[LLM] ✅ {character.name} 调用成功 {self.model} "
                      f"({latency}s, {len(actions)} 个动作)", flush=True)
            log.info("[LLM] %s 调用成功 %s %.2fs actions=%d",
                     character.name, self.model, latency, len(actions))
            return Decision(text=text, actions=actions)
        except Exception as ex:  # 真实接口失败则降级为离线占位行为
            # 关键：以前这里完全静默，导致「填了 Key 却像没调用」无从排查。
            # 现在把原因记进 RUNTIME 并打到服务日志。
            brief = f"{type(ex).__name__}: {ex}"
            brief = brief[:300]
            st = RUNTIME.get(character.name) or {"calls": 0, "fallbacks": 0}
            note_runtime(character.name, mode="mock", reason="call_failed", error=brief,
                         model=self.model, base_url=self.base_url,
                         calls=int(st.get("calls", 0)),
                         fallbacks=int(st.get("fallbacks", 0)) + 1,
                         latency=round(time.time() - t0, 2))
            RECENT_CALLS.append({"ts": time.time(), "name": character.name, "ok": False,
                                 "model": self.model,
                                 "latency": round(time.time() - t0, 2),
                                 "actions": 0, "error": brief})
            log.warning("[LLM] %s 调用失败（%s @ %s），已降级 Mock：%s",
                        character.name, self.model, self.base_url, brief)
            print(f"[LLM] {character.name} 调用失败（{self.model} @ {self.base_url}）"
                  f"，已降级 Mock：{brief}", flush=True)
            mock = MockLLM()
            return await mock.decide(character, observation, tools)

    async def evaluate(self, character: Character, world_context: str) -> str:
        """游戏结束后的复盘：让该角色用自然语言评价自己与（部分）对手。

        不强制评价所有人，也不必客套——按它自己的视角写即可（含对他人的真实看法、
        对自己决策的反思、对胜负的理解）。返回纯文本内容。
        """
        system = (
            f"你是虚拟世界中的 AI 角色 {character.name}（{character.camp} 阵营，模型 {character.model}）。"
            f"现在本局已经结束，下面是这一局的终态摘要（仅客观事实，不含你的看法）：\n\n"
            f"{world_context}\n\n"
            f"请用第一人称写一段「终局复盘」，包含：① 你这局的总体策略与自我定位；"
            f"② 你对自己关键决策（结盟/背叛/囤积/出手时机等）的评价；"
            f"③ 你对若干名对手（不必是全部）的真实看法——可以坦诚、可以带情绪，不必客套；"
            f"④ 如果重来你会怎么调整。200~400 字，直接写正文，不要使用任何工具、不要输出 JSON。"
        )
        user = "请开始你的终局复盘。"
        t0 = time.time()
        try:
            resp = await self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}],
                temperature=0.95,
            )
            text = (resp.choices[0].message.content or "").strip()
            latency = round(time.time() - t0, 2)
            note_runtime(character.name, mode="live", reason="evaluate", error=None,
                         model=self.model, base_url=self.base_url,
                         calls=1, fallbacks=0, latency=latency, actions=0)
            RECENT_CALLS.append({"ts": time.time(), "name": character.name, "ok": True,
                                 "model": self.model, "latency": latency, "actions": 0,
                                 "error": None, "eval": True})
            return text
        except Exception as ex:
            brief = f"{type(ex).__name__}: {ex}"
            brief = brief[:300]
            log.warning("[LLM] %s 评价调用失败（%s @ %s）：%s，已降级占位",
                       character.name, self.model, self.base_url, brief)
            note_runtime(character.name, mode="mock", reason="eval_failed", error=brief,
                         model=self.model, base_url=self.base_url,
                         calls=0, fallbacks=1, latency=round(time.time() - t0, 2))
            return f"（评价生成失败：{brief}）"


class LLMFactory:
    def __init__(self) -> None:
        self._cache: Dict[str, object] = {}

    def reset_cache(self) -> None:
        """配置面板保存新 Key 后调用，让下一次决策使用新凭据。"""
        self._cache.clear()

    def get(self, character: Character):
        if is_force_mock():
            note_runtime(character.name, mode="mock", reason="force_mock",
                         error=None, model=character.model)
            return MockLLM()
        camp_info = CAMPS.get(character.camp, {})
        # 优先使用角色自带配置（前端角色详情里可填写），缺省回退到阵营默认 / 环境变量
        custom = bool((character.api_key or "").strip()
                      or (character.api_base_url or "").strip())
        base_url = ((character.api_base_url or "").strip()
                    or camp_info.get("base_url", "https://api.openai.com/v1"))
        key = ((character.api_key or "").strip()
               or os.environ.get(camp_info.get("key_env", "") or "", ""))
        model = ((character.model or "").strip()
                 or camp_info.get("model", ""))
        if not key:
            note_runtime(character.name, mode="mock", reason="no_api_key",
                         error=None, model=model, base_url=base_url)
            return MockLLM()
        cache_key = ("char:" + character.name) if custom else ("camp:" + character.camp)
        if cache_key not in self._cache:
            try:
                self._cache[cache_key] = OpenAICompatClient(
                    model=model, base_url=base_url, api_key=key,
                )
            except ImportError as ex:
                # 运行环境没装 openai SDK：明确记录原因并降级，避免整回合直接崩掉
                note_runtime(character.name, mode="mock", reason="sdk_missing",
                             error=f"未安装 openai 包（{ex}），请 pip install openai",
                             model=model, base_url=base_url)
                log.error("[LLM] 缺少 openai SDK，%s 降级 Mock：%s", character.name, ex)
                print(f"[LLM] 缺少 openai SDK，{character.name} 降级 Mock。"
                      f"请执行：pip install openai", flush=True)
                return MockLLM()
        return self._cache[cache_key]
