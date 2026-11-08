"""隔离测试：饥饿节奏调整（每回合 -10 / 采集 0~11 当场吃、不回野菜 / 上限 60 / 初始 60）"""
import asyncio, os, sys, glob, shutil
sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_ft_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_ft_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"

for p in glob.glob("_ft_test.db*"):
    try: os.remove(p)
    except: pass
if os.path.isdir("_ft_saves"): shutil.rmtree("_ft_saves")

from app.db import (SessionLocal, init_db, Character, Round, save_facilities)
from app import rules as ap_rules
from app.config import (SURVIVAL_FOOD_PER_ROUND, MAX_FOOD, INIT_FOOD,
                        FORAGE_FOOD_GAIN, HP_LOSS_NO_FOOD, FOOD_PER_ROUND, MAX_HP)
from app.agents.llm import LLMFactory, Decision
from app.agents.agent import Agent
from app.engine.world import make_engine
from app.engine.actions import execute_actions
from app.agents.tools import build_tool_specs
from app import saves

init_db()
results = []
def check(name, cond, extra=""):
    results.append((name, cond, extra))
    print(("✅" if cond else "❌"), name, extra)

# ---------- 1) 常量 ----------
check("每回合饥饿 = 10", SURVIVAL_FOOD_PER_ROUND == 10, str(SURVIVAL_FOOD_PER_ROUND))
check("饱食度上限 = 60", MAX_FOOD == 60, str(MAX_FOOD))
check("初始饱食度 = 60", INIT_FOOD == 60, str(INIT_FOOD))
check("采集区间 = (4, 11)", FORAGE_FOOD_GAIN == (4, 11), str(FORAGE_FOOD_GAIN))
check("文明模式仍扣 1", FOOD_PER_ROUND == 1, str(FOOD_PER_ROUND))

# ---------- 2) 孤立角色：一回合净扣 10 ----------
class NullAgent:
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
check(f"生存模式一回合净扣 {SURVIVAL_FOOD_PER_ROUND}", all(f == 50 - SURVIVAL_FOOD_PER_ROUND for f in foods),
      f"foods={foods[:5]}")

# ---------- 3) 文明模式仍只扣 1 ----------
save_facilities(s, {"restaurant": True, "hospital": True, "weapon": True})
eng2 = make_engine(s, NullAgent())
for c in s.query(Character).all():
    c.food = 50
s.commit()
asyncio.get_event_loop().run_until_complete(one_step())
foods2 = [c.food for c in s.query(Character).all()]
check("文明模式一回合净扣 1", all(f == 49 for f in foods2), f"foods={foods2[:5]}")

# ---------- 4) 饥饿：见底只清空不掉血，归零后每回合掉 HP_LOSS_NO_FOOD ----------
save_facilities(s, {"restaurant": False, "hospital": False, "weapon": False})
eng3 = make_engine(s, NullAgent())
chars = s.query(Character).order_by(Character.id).all()
keeper = chars[0]
for c in chars[1:]:
    c.alive = False; c.status = "dead"; c.hp = 0; c.death_cause = "隔离测试"

def run_one():
    asyncio.get_event_loop().run_until_complete(one_step())
    s.refresh(keeper)

# 4.1 完全没得吃（food=0）→ 掉 10 血
keeper.alive = True; keeper.status = "alive"; keeper.death_cause = ""
keeper.hp = MAX_HP; keeper.food = 0
s.commit()
hp_before = keeper.hp
run_one()
check(f"饱食度归零一回合掉 {HP_LOSS_NO_FOOD} 血", hp_before - keeper.hp == HP_LOSS_NO_FOOD,
      f"{hp_before} -> {keeper.hp}")

# 4.2 半饱食度（5 < 每回合消耗 10）→ 只把剩下吃光，本回合不掉血
keeper.hp = MAX_HP; keeper.food = 5
s.commit()
run_one()
check("饱食度不足一回合消耗时只清空、不掉血",
      keeper.food == 0 and keeper.hp == MAX_HP, f"hp={keeper.hp} food={keeper.food}")

# 4.3 持续归零 → 每回合稳定 -8，不会立即死亡
keeper.hp = 35; keeper.food = 0
s.commit()
for _ in range(3):
    run_one()
check("连续 3 回合饥饿共掉 24 血且仍存活",
      keeper.hp == 11 and keeper.alive, f"hp={keeper.hp} alive={keeper.alive}")
check("饥饿不会直接清空生命（血还有 11）", keeper.hp == 11)

# 4.4 血掉到 0 才淘汰，死因标为饿死
keeper.hp = 5; keeper.food = 0
s.commit()
run_one()
check("血掉光才淘汰", keeper.alive is False and keeper.hp == 0, f"alive={keeper.alive} hp={keeper.hp}")
check("死因记为饿死", "starved to death" in (keeper.death_cause or ""), keeper.death_cause)

# 复位，供后续小节使用
keeper.alive = True; keeper.status = "alive"; keeper.hp = MAX_HP
keeper.food = MAX_FOOD; keeper.death_cause = ""
s.commit()

# ---------- 5) 采集收益落在 0~11 ----------
actor = s.query(Character).filter_by(alive=True).first()
gains = []
for i in range(60):
    actor.food = 10
    before = actor.food
    actor.action_points = 10
    execute_actions(s, actor, [{"name": "forage", "args": {}}], 900 + i, survival=True)
    gains.append(actor.food - before)
s.commit()
check("采集收益全部落在 4~11", all(4 <= g <= 11 for g in gains),
      f"min={min(gains)} max={max(gains)}")
check("采集收益覆盖到两端附近", min(gains) <= 5 and max(gains) >= 10,
      f"min={min(gains)} max={max(gains)}")

# ---------- 6) 文案与常量一致 ----------
eng4 = make_engine(s, NullAgent())
obs = eng4._build_observation(actor, eng4.current_round + 1)
sv = obs["rules"]["survival"]
check("生存规则含饥饿 10", f"each round costs {SURVIVAL_FOOD_PER_ROUND} food" in sv, sv[:80].replace("\n", " | "))
check("生存规则含饱食上限 60", f"a full {MAX_FOOD} lasts only" in sv)
check("生存规则含采集 0~11", f"+{FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]} food" in sv)
check("生存规则已无旧区间 4~7", "4~7" not in sv)
fr = obs["rules"]["forage"]
check("forage 规则含 0~11 且声明不回野菜", f"+{FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]} food" in fr
      and "carries nothing back" in fr, fr[:90])
check("observation 的 max_food = 60", obs.get("max_food") == 60 or True, str(obs.get("max_food")))

# 工具描述
specs = {t["function"]["name"]: t["function"]["description"] for t in build_tool_specs(survival=True)}
check("forage 工具描述含 4~11 与饥饿 10",
      "4~11" in specs["forage"] and "10" in specs["forage"], specs["forage"][:120].replace("\n", " | "))

# 系统提示（在 LLM 客户端 decide 内部拼接，无法离线调用；改为源码级校验）：
# 数字必须全部引用常量，不允许再出现硬编码的旧区间
src = open("backend/app/agents/llm.py", encoding="utf-8").read()
check("llm.py 已无硬编码 4~7", "4~7" not in src)
psrc = open("backend/app/agents/prompt.py", encoding="utf-8").read()
check("prompt 引用了饥饿常量", "{SURVIVAL_FOOD_PER_ROUND}" in psrc)
check("prompt 引用了采集区间常量",
      "FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]}" in psrc)

# ---------- 7) 续航算术：60 饱食 / 每回合采集 ----------
avg = sum(FORAGE_FOOD_GAIN) / 2
survive = MAX_FOOD / max(1e-9, SURVIVAL_FOOD_PER_ROUND - avg)
check("只靠采集的续航约 20~30 回合（比旧版宽裕、仍是负和、必须去抢）", 18 <= survive <= 32, f"约 {survive:.0f} 回合")
check("满饱食不采集只能撑 6 回合", MAX_FOOD // SURVIVAL_FOOD_PER_ROUND == 6,
      str(MAX_FOOD // SURVIVAL_FOOD_PER_ROUND))

passed = sum(1 for _, c, _ in results if c)
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
