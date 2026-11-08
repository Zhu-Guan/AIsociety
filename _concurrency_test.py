"""隔离测试：回合串行化（step 互斥锁 / 被打断回合补记录 / 循环不静默停摆）"""
import asyncio, os, sys, glob, shutil
sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_cc_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_cc_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"
os.environ["WORLD_TICK"] = "0.05"

for p in glob.glob("_cc_test.db*"):
    try: os.remove(p)
    except: pass
if os.path.isdir("_cc_saves"): shutil.rmtree("_cc_saves")

from app.db import SessionLocal, init_db, Character, Round, save_facilities
from app import rules as ap_rules
from app.agents.llm import LLMFactory, Decision
from app.agents.agent import Agent
from app.engine.world import make_engine
from app import saves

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


def fresh_engine():
    s = SessionLocal()
    s.query(Round).delete(); s.commit()
    save_facilities(s, {"restaurant": False, "hospital": False, "weapon": False})
    eng = make_engine(s, NullAgent())
    ap_rules.apply_game_settings(s, {"max_rounds": 100})
    return s, eng


# ---------- 1) 并发 step 必须串行 ----------
s, eng = fresh_engine()

active = {"now": 0, "peak": 0}
orig = eng._step_impl
async def slow_impl():
    active["now"] += 1
    active["peak"] = max(active["peak"], active["now"])
    try:
        await asyncio.sleep(0.05)      # 制造重叠窗口：没有锁就一定会并行
        return await orig()
    finally:
        active["now"] -= 1
eng._step_impl = slow_impl

async def fire_three():
    eng.bind_save(saves.create("并发测试"))
    return await asyncio.gather(eng.step(), eng.step(), eng.step())

got = asyncio.get_event_loop().run_until_complete(fire_three())
check("三个并发 step 全部成功返回", len(got) == 3, str(got))
check("同一时刻最多只有 1 个回合在跑", active["peak"] == 1, f"peak={active['peak']}")
check("回合号连续递增 1/2/3", sorted(got) == [1, 2, 3], f"got={sorted(got)}")
nums = [r.round_no for r in s.query(Round).order_by(Round.round_no).all()]
check("rounds 表无重复、无缺号", nums == [1, 2, 3], f"rounds={nums}")
check("current_round 与落库回合数一致", eng.current_round == 3, str(eng.current_round))

# ---------- 2) 被打断的回合会补占位记录，历史不跳号 ----------
eng._record_interrupted_round(5, "测试用：模拟中途异常")
nums2 = [r.round_no for r in s.query(Round).order_by(Round.round_no).all()]
check("补记后 rounds 为 1,2,3,5（缺 4 但不缺 5 之后的号）", nums2 == [1, 2, 3, 5], f"rounds={nums2}")
eng._record_interrupted_round(5, "重复调用")
nums3 = [r.round_no for r in s.query(Round).order_by(Round.round_no).all()]
check("重复补记不会插入重复行", nums3 == [1, 2, 3, 5], f"rounds={nums3}")

# ---------- 3) 单回合异常不会让循环静默停摆 ----------
s2, eng2 = fresh_engine()
eng2.bind_save(saves.create("异常恢复测试"))
# 在「回合号已经 +1 之后」制造一次失败（_snapshot 在回合末被调用），
# 这样能真实模拟「回合号被吃掉、数据没落库」的现场
calls = {"n": 0}
orig_snap = eng2._snapshot
def flaky_snapshot(r):
    calls["n"] += 1
    if calls["n"] == 2:
        raise RuntimeError("模拟：回合末写快照时炸了")
    return orig_snap(r)
eng2._snapshot = flaky_snapshot

async def run_briefly():
    task = asyncio.create_task(eng2.run_loop())
    for _ in range(200):          # 最多等 ~10s（TICK 已调到 0.05s）
        await asyncio.sleep(0.05)
        if eng2.current_round >= 5:
            break
    eng2.running = False
    await asyncio.wait_for(task, timeout=10)

asyncio.get_event_loop().run_until_complete(run_briefly())
nums4 = [r.round_no for r in s2.query(Round).order_by(Round.round_no).all()]
check("异常回合之后循环继续跑（跑到第 5 回合）", eng2.current_round >= 5, f"round={eng2.current_round}")
check("被中断的回合也被补记，历史回合号连续",
      nums4 == list(range(1, len(nums4) + 1)) and len(nums4) >= 5, f"rounds={nums4}")

# ---------- 4) wait_idle：空闲时立刻返回 ----------
ok = asyncio.get_event_loop().run_until_complete(eng.wait_idle(timeout=1))
check("空闲时 wait_idle 立即成功", ok is True, str(ok))

passed = sum(1 for _, c, _ in results if c)
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
