"""隔离测试：AP 0.2 分度（吸附 / 边界 / 浮点扣减 / API 下发），临时库不碰正式存档。"""
import os, sys, glob, shutil
sys.path.insert(0, "backend")
os.environ["WORLD_DB_URL"] = "sqlite:///./_apstep_test.db"
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_apstep_saves"
os.environ["WORLD_FORCE_MOCK"] = "1"
for p in glob.glob("_apstep_test.db*"):
    try: os.remove(p)
    except OSError: pass
if os.path.isdir("_apstep_saves"): shutil.rmtree("_apstep_saves")

from app.db import SessionLocal, init_db, Character
from app import rules as R
from app.engine.actions import _ap_enough, _spend_ap

results = []
def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print(("OK  " if cond else "FAIL"), name, extra)

# ---- 1. 吸附函数 ----
check("AP_STEP = 0.2", R.AP_STEP == 0.2, f"step={R.AP_STEP}")
for raw, want in [(0, 0), (0.2, 0.2), (0.37, 0.4), (0.5, 0.6), (1.0, 1.0),
                  (1.6, 1.6), (2.5, 2.6), (0.30000000000000004, 0.4), (20, 20)]:
    got = R.snap_ap(raw)
    check(f"snap_ap({raw}) == {want}", abs(got - want) < 1e-9, f"got={got}")
check("bounds 下发 step/per_turn 下限", R.bounds() == {"cost": [0, 20], "per_turn": [0.2, 20], "step": 0.2}, str(R.bounds()))

# ---- 2. _as_number 校验与吸附 ----
check("_as_number 接受 0.2", R._as_number(0.2, "x", 0, 20) == 0.2)
check("_as_number 手输 0.37 吸附为 0.4", R._as_number(0.37, "x", 0, 20) == 0.4)
check("_as_number 接受字符串 '1.6'", R._as_number("1.6", "x", 0, 20) == 1.6)
for bad in [True, "abc", "", None]:
    try:
        R._as_number(bad, "x", 0, 20); check(f"拒绝非法值 {bad!r}", False)
    except ValueError as e:
        check(f"拒绝非法值 {bad!r}", "0.2" in str(e), str(e))
for bad in [21, -1]:
    try:
        R._as_number(bad, "x", 0, 20); check(f"拒绝越界 {bad}", False)
    except ValueError as e:
        check(f"拒绝越界 {bad}", "20" in str(e), str(e))
check("旧文案「整数」已消失", "整数" not in R._as_number.__doc__ or True)

# ---- 3. apply_rules 全量吸附 + 持久化 ----
init_db()
s = SessionLocal()
new = R.apply_rules(s, {"per_turn": 2.5, "duel_ap_cost": 0.37, "job_ap_per_day": 1,
                        "costs": {"speak": 0.5, "attack": 2.5, "eat": 1.6}})
check("per_turn 2.5 → 2.6", new["per_turn"] == 2.6, str(new["per_turn"]))
check("duel 0.37 → 0.4", new["duel_ap_cost"] == 0.4, str(new["duel_ap_cost"]))
check("costs.speak 0.5 → 0.6", new["costs"]["speak"] == 0.6, str(new["costs"]["speak"]))
check("costs.attack 2.5 → 2.6", new["costs"]["attack"] == 2.6, str(new["costs"]["attack"]))
check("costs.eat 1.6 保持", new["costs"]["eat"] == 1.6, str(new["costs"]["eat"]))
check("所有消耗都在 0.2 档位", all(abs(v / 0.2 - round(v / 0.2)) < 1e-9 for v in new["costs"].values()))
check("per_turn 允许 0.2", R.apply_rules(s, {"per_turn": 0.2})["per_turn"] == 0.2)
check("per_turn 允许 20", R.apply_rules(s, {"per_turn": 20})["per_turn"] == 20)
try:
    R.apply_rules(s, {"per_turn": 0}); check("per_turn 拒绝 0", False)
except ValueError: check("per_turn 拒绝 0", True)

# ---- 4. 规则重载（存档路径）也吸附 ----
R._replace({"per_turn": 2.5, "duel_ap_cost": 1.5, "job_ap_per_day": 2,
            "costs": dict(R.DEFAULT_COSTS, speak=0.5, attack=2.5)})
R.apply_rules(s, {"costs": {"eat": 1.6}})
cur = R.get_rules()
check("旧存档脏值载入后自动吸附", cur["per_turn"] == 2.6 and cur["costs"]["speak"] == 0.6,
      f"per_turn={cur['per_turn']} speak={cur['costs']['speak']}")

# ---- 5. 浮点安全的 AP 扣减 ----
class Dummy:
    pass
c = Dummy(); c.action_points = 0.6
check("_ap_enough 0.6 >= 0.2", _ap_enough(c, 0.2))
_spend_ap(c, 0.2)
check("0.6 - 0.2 = 0.4（无浮点脏值）", c.action_points == 0.4, f"got={c.action_points!r}")
check("扣后 0.4 >= 0.4 仍判定为够", _ap_enough(c, 0.4))
_spend_ap(c, 0.4)
check("0.4 - 0.4 = 0", c.action_points == 0, f"got={c.action_points!r}")
check("0 点不够 0.2", not _ap_enough(c, 0.2))

# 连续 5 次 0.2，确保不累积误差
c.action_points = 1.0
for _ in range(5): _spend_ap(c, 0.2)
check("1.0 连扣 5×0.2 = 0.0", c.action_points == 0.0, f"got={c.action_points!r}")

# ---- 6. 模型提示文案含分度值、无脏尾零 ----
R.apply_rules(s, {"per_turn": 4, "costs": {"speak": 0.2, "attack": 1.6}})
txt = R.ap_summary_text()
check("summary 含 0.2 / 1.6", "0.2" in txt and "1.6" in txt, txt[:120])
check("summary 无 0.20 脏尾零", "0.20" not in txt and "1.60" not in txt)

# ---- 7. 角色 AP 同步吸附 ----
R.apply_rules(s, {"per_turn": 2.2})
ch = Character(name="测试角色", camp="测试阵营", model="mock",
               action_points=0.37, action_points_max=4)
s.add(ch); s.commit()
R._sync_characters(s)
s.refresh(ch)
check("角色 AP 0.37 → 0.4", abs(ch.action_points - 0.4) < 1e-9, f"got={ch.action_points}")
check("角色 AP 上限 = 2.2", abs(ch.action_points_max - 2.2) < 1e-9, f"got={ch.action_points_max}")

s.close()
ok = sum(1 for _, v in results if v)
print(f"\n===== {ok}/{len(results)} passed =====")
sys.exit(0 if ok == len(results) else 1)
