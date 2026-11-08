"""行动点(AP)规则：唯一真相源（服务层）。

用户在仪表盘里改「每回合回满 AP / 各动作消耗 / 决斗附加消耗 / 工作每日消耗」后，
必须同时影响三处，缺一就会出现「界面写 2 点、引擎扣 4 点、模型还以为要 4 点」的错位：

  1. 引擎真正扣点            actions.execute_actions / process_jobs / _register_intent
  2. 下发给模型的工具描述    agents.tools.build_tool_specs()
  3. 系统提示与观察里的规则  agents.llm / engine.world

因此这里集中持有「进程级当前规则」，engine/agents 一律通过访问器读取，
不再各自 import config 里的静态常量。规则以 JSON 存进活跃库 KV 表（随每回合归档进存档），
启动、载入存档、重置世界时都会按下面的语义恢复，保证配置不会被重置清掉。

分层：本模块不依赖任何 HTTP/请求类型；KV 读写委托给 db.py。
"""
from __future__ import annotations

import copy
import math
from typing import Dict

from . import db
from .config import AP_PER_TURN, DUEL_AP_COST, JOB_AP_PER_DAY, MAX_ROUNDS

# 工具名 -> 默认 AP 消耗。用字符串字面量而非 import agents.tools 的常量，
# 避免 tools.py -> rules.py -> tools.py 的循环导入。
DEFAULT_COSTS: Dict[str, int] = {
    "speak": 0,             # 说话（全体/悄悄话/独白），不消耗
    "send_message": 1,      # 旧接口：私聊
    "announce": 1,          # 旧接口：广播
    "remember": 1,
    "respond_alliance": 1,
    "eat": 1,
    "use_medicine": 1,
    "duel": 1,
    "transfer_gold": 2,
    "propose_alliance": 2,
    "forage": 2,
    "start_job": 2,
    "buy_food": 2,
    "buy_medicine": 2,
    "buy_weapon": 2,
    "attack": 4,
}

DEFAULT_RULES: Dict = {
    "per_turn": AP_PER_TURN,
    "duel_ap_cost": DUEL_AP_COST,
    "job_ap_per_day": JOB_AP_PER_DAY,
    "costs": dict(DEFAULT_COSTS),
}

# AP 数值的最小分度：所有消耗/回满值都是 0.2 的整数倍（0 / 0.2 / 0.4 / 1.6 …）。
AP_STEP = 0.2

# 允许的范围：消耗可以为 0（免费动作）；每回合满 AP 下限取一个分度（0.2），
# 太小会导致角色动不了，由使用者自行权衡。上限 20 是 0.2 的整数倍，吸附后不会越界。
_COST_MIN, _COST_MAX = 0, 20
_PER_TURN_MIN, _PER_TURN_MAX = AP_STEP, 20
_SCALAR_KEYS = ("per_turn", "duel_ap_cost", "job_ap_per_day")


def snap_ap(value) -> float:
    """把任意数值吸附到最近的 0.2 档位，消除浮点噪声（0.30000000000000004 → 0.4 的最近档）。

    前端输入框用 step=0.2 只能点出合法档位，但仍可能手输 0.37 这类值；
    与其报「保存失败」让用户猜，不如统一吸附，前后端口径完全一致。
    """
    n = float(value)
    # +1e-9 抵消 0.3/0.2=1.4999999999999998 一类二进制误差，保证四舍五入稳定
    steps = math.floor(n / AP_STEP + 0.5 + 1e-9)
    return round(steps * AP_STEP, 4)


def ap_step() -> float:
    return AP_STEP


def bounds() -> dict:
    """AP 编辑器的合法范围与分度，供 API 下发前端（前端不硬编码）。"""
    return {"cost": [_COST_MIN, _COST_MAX],
            "per_turn": [_PER_TURN_MIN, _PER_TURN_MAX],
            "step": AP_STEP}

_RULES: Dict = copy.deepcopy(DEFAULT_RULES)


# ---------------- 读取（engine / agents / api 只走这几个访问器）----------------
def get_rules() -> dict:
    return copy.deepcopy(_RULES)


def defaults() -> dict:
    return copy.deepcopy(DEFAULT_RULES)


def per_turn() -> float:
    return float(_RULES["per_turn"])


def duel_ap_cost() -> float:
    return float(_RULES["duel_ap_cost"])


def job_ap_per_day() -> float:
    return float(_RULES["job_ap_per_day"])


def ap_cost(tool: str) -> float:
    """取某工具的当前 AP 消耗；未知工具保守按 1 点计。支持小数（如 0.5）。"""
    return float(_RULES["costs"].get(tool, 1))


def ap_cost_map() -> dict:
    return {k: float(v) for k, v in _RULES["costs"].items()}


def _fmt_number(n) -> str:
    """把 AP 数值格式化为干净的字符串：整数去小数，小数最多两位小数且去尾零。"""
    n = float(n)
    if n == int(n):
        return str(int(n))
    return f"{n:.2f}".rstrip("0").rstrip(".")


def ap_summary_text() -> str:
    """给模型看的 AP 规则说明，随用户改动动态生成（按消耗值分组，简洁且准确）。"""
    by: Dict[float, list] = {}
    for name, cost in _RULES["costs"].items():
        by.setdefault(round(float(cost), 2), []).append(name)
    parts = []
    for cost, names in sorted(by.items()):
        parts.append(f"{'/'.join(names)} {'不消耗' if cost == 0 else f'各 {_fmt_number(cost)} 点'}")
    return (
        f"每回合回满 {_fmt_number(per_turn())} 点行动点(AP)，只有调用工具才消耗——" + "；".join(parts) + "；"
        f"抢购选 mode=duel 或主动发起决斗再额外消耗 {_fmt_number(duel_ap_cost())} 点"
        f"（AP 不足则自动改为竞价），工作期间每工作日自动扣 {_fmt_number(job_ap_per_day())} 点；"
        "自然语言发言不消耗 AP。"
    )


def ap_summary_text_en() -> str:
    """英文版 AP 规则说明（WORLD_LANG=en 时下发模型与写入日志）。"""
    by: Dict[float, list] = {}
    for name, cost in _RULES["costs"].items():
        by.setdefault(round(float(cost), 2), []).append(name)
    parts = []
    for cost, names in sorted(by.items()):
        parts.append(f"{'/'.join(names)}: " + ("free" if cost == 0 else f"{_fmt_number(cost)} AP each"))
    return (
        f"{_fmt_number(per_turn())} AP refilled every round, spent only when you call a tool — "
        + "; ".join(parts)
        + f"; choosing mode=duel while bidding, or starting a duel, costs an extra "
          f"{_fmt_number(duel_ap_cost())} AP (automatically downgraded to bidding if AP is short); "
          f"each working day automatically costs {_fmt_number(job_ap_per_day())} AP; "
          "natural-language speech costs no AP."
    )


# ---------------- 校验与写入 ----------------
def _as_number(value, label: str, lo: float, hi: float) -> float:
    """接受 int / float / 数字字符串（含小数），吸附到 0.2 档位并校验 [lo, hi]，返回 float。"""
    if isinstance(value, bool):
        raise ValueError(f"{label} 必须是数字（按 {AP_STEP} 递进，如 0.2 / 0.4 / 1.6）")
    try:
        if isinstance(value, (int, float)):
            n = float(value)
        elif isinstance(value, str) and value.strip() != "":
            n = float(value.strip())
        else:
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError(f"{label} 必须是数字（按 {AP_STEP} 递进，如 0.2 / 0.4 / 1.6）")
    n = snap_ap(n)  # 同时完成 0.2 分度吸附与浮点噪声清理
    if n < lo or n > hi:
        raise ValueError(f"{label} 必须在 {lo}~{hi} 之间（按 {AP_STEP} 递进，如 0.2 / 0.4 / 1.6）")
    return n


def _sanitize(patch: dict, base: dict | None = None) -> dict:
    """以 base 为底，用 patch 覆盖；只收已知字段与已知工具，全部边界校验后再返回。"""
    if not isinstance(patch, dict):
        raise ValueError("规则格式无效：应为对象")
    out = copy.deepcopy(base or DEFAULT_RULES)
    for key in _SCALAR_KEYS:
        if key in patch:
            lo, hi = (_PER_TURN_MIN, _PER_TURN_MAX) if key == "per_turn" else (_COST_MIN, _COST_MAX)
            out[key] = _as_number(patch[key], key, lo, hi)
    if "costs" in patch:
        costs = patch["costs"]
        if not isinstance(costs, dict):
            raise ValueError("costs 必须是 {工具名: AP} 对象")
        merged = dict(out.get("costs") or {})
        for tool, val in costs.items():
            if tool not in DEFAULT_COSTS:
                continue  # 忽略未知工具，避免把垃圾写进规则
            merged[tool] = _as_number(val, f"消耗·{tool}", _COST_MIN, _COST_MAX)
        out["costs"] = merged
    # base 带过来的历史值也统一吸附（旧存档可能存过 2.5 这类非 0.2 档位的数），
    # 保证「界面显示 / 引擎扣点 / 模型提示」看到的永远是同一套分度值。
    for key in _SCALAR_KEYS:
        lo, hi = (_PER_TURN_MIN, _PER_TURN_MAX) if key == "per_turn" else (_COST_MIN, _COST_MAX)
        out[key] = min(hi, max(lo, snap_ap(out.get(key, lo))))
    out["costs"] = {
        t: min(_COST_MAX, max(_COST_MIN, snap_ap(v)))
        for t, v in (out.get("costs") or {}).items() if t in DEFAULT_COSTS
    }
    return out


def _replace(new: dict) -> None:
    _RULES.clear()
    _RULES.update(copy.deepcopy(new))


def load_rules(session) -> dict:
    """从活跃库 KV 载入规则到进程内。启动时、载入存档后调用。"""
    raw = db.load_ap_rules(session)
    if raw:
        try:
            _replace(_sanitize(raw))
        except ValueError:
            pass  # 存档里的规则损坏时回退内置默认，不让启动失败
    return get_rules()


def apply_rules(session, patch: dict) -> dict:
    """校验 → 持久化到 KV → 更新进程内规则 → 同步所有角色的 AP 上限。"""
    new = _sanitize(patch, base=get_rules())
    db.save_ap_rules(session, new)
    _replace(new)
    _sync_characters(session)
    return get_rules()


def reset_rules(session) -> dict:
    return apply_rules(session, defaults())


def keep_rules(session) -> None:
    """重置世界会清空整张 KV 表；把当前规则原样写回去，避免用户调好的参数丢失。"""
    db.save_ap_rules(session, get_rules())


def _sync_characters(session) -> None:
    """让角色卡片里的「当前 AP / 上限」立刻反映新规则（引擎回满时也会再同步一次）。"""
    from .db import Character
    try:
        rows = session.query(Character).all()
    except Exception:
        return
    cap = per_turn()
    for c in rows:
        c.action_points_max = cap
        # 当前 AP 也吸附到 0.2 档位，清掉旧存档可能残留的脏小数
        c.action_points = min(snap_ap(c.action_points or 0), cap)
    session.commit()


# 兼容旧代码：tools.py 里曾有 ACTION_AP_COST 常量，现有模块仍可 import 它作为「默认表」。
# 但真正扣点一律走 ap_cost()，不要直接读这个 dict（它不会随用户修改变化）。
ACTION_AP_COST = DEFAULT_COSTS


# =============================================================================
# 本局游戏设置（胜负相关）：与行动点规则分开存，KV key = rules:game
#   - max_rounds：本局总回合数（达到后按「金币最多」判定胜负）
#   - 两种胜利条件都默认开启：① 回合结束金币最多；② 回合结束前成为最后一个活着的人
# =============================================================================
GAME_SETTINGS_KEY = "rules:game"
DEFAULT_MAX_ROUNDS = MAX_ROUNDS          # 来自 config（默认 30，可由环境变量 WORLD_MAX_ROUNDS 覆盖）
_MAX_ROUNDS_MIN, _MAX_ROUNDS_MAX = 1, 500

_GAME: dict = {"max_rounds": int(DEFAULT_MAX_ROUNDS)}


def get_game_settings() -> dict:
    return dict(_GAME)


def max_rounds(current_round: int = 0) -> int:
    """本局总回合数。

    - 用户显式设过 → 直接用（但若存档进度已超过该上限——老存档从未存过此设置——
      则放宽到 current_round+1，避免「一载入就判定结束」）。
    - 没设过（老存档/全新局）→ 默认 DEFAULT_MAX_ROUNDS，但至少为 current_round+1。
    """
    stored = _GAME.get("max_rounds")
    cur = int(current_round)
    if not stored:
        return max(int(DEFAULT_MAX_ROUNDS), cur + 1)
    stored = int(stored)
    if cur > stored:
        # 存档进度已超过配置上限（老存档/手动调小上限后又载入旧进度），
        # 放宽到 cur+1，避免「一载入就判定结束」；正常推进到此分支不会被触发。
        return max(stored, cur + 1)
    return stored


def apply_game_settings(session, patch: dict) -> dict:
    """保存本局游戏设置（目前仅 max_rounds）。校验 → 持久化 → 更新进程内。"""
    if not isinstance(patch, dict):
        raise ValueError("游戏设置格式无效")
    out = dict(_GAME)
    if "max_rounds" in patch:
        v = patch["max_rounds"]
        if isinstance(v, bool):
            raise ValueError("总回合数必须是整数")
        if isinstance(v, int):
            n = v
        elif isinstance(v, str) and v.strip().lstrip("-").isdigit():
            n = int(v.strip())
        else:
            raise ValueError(f"总回合数必须是 {_MAX_ROUNDS_MIN}~{_MAX_ROUNDS_MAX} 的整数")
        if n < _MAX_ROUNDS_MIN or n > _MAX_ROUNDS_MAX:
            raise ValueError(f"总回合数必须在 {_MAX_ROUNDS_MIN}~{_MAX_ROUNDS_MAX} 之间")
        out["max_rounds"] = n
    db.save_game_settings(session, out)
    _GAME.clear()
    _GAME.update(out)
    return dict(_GAME)


def reset_game_settings(session) -> dict:
    return apply_game_settings(session, {"max_rounds": DEFAULT_MAX_ROUNDS})


def load_game_settings(session) -> dict:
    """从 KV 载入本局游戏设置。启动时/载入存档后调用。"""
    raw = db.load_game_settings(session)
    if raw and isinstance(raw, dict) and raw.get("max_rounds"):
        try:
            n = int(raw["max_rounds"])
            if _MAX_ROUNDS_MIN <= n <= _MAX_ROUNDS_MAX:
                _GAME["max_rounds"] = n
        except (TypeError, ValueError):
            pass
    return dict(_GAME)


def keep_game_settings(session) -> None:
    """重置世界会清空 KV；把当前设置原样写回，避免用户调好的参数丢失。"""
    db.save_game_settings(session, _GAME)
