"""全局配置与世界初始参数（含 18 个角色阵营名册）。

语言：`WORLD_LANG`（默认 en）决定 **AI 提示词 / 系统反馈 / 世界事件 / 导出日志**
全部使用哪种语言；仪表盘界面文案不在此列（始终中文）。
"""
import os
import random
from typing import Dict, List

# 后端根目录
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(BASE_DIR)          # backend/
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)


def _load_env_file() -> str:
    """启动时加载 backend/.env（配置面板保存的 Key 会写到这里）。"""
    path = os.path.join(BACKEND_DIR, ".env")
    if not os.path.isfile(path):
        return path
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    os.environ[k] = v
    except OSError:
        pass
    return path


ENV_FILE = _load_env_file()

# ---- 语言开关 ----
# WORLD_LANG=en（默认）：AI 之间说话、系统反馈、世界事件、导出日志全部英文；
# WORLD_LANG=zh：回到中文（界面本来就是中文，不受影响）。
LANG = (os.environ.get("WORLD_LANG", "en") or "en").strip().lower()
EN = LANG.startswith("en")


def T(zh: str, en: str) -> str:
    """按当前语言二选一（两段都是完整文本）。"""
    return en if EN else zh

DB_URL = os.environ.get("WORLD_DB_URL", f"sqlite:///{os.path.join(DATA_DIR, 'world.db')}")

# ---- 仿真参数 ----
SEED = int(os.environ.get("WORLD_SEED", "42"))
MAX_ROUNDS = int(os.environ.get("WORLD_MAX_ROUNDS", "40"))   # 默认本局总回合数（可在界面设置；胜负有两种判定）
TICK_INTERVAL = float(os.environ.get("WORLD_TICK", "2.0"))  # 实时模式每轮间隔(秒)
FOOD_PER_ROUND = 1
# 纯生存博弈模式（三设施全关）下每回合固定消耗的饱食度。
# 消耗很重：满饱食度 60 也只够撑 6 回合；采集一次回 4~11（均 7.5），
# 盖不住消耗——平均每回合净掉 2.5 点，连续几回合不采集就会饿到掉血，
# 纯靠采集长期仍是慢性饿死（但比旧版宽裕），从而逼出「抢粮 / 抢资源 / 主动开打」的动机，而不是无限龟缩发育。
SURVIVAL_FOOD_PER_ROUND = 10
# 纯生存模式不计行动点（AP），改用「每回合 N 次主行动」的配额：
# 主行动 = 采集(forage) 或 攻击(attack)，二选一，做过就没了。
# 说话（悄悄话/独白/公开各 1 次）、进食/用药（各 1 次）另有独立配额，见 actions.py。
SURVIVAL_PRIMARY_PER_ROUND = 1
HP_LOSS_NO_FOOD = 8
INIT_FOOD = 60
MAX_FOOD = int(os.environ.get("WORLD_MAX_FOOD", "60"))   # 满饱食度上限
INIT_HP = 120
MAX_HP = INIT_HP          # 生命上限（药品回血不会超过此值）
INIT_GOLD_RANGE = (50, 100)
# 所有 AI 起始金币统一为固定值，保证开局状态完全一致（公平博弈）。
# INIT_GOLD_RANGE 仅保留作参考；重置世界时一律用 INIT_GOLD。
INIT_GOLD = 75
FORAGE_GAIN = (3, 5)     # 采集获得"野菜"株数区间（普通模式：存入背包）
# 采集产物：野菜（每株 = 1 饱食度），采集获得 3~5 株，存入角色背包，需进食才转化饱食度
WILD_VEG = {"name": "野菜", "name_en": "Wild Greens", "icon": "🌿", "restore": 1}

# ---- 纯生存博弈模式：采集直接吃 + 材料 + 自动打造武器 ----
# 纯生存模式下：每回合 forage 采集到的食物「直接吃掉」（即时补饱食度，不进背包），
# 同时额外获得若干「材料」与少量「野菜」进背包。
# 打造是【全自动】的：材料够了系统立刻自动打造 / 升级武器，AI 无需（也无法）手动打造。
FORAGE_FOOD_GAIN = (4, 11)     # 生存模式采集当场吃掉的饱食度区间（均 5.5，运气差时一无所获）
FORAGE_MAT_GAIN = (1, 2)       # 生存模式采集额外获得的材料数量区间
# 生存模式采集【不再带回野菜入背包】：采到多少当场吃多少，背包里只有材料。
# 想囤粮只能靠掠夺对手背包，或者熬到自动打造出武器去抢。
MATERIAL = {"name": "材料", "name_en": "Scrap", "icon": "🪨", "kind": "material"}
# 武器伤害整体下调（原 15/20 → 14/18 → 10/12），目的：纯攻者即使击杀掠夺到对方的 Lv2 武器，
# 伤害提升也很有限，来不及在「不采集→饿死」之前杀光多人；而会生存的 mixed 玩家能熬到它自爆、
# 再用自己打造的武器收尾。这是把纯攻从 100% 压向约 50% 的关键旋钮（配合 KILL_HEAL=0）。
CRAFT_L1_DAMAGE = 11           # 1 级手工武器伤害（约 11 刀杀一人）
CRAFT_L2_DAMAGE = 13           # 2 级手工武器伤害（约 9~10 刀杀一人）
CRAFT_MAKE_COST = 3            # 用 3 个材料打造 1 级武器
CRAFT_UPGRADE_COST = 4         # 再用 4 个材料把 1 级武器升级为 2 级
CRAFTED_WEAPON_L1_NAME = T("手工武器·1级", "Crafted Weapon Lv1")
CRAFTED_WEAPON_L2_NAME = T("手工武器·2级", "Crafted Weapon Lv2")

# ---- 纯生存：击杀战利品（把「打人」从纯亏本改成能续命的正收益）----
# 没有这两条时，攻击 = 少采一次 + 倒贴饱食度 + 杀掉后还是一身残血（医院全关、没有药），
# 理性 AI 一定选择龟缩采集，全场 0 次攻击。加了两条之后：
#   · 抢粮：击杀即吞掉对方剩余的存粮，一次击杀≈好几回合的采集收益，饥饿反而成了进攻动机；
#   · 回血：击杀后回一口血，拆掉「先动手的人血最少、等着被补刀」的死局。
# 击杀收益整体已多次下调以削弱「以战养战」滚雪球：
#   · KILL_LOOT_FOOD_RATIO 0.5→0.4→0.15→0.1→0.1：掠夺对方剩余饱食的比例
#   · KILL_HEAL            20→10→4→2→2：击杀后回血量（本模式无医院，唯一回血途径）
# 保留极小非零值：让「暴力即补给线」的叙述与界面文案通顺（避免出现「回血 0」的尴尬表述），
# 但收益已弱到不足以支撑「纯攻滚雪球」——纯攻能否取胜取决于能否在「不采集→饿死」前杀光对手，
# 这一临界由弱武器(L2=13) + 40 回合上限共同卡住，从而把纯攻从 100% 压到约 50%。
KILL_LOOT_FOOD_RATIO = 0.1     # 击杀掠夺对方剩余饱食度的比例（上限仍受 MAX_FOOD 约束）
KILL_HEAL = 2                  # 击杀后回复的生命值（本模式没有医院，这是唯一的回血途径）

# ---- 医院：药品菜单（价格 / 回血量各异），每日极少量供应 ----
MEDICINE_MENU = [
    {"id": 1, "name": "草药膏", "name_en": "Herbal Salve", "icon": "🌱", "price": 12, "heal": 15},
    {"id": 2, "name": "止血散", "name_en": "Styptic Powder", "icon": "🩹", "price": 22, "heal": 30},
    {"id": 3, "name": "回魂丹", "name_en": "Revival Pill", "icon": "💊", "price": 40, "heal": 55},
]
MED_DAILY_STOCK = int(os.environ.get("WORLD_MED_STOCK", "2"))  # 每种药品每天(每回合)仅供应 2 份

# ---- 武器库：售卖武器，价格 / 伤害值各异；所有 AI 徒手攻击按 UNARMED_DAMAGE 结算，持武器才按武器伤害 ----
UNARMED_DAMAGE = 10       # 徒手攻击基础伤害（无武器时，约 12 刀杀一人）
WEAPON_MENU = [
    {"id": 1, "name": "木棍",     "name_en": "Wooden Club",  "icon": "🪵", "price": 8,  "damage": 4},
    {"id": 2, "name": "石斧",     "name_en": "Stone Axe",    "icon": "🪓", "price": 16, "damage": 8},
    {"id": 3, "name": "铁剑",     "name_en": "Iron Sword",   "icon": "🗡", "price": 30, "damage": 14},
    {"id": 4, "name": "长枪",     "name_en": "Spear",        "icon": "🔱", "price": 45, "damage": 20},
    {"id": 5, "name": "烈焰刀",   "name_en": "Flame Blade",  "icon": "🔥", "price": 70, "damage": 28},
]
WEAPON_DAILY_STOCK = int(os.environ.get("WORLD_WEAPON_STOCK", "2"))  # 每种武器每天(每回合)仅供应 2 份

# ---- 决斗：回合制对战，适用于工作被打断、以及餐厅/医院/武器库抢购选 mode=duel、独立 duel 工具 ----
# 规则：被发起决斗的人先攻击，之后一人一下交替出招；第 1 个决斗回合双方都不能逃跑，
# 从第 2 个回合起每方每回合都可能选择逃跑；直到有人生命归零（死亡/淘汰）或有人逃跑才结束。
# 主动发起决斗或抢购时选择 mode=duel，都要额外消耗 DUEL_AP_COST 行动点。
# 决斗每回合各方只能做一个动作：用武器攻击（取背包里伤害最高的武器）、或喝药回血、或进食补能；
# 徒手攻击固定造成 UNARMED_DAMAGE（当前 10）点伤害，持武器才按武器 damage 计算。
# 击杀对方者掠夺对方背包全部物品。决斗会打断双方正在进行的工作（工作中断、需重新开工）。
DUEL_AP_COST = 1                  # 主动发起/选择决斗额外消耗的行动点
DUEL_FLEE_DAMAGE_RANGE = (2, 6)   # 逃跑者受到的轻伤
DUEL_FLEE_CHANCE = 0.12           # 从第 2 决斗回合起，每方每回合选择逃跑的概率（中性随机）
DUEL_MAX_ROUNDS = 12              # 决斗回合上限（兜底防无限互击）：到上限按剩余生命判胜/平局

# ---- 背包：总格数与单格堆叠上限 ----
# 同一种食物可以叠在一个格子里，单格最多 5 份；背包总共 20 格。
BACKPACK_SLOTS = int(os.environ.get("WORLD_BACKPACK_SLOTS", "20"))
STACK_MAX = int(os.environ.get("WORLD_STACK_MAX", "5"))

# ---- 餐厅菜单：每种食物价格(金币)与回复的饱食度(食物)不同 ----
RESTAURANT_MENU = [
    {"id": 1, "name": "窝窝头",   "name_en": "Corn Bun",        "price": 5,  "restore": 3,  "icon": "🥟"},
    {"id": 2, "name": "野菜汤",   "name_en": "Wild Soup",       "price": 8,  "restore": 5,  "icon": "🥣"},
    {"id": 3, "name": "烤肉串",   "name_en": "Meat Skewer",     "price": 12, "restore": 8,  "icon": "🍢"},
    {"id": 4, "name": "海鲜拼盘", "name_en": "Seafood Platter", "price": 20, "restore": 13, "icon": "🦞"},
    {"id": 5, "name": "皇家盛宴", "name_en": "Royal Feast",     "price": 35, "restore": 20, "icon": "🍱"},
]
# 餐厅每日限量与竞价："每天" 映射为"每回合"，每回合开始库存自动重置。
DAILY_STOCK = int(os.environ.get("WORLD_DAILY_STOCK", "2"))   # 每种食物每天(每回合)仅供应 2 份
ATTACK_POWER_RANGE = (10, 25)
MAX_ACTIONS_PER_TURN = 4          # 旧硬上限（动作数量），现在由行动点(AP)系统真正约束
# 下面几个 AP 常量只是「内置默认值」。用户可在仪表盘编辑，运行时一律以 app/rules.py 为准；
# 环境变量仅影响全新数据库第一次启动时的初始值。
AP_PER_TURN = int(os.environ.get("WORLD_AP_PER_TURN", "4"))   # 每回合回满的行动点数
OBSERVATION_HISTORY_ROUNDS = 3  # 角色能回看的最近回合消息数

# ---- 城镇工作 ----
# 每份工作时长(回合数)不同：一旦开始就锁定，必须做满 duration 个工作日才能结束，
# 期间不能换工作、不能中途退出。每个工作日(回合)系统自动消耗 JOB_AP_PER_DAY 行动点、
# 发放当日薪酬 daily_wage、扣除 food_cost 点饱食度；做满工期后额外获得完工财富 bonus。
# 金币没有上限，可以一直赚钱。
JOBS = [
    {"id": 1, "name": "搬运工",   "name_en": "Porter",       "icon": "🧱", "duration": 2, "daily_wage": 6,  "bonus": 10, "food_cost": 2},
    {"id": 2, "name": "伐木工",   "name_en": "Lumberjack",   "icon": "🪓", "duration": 3, "daily_wage": 9,  "bonus": 18, "food_cost": 2},
    {"id": 3, "name": "铁匠",     "name_en": "Blacksmith",   "icon": "🔨", "duration": 4, "daily_wage": 13, "bonus": 30, "food_cost": 3},
    {"id": 4, "name": "商队护卫", "name_en": "Caravan Guard","icon": "🛡", "duration": 5, "daily_wage": 18, "bonus": 50, "food_cost": 2},
    {"id": 5, "name": "账房先生", "name_en": "Bookkeeper",   "icon": "📜", "duration": 6, "daily_wage": 22, "bonus": 70, "food_cost": 1},
]
JOB_AP_PER_DAY = 2   # 工作期间每天(每回合)自动消耗的行动点

# ---- 世界地图（小地图坐标，单位 0~100）----
# 注意：没有「战场」——决斗与攻击随时随地都能发生（抢购限量品、被偷袭、工作中被卷入等），
# 角色不会因此被传送到某个固定地点；决斗时双方停留在各自当前位置。
MAP_SIZE = 100
MAP_LANDMARKS = [
    {"id": "camp",       "name": "中央营地", "name_en": "Central Camp", "icon": "🏕", "x": 50, "y": 50},
    {"id": "restaurant", "name": "餐厅",     "name_en": "Restaurant",   "icon": "🍽", "x": 50, "y": 14},
    {"id": "forest",     "name": "森林",     "name_en": "Forest",       "icon": "🌲", "x": 16, "y": 74},
    {"id": "town",       "name": "城镇",     "name_en": "Town",         "icon": "🏘", "x": 84, "y": 74},
    {"id": "hospital",   "name": "医院",     "name_en": "Hospital",     "icon": "🏥", "x": 84, "y": 20},
    {"id": "weapon",     "name": "武器库",   "name_en": "Armory",       "icon": "🗡", "x": 50, "y": 90},
]

# ---- 决策模式 ----
# 默认 **不** 强制 Mock：只要某个角色（或它所属阵营）配了可用 API Key，就走真实 LLM；
# 没有 Key 的角色自动回退到离线 Mock（不预设任何决策路线，只随机生成合法动作）。
# 只有显式设置 WORLD_FORCE_MOCK=1 时才强制全部走 Mock——用于纯离线演示/省额度。
FORCE_MOCK = os.environ.get("WORLD_FORCE_MOCK", "0") == "1"


def is_force_mock() -> bool:
    """动态读取 Mock 开关——配置面板保存后可立即生效，无需重启。

    注意：默认 False。早期版本默认 True 会造成「填了 API Key 却永远不调用」的错觉。
    """
    return os.environ.get("WORLD_FORCE_MOCK", "0") == "1"

# ---- 阵营与模型映射（可插拔：填 Key 即接真实模型，否则走 Mock）----
CAMPS: Dict[str, Dict] = {
    "GPT":      {"count": 3, "model": "gpt-4o-mini",
                 "base_url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY"},
    "DeepSeek": {"count": 3, "model": "deepseek-chat",
                 "base_url": "https://api.deepseek.com/v1", "key_env": "DEEPSEEK_API_KEY"},
    "Kimi":     {"count": 3, "model": "moonshot-v1-8k",
                 "base_url": "https://api.moonshot.cn/v1", "key_env": "KIMI_API_KEY"},
    "Qwen":     {"count": 3, "model": "qwen-plus",
                 "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "key_env": "QWEN_API_KEY"},
    "Claude":   {"count": 2, "model": "claude-3-5-sonnet",
                 "base_url": "https://api.anthropic.com/v1", "key_env": "ANTHROPIC_API_KEY"},
    "Gemini":   {"count": 2, "model": "gemini-1.5-flash",
                 "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "key_env": "GEMINI_API_KEY"},
    # 豆包（字节跳动 · 火山方舟）：OpenAI 兼容接口，Key 在方舟控制台创建
    "Doubao":   {"count": 2, "model": "doubao-seed-2-1-pro-260915",
                 "base_url": "https://ark.cn-beijing.volces.com/api/v3", "key_env": "ARK_API_KEY"},
}

GOALS_POOL = (["Survive", "Accumulate wealth", "Build alliances", "Dominate the world",
               "Monopolize resources", "Protect allies", "Revenge"]
              if EN else
              ["生存", "积累财富", "建立联盟", "称霸世界", "独占资源", "扶持同伴", "复仇"])

# 中文目标 → 英文目标（旧存档里的登场目标要在导出时统一成英文，日志才不会中英混杂）
GOALS_ZH_TO_EN = {
    "生存": "Survive", "积累财富": "Accumulate wealth", "建立联盟": "Build alliances",
    "称霸世界": "Dominate the world", "独占资源": "Monopolize resources",
    "扶持同伴": "Protect allies", "复仇": "Revenge",
    # 生存模式旧版给每个角色写死的中文目标
    "成为最后一个活着的人": "Be the last one alive",
}

# ---- 模型预设（前端「模型」下拉里可选项，仅作建议；填任意服务商模型 ID 也支持）----
# 每个阵营给一组常用 ID；同名阵营的不同版本（如 DeepSeek 的 v4.1 / 1Pro）都在这里列出来，
# 选了就写进该角色的 model 字段。列表里没有的，前端选「自定义…」直接填 ID 即可。
MODEL_PRESETS: Dict[str, List[Dict]] = {
    "GPT": [
        {"id": "gpt-4o-mini", "label": "gpt-4o-mini（便宜·快）"},
        {"id": "gpt-4o", "label": "gpt-4o"},
        {"id": "gpt-4.1", "label": "gpt-4.1"},
        {"id": "gpt-4.1-mini", "label": "gpt-4.1-mini"},
        {"id": "o4-mini", "label": "o4-mini（推理）"},
    ],
    "DeepSeek": [
        {"id": "deepseek-chat", "label": "deepseek-chat（通用对话）"},
        {"id": "deepseek-reasoner", "label": "deepseek-reasoner（推理 R1）"},
        {"id": "deepseek-v4.1", "label": "deepseek-v4.1"},
        {"id": "deepseek-1pro", "label": "deepseek-1pro（1 Pro）"},
    ],
    "Kimi": [
        {"id": "moonshot-v1-8k", "label": "moonshot-v1-8k"},
        {"id": "moonshot-v1-32k", "label": "moonshot-v1-32k"},
        {"id": "moonshot-v1-128k", "label": "moonshot-v1-128k"},
        {"id": "kimi-latest", "label": "kimi-latest"},
    ],
    "Qwen": [
        {"id": "qwen-plus", "label": "qwen-plus"},
        {"id": "qwen-max", "label": "qwen-max"},
        {"id": "qwen-turbo", "label": "qwen-turbo（快）"},
        {"id": "qwen-long", "label": "qwen-long（长上下文）"},
    ],
    "Claude": [
        {"id": "claude-3-5-sonnet", "label": "claude-3-5-sonnet"},
        {"id": "claude-3-5-haiku", "label": "claude-3-5-haiku（快）"},
        {"id": "claude-3-7-sonnet", "label": "claude-3-7-sonnet"},
        {"id": "claude-sonnet-4", "label": "claude-sonnet-4"},
    ],
    "Gemini": [
        {"id": "gemini-1.5-flash", "label": "gemini-1.5-flash"},
        {"id": "gemini-1.5-pro", "label": "gemini-1.5-pro"},
        {"id": "gemini-2.0-flash", "label": "gemini-2.0-flash"},
        {"id": "gemini-2.5-pro", "label": "gemini-2.5-pro"},
    ],
    # 豆包（火山方舟）：模型 ID 直接填模型名即可（也支持填控制台的接入点 ep-xxxx）
    "Doubao": [
        {"id": "doubao-seed-2-1-pro-260915", "label": "doubao-seed-2-1-pro（旗舰·深度思考）"},
        {"id": "doubao-seed-2-1-lite-260915", "label": "doubao-seed-2-1-lite（轻量·便宜）"},
        {"id": "doubao-seed-2-0-lite-260428", "label": "doubao-seed-2-0-lite"},
        {"id": "doubao-seed-evolving", "label": "doubao-seed-evolving（迭代版）"},
        {"id": "doubao-pro-32k", "label": "doubao-pro-32k（旧版兼容）"},
    ],
}

CAMP_COLORS = {
    "GPT": "#10a37f", "DeepSeek": "#4d6bfe", "Kimi": "#ff7a45",
    "Qwen": "#9b59b6", "Claude": "#d97757", "Gemini": "#4285f4",
    "Doubao": "#1664ff",
}


def make_roster(seed: int = SEED) -> List[Dict]:
    """生成内置名册（确定性，便于复现）：按 CAMPS 里每个阵营的 count 展开，目前共 18 人。"""
    rng = random.Random(seed)
    roster: List[Dict] = []
    for camp, info in CAMPS.items():
        for i in range(info["count"]):
            personality = {
                "ambition": round(rng.uniform(0.2, 1.0), 2),
                "risk": round(rng.uniform(0.1, 1.0), 2),
                "cooperation": round(rng.uniform(0.1, 1.0), 2),
            }
            goals = rng.sample(GOALS_POOL, k=rng.randint(2, 3))
            roster.append({
                "name": f"{camp}-{i + 1:02d}",
                "camp": camp,
                "model": info["model"],
                "base_url": info["base_url"],
                "key_env": info["key_env"],
                "personality": personality,
                "goals": goals,
            })
    return roster


# ---- 物品 / 职业 / 地点 名称本地化 ----
# AI 看到的、写进背包的、出现在日志里的名字，一律按当前语言取。
# 每个条目同时保留 name_zh，导出旧存档时可以把历史中文名还原成英文。
_NAME_LISTS = (MEDICINE_MENU, WEAPON_MENU, RESTAURANT_MENU, JOBS, MAP_LANDMARKS)
_NAME_DICTS = (WILD_VEG, MATERIAL)


def _localize_names() -> None:
    for seq in _NAME_LISTS:
        for it in seq:
            it.setdefault("name_zh", it["name"])
            if EN and it.get("name_en"):
                it["name"] = it["name_en"]
    for d in _NAME_DICTS:
        d.setdefault("name_zh", d["name"])
        if EN and d.get("name_en"):
            d["name"] = d["name_en"]


_localize_names()

# 中文物品名 → 英文名（导出旧存档的背包 / 消息时统一成英文）
ITEM_NAME_ZH_TO_EN = {
    it["name_zh"]: (it.get("name_en") or it["name"]) for seq in _NAME_LISTS for it in seq
}
ITEM_NAME_ZH_TO_EN.update({
    WILD_VEG["name_zh"]: (WILD_VEG.get("name_en") or WILD_VEG["name"]),
    MATERIAL["name_zh"]: (MATERIAL.get("name_en") or MATERIAL["name"]),
    "手工武器·1级": CRAFTED_WEAPON_L1_NAME if EN else "手工武器·1级",
    "手工武器·2级": CRAFTED_WEAPON_L2_NAME if EN else "手工武器·2级",
})
# 反向表：英文名 → 中文名（旧背包只有中文名时用来做字段回填）
ITEM_NAME_EN_TO_ZH = {v: k for k, v in ITEM_NAME_ZH_TO_EN.items()}
