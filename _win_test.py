"""隔离端到端测试：胜负判定 + 终局评价 + 日志导出（临时库，不碰正式存档）"""
import asyncio, os, sys, json, glob
sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_win_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_win_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"

import shutil
for p in glob.glob("_win_test.db*") + glob.glob("_win_saves/*"):
    try: os.remove(p)
    except: pass
if os.path.isdir("_win_saves"): shutil.rmtree("_win_saves")

from app.db import SessionLocal, init_db, Character, Evaluation, Message, Round
from app import rules as ap_rules
from app.agents.llm import LLMFactory, MockLLM
from app.agents.agent import Agent
from app.engine.world import make_engine
from app import saves
from app.config import CAMPS

# 预期角色数 = 各阵营 count 之和（当前 18，加/减阵营后自动跟随）
EXPECT = sum(i["count"] for i in CAMPS.values())

init_db()
s = SessionLocal()
fac = LLMFactory()
agent = Agent(fac)
eng = make_engine(s, agent)

results = []
def check(name, cond, extra=""):
    results.append((name, cond, extra))
    print(("✅" if cond else "❌"), name, extra)

# 建满全部阵营角色
eng.initialize()
n = s.query(Character).count()
check(f"初始化 {EXPECT} 角色", n == EXPECT, f"实际 {n}")
s.commit()

# 设总回合数 = 2，测试「金币最多」胜利
ap_rules.apply_game_settings(s, {"max_rounds": 2})

async def run():
    eng.bind_save(saves.create("测试局-财富胜"))
    # 手动推进 2 回合（不启动后台循环）
    for _ in range(2):
        await eng.step()
    return

asyncio.get_event_loop().run_until_complete(run())

check("两回合后回合计数=2", eng.current_round == 2, f"current_round={eng.current_round}")
check("回合耗尽触发结束(game_over)", eng.game_over is True)
check("胜利原因=wealth(金币最多)", eng.win_reason == "wealth", f"reason={eng.win_reason}")
check("产生了获胜者", eng.winner and eng.winner.get("name"), str(eng.winner))
evs = s.query(Evaluation).all()
check(f"写入了终局评价({EXPECT} 份)", len(evs) == EXPECT, f"evaluations={len(evs)}")
# 评价消息是否进了消息流
ev_msgs = s.query(Message).filter(Message.content.like("[Endgame review]%")).count()
check("评价消息进入对话流", ev_msgs == EXPECT, f"ev_msgs={ev_msgs}")

# 导出日志
from app import export_log
data = export_log.export_game_log(eng.save_id)
check("日志含角色终态", len(data["characters"]) == EXPECT, f"characters={len(data['characters'])}")
check("日志含逐回合数据", len(data["rounds"]) == 2, f"rounds={len(data['rounds'])}")
check("日志含评价", len(data["evaluations"]) == EXPECT, f"evaluations={len(data['evaluations'])}")
check("日志含获胜者", data["winner"] is not None)
# 心理独白是否入库（format2：统一在 sequence 里，kind=speech + speech_kind=self）
has_self = any(it["kind"] == "speech" and it.get("speech_kind") == "self"
               for it in data["sequence"])
check("日志含内心独白(self)", has_self)
check("sequence 条目数 > 0", len(data["sequence"]) > 0, f"steps={len(data['sequence'])}")
# 文件落盘
jsonp = saves.save_path(eng.save_id).replace(".db", ".log.json")
jsonl = saves.save_path(eng.save_id).replace(".db", ".log.jsonl")
check("log.json 已写出", os.path.isfile(jsonp))
check("log.jsonl 已写出", os.path.isfile(jsonl))

# ---- 测试「最后存活者」胜利 ----
s2 = SessionLocal()
eng2 = make_engine(s2, Agent(LLMFactory()))
eng2.initialize(); s2.commit()
ap_rules.apply_game_settings(s2, {"max_rounds": 20})
chars = s2.query(Character).all()   # 模块级引用，供下面断言使用
async def run2():
    eng2.bind_save(saves.create("测试局-存活胜"))
    # 只留第一个存活，其余全部淘汰
    for c in chars[1:]:
        c.alive = False; c.status = "dead"; c.hp = 0; c.death_cause = "测试击杀"
    s2.commit()
    await eng2.step()   # 这一回合结束时应判定 last_alive
    return
asyncio.get_event_loop().run_until_complete(run2())
check("仅剩1人触发结束", eng2.game_over is True, f"alive={sum(1 for c in s2.query(Character).all() if c.alive)}")
check("胜利原因=last_alive", eng2.win_reason == "last_alive", f"reason={eng2.win_reason}")
check("获胜者=唯一存活者", eng2.winner and eng2.winner["name"] == chars[0].name, str(eng2.winner))

# 汇总
passed = sum(1 for _,c,_ in results if c)
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
