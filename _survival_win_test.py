"""隔离测试：纯生存博弈胜负（只剩1人）+ 发言配额（悄悄话/独白/公开各1次）"""
import asyncio, os, sys, glob, shutil
sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_sw_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_sw_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"

for p in glob.glob("_sw_test.db*"):
    try: os.remove(p)
    except: pass
if os.path.isdir("_sw_saves"): shutil.rmtree("_sw_saves")

from app.db import (SessionLocal, init_db, Character, Message, Round, save_facilities,
                    load_facilities, is_survival_mode, KV)
from app import rules as ap_rules
from app.agents.llm import LLMFactory
from app.agents.agent import Agent
from app.engine.world import make_engine
from app.engine.actions import execute_actions, SPEAK_QUOTA
from app import saves

init_db()
results = []
def check(name, cond, extra=""):
    results.append((name, cond, extra))
    print(("✅" if cond else "❌"), name, extra)

def revive(sess):
    """同一测试库被多个场景复用，先把所有角色复位成健康状态、并清空回合表，
    保证场景之间互不污染（make_engine 会从 Round 表恢复 current_round）。"""
    sess.query(Round).delete()
    sess.commit()
    for c in sess.query(Character).all():
        c.alive = True; c.hp = 100; c.food = 30
        c.status = "alive"; c.death_cause = ""
        c.action_points = ap_rules.per_turn()
    sess.commit()

s = SessionLocal()
eng = make_engine(s, Agent(LLMFactory()))
eng.initialize()
s.commit()

# ================= 1) 纯生存模式：打满回合仍多人生存 → 无人获胜 =================
save_facilities(s, {"restaurant": False, "hospital": False, "weapon": False})
check("设施全关 → 生存模式", is_survival_mode(load_facilities(s)))
ap_rules.apply_game_settings(s, {"max_rounds": 2})

async def run_survival_timeout():
    eng.bind_save(saves.create("测试-生存超时"))
    for _ in range(2):
        await eng.step()

asyncio.get_event_loop().run_until_complete(run_survival_timeout())
alive = [c for c in s.query(Character).all() if c.alive]
check("生存局打满回合 → game_over", eng.game_over is True, f"round={eng.current_round}")
check("生存局打满回合 → 无胜者", eng.winner is None, str(eng.winner))
check("胜因=timeout_no_winner", eng.win_reason == "timeout_no_winner", eng.win_reason)
check("此时仍有多人存活（验证确实不是 last_alive）", len(alive) > 1, f"alive={len(alive)}")

# ================= 2) 生存模式：只剩 1 人 → last_alive =================
s2 = SessionLocal()
s2.query(Round).delete(); s2.commit()
eng2 = make_engine(s2, Agent(LLMFactory()))
eng2.initialize()
save_facilities(s2, {"restaurant": False, "hospital": False, "weapon": False})
ap_rules.apply_game_settings(s2, {"max_rounds": 20})
chars2 = s2.query(Character).all()

async def run_survival_last():
    eng2.bind_save(saves.create("测试-生存最后一人"))
    for c in chars2[1:]:
        c.alive = False; c.status = "dead"; c.hp = 0; c.death_cause = "测试击杀"
    s2.commit()
    await eng2.step()

asyncio.get_event_loop().run_until_complete(run_survival_last())
check("生存局仅剩1人 → last_alive", eng2.win_reason == "last_alive", eng2.win_reason)
check("生存局仅剩1人 → 该人获胜", bool(eng2.winner) and eng2.winner["name"] == chars2[0].name, str(eng2.winner))

# ================= 3) 生存模式：全员阵亡 → no_survivor =================
s3 = SessionLocal()
s3.query(Round).delete(); s3.commit()
eng3 = make_engine(s3, Agent(LLMFactory()))
eng3.initialize()
save_facilities(s3, {"restaurant": False, "hospital": False, "weapon": False})
ap_rules.apply_game_settings(s3, {"max_rounds": 20})

async def run_survival_none():
    eng3.bind_save(saves.create("测试-全员阵亡"))
    for c in s3.query(Character).all():
        c.alive = False; c.status = "dead"; c.hp = 0; c.death_cause = "测试全灭"
    s3.commit()
    await eng3.step()

asyncio.get_event_loop().run_until_complete(run_survival_none())
check("全员阵亡 → 无胜者", eng3.winner is None, str(eng3.winner))
check("胜因=no_survivor", eng3.win_reason == "no_survivor", eng3.win_reason)

# ================= 4) 文明模式：打满回合仍按金币判胜（未被误伤） =================
s4 = SessionLocal()
s4.query(Round).delete(); s4.commit()
eng4 = make_engine(s4, Agent(LLMFactory()))
eng4.initialize()
save_facilities(s4, {"restaurant": True, "hospital": True, "weapon": True})
revive(s4)
ap_rules.apply_game_settings(s4, {"max_rounds": 2})

async def run_civil():
    eng4.bind_save(saves.create("测试-文明财富胜"))
    for _ in range(2):
        await eng4.step()

asyncio.get_event_loop().run_until_complete(run_civil())
check("文明模式 → wealth", eng4.win_reason == "wealth", eng4.win_reason)
check("文明模式 → 有胜者", bool(eng4.winner), str(eng4.winner))

# ================= 5) 发言配额 =================
save_facilities(s, {"restaurant": True, "hospital": True, "weapon": True})
revive(s)
actor = s.query(Character).filter_by(alive=True).first()
def msg_count(kind, rnd):
    q = s.query(Message).filter_by(round=rnd, from_name=actor.name)
    rows = q.all()
    if kind == "public":
        return sum(1 for m in rows if (not m.is_private) and m.to_name == "all")
    if kind == "whisper":
        return sum(1 for m in rows if m.is_private and m.to_name != actor.name
                   and not m.is_system)
    return sum(1 for m in rows if m.is_private and m.to_name == actor.name
               and not m.is_system)

others = [c.name for c in s.query(Character).filter(Character.alive.is_(True),
                                                   Character.id != actor.id).all()]
other = others[0]

# 5.1 两次公开 → 只发 1 条
actor.action_points = 100
res = execute_actions(s, actor, [
    {"name": "speak", "args": {"to": "all", "content": "第一条公开"}},
    {"name": "speak", "args": {"to": "all", "content": "第二条公开"}},
], 99, survival=True)
s.commit()
check("两次公开只发出 1 条", msg_count("public", 99) == 1, f"public={msg_count('public', 99)}")
check("超额时有系统提示", any("quota for this round is used up" in f for f in res["feedback"]), str(res["feedback"][-1:]))
check("speak_used 记录 public=1", res["speech_used"].get("public") == 1, str(res["speech_used"]))

# 5.2 悄悄话两次 → 只发 1 条
actor.action_points = 100
res = execute_actions(s, actor, [
    {"name": "speak", "args": {"to": other, "content": "悄悄1"}},
    {"name": "speak", "args": {"to": other, "content": "悄悄2"}},
], 98, survival=True)
s.commit()
check("两次悄悄话只发出 1 条", msg_count("whisper", 98) == 1, f"whisper={msg_count('whisper', 98)}")

# 5.3 三种听众各 1 次 → 全部通过
actor.action_points = 100
res = execute_actions(s, actor, [
    {"name": "speak", "args": {"to": "all", "content": "公开"}},
    {"name": "speak", "args": {"to": other, "content": "悄悄"}},
    {"name": "speak", "args": {"to": "self", "content": "独白"}},
], 97, survival=True)
s.commit()
check("三渠道各1次 → 全部发出", (msg_count("public", 97), msg_count("whisper", 97), msg_count("self", 97)) == (1, 1, 1),
      f"public/whisper/self={msg_count('public', 97)}/{msg_count('whisper', 97)}/{msg_count('self', 97)}")
check("无超额提示", not any("quota for this round is used up" in f for f in res["feedback"]),
      str([f for f in res["feedback"] if "quota" in f]))

# 5.4 独白两次 → 只发 1 条
actor.action_points = 100
res = execute_actions(s, actor, [
    {"name": "speak", "args": {"to": "self", "content": "独白A"}},
    {"name": "speak", "args": {"to": "self", "content": "独白B"}},
], 96, survival=True)
s.commit()
check("两次独白只发出 1 条", msg_count("self", 96) == 1, f"self={msg_count('self', 96)}")

# 5.5 超额不扣行动点
actor.action_points = 100
execute_actions(s, actor, [
    {"name": "speak", "args": {"to": "all", "content": "a"}},
    {"name": "speak", "args": {"to": "all", "content": "b"}},
], 95, survival=True)
s.commit()
check("超额发言不扣行动点", float(actor.action_points) == 100.0, f"ap={actor.action_points}")

# ================= 6) 提示文案 =================
save_facilities(s, {"restaurant": False, "hospital": False, "weapon": False})
obs = eng._build_observation(actor, 1)   # noqa: SLF001
vtxt = obs["rules"]["victory"]
check("生存 victory 文案：唯一条件", "exactly one win condition" in vtxt and "last player alive" in vtxt, vtxt[:40])
check("生存 victory 文案：超时无人获胜", "NO WINNER" in vtxt)
stxt = obs["rules"]["speech"]
check("speech 文案三渠道各1次", "1 whisper" in stxt and "1 monologue" in stxt
      and "1 public statement" in stxt, stxt[:120])

save_facilities(s, {"restaurant": True, "hospital": True, "weapon": True})
obs2 = eng._build_observation(actor, 1)
check("文明 victory 文案仍是两条件", "two decisions" in obs2["rules"]["victory"],
      obs2["rules"]["victory"][:40])

from app.agents.tools import build_tool_specs
specs = build_tool_specs(survival=True)
speak_desc = [t["function"]["description"] for t in specs if t["function"]["name"] == "speak"][0]
check("speak 工具描述含配额", "Speech quota" in speak_desc)

passed = sum(1 for _, c, _ in results if c)
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
