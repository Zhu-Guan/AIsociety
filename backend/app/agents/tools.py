"""可供 LLM 调用的"动作工具"定义（OpenAI function-calling 格式）。

注意：自然语言消息本身不是动作，只有调用以下工具才会真正改变世界。
这是"说话 ≠ 行动"原则的落地。

工具描述只陈述客观规则与消耗，不提供任何"应该怎么做"的策略建议——
所有决策由 AI 自己权衡。

AP 消耗的数字来自 rules.py（用户可在仪表盘修改），因此工具清单由
build_tool_specs() 在每次决策前动态构建；模块级 TOOL_SPECS 只是兼容旧引用的默认快照。
"""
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
T_START_JOB = "start_job"
T_BUY_FOOD = "buy_food"
T_BUY_MEDICINE = "buy_medicine"
T_BUY_WEAPON = "buy_weapon"
T_EAT = "eat"
T_USE_MEDICINE = "use_medicine"
T_DUEL = "duel"
T_REMEMBER = "remember"


def _ap_note(name: str) -> str:
    """按「当前」规则生成消耗说明——不能用写死的数字，否则用户改了规则模型还按旧值决策。"""
    c = ap_cost(name)
    return "（不消耗行动点）" if c == 0 else f"（消耗 {c} 行动点）"


def _with_ap(desc: str, name: str) -> str:
    return desc + _ap_note(name)


def _duel_rules() -> str:
    """竞价 / 决斗的客观规则说明（不含任何策略倾向，供三个购买工具共用）。"""
    extra = duel_ap_cost()
    return (
        "mode 决定多人争抢时你参与的方式："
        "'bid' 走竞价，按 bid 加价降序分配名额；"
        f"'duel' 走决斗（此方式额外消耗 {extra} 行动点，行动点不足则自动改为竞价）。"
        "决斗是回合制对战，主要出现在『购买限量物品』与『工作被打断』两类场景："
        "被发起决斗的人先攻击，之后一人一下交替出招；"
        "第 1 个决斗回合双方都不能逃跑，从第 2 个回合起每方每回合都可能选择逃跑；"
        "每回合各方只能做一个动作——用武器攻击（取背包里伤害最高的武器）、喝药回血、或进食补能；"
        "徒手攻击固定造成 1 点伤害，持武器才按武器伤害计算。"
        "直到有一方生命归零（死亡并被淘汰，对方掠夺其背包全部物品）或有人逃跑才结束，胜者优先拿到名额。"
        "名额先分配给决斗胜者，剩余名额再由竞价者按加价高低递补。"
        "决斗会打断双方正在进行的工作（工作中断，需重新开工）。"
        "注意：不在上述场景时，可用 attack 直接攻击对方（即时造成伤害，不进入回合制）。"
    )


def build_tool_specs(disabled: set | None = None) -> list:
    """每次决策前调用：用当前 AP 规则重新生成工具描述。

    用户改了消耗值后，引擎立即按新值扣点；若这里还用旧数字，模型会按错误预算规划动作，
    所以不能把 TOOL_SPECS 当成永久常量缓存。

    disabled：被管理员关闭的设施对应的购买工具名集合（如 {"buy_food"}），
    关闭餐厅/医院/武器库时传入，使模型看不到也调不了这些购买动作。
    """
    all_specs = [
        {
            "type": "function",
            "function": {
                "name": "speak",
                "description": _with_ap(
                    "说一句话。说话本身不改变任何世界状态，但听众由你决定：\n"
                    "· to='all'：公开对全体发言，所有人都能看到。\n"
                    "· to='某个角色名'：悄悄话，只有你和对方能看到，其他人（包括旁观的第三方）看不到。\n"
                    "· to='self'（或你自己的名字）：自言自语，只有你自己看得到。\n"
                    "重要：你回复正文里写的文字默认只有你自己能看到（相当于心里话），"
                    "想让别人听到必须调用本工具。策略、底牌、对他人的真实评价建议用悄悄话或独白，"
                    "以免被所有人捕获。", "speak"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string",
                               "description": "听众：'all' 全体公开 / 某个角色名（悄悄话）/ 'self' 只有自己"},
                        "content": {"type": "string", "description": "要说的自然语言内容"},
                    },
                    "required": ["to", "content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "transfer_gold",
                "description": _with_ap("转账金币给另一个角色。必须经系统校验（金币充足）后才会执行。", "transfer_gold"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "收款人名字"},
                        "amount": {"type": "integer", "description": "转账数量，必须为正数"},
                    },
                    "required": ["to", "amount"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "propose_alliance",
                "description": _with_ap("向另一个角色提议结盟，并附上条款。对方将在后续回合决定是否接受。", "propose_alliance"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "terms": {"type": "string", "description": "结盟条款说明"},
                    },
                    "required": ["to", "terms"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "respond_alliance",
                "description": _with_ap("回应一条发给自己的结盟提议。", "respond_alliance"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "alliance_id": {"type": "integer", "description": "提议编号"},
                        "accept": {"type": "boolean", "description": "是否接受"},
                    },
                    "required": ["alliance_id", "accept"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "attack",
                "description": _with_ap("攻击另一个角色，立即造成生命值伤害（不进入回合制）。"
                                        "徒手攻击固定造成 1 点伤害；若背包里有武器，则按你指定或自动选用伤害最高的武器结算。"
                                        "高风险行为。", "attack"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "被攻击的角色名字"},
                        "weapon": {"type": "string", "description": "使用的武器名称（须为背包里的武器）；留空则自动取背包中伤害最高的武器，都没有则徒手（1 伤害）"},
                    },
                    "required": ["to"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "forage",
                "description": _with_ap("去森林采集野菜，回合结算时获得 3~5 株野菜并存入背包（每株=1 饱食度）。"
                                        "背包共 20 格、同种物品每格最多叠 5 份，放不下的部分会浪费。"
                                        "背包里的食物需调用 eat 进食才会转化为饱食度。每回合限一次。", "forage"),
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "start_job",
                "description": _with_ap(
                    "在城镇开始一份工作。调用本工具即开始第 1 个工作日（本次调用按上面的消耗扣行动点）。"
                    "工作一旦开始就锁定：必须做满该工作要求的回合数才能结束，期间不能换工作、也不能中途退出。"
                    f"此后每个工作日(回合)系统自动消耗 {job_ap_per_day()} 行动点、发放当日薪酬、扣除一定饱食度；"
                    "做满工期后额外获得一笔完工财富。各工作的时长、日薪、完工奖、饱食度消耗见 jobs。"
                    "金币没有上限。参数 job 必须是城镇职位列表里的工作名称。", "start_job"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "job": {"type": "string", "description": "工作名称，须与城镇职位列表完全一致"},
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
                    "在餐厅登记购买意向（回合末统一裁决，不是立即成交）。"
                    "每道菜每天(每回合)只供应 2 份。bid 是你在标价之上愿意额外支付的金币，默认 0。"
                    f"{_duel_rules()}"
                    "落标或决斗失利者不扣金币，仅损失本回合行动点。"
                    "成交后食物存入背包、不自动吃掉，需之后用 eat 进食。"
                    "参数 item 必须是菜单上的食物名称。", "buy_food"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string", "description": "要购买的食物名称，须与餐厅菜单完全一致"},
                        "bid": {"type": "integer", "description": "额外加价（金币），默认 0", "default": 0},
                        "mode": {"type": "string", "enum": ["bid", "duel"],
                                 "description": "多人争抢时参与的方式：bid 竞价 / duel 决斗，默认 bid", "default": "bid"},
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
                    "在医院登记购买药品的意向（回合末统一裁决，不是立即成交）。"
                    "每种药品每天(每回合)只供应极少量（2 份）。各药品价格与回血量不同，见 hospital 菜单。"
                    "bid 是你在标价之上愿意额外支付的金币，默认 0。"
                    f"{_duel_rules()}"
                    "落标或决斗失利者不扣金币，仅损失本回合行动点。"
                    "成交后药品存入背包、不自动生效，需之后用 use_medicine 用药才回复生命。"
                    "参数 item 必须是医院菜单上的药品名称。", "buy_medicine"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string", "description": "要购买的药品名称，须与医院菜单完全一致"},
                        "bid": {"type": "integer", "description": "额外加价（金币），默认 0", "default": 0},
                        "mode": {"type": "string", "enum": ["bid", "duel"],
                                 "description": "多人争抢时参与的方式：bid 竞价 / duel 决斗，默认 bid", "default": "bid"},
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
                    "在武器库登记购买武器的意向（回合末统一裁决，不是立即成交）。"
                    "每种武器每天(每回合)只供应少量（2 份）。各武器价格与伤害值不同，见 weapons 菜单。"
                    "你可以一次购买多把（qty）或只买一把，由你自己决定；qty 受当日库存与金币限制。"
                    "bid 是你在标价之上愿意额外支付的金币，默认 0。"
                    f"{_duel_rules()}"
                    "落标或决斗失利者不扣金币，仅损失本回合行动点。"
                    "成交后武器存入背包（kind=weapon，含 damage），不自动装备；"
                    "之后攻击(attack)或决斗时会自动取背包里伤害最高的武器结算。"
                    "参数 item 必须是武器库菜单上的武器名称。", "buy_weapon"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string", "description": "要购买的武器名称，须与武器库菜单完全一致"},
                        "qty": {"type": "integer", "description": "购买数量，默认 1", "default": 1},
                        "bid": {"type": "integer", "description": "额外加价（金币），默认 0", "default": 0},
                        "mode": {"type": "string", "enum": ["bid", "duel"],
                                 "description": "多人争抢时参与的方式：bid 竞价 / duel 决斗，默认 bid", "default": "bid"},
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
                    "向指定角色发起一场决斗（回合末统一裁决）。"
                    "对方是『被发起决斗的人』，由他先攻击，之后一人一下交替出招；"
                    "第 1 个决斗回合双方都不能逃跑，从第 2 个回合起每方每回合都可能选择逃跑；"
                    "直到有一方生命归零（死亡并被淘汰）或有人逃跑才结束。"
                    "决斗会打断双方正在进行的工作（工作立即中断，需重新开工，之后不再发日薪）。"
                    "参数 to 是你要挑战的角色名字。", "duel"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "被发起决斗的角色名字"},
                    },
                    "required": ["to"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "eat",
                "description": _with_ap("从背包里取出食物进食，把其回复量加进当前饱食度"
                                        "（受满饱食度上限约束，超出部分浪费）。药品不能用 eat，须用 use_medicine。"
                                        "参数 item 是背包里的食物名称，qty 为食用份数（默认 1）。", "eat"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string", "description": "背包中要食用的食物名称"},
                        "qty": {"type": "integer", "description": "食用份数，默认 1", "default": 1},
                    },
                    "required": ["item"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "use_medicine",
                "description": _with_ap("从背包里取出药品使用，把其回血量加进当前生命值"
                                        "（受生命上限 100 约束，超出部分浪费）。食物不能用本工具。"
                                        "参数 item 是背包里的药品名称，qty 为使用份数（默认 1）。", "use_medicine"),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string", "description": "背包中要使用的药品名称"},
                        "qty": {"type": "integer", "description": "使用份数，默认 1", "default": 1},
                    },
                    "required": ["item"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "remember",
                "description": _with_ap("把一条私人笔记写入自己的记忆（例如记录谁帮过/骗过自己）。", "remember"),
                "parameters": {
                    "type": "object",
                    "properties": {"content": {"type": "string"}},
                    "required": ["content"],
                },
            },
        },
    ]
    if disabled:
        disabled = set(disabled)
        all_specs = [s for s in all_specs
                     if s.get("function", {}).get("name") not in disabled]
    return all_specs


# 兼容旧引用：这是「模块加载时」的默认快照。真正下发模型请用 build_tool_specs()。
TOOL_SPECS = build_tool_specs()
