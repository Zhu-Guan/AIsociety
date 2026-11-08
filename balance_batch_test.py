"""批量平衡验证：纯生存博弈模式，固定种子跑大量对局，量化「吃不吃运气」。

两套实验：
  A. Mock 随机博弈（无策略基准）——代表「无脑随机玩家」的运气分布。
  B. 确定性策略对照（纯农 forager / 纯攻 attacker / 混合 mixed × 座位轮转）——
     检验「同一策略换座位/换种子后是否仍稳定获胜」，这是判断「还吃不吃运气」的硬指标。

统计指标：
  · 结局分布：有人胜(last_alive) / 超时无人胜(timeout_no_winner) / 全灭(no_survivor)
  · 各座位胜率极差 → 先手/顺序优势是否显著（越大越吃运气）
  · 各策略总胜率差 → 策略是否有区分度（越大说明策略有效）
  · 同一策略跨座位胜率极差 → 座位劣势越大说明越「吃运气」
  · 首杀回合分布 + 首杀者最终胜率 → 滚雪球是否被刹住

用法：
  python balance_batch_test.py --probe        # 打印一局 observation 结构后退出
  python balance_batch_test.py                # 默认前 3 个角色（契合"3 个 AI"）
  python balance_batch_test.py --n 18         # 用全部 18 个角色跑
"""
import argparse
import asyncio
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, "backend")
os.environ["WORLD_FORCE_MOCK"] = "1"
os.environ["WORLD_DB_URL"] = "sqlite:///./_bal_test.db"
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_bal_saves"

from app.db import (SessionLocal, init_db, Character, Round, Message, Event,
                    Alliance, Transaction, save_facilities)
from app import rules as ap_rules
from app import config as CFG
from app.agents.llm import MockLLM, _MOCK_RNG, Decision
from app.engine.world import make_engine

PROBE = "--probe" in sys.argv
N_MOCK = int(os.environ.get("BAL_N", 200))
PER_COMBO = int(os.environ.get("BAL_PER_COMBO", "40"))
STRATS = ["forager", "attacker", "mixed"]


def _alive(c: dict) -> bool:
    # leaderboard 项只有 {name,camp,gold,hp}，没有 alive/status 字段，
    # 用 hp>0 判断存活（死人 hp 归 0）。
    return c.get("hp", 0) > 0


# ---------- 确定性策略 Agent ----------
import random as _random

class StrategyAgent:
    """strategies: {角色名: 'forager'|'attacker'|'mixed'}。
    随机源：① 引擎 forage rng（外部每局 seed 控制）；② 目标 tie-break 用本局种子，
    避免「按名字字典序」造成的系统性座位偏差（如 GPT-01 永远被集火第一）。
    这样策略占比才反映真实强度，而非名字排序伪影。"""

    def __init__(self, strategies: dict, seed: int = 0):
        self.strategies = strategies
        self._rng = _random.Random(seed)

    def _pick_target(self, targets):
        if not targets:
            return None
        min_hp = min(t.get("hp", 1e9) for t in targets)
        cands = [t for t in targets if t.get("hp", 1e9) == min_hp]
        return self._rng.choice(cands)["name"]

    async def decide(self, character, observation, tools):
        self_name = character.name
        strat = self.strategies.get(self_name, "mixed")
        self_info = observation.get("self", {}) or {}
        my_food = self_info.get("food", character.food)
        board = observation.get("leaderboard", []) or []
        targets = [c for c in board
                   if c.get("name") != self_name and _alive(c)]
        if strat == "forager":
            actions = [{"name": "forage", "args": {}}]
        elif strat == "attacker":
            if targets:
                t = self._pick_target(targets)
                actions = [{"name": "attack", "args": {"to": t}}]
            else:
                actions = [{"name": "forage", "args": {}}]
        else:  # mixed：合理的「平衡玩家」——除非真的饿(饱食<30)否则出手，集火最弱者
            if targets and my_food < 30:
                actions = [{"name": "forage", "args": {}}]
            elif targets:
                t = self._pick_target(targets)
                actions = [{"name": "attack", "args": {"to": t}}]
            else:
                actions = [{"name": "forage", "args": {}}]
        return Decision(text="", actions=actions)

    async def evaluate(self, character, world_context):
        return "(strategy agent review)"


# ---------- 世界重置 / 配置 ----------
def reset_world(s, n):
    for tbl in (Round, Message, Event, Alliance, Transaction):
        s.query(tbl).delete()
    s.commit()
    cap = ap_rules.per_turn()
    names = [c.name for c in s.query(Character).order_by(Character.id).all()]
    for i, c in enumerate(s.query(Character).order_by(Character.id).all()):
        active = i < n
        c.hp = CFG.INIT_HP if active else 0
        c.food = CFG.INIT_FOOD if active else 0
        c.alive = active
        c.status = "alive" if active else "dead"
        c.death_cause = "" if active else "unused in this run"
        c.backpack = []
        c.trust = {}
        c.notes = []
        c.job = {}
        c.gold = CFG.INIT_GOLD
        c.action_points = cap
        c.action_points_max = cap
    s.commit()


def setup(s):
    save_facilities(s, {"restaurant": False, "hospital": False, "weapon": False})
    ap_rules.apply_game_settings(s, {"max_rounds": 40})


# ---------- 单局驱动 ----------
async def drive_one(eng, s, seed):
    eng.game_over = False
    eng.winner = None
    eng.rng.seed(seed)
    _MOCK_RNG.seed(seed)
    eng.current_round = 0
    names = [c.name for c in s.query(Character).all() if c.alive]
    alive_prev = set(names)
    rec = {"first_kill_round": None, "first_kill_killer": None,
           "first_kill_victim": None, "winner": None,
           "win_reason": None, "rounds": 0}
    while not eng.game_over and eng.current_round < ap_rules.max_rounds(0):
        await eng.step()
        alive_now = set(c.name for c in s.query(Character).all() if c.alive)
        newly_dead = alive_prev - alive_now
        if newly_dead and rec["first_kill_round"] is None:
            rec["first_kill_round"] = eng.current_round
            victim = newly_dead.pop()
            vc = s.query(Character).filter_by(name=victim).first()
            m = re.search(r"killed by ([^\s(]+)", vc.death_cause or "")
            rec["first_kill_killer"] = m.group(1) if m else None
            rec["first_kill_victim"] = victim
        alive_prev = alive_now
    rec["rounds"] = eng.current_round
    rec["win_reason"] = eng.win_reason
    w = eng.winner
    rec["winner"] = w.get("name") if isinstance(w, dict) else None
    return rec


# ---------- 统计 ----------
def summarize(results, seat_names):
    n = len(results)
    reasons = Counter(r["win_reason"] for r in results)
    print(f"\n  总对局: {n}")
    print("  结局分布:")
    for k in ("last_alive", "timeout_no_winner", "no_survivor"):
        if reasons.get(k):
            print(f"    · {k:18s}: {reasons[k]:4d}  ({reasons[k]*100//n}%)")
    seat_wins = Counter()
    for r in results:
        if r["winner"]:
            seat_wins[seat_names.index(r["winner"])] += 1
    pcts = [seat_wins.get(i, 0) * 100 // n for i in range(len(seat_names))]
    if len(seat_names) <= 6:
        print("  座位胜率:",
              " / ".join(f"{i+1}号位 {pcts[i]}%" for i in range(len(seat_names))))
    else:
        print(f"  座位胜率极差: {max(pcts)-min(pcts)}%  (最大 {max(pcts)}% 最小 {min(pcts)}%)")
    fk = [r["first_kill_round"] for r in results if r["first_kill_round"]]
    if fk:
        print(f"  首杀回合: 均值 {sum(fk)/len(fk):.1f}，范围 {min(fk)}~{max(fk)}")
        killer_won = sum(1 for r in results
                         if r["first_kill_killer"] and r["winner"] == r["first_kill_killer"])
        base = sum(1 for r in results if r["first_kill_killer"])
        if base:
            print(f"  首杀者最终胜率: {killer_won*100//base}% ({killer_won}/{base})")


def summarize_strategy(results, agents, seat_names):
    strat_wins = defaultdict(int)
    strat_games = defaultdict(int)
    strat_seat = defaultdict(lambda: [0, 0])   # [wins, games] per (strat, seat)
    for r in results:
        perm = agents[r["perm"]].strategies
        w = r["winner"]
        for nm, st in perm.items():
            strat_games[st] += 1
            seat = seat_names.index(nm)
            strat_seat[(st, seat)][1] += 1
            if nm == w:
                strat_wins[st] += 1
                strat_seat[(st, seat)][0] += 1

    print("\n  【确定性策略对照】各策略总胜率:")
    sp = {}
    for st in STRATS:
        g = strat_games[st]
        p = strat_wins[st] * 100 // g if g else 0
        sp[st] = p
        print(f"    · {st:9s}: {p}%  ({strat_wins[st]}/{g})")
    print(f"  → 策略胜率极差 = {max(sp.values())-min(sp.values())}%"
          f"（越大说明『策略本身』区分度越高）")

    print("  【同一策略跨座位胜率极差】（越大越吃先手/顺序运气）:")
    for st in STRATS:
        diffs = []
        for seat in range(len(seat_names)):
            wins, games = strat_seat[(st, seat)]
            diffs.append((wins * 100 // games) if games else 0)
        print(f"    · {st:9s}: 极差 {max(diffs)-min(diffs)}%"
              f"  各座位=" + "/".join(f"{d}%" for d in diffs))


async def run_all(n):
    init_db()
    s = SessionLocal()
    setup(s)
    eng = make_engine(s, MockLLM())

    if PROBE:
        reset_world(s, max(n, 1))
        eng.current_round = 1
        chars = s.query(Character).order_by(Character.id).all()[:max(n, 1)]
        obs = eng._build_observation(chars[0], 1)
        print("SELF keys   :", list(obs.get("self", {}).keys()))
        print("LEADERBOARD[0]:", obs.get("leaderboard", [{}])[0])
        return

    seat_names = [c.name for c in s.query(Character).order_by(Character.id).all()][:n]

    # ---- A. Mock 随机博弈（运气基准）----
    print("=" * 64)
    print(f"A. Mock 随机博弈基准  (N={N_MOCK}, 参与角色={n}, 总回合上限={ap_rules.max_rounds(0)})")
    print("=" * 64)
    eng.agent = MockLLM()
    mock_results = []
    for i in range(N_MOCK):
        reset_world(s, n)
        rec = await drive_one(eng, s, seed=i + 1)
        mock_results.append(rec)
        if os.environ.get("BAL_DEBUG"):
            print(f"  [m{i+1}] seed={i+1} fk={rec['first_kill_round']} "
                  f"w={rec['winner']} reason={rec['win_reason']} r={rec['rounds']}")
        if (i + 1) % 50 == 0:
            print(f"  ...mock {i+1}/{N_MOCK}")
    summarize(mock_results, seat_names)

    # ---- B. 确定性策略对照：轮转分配，确保每个策略在每个座位均衡出场 ----
    print("\n" + "=" * 64)
    num_assign = 3 * PER_COMBO
    print(f"B. 确定性策略对照  (策略轮转配置={num_assign} 种 × 1 局, 参与角色={n})")
    print("=" * 64)
    agents = []
    for k in range(num_assign):
        strat = {seat_names[i]: STRATS[(i + (k % 3)) % 3] for i in range(n)}
        agents.append(StrategyAgent(strat, seed=1000 + k))
    strat_results = []
    for idx, agent in enumerate(agents):
        eng.agent = agent
        reset_world(s, n)
        rec = await drive_one(eng, s, seed=1000 + idx)
        rec["perm"] = idx
        strat_results.append(rec)
        if (idx + 1) % 30 == 0:
            print(f"  ...strategy {idx+1}/{num_assign}")
    summarize_strategy(strat_results, agents, seat_names)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=3, help="启用前 N 个角色参与（默认 3）")
    args = ap.parse_args()
    N = args.n
    asyncio.run(run_all(N))
