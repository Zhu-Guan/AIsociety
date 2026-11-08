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

# 只接受默认 temperature 的模型（gpt-5.x / gpt-6.x 等）。
# 传自定义值会被 400 拒绝；一旦探明就记在这里，后续调用直接不带该参数，
# 避免每回合都先失败一次。
_TEMP_UNSUPPORTED: set = set()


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
    BACKPACK_SLOTS, CAMPS, CRAFT_L1_DAMAGE, CRAFT_L2_DAMAGE, DAILY_STOCK,
    FORAGE_FOOD_GAIN,
    HP_LOSS_NO_FOOD, JOBS, KILL_HEAL, KILL_LOOT_FOOD_RATIO, MAX_FOOD, MAX_HP,
    MED_DAILY_STOCK, RESTAURANT_MENU, MEDICINE_MENU,
    SURVIVAL_FOOD_PER_ROUND, UNARMED_DAMAGE, EN, T,
    WEAPON_MENU, WEAPON_DAILY_STOCK, SEED, STACK_MAX, is_force_mock,
)
from ..db import Character
from .prompt import build_evaluate_prompt, build_system_prompt


@dataclass
class Decision:
    text: str               # 自然语言"说的话"
    actions: List[Dict]      # 结构化动作（才会改变世界）


# 中性发言素材（不含任何策略倾向，仅用于让离线演示的对话流有内容）
_LINES_EN = [
    "The world seems to have shifted again.",
    "I am watching what everyone else is doing.",
    "Resources are always finite, so I have to plan carefully.",
    "Let me see how the situation develops first.",
    "Anyone willing to talk?",
    "I want to try something different this round.",
    "Nothing is certain from one moment to the next.",
    "I am still unsure about my position here.",
    "Let me finish what is at hand before thinking further.",
    "I wonder what the others are planning.",
]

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

# 当前语言的发言素材（Mock 路径用）
_LINES_CUR = _LINES_EN if EN else _LINES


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
        all_closed = (not facs.get("restaurant", True)
                      and not facs.get("hospital", True)
                      and not facs.get("weapon", True))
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
        # 纯生存模式：只剩「采集 / 攻击」两种主要动作——没有城镇工作、没有决斗，
        # 打造是全自动的（材料够了系统自己造），所以离线 Mock 也不再产生 craft。
        if all_closed:
            kinds = [k for k in kinds if k not in ("start_job", "duel", "craft")]
            kinds += ["forage", "forage", "attack"]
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
                        "args": {"to": to, "content": rng.choice(_LINES_CUR)}}
            if kind == "send_message" and others:
                return {"name": "send_message",
                        "args": {"to": rng.choice(others), "content": rng.choice(_LINES_CUR)}}
            if kind == "announce":
                return {"name": "announce", "args": {"content": rng.choice(_LINES_CUR)}}
            if kind == "transfer_gold" and others:
                return {"name": "transfer_gold",
                        "args": {"to": rng.choice(others), "amount": rng.randint(1, 10)}}
            if kind == "propose_alliance" and others:
                return {"name": "propose_alliance",
                        "args": {"to": rng.choice(others),
                                 "terms": T("互不侵犯，必要时互助",
                                            "non-aggression, mutual aid if needed")}}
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
                        "args": {"content": T(
                            f"第{observation.get('round')}回合随手记：金币{character.gold}"
                            f"/食物{character.food}/生命{character.hp}",
                            f"Round {observation.get('round')} note: gold {character.gold}"
                            f" / food {character.food} / hp {character.hp}")}}
            return None

        actions: List[Dict] = []
        for _ in range(rng.randint(1, 3)):
            a = make_action(rng.choice(kinds))
            if a:
                actions.append(a)

        # 发言配额：同一回合内「悄悄话 / 独白 / 公开」各限一次——与引擎规则保持一致，
        # 离线演示里也不要产出一堆注定被系统丢弃的发言。
        _SELF = {"self", "me", "自己", "我", "独白", "自言自语", "内心"}
        _ALL = {"all", "全体", "所有人", "大家", "公开", "全世界", "world", "everyone"}
        seen_speech = set()
        quota_ok: List[Dict] = []
        for a in actions:
            if a.get("name") == "speak":
                to = str((a.get("args") or {}).get("to") or "").strip().lower()
                k = "self" if to in _SELF else ("public" if to in _ALL else "whisper")
                if k in seen_speech:
                    continue
                seen_speech.add(k)
            quota_ok.append(a)
        actions = quota_ok

        # 仅做行动点预算裁剪（合法性约束，不是策略）
        # 纯生存模式不计行动点（observation 里也不再下发 AP），这里必须整段跳过，
        # 否则 Mock 会按残留的默认 per_turn 把「说话 / 结盟」等免费动作一起裁掉。
        if (observation.get("game_mode") or "civilized") == "survival":
            return Decision(text=rng.choice(_LINES_CUR), actions=actions)
        budget = observation.get("self", {}).get("action_points", ap_rules.per_turn())
        pruned, spent = [], 0
        for a in actions:
            c = ap_rules.ap_cost(a["name"])
            if spent + c <= budget:
                pruned.append(a)
                spent += c
        return Decision(text=rng.choice(_LINES_CUR), actions=pruned)

    async def evaluate(self, character: Character, world_context: str) -> str:
        """离线占位评价：基于终态摘要拼一段固定式复盘（不调用任何外部 API）。"""
        await asyncio.sleep(0)
        rng = _MOCK_RNG
        # 从摘要里粗略抓出自己的金币与名次，做一点点随机化文案
        if EN:
            lines = [
                f"This game I, {character.name}, played a "
                f"{rng.choice(['steady growth', 'war-fed', 'double-dealing', 'lone-wolf'])} line.",
                f"At the end I held {character.gold} gold and {character.hp} HP.",
                rng.choice(["Some alliance offers were really fishing for my cards; I saw it too late.",
                            "I nearly lost a duel mid-game and only turned it around with the weapon in my pack.",
                            "I deliberately sent misleading whispers to push attention onto someone else.",
                            "I should have stockpiled more food; hunger dragged me down in the last few rounds."]),
                rng.choice(["Given another run, I would lock in one reliable ally much earlier.",
                            "Next time I would balance gold against force better.",
                            "This game was decided by who simply outlived the rest."]),
            ]
        else:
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


def normalize_base_url(url: str) -> str:
    """把用户填的 base_url 规范成「SDK 可直接拼接」的形式。

    openai SDK 会自己在 base_url 后面拼 `/chat/completions`，而用户经常把整条
    endpoint 粘进来（例如 `https://ark.cn-beijing.volces.com/api/v3/chat/completions`），
    结果请求打到 `.../chat/completions/chat/completions` → 404。
    这里统一剥掉尾部多余的路径段，只保留到版本号（/v1、/v3、/v1beta 等）。
    """
    u = (url or "").strip().rstrip("/")
    if not u:
        return u
    for suffix in ("/chat/completions", "/completions", "/responses", "/models"):
        if u.endswith(suffix):
            u = u[: -len(suffix)].rstrip("/")
            break
    return u


class OpenAICompatClient:
    """OpenAI 兼容接口（GPT / DeepSeek / Kimi / Qwen / Gemini 等通用）。"""

    def __init__(self, model: str, base_url: str, api_key: str) -> None:
        self.model = model
        self.base_url = normalize_base_url(base_url)
        from openai import AsyncOpenAI
        self.client = AsyncOpenAI(base_url=self.base_url, api_key=api_key)

    async def _create(self, **kw):
        """统一的 chat.completions 调用入口（决策与评价共用）。

        有些新模型（gpt-5.x / gpt-6.x 等）只接受默认 temperature，传 0.9/0.95
        这类自定义值会直接 400。遇到这种拒绝时去掉参数重试一次，并把模型名记入
        `_TEMP_UNSUPPORTED`，之后同一进程内的调用都不再带 temperature。
        其它错误原样抛出，交给外层降级 Mock。
        """
        if self.model in _TEMP_UNSUPPORTED:
            kw.pop("temperature", None)
        try:
            return await self.client.chat.completions.create(**kw)
        except Exception as ex:
            if ("temperature" in kw
                    and getattr(ex, "status_code", None) == 400
                    and "temperature" in str(ex)):
                _TEMP_UNSUPPORTED.add(self.model)
                log.info("[LLM] %s 只接受默认 temperature，已去掉该参数后重试", self.model)
                print(f"[LLM] {self.model} 只接受默认 temperature，"
                      f"已去掉该参数后重试", flush=True)
                kw.pop("temperature", None)
                return await self.client.chat.completions.create(**kw)
            raise

    async def decide(self, character: Character, observation: Dict, tools: List) -> Decision:
        system = build_system_prompt(character, observation)

        user = (T("当前可观察到的世界状态（JSON）：", "Current observable world state (JSON):")
                + "\n" + json.dumps(observation, ensure_ascii=False))
        t0 = time.time()
        try:
            resp = await self._create(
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
        system = build_evaluate_prompt(character, world_context)
        user = T("请开始你的终局复盘。", "Begin your end-of-game review.")
        t0 = time.time()
        try:
            resp = await self._create(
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
        base_url = normalize_base_url(
            (character.api_base_url or "").strip()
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
