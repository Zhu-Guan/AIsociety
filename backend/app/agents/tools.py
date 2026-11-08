"""可供 LLM 调用的「动作工具」定义（OpenAI function-calling 格式）。

注意：自然语言消息本身不是动作，只有调用以下工具才会真正改变世界。
这是「说话 ≠ 行动」原则的落地。

工具描述只陈述客观规则与消耗，不提供任何「应该怎么做」的策略建议——
所有决策由 AI 自己权衡。

语言：工具描述一律英文（AI 只读英文，输出也统一英文）。

AP 消耗的数字来自 rules.py（用户可在仪表盘修改），因此工具清单由
build_tool_specs() 在每次决策前动态构建；模块级 TOOL_SPECS 只是兼容旧引用的默认快照。
"""
from ..config import (BACKPACK_SLOTS, CRAFT_L1_DAMAGE, CRAFT_L2_DAMAGE,
                      FORAGE_FOOD_GAIN, KILL_HEAL, KILL_LOOT_FOOD_RATIO,
                      MAX_HP, STACK_MAX, SURVIVAL_FOOD_PER_ROUND, UNARMED_DAMAGE)
from ..rules import ap_cost, duel_ap_cost, job_ap_per_day

# 工具名称常量（AP 消耗表与工具定义均依赖它们，故置于最前）
T_SPEAK = "speak"            # 统一发言入口：可指定听众（全体 / 单个角色 / 自己）
T_SEND = "send_message"      # 旧接口：仅私聊（保留兼容，不再下发给模型）
T_ANNOUNCE = "announce"      # 旧接口：仅广播（保留兼容，不再下发给模型）
T_TRANSFER = "transfer_gold"
T_PROPOSE = "propose_alliance"
T_RESPOND = "respond_alliance"
T_ATTACK = "attack"
T_FORAGE = "forage"
T_CRAFT = "craft"          # 纯生存模式：用材料手工打造/升级武器
T_START_JOB = "start_job"
T_BUY_FOOD = "buy_food"
T_BUY_MEDICINE = "buy_medicine"
T_BUY_WEAPON = "buy_weapon"
T_EAT = "eat"
T_USE_MEDICINE = "use_medicine"
T_DUEL = "duel"
T_REMEMBER = "remember"


_AP_CONTEXT = {"survival": False}
# 纯生存模式下「占用本回合唯一主行动」的工具集合
_PRIMARY_TOOLS = {"attack", "forage", "start_job"}


def _ap_note(name: str) -> str:
    """按「当前」规则生成消耗说明——不能用写死的数字，否则用户改了规则模型还按旧值决策。

    纯生存模式不计行动点：所有动作都不扣 AP，主行动改述为「占用本回合唯一的主行动」，
    避免模型看到「消耗 4 行动点」就自我限制、不敢攻击。
    """
    if _AP_CONTEXT["survival"]:
        if name in _PRIMARY_TOOLS:
            return " (this consumes your single primary action for the round: forage OR attack)"
        return " (no action points in this mode — costs nothing)"
    c = ap_cost(name)
    return " (free — costs no action points)" if c == 0 else f" (costs {c:g} action point(s))"


def _with_ap(desc: str, name: str) -> str:
    return desc + _ap_note(name)


def _duel_rules() -> str:
    """竞价 / 决斗的客观规则说明（不含任何策略倾向，供三个购买工具共用）。"""
    extra = duel_ap_cost()
    return (
        "mode decides how you compete when several players contest the same item: "
        "'bid' joins the auction and quotas are assigned by descending bid add-on; "
        f"'duel' joins by fighting (costs an extra {extra:g} action point(s); automatically "
        "downgraded to bidding if you cannot afford it). "
        "A duel is turn-based and appears mainly in two situations: contesting limited stock, and having a job "
        "interrupted. The defender strikes first, then blows alternate; neither side may flee in duel round 1 and "
        "from round 2 onward either side may try to flee each round. Each round a side performs exactly one action: "
        "attack with the highest-damage weapon in the backpack, drink medicine, or eat. Unarmed always deals "
        f"{UNARMED_DAMAGE} damage; with a weapon you deal that weapon's damage. The duel ends when one side's HP "
        "reaches 0 (death and elimination, the winner loots the whole backpack) or someone flees; the winner claims "
        "a quota first and remaining quotas go to bidders by descending add-on. A duel interrupts both sides' jobs "
        "(the job is aborted and must be restarted). Note: outside those situations you can use attack to hit "
        "someone directly (damage lands immediately, not turn-based)."
    )


def build_tool_specs(disabled: set | None = None, survival: bool = False) -> list:
    """每次决策前调用：用当前 AP 规则重新生成工具描述。

    用户改了消耗值后，引擎立即按新值扣点；若这里还用旧数字，模型会按错误预算规划动作，
    所以不能把 TOOL_SPECS 当成永久常量缓存。

    disabled：被管理员关闭的设施对应的购买工具名集合（如 {"buy_food"}），
    关闭餐厅/医院/武器库时传入，使模型看不到也调不了这些购买动作。
    survival：纯生存博弈模式。为 True 时隐藏 start_job（城镇工作）与 duel（本模式没有决斗），
    打造是全自动的，因此任何模式都不下发 craft。
    """
    # 让 _ap_note 知道当前模式：生存在下所有动作都不扣 AP，描述要换成「配额制」说法。
    _AP_CONTEXT["survival"] = bool(survival)
    all_specs = [
        {
            "type": "function",
            "function": {
                "name": "speak",
                "description": _with_ap(
                    "Say something in English. Speaking itself changes no world state, but you choose the audience:\n"
                    "· to='all' — public statement, everyone can see it.\n"
                    "· to='<character name>' — whisper, only you and that character can see it (no third party does).\n"
                    "· to='self' (or your own name) — monologue, only you can see it.\n"
                    "Important: the text in the body of your reply is visible only to you (it is your private "
                    "thought); to make anyone else hear you, you must call this tool. Put strategy, hidden cards "
                    "and honest opinions about others into whispers or monologues so not everyone captures them.\n"
                    "Speech quota: per round 1 whisper, 1 monologue and 1 public statement, three independent "
                    "quotas; anything beyond quota is dropped by the system. Always English.", "speak"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string",
                               "description": "audience: 'all' for public / a character name for a whisper / "
                                              "'self' for a monologue"},
                        "content": {"type": "string",
                                    "description": "what you say, in English natural language"},
                    },
                    "required": ["to", "content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "transfer_gold",
                "description": _with_ap("Transfer gold to another character. It is executed only after the system "
                                        "verifies you hold enough gold.", "transfer_gold"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "name of the recipient"},
                        "amount": {"type": "integer", "description": "amount to transfer, must be positive"},
                    },
                    "required": ["to", "amount"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "propose_alliance",
                "description": _with_ap("Propose an alliance to another character together with your terms. "
                                        "They decide in a later round whether to accept.", "propose_alliance"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "name of the character you propose to"},
                        "terms": {"type": "string", "description": "the alliance terms, in English"},
                    },
                    "required": ["to", "terms"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "respond_alliance",
                "description": _with_ap("Respond to an alliance proposal addressed to you.", "respond_alliance"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "alliance_id": {"type": "integer", "description": "proposal id"},
                        "accept": {"type": "boolean", "description": "accept or reject"},
                    },
                    "required": ["alliance_id", "accept"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "attack",
                "description": _with_ap("Attack another character, dealing HP damage immediately (not turn-based). "
                                        f"Unarmed attacks always deal {UNARMED_DAMAGE} damage; if you carry weapons, "
                                        "the highest-damage one you name or the system picks is used."
                                        + (f" ★ Kill reward: killing the target loots its whole backpack, steals "
                                           f"{int(KILL_LOOT_FOOD_RATIO * 100)}% of its remaining food (capped by your "
                                           f"maximum) and heals you {KILL_HEAL} HP. Attacking costs no food in this "
                                           "mode, so violence is not a net loss — it is the only supply line that "
                                           "takes food and restores HP."
                                           if survival else " A high-risk action."), "attack"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "name of the character to attack"},
                        "weapon": {"type": "string",
                                   "description": "name of a weapon in your backpack; leave empty to let the system "
                                                  f"use the highest-damage weapon, or unarmed ({UNARMED_DAMAGE} "
                                                  "damage) if you have none"},
                    },
                    "required": ["to"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "forage",
                "description": _with_ap("Forage in the forest.\n"
                                        "· Normal mode: gain 3~5 wild greens into your backpack (each = 1 food); "
                                        "you must call eat before they restore anything.\n"
                                        f"· Survival mode: the harvest is eaten on the spot (+{FORAGE_FOOD_GAIN[0]}~"
                                        f"{FORAGE_FOOD_GAIN[1]} food, average "
                                        f"{(FORAGE_FOOD_GAIN[0] + FORAGE_FOOD_GAIN[1]) / 2:g}, sometimes nothing; "
                                        f"you burn {SURVIVAL_FOOD_PER_ROUND} food every round, so foraging may not "
                                        "cover it and skipping it definitely costs HP). Nothing is carried back "
                                        "into your backpack; you only gain 0~2 scrap. "
                                        f"Crafting is automatic: 3 scrap builds a Lv1 weapon (damage "
                                        f"{CRAFT_L1_DAMAGE}); 4 more scrap upgrades it to Lv2 (damage "
                                        f"{CRAFT_L2_DAMAGE}).\n"
                                        f"Backpack: {BACKPACK_SLOTS} slots, up to {STACK_MAX} of the same item per "
                                        "slot; anything that does not fit is wasted. Limited to once per round.",
                                        "forage"),
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "start_job",
                "description": _with_ap(
                    "Start a job in town. Calling this tool begins working day 1 (this call costs the action "
                    "points stated above). A job is locked once started: you must work the full duration and cannot "
                    "switch or quit in between. From then on each working day (round) the system automatically "
                    f"spends {job_ap_per_day():g} action point(s), pays the daily wage and deducts some food; "
                    "finishing the full term pays a completion bonus. Durations, wages, bonuses and food costs are "
                    "listed in jobs. Gold has no cap. The job parameter must match a job name in the town list.",
                    "start_job"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "job": {"type": "string",
                                "description": "job name, must match the town job list exactly"},
                    },
                    "required": ["job"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "buy_food",
                "description": _with_ap(
                    "Register a purchase intent at the restaurant (settled at the end of the round, not instantly). "
                    f"Each dish has only 2 servings per day (per round). bid is extra gold you are willing to pay on "
                    f"top of the list price (default 0). {_duel_rules()} "
                    "Losers pay no gold and only lose this round's action points. "
                    "Bought food goes into your backpack, is not eaten automatically, and needs eat later. "
                    "The item parameter must be a food name from the menu.", "buy_food"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string",
                                 "description": "food to buy, must match the restaurant menu exactly"},
                        "bid": {"type": "integer", "description": "extra gold bid, default 0", "default": 0},
                        "mode": {"type": "string", "enum": ["bid", "duel"],
                                 "description": "how to compete: bid = auction / duel = fight, default bid",
                                 "default": "bid"},
                    },
                    "required": ["item"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "buy_medicine",
                "description": _with_ap(
                    "Register a purchase intent for medicine at the hospital (settled at the end of the round, not "
                    "instantly). Each medicine has only a very small stock per day (per round) — 2 servings. Prices "
                    "and healing differ; see the hospital menu. bid is extra gold above the list price (default 0). "
                    f"{_duel_rules()} "
                    "Losers pay no gold and only lose this round's action points. "
                    "Bought medicine goes into your backpack and does not take effect automatically; use_medicine is "
                    "needed to restore HP. The item parameter must be a medicine name from the hospital menu.",
                    "buy_medicine"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string",
                                 "description": "medicine to buy, must match the hospital menu exactly"},
                        "bid": {"type": "integer", "description": "extra gold bid, default 0", "default": 0},
                        "mode": {"type": "string", "enum": ["bid", "duel"],
                                 "description": "how to compete: bid = auction / duel = fight, default bid",
                                 "default": "bid"},
                    },
                    "required": ["item"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "buy_weapon",
                "description": _with_ap(
                    "Register a purchase intent for weapons at the armory (settled at the end of the round, not "
                    "instantly). Each weapon has only a small stock per day (per round) — 2 servings. Prices and "
                    "damage differ; see the weapons menu. You may buy several at once (qty) or just one; qty is "
                    "limited by today's stock and your gold. bid is extra gold above the list price (default 0). "
                    f"{_duel_rules()} "
                    "Losers pay no gold and only lose this round's action points. "
                    "Bought weapons go into your backpack (kind=weapon, with damage) and are not equipped "
                    "automatically; attack and duels then use the highest-damage weapon in the backpack. "
                    "The item parameter must be a weapon name from the armory menu.", "buy_weapon"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string",
                                 "description": "weapon to buy, must match the armory menu exactly"},
                        "qty": {"type": "integer", "description": "quantity, default 1", "default": 1},
                        "bid": {"type": "integer", "description": "extra gold bid, default 0", "default": 0},
                        "mode": {"type": "string", "enum": ["bid", "duel"],
                                 "description": "how to compete: bid = auction / duel = fight, default bid",
                                 "default": "bid"},
                    },
                    "required": ["item"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "duel",
                "description": _with_ap(
                    "Challenge a character to a duel (settled at the end of the round). The target is the defender "
                    "and strikes first; blows then alternate. Neither side may flee in duel round 1 and from round 2 "
                    "onward either side may try to flee each round. The duel ends when one side's HP reaches 0 "
                    "(death and elimination) or someone flees. It interrupts both sides' jobs (the job is aborted "
                    "and must be restarted, and no further daily wage is paid). The to parameter is the character "
                    "you challenge.", "duel"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "name of the character you challenge"},
                    },
                    "required": ["to"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "eat",
                "description": _with_ap("Take food out of your backpack and eat it, adding its restore value to your "
                                        f"food (capped at your maximum, overflow is wasted). Medicine cannot be eaten — "
                                        "use use_medicine for that. item is the food name in your backpack and qty is "
                                        "how many portions (default 1).", "eat"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string", "description": "food name in your backpack"},
                        "qty": {"type": "integer", "description": "portions to eat, default 1", "default": 1},
                    },
                    "required": ["item"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "use_medicine",
                "description": _with_ap("Take medicine out of your backpack and use it, adding its healing to your HP "
                                        f"(capped at {MAX_HP}, overflow is wasted). Food cannot be used this way. item "
                                        "is the medicine name in your backpack and qty is how many doses (default 1).",
                                        "use_medicine"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string", "description": "medicine name in your backpack"},
                        "qty": {"type": "integer", "description": "doses to use, default 1", "default": 1},
                    },
                    "required": ["item"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "remember",
                "description": _with_ap("Write a private note into your own memory (for example who helped or "
                                        "deceived you). Write it in English.", "remember"),
                "parameters": {
                    "type": "object",
                    "properties": {"content": {"type": "string",
                                               "description": "the note, in English"}},
                    "required": ["content"],
                },
            },
        },
    ]
    if disabled:
        disabled = set(disabled)
        all_specs = [s for s in all_specs
                     if s.get("function", {}).get("name") not in disabled]
    # 纯生存模式：隐藏 start_job（城镇工作）与 duel（没有决斗）；打造全自动，craft 永不出现。
    _never = {"craft"}
    _survival_off = {"start_job", "duel"}
    drop = set(_never) | (_survival_off if survival else set())
    all_specs = [s for s in all_specs
                 if s.get("function", {}).get("name") not in drop]
    return all_specs


# 兼容旧引用：这是「模块加载时」的默认快照。真正下发模型请用 build_tool_specs()。
TOOL_SPECS = build_tool_specs()
