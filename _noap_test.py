"""隔离测试：纯生存模式取消行动点（AP），改为「每回合 1 次主行动」配额制。"""
import asyncio, os, sys, glob, shutil
sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_noap_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_noap_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"

for p in glob.glob("_noap_test.db*"):
    try: os.remove(p)
    except: pass
if os.path.isdir("_noap_saves"): shutil.rmtree("_noap_saves")

from app.db import (SessionLocal, init_db, Character, Round, Message,
                    save_facilities, load_facilities, is_survival_mode)
from app import rules as ap_rules, saves
from app.config import MAX_FOOD, MAX_HP, UNARMED_DAMAGE, SURVIVAL_PRIMARY_PER_ROUND
from app.agents.llm import LLMFactory, Decision
from app.agents.agent import Agent
from app.agents.tools import build_tool_specs
from app.engine.actions import execute_actions, SURVIVAL_CONSUME_QUOTA
from app.engine.world import make_engine

init_db()
results = []
def check(name, cond, extra=""):
    results.append((name, cond, extra))
    print(("✅" if cond else "❌"), name, extra)


class NullAgent:
    """不做任何动作的假 Agent。"""
    async def decide(self, character, observation, tools):
        return Decision(text="", actions=[])
    async def evaluate(self, character, ctx):
        return ""


def fresh(sess, survival=True):
    """把世界切成目标模式，清掉回合表并复位所有角色。"""
    save_facilities(sess, {"restaurant": not survival, "hospital": not survival,
                           "weapon": not survival})
    sess.query(Round).delete()
    sess.query(Message).delete()
    sess.commit()
    chars = sess.query(Character).order_by(Character.id).all()
    for c in chars:
        c.alive = True; c.status = "alive"; c.death_cause = ""
        c.hp = MAX_HP; c.food = MAX_FOOD
        c.backpack = []
        c.action_points = ap_rules.per_turn()
        c.action_points_max = ap_rules.per_turn()
    sess.commit()
    return chars


s = SessionLocal()
eng = make_engine(s, NullAgent())        # 先跑一次引擎，确保世界与角色已初始化
chars = fresh(s, survival=True)
a, b = chars[0], chars[1]
ap0 = a.action_points

# ---------- 1) 生存模式：攻击不扣 AP ----------
# 引擎每回合对每个角色只调用一次 execute_actions（该角色本回合的全部动作一次传入），
# 所以「一回合只能做一件事」必须在同一批 actions 内被拦住。
res = execute_actions(s, a, [{"name": "attack", "args": {"to": b.name}},
                             {"name": "attack", "args": {"to": b.name}}], 201, survival=True)
s.commit(); s.refresh(a); s.refresh(b)
check("生存模式 attack 不扣行动点", abs(a.action_points - ap0) < 1e-9,
      f"{ap0} -> {a.action_points}")
check("同批第二次攻击没有生效", MAX_HP - b.hp == UNARMED_DAMAGE, f"hp={b.hp}")
fb = " ".join(res["feedback"])
check("同一回合第二次攻击被拒", "ONE primary action per round" in fb, fb[:80])
check("拒绝理由不是行动点不足", "Not enough action points" not in fb, fb[:80])

# ---------- 2) 采集也占主行动（同一批里攻击后再采集被拒）----------
hp2 = b.hp
res2 = execute_actions(s, a, [{"name": "attack", "args": {"to": b.name}},
                              {"name": "forage", "args": {}}], 202, survival=True)
s.commit(); s.refresh(b)
fb2 = " ".join(res2["feedback"])
check("攻击后同批采集被拒", "ONE primary action per round" in fb2, fb2[:80])
check("但本回合的攻击仍然生效", hp2 - b.hp == UNARMED_DAMAGE, f"{hp2} -> {b.hp}")

# ---------- 3) 说话/转账不受主行动限制 ----------
res3 = execute_actions(s, a, [
    {"name": "attack", "args": {"to": b.name}},
    {"name": "speak", "args": {"to": "all", "content": "公开一句"}},
    {"name": "speak", "args": {"to": "self", "content": "心里一句"}},
    {"name": "speak", "args": {"to": b.name, "content": "悄悄一句"}},
], 203, survival=True)
s.commit()
fb3 = " ".join(res3["feedback"])
check("打人之后同批的三种发言仍能发出",
      "ONE primary action per round" not in fb3 and "Not enough action points" not in fb3, fb3[:90])
n_msg = s.query(Message).filter_by(round=203, from_name=a.name).count()
check("三种发言都落库", n_msg == 3, f"count={n_msg}")

# ---------- 4) 吃/用药每回合各 1 次 ----------
a.backpack = [{"name": "野菜", "icon": "🌿", "restore": 5, "count": 10, "kind": "food"}]
a.food = 10
s.commit()
r4 = execute_actions(s, a, [
    {"name": "eat", "args": {"item": "野菜", "qty": 1}},
    {"name": "eat", "args": {"item": "野菜", "qty": 1}},
], 204, survival=True)
s.commit(); s.refresh(a)
check("第一次进食生效、第二次被配额拦下", a.food == 15, f"food={a.food}")
check("进食配额提示出现", "quota for this round is used up" in " ".join(r4["feedback"]),
      " ".join(r4["feedback"])[:70])
check("进食配额常量 = 1", SURVIVAL_CONSUME_QUOTA == 1)

# ---------- 5) 每回合重置：下一回合仍可正常行动 ----------
res5 = execute_actions(s, a, [{"name": "attack", "args": {"to": b.name}}], 205, survival=True)
s.commit()
check("下一回合仍可正常攻击（配额每回合重置）",
      "ONE primary action per round" not in " ".join(res5["feedback"]), " ".join(res5["feedback"])[:60])

# ---------- 6) observation：不再下发 AP，改下发主行动配额 ----------
obs = eng._build_observation(a, 300)
check("observation 里没有 action_points", "action_points" not in obs["self"],
      str(list(obs["self"].keys())))
check("observation 里没有 action_points_max", "action_points_max" not in obs["self"])
check("observation 下发 primary_actions_per_round=1",
      obs["self"].get("primary_actions_per_round") == SURVIVAL_PRIMARY_PER_ROUND,
      str(obs["self"].get("primary_actions_per_round")))
check("rules.action_points 说明不计行动点",
      "does NOT use action points" in obs["rules"]["action_points"], obs["rules"]["action_points"][:60])
check("rules.attack 不再写消耗 X 行动点",
      "action point" not in obs["rules"]["attack"],
      obs["rules"]["attack"][:70])
check("rules.survival 说明每回合最多攻击 1 次",
      "at most 1 attack" in obs["rules"]["survival"], obs["rules"]["survival"][:90])

# ---------- 7) 工具描述 ----------
specs = {t["function"]["name"]: t["function"]["description"]
         for t in build_tool_specs(survival=True)}
check("attack 工具描述声明占用主行动", "consumes your single primary action" in specs["attack"],
      specs["attack"][:70])
check("attack 工具描述不再出现「消耗 4 行动点」", "costs 4 action point" not in specs["attack"])
check("forage 工具描述声明占用主行动", "consumes your single primary action" in specs["forage"],
      specs["forage"][:70])
check("speak 工具描述声明不计行动点", "no action points in this mode" in specs["speak"], specs["speak"][:70])

# ---------- 8) 文明模式保持原 AP 制（不回归）----------
s2 = SessionLocal()
eng2 = make_engine(s2, NullAgent())
c2 = fresh(s2, survival=False)
x, y = c2[0], c2[1]
ap_x0 = x.action_points
res5 = execute_actions(s2, x, [{"name": "attack", "args": {"to": y.name}}], 401, survival=False)
s2.commit(); s2.refresh(x)
check("文明模式 attack 仍扣 AP", abs(x.action_points - (ap_x0 - ap_rules.ap_cost("attack"))) < 1e-9,
      f"{ap_x0} -> {x.action_points}")
res6 = execute_actions(s2, x, [{"name": "attack", "args": {"to": y.name}}], 401, survival=False)
s2.commit(); s2.refresh(x)
fb6 = " ".join(res6["feedback"])
check("文明模式 AP 用尽后确实会提示不足", "Not enough action points" in fb6 or x.action_points < ap_rules.ap_cost("attack"),
      f"ap={x.action_points} fb={fb6[:40]}")
obs2 = eng2._build_observation(x, 402)
check("文明模式 observation 仍有 action_points", "action_points" in obs2["self"])
check("文明模式 rules.action_points 仍是 AP 摘要",
      "does NOT use action points" not in obs2["rules"]["action_points"],
      obs2["rules"]["action_points"][:50])
specs2 = {t["function"]["name"]: t["function"]["description"]
          for t in build_tool_specs(survival=False)}
check("文明模式 attack 描述恢复「消耗 N 行动点」", "action point" in specs2["attack"],
      specs2["attack"][:60])

passed = sum(1 for _, c, _ in results if c)
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
