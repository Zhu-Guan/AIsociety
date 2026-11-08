"""隔离测试：纯生存模式击杀战利品（抢粮 10% + 回血 2 + 攻击不耗饱食度）"""
import os, sys, glob, shutil
sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_kl_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_kl_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"

for p in glob.glob("_kl_test.db*"):
    try:
        os.remove(p)
    except OSError:
        pass
if os.path.isdir("_kl_saves"):
    shutil.rmtree("_kl_saves")

from app.db import SessionLocal, init_db, Character, Round, save_facilities
from app.config import (KILL_HEAL, KILL_LOOT_FOOD_RATIO, MAX_FOOD, MAX_HP,
                        UNARMED_DAMAGE, FORAGE_FOOD_GAIN, SURVIVAL_FOOD_PER_ROUND)
from app.engine.actions import execute_actions
from app.engine.world import make_engine
from app.agents.llm import Decision
from app.agents.tools import build_tool_specs

init_db()
results = []


def check(name, cond, extra=""):
    results.append((name, cond, extra))
    print(("✅" if cond else "❌"), name, extra)


class NullAgent:
    async def decide(self, character, observation, tools):
        return Decision(text="", actions=[])

    async def evaluate(self, character, ctx):
        return ""


check("抢粮比例 = 10%", KILL_LOOT_FOOD_RATIO == 0.1, str(KILL_LOOT_FOOD_RATIO))
check("击杀回血 = 2", KILL_HEAL == 2, str(KILL_HEAL))
check("血量上限 = 120", MAX_HP == 120, str(MAX_HP))

s = SessionLocal()
s.query(Round).delete()
s.commit()
save_facilities(s, {"restaurant": False, "hospital": False, "weapon": False})
eng = make_engine(s, NullAgent())

chars = s.query(Character).filter_by(alive=True).limit(2).all()
actor, tgt = chars[0], chars[1]


def reset(a_food=20, a_hp=50, t_food=40, t_hp=5):
    actor.food, actor.hp = a_food, a_hp
    tgt.food, tgt.hp = t_food, t_hp
    tgt.alive, tgt.status = True, "alive"
    actor.backpack, tgt.backpack = [], [{"name": "材料", "icon": "🪨", "count": 2, "kind": "material"}]
    s.commit()


# ---------- 1) 击杀：抢粮 + 回血 ----------
reset()
res = execute_actions(s, actor, [{"name": "attack", "args": {"to": tgt.name}}], 1, survival=True)
s.commit()
s.refresh(actor)
s.refresh(tgt)
expect_food = 20 + int(40 * KILL_LOOT_FOOD_RATIO)     # 现抢粮比例 0 → 20 + 0 = 20
expect_hp = 50 + KILL_HEAL                            # 现击杀回血 0 → 50
check("击杀后饱食度 = 原值 + 敌方存粮的掠夺比例部分", actor.food == expect_food,
      f"{actor.food} (期望 {expect_food})")
check("击杀后生命回血（现 0）", actor.hp == expect_hp, f"{actor.hp} (期望 {expect_hp})")
check("被击杀者存粮清零", tgt.food == 0, str(tgt.food))
check("被击杀者已淘汰", not tgt.alive and tgt.hp == 0, f"alive={tgt.alive} hp={tgt.hp}")
check("掠夺了对方背包材料", any(i.get("name") == "材料" for i in (actor.backpack or [])),
      str([(i.get("name"), i.get("count")) for i in (actor.backpack or [])]))
fb = " ".join(res["feedback"])
_got = expect_food - 20
check("反馈说明抢到粮食与回血", (f"you took +{_got} food" in fb) and (f"+{KILL_HEAL} HP" in fb), fb[:160])

# ---------- 2) 攻击本身不消耗饱食度 ----------
reset(a_food=30, a_hp=80, t_food=40, t_hp=999)   # 打不死，看纯攻击开销
execute_actions(s, actor, [{"name": "attack", "args": {"to": tgt.name}}], 2, survival=True)
s.commit()
s.refresh(actor)
check("未击杀时攻击不扣饱食度", actor.food == 30, f"food={actor.food}")

# ---------- 3) 溢出保护：食物/生命已满 ----------
actor.food, actor.hp = MAX_FOOD, MAX_HP
tgt.food, tgt.hp = 60, 5
tgt.alive, tgt.status = True, "alive"
s.commit()
execute_actions(s, actor, [{"name": "attack", "args": {"to": tgt.name}}], 3, survival=True)
s.commit()
s.refresh(actor)
check("饱食度不溢出上限", actor.food == MAX_FOOD, f"food={actor.food}")
check("生命不溢出上限", actor.hp == MAX_HP, f"hp={actor.hp}")

# ---------- 4) 高血量目标一刀打不死时无战利品 ----------
reset(a_food=20, a_hp=50, t_food=40, t_hp=50)
execute_actions(s, actor, [{"name": "attack", "args": {"to": tgt.name}}], 4, survival=True)
s.commit()
s.refresh(actor)
check("未击杀不得抢粮", actor.food == 20, f"food={actor.food}")
check("未击杀不回血", actor.hp == 50, f"hp={actor.hp}")

# ---------- 5) 文案：AI 能看到击杀收益 ----------
specs = {t["function"]["name"]: t["function"]["description"] for t in build_tool_specs(survival=True)}
check("attack 工具描述含击杀战利品", ("Kill reward" in specs["attack"]) and (str(KILL_HEAL) in specs["attack"]),
      specs["attack"][-140:])

eng2 = make_engine(s, NullAgent())
obs = eng2._build_observation(actor, 1)
sv = obs["rules"]["survival"]
atk = obs["rules"]["attack"]
check("survival 规则含抢粮 10%", f"{int(KILL_LOOT_FOOD_RATIO * 100)}%" in sv, sv[-260:])
check("survival 规则含击杀回血", f"healing you {KILL_HEAL} HP" in sv)
check("attack 规则含击杀战利品", ("Kill reward" in atk) and (f"{int(KILL_LOOT_FOOD_RATIO * 100)}%" in atk), atk[-80:])
check("规则声明攻击不耗饱食度", "costs no food" in atk)

s.close()
ok = sum(1 for _, c, _ in results if c)
print(f"\n通过 {ok}/{len(results)}")
sys.exit(0 if ok == len(results) else 1)
