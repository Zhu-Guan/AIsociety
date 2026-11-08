"""隔离测试：战斗数值调整（徒手6/L1-11/L2-15）+ 饥饿压力(3) + leaderboard 血量"""
import asyncio, os, sys, glob, shutil
sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_ct_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_ct_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"

for p in glob.glob("_ct_test.db*"):
    try: os.remove(p)
    except: pass
if os.path.isdir("_ct_saves"): shutil.rmtree("_ct_saves")

from app.db import (SessionLocal, init_db, Character, Round, save_facilities,
                    is_survival_mode, load_facilities)
from app import rules as ap_rules
from app.config import (UNARMED_DAMAGE, CRAFT_L1_DAMAGE, CRAFT_L2_DAMAGE, WILD_VEG,
                        CRAFTED_WEAPON_L1_NAME, CRAFTED_WEAPON_L2_NAME,
                        SURVIVAL_FOOD_PER_ROUND, MAX_HP)
from app.agents.llm import LLMFactory
from app.agents.agent import Agent
from app.engine.world import make_engine
from app.agents.tools import build_tool_specs
from app import saves

init_db()
results = []
def check(name, cond, extra=""):
    results.append((name, cond, extra))
    print(("✅" if cond else "❌"), name, extra)

# ---------- 1) 常量 ----------
check("徒手伤害 = 10", UNARMED_DAMAGE == 10, str(UNARMED_DAMAGE))
check("L1 武器伤害 = 11", CRAFT_L1_DAMAGE == 11, str(CRAFT_L1_DAMAGE))
check("L2 武器伤害 = 13", CRAFT_L2_DAMAGE == 13, str(CRAFT_L2_DAMAGE))
check("生存饥饿 = 10/回合", SURVIVAL_FOOD_PER_ROUND == 10, str(SURVIVAL_FOOD_PER_ROUND))
check("L2 杀一人 10 刀（120 HP）", -(-MAX_HP // CRAFT_L2_DAMAGE) == 10, str(-(-MAX_HP // CRAFT_L2_DAMAGE)))

# ---------- 2) 饥饿结算净扣减（用不行动的假 Agent，避免 forage 把 food 补回去）----------
from app.agents.llm import Decision
class NullAgent:
    """不做任何动作的假 Agent：让饥饿结算的净效果可见。"""
    async def decide(self, character, observation, tools):
        return Decision(text="", actions=[])
    async def evaluate(self, character, ctx):
        return ""

s = SessionLocal()
save_facilities(s, {"restaurant": False, "hospital": False, "weapon": False})
eng = make_engine(s, NullAgent())
for c in s.query(Character).all():
    c.food = 50
s.commit()
ap_rules.apply_game_settings(s, {"max_rounds": 50})

async def one_step():
    eng.bind_save(saves.create("测试-饥饿结算"))
    await eng.step()

asyncio.get_event_loop().run_until_complete(one_step())
foods = [c.food for c in s.query(Character).all()]
check(f"生存模式每回合净扣 {SURVIVAL_FOOD_PER_ROUND} 饱食度",
      all(f == 50 - SURVIVAL_FOOD_PER_ROUND for f in foods), f"foods={foods[:5]}")

# 对照组：文明模式只扣 1
s_civ = SessionLocal()
save_facilities(s_civ, {"restaurant": True, "hospital": True, "weapon": True})
s_civ.query(Round).delete(); s_civ.commit()
eng_civ = make_engine(s_civ, NullAgent())
for c in s_civ.query(Character).all():
    c.food = 20
s_civ.commit()
ap_rules.apply_game_settings(s_civ, {"max_rounds": 50})

async def one_step_civ():
    eng_civ.bind_save(saves.create("测试-文明饥饿"))
    await eng_civ.step()

asyncio.get_event_loop().run_until_complete(one_step_civ())
foods_civ = [c.food for c in s_civ.query(Character).all()]
check("文明模式仍只扣 1 饱食度（未被误伤）", all(f == 19 for f in foods_civ), f"foods={foods_civ[:5]}")

# ---------- 3) leaderboard 暴露血量 ----------
s2 = SessionLocal()
save_facilities(s2, {"restaurant": True, "hospital": True, "weapon": True})
eng2 = make_engine(s2, Agent(LLMFactory()))
c2 = s2.query(Character).filter_by(alive=True).first()
obs = eng2._build_observation(c2, 1)   # noqa: SLF001
lb = obs["leaderboard"][0]
check("leaderboard 含 hp", "hp" in lb, str(lb))
check("leaderboard 仍含 gold", "gold" in lb, str(lb))
check("rules 说明 leaderboard 含血量", f"hp (current HP, maximum {MAX_HP})" in obs["rules"].get("leaderboard", ""),
      obs["rules"].get("leaderboard", "")[:40])

# ---------- 4) 生存模式文案与常量一致 ----------
save_facilities(s2, {"restaurant": False, "hospital": False, "weapon": False})
obs_s = eng2._build_observation(c2, 5)   # noqa: SLF001
sv = obs_s["rules"]["survival"]
check(f"文案含 L1={CRAFT_L1_DAMAGE}", f"damage {CRAFT_L1_DAMAGE}" in sv, sv[:40])
check(f"文案含 L2={CRAFT_L2_DAMAGE}", f"damage {CRAFT_L2_DAMAGE}" in sv)
check(f"文案含徒手={UNARMED_DAMAGE}", f"Unarmed damage {UNARMED_DAMAGE}" in sv)
check(f"文案含饥饿 {SURVIVAL_FOOD_PER_ROUND}/回合", f"each round costs {SURVIVAL_FOOD_PER_ROUND} food" in sv)
check("文案提示几刀杀一人", f"{max(1, -(-MAX_HP // CRAFT_L2_DAMAGE))} hits for a kill" in sv)
atk = obs_s["rules"]["attack"]
check(f"attack 文案含徒手={UNARMED_DAMAGE}", f"deals {UNARMED_DAMAGE} damage" in atk, atk[:60])

# ---------- 5) 工具描述与常量一致 ----------
specs = {t["function"]["name"]: t["function"]["description"] for t in build_tool_specs(survival=True)}
check("attack 工具描述 6 伤", f"deal {UNARMED_DAMAGE} damage" in specs["attack"], specs["attack"][:60])
check("forage 工具描述 L1/L2", f"damage {CRAFT_L1_DAMAGE}" in specs["forage"]
      and f"damage {CRAFT_L2_DAMAGE}" in specs["forage"])

# ---------- 6) 自动打造出的武器用新伤害 ----------
s3 = SessionLocal()
save_facilities(s3, {"restaurant": False, "hospital": False, "weapon": False})
eng3 = make_engine(s3, Agent(LLMFactory()))
from app.engine.actions import _auto_craft, _backpack_add
from app.config import MATERIAL
actor = s3.query(Character).filter_by(alive=True).first()
actor.backpack = []
_backpack_add(actor, MATERIAL, 3)
msgs = _auto_craft(actor)
wps = [(i["name"], i.get("damage"), i.get("level")) for i in (actor.backpack or []) if i.get("kind") == "weapon"]
check(f"3 材料自动造 L1（伤害 {CRAFT_L1_DAMAGE}）", any(d == CRAFT_L1_DAMAGE for _, d, _ in wps), str(wps))
_backpack_add(actor, MATERIAL, 4)
_auto_craft(actor)
wps2 = [(i["name"], i.get("damage"), i.get("level")) for i in (actor.backpack or []) if i.get("kind") == "weapon"]
check(f"再 4 材料升 L2（伤害 {CRAFT_L2_DAMAGE}）", any(d == CRAFT_L2_DAMAGE for _, d, _ in wps2), str(wps2))


# ---------- 7) 旧存档武器字段修复（make_engine 的背包归一化） ----------
s4 = SessionLocal()
save_facilities(s4, {"restaurant": False, "hospital": False, "weapon": False})
# 模拟「被旧代码抹掉标识」的手工武器：只剩名字，没有 crafted/level/damage
victim = s4.query(Character).filter_by(alive=True).first()
victim.backpack = [
    {"name": "手工武器·2级", "icon": "🗡", "restore": 0, "count": 1, "kind": "weapon"},
    {"name": "手工武器·1级", "icon": "🗡", "restore": 0, "count": 1, "kind": "weapon"},
    {"name": "野菜", "icon": "🌿", "restore": 1, "count": 2, "kind": "food"},
]
s4.commit()
eng4 = make_engine(s4, Agent(LLMFactory()))   # 触发归一化
s4.refresh(victim)
wps = {i["name"]: i for i in victim.backpack if i.get("kind") == "weapon"}
print("修复后背包武器:", wps)
check("旧中文武器名已译成英文",
      set(wps) == {CRAFTED_WEAPON_L1_NAME, CRAFTED_WEAPON_L2_NAME}, str(sorted(wps)))
check("旧 L2 武器恢复 level=2", wps.get(CRAFTED_WEAPON_L2_NAME, {}).get("level") == 2,
      str(wps.get(CRAFTED_WEAPON_L2_NAME)))
check(f"旧 L2 武器伤害重建为 {CRAFT_L2_DAMAGE}",
      wps.get(CRAFTED_WEAPON_L2_NAME, {}).get("damage") == CRAFT_L2_DAMAGE)
check("旧 L1 武器恢复 level=1", wps.get(CRAFTED_WEAPON_L1_NAME, {}).get("level") == 1)
check(f"旧 L1 武器伤害重建为 {CRAFT_L1_DAMAGE}",
      wps.get(CRAFTED_WEAPON_L1_NAME, {}).get("damage") == CRAFT_L1_DAMAGE)
check("野菜等非武器不受影响（名字已译成英文）",
      any(i["name"] == WILD_VEG["name"] and i["count"] == 2 for i in victim.backpack),
      str([(i["name"], i["count"]) for i in victim.backpack]))

# ---------- 8) 攻击实际结算用新伤害 ----------
from app.engine.actions import execute_actions
atk = s4.query(Character).filter(Character.alive.is_(True), Character.id != victim.id).first()
before_hp = atk.hp
atk.action_points = 10
res = execute_actions(s4, victim, [{"name": "attack", "args": {"to": atk.name}}], 500, survival=True)
s4.commit()
s4.refresh(atk)
check(f"L2 武器攻击造成 {CRAFT_L2_DAMAGE} 伤害", before_hp - atk.hp == CRAFT_L2_DAMAGE,
      f"{before_hp} -> {atk.hp}")

# ---------- 9) 徒手 / L1 / L2 三档伤害实测 ----------
def _raw_hit(backpack):
    """让 victim 用指定背包去打 atk，返回目标实际掉血。"""
    victim.backpack = backpack
    atk.hp = 100
    s4.commit()
    execute_actions(s4, victim, [{"name": "attack", "args": {"to": atk.name}}], 501, survival=True)
    s4.commit()
    s4.refresh(atk)
    return 100 - atk.hp

d_unarmed = _raw_hit([])
d_l1 = _raw_hit([{"name": "手工武器·1级", "icon": "🗡", "restore": 0, "count": 1,
                  "kind": "weapon", "crafted": True, "level": 1}])
d_l2 = _raw_hit([{"name": "手工武器·2级", "icon": "🗡", "restore": 0, "count": 1,
                  "kind": "weapon", "crafted": True, "level": 2}])
check(f"徒手攻击造成 {UNARMED_DAMAGE} 伤害", d_unarmed == UNARMED_DAMAGE, str(d_unarmed))
check(f"L1 武器攻击造成 {CRAFT_L1_DAMAGE} 伤害", d_l1 == CRAFT_L1_DAMAGE, str(d_l1))
check(f"L2 武器攻击造成 {CRAFT_L2_DAMAGE} 伤害", d_l2 == CRAFT_L2_DAMAGE, str(d_l2))

passed = sum(1 for _, c, _ in results if c)
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
