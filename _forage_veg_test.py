"""隔离测试：生存模式采集「当场吃掉 0~11、不回野菜入背包」"""
import os, sys, glob, random
sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_fv_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_fv_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"

for p in glob.glob("_fv_test.db*"):
    try:
        os.remove(p)
    except OSError:
        pass

from app.db import SessionLocal, init_db, Character, Round
from app.config import (FORAGE_FOOD_GAIN, FORAGE_MAT_GAIN, MATERIAL, MAX_FOOD,
                        INIT_FOOD, WILD_VEG)
from app.engine.actions import execute_actions, settle_gather
from app.engine.world import make_engine
from app import saves

init_db()
results = []


def check(name, cond, extra=""):
    results.append((name, cond, extra))
    print(("✅" if cond else "❌"), name, extra)


check("采集饱食度区间 = (0, 11)", FORAGE_FOOD_GAIN == (0, 11), str(FORAGE_FOOD_GAIN))
check("config 已无 FORAGE_VEG_GAIN", not hasattr(__import__("app.config", fromlist=["x"]), "FORAGE_VEG_GAIN"))

s = SessionLocal()
s.query(Round).delete()
s.commit()

class NullAgent:
    async def decide(self, character, observation, tools):
        from app.agents.llm import Decision
        return Decision(text="", actions=[])

    async def evaluate(self, character, ctx):
        return ""

eng = make_engine(s, NullAgent())
c = s.query(Character).first()
c.backpack = []
c.food = 0
c.hp = 100
c.alive = True
s.commit()

# ---------- 1) 生存模式 500 次采集：增量 ∈ [0,11]，背包无野菜 ----------
rng = random.Random(7)
gains = []
veg_seen = 0
mat_total = 0
for i in range(500):
    c.food = 0
    c.backpack = []
    s.commit()
    before_bp = dict()
    execute_actions(s, c, [{"name": "forage", "args": {}}], 1, survival=True, rng=rng)
    g = c.food
    gains.append(g)
    settle_gather(s, c, 1, 1, rng, survival=True)
    s.commit()
    names = [it.get("name") for it in (c.backpack or [])]
    if WILD_VEG["name"] in names:
        veg_seen += 1
    mat_total += sum(int(it.get("count", 0)) for it in (c.backpack or [])
                     if it.get("name") == MATERIAL["name"])

check("单次采集饱食度落在 0~11", all(0 <= g <= 11 for g in gains),
      f"min={min(gains)} max={max(gains)} avg={sum(gains)/len(gains):.2f}")
check("500 次采集背包里从未出现野菜", veg_seen == 0, f"出现 {veg_seen} 次")
check("采集仍产出材料", mat_total > 0, f"材料总计 {mat_total}")

# ---------- 2) 饱食度满时 +0，不溢出 ----------
c.food = MAX_FOOD
c.backpack = []
s.commit()
execute_actions(s, c, [{"name": "forage", "args": {}}], 1, survival=True, rng=rng)
check("满饱食度采集不溢出", c.food == MAX_FOOD, f"food={c.food}")

# ---------- 3) 普通模式仍然 3~5 株野菜入背包 ----------
c.backpack = []
c.food = INIT_FOOD
s.commit()
execute_actions(s, c, [{"name": "forage", "args": {}}], 1, survival=False, rng=rng)
msgs = settle_gather(s, c, 1, 1, rng, survival=False)
s.commit()
veg_n = sum(int(it.get("count", 0)) for it in (c.backpack or [])
            if it.get("name") == WILD_VEG["name"])
check("普通模式采集 3~5 株野菜入背包", 3 <= veg_n <= 5, f"野菜 {veg_n} 株")

# ---------- 4) 每回合主行动配额仍是 1 次 ----------
c.backpack = []
c.food = 0
s.commit()
res = execute_actions(s, c, [{"name": "forage", "args": {}},
                             {"name": "forage", "args": {}}], 1, survival=True, rng=rng)
check("每回合仍只能采集 1 次", res["forage_n"] == 1, str(res["forage_n"]))

s.close()
ok = sum(1 for _, cond, _ in results if cond)
print(f"\n{ok}/{len(results)} 通过")
sys.exit(0 if ok == len(results) else 1)
