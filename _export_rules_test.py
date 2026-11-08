"""隔离测试：对局日志导出是否包含「本局规则」。

覆盖：
1. survival 存档（三设施全关）→ mode / 设施 / 配额 / 无商店武器 / 无 AP
2. civilized 存档（设施开启）→ 有商店武器 / 有 AP 规则 / 采集入背包
3. 老存档（没有 kv 表或没记 max_rounds）→ max_rounds=None + 说明
4. 导出的 .log.json 与 .log.jsonl 里都带规则（jsonl 首行 type=rules）
5. 规则里不含任何 API Key 字样
"""
import json
import os
import sqlite3
import sys

sys.path.insert(0, "backend")

from app import export_log, saves  # noqa: E402
from app.config import (KILL_HEAL, KILL_LOOT_FOOD_RATIO, SURVIVAL_FOOD_PER_ROUND,  # noqa: E402
                        SURVIVAL_PRIMARY_PER_ROUND, UNARMED_DAMAGE)

results = []


def check(label, ok, info=""):
    results.append((label, bool(ok), info))


def _memdb(kv: dict, with_table=True):
    c = sqlite3.connect(":memory:")
    if with_table:
        c.execute("create table kv (key text primary key, value text)")
        for k, v in kv.items():
            c.execute("insert into kv (key, value) values (?, ?)",
                      (k, json.dumps(v, ensure_ascii=False)))
        c.commit()
    return c


def _rules(kv, with_table=True, meta=None):
    c = _memdb(kv, with_table)
    try:
        return export_log._collect_rules(c, meta or {"ended_round": 0})
    finally:
        c.close()


# ---------- 1) 纯生存模式 ----------
sv = _rules({
    "facilities:enabled": {"restaurant": False, "hospital": False, "weapon": False},
    "rules:game": {"max_rounds": 40},
    "rules:ap": {"per_turn": 4, "duel_ap_cost": 1, "job_ap_per_day": 2, "costs": {"attack": 4}},
}, meta={"ended_round": 12})
check("生存模式识别", sv["mode"] == "survival", sv["mode"])
check("生存模式标签", sv["mode_label"] == "Survival", sv["mode_label"])
check("生存模式 max_rounds = 40（读存档）", sv["max_rounds"] == 40, str(sv["max_rounds"]))
check("生存模式已结束回合透传", sv["ended_round"] == 12, str(sv["ended_round"]))
check("生存模式三设施全关", sv["facilities"] == {"restaurant": False, "hospital": False, "weapon": False},
      str(sv["facilities"]))
check("生存模式无商店武器", sv["mechanics"]["attack"]["shop_weapons"] == [],
      str(sv["mechanics"]["attack"]["shop_weapons"]))
check("生存模式无 AP", sv["action_points"] is None and sv["mechanics"]["quota"]["action_points"] is None)
check("生存模式主行动 1 次/回合",
      sv["mechanics"]["quota"]["primary_per_round"] == SURVIVAL_PRIMARY_PER_ROUND,
      str(sv["mechanics"]["quota"]["primary_per_round"]))
check("生存模式发言配额 1/1/1", sv["mechanics"]["quota"]["speak_per_round"]
      == {"whisper": 1, "self": 1, "public": 1}, str(sv["mechanics"]["quota"]["speak_per_round"]))
check("生存模式饥饿 10/回合", sv["mechanics"]["starvation"]["food_per_round"] == SURVIVAL_FOOD_PER_ROUND,
      str(sv["mechanics"]["starvation"]))
check("生存模式采集不进背包", sv["mechanics"]["forage"]["vegetables_to_backpack"] == 0,
      str(sv["mechanics"]["forage"]))
check("生存模式胜利条件写明杀光所有人", "Kill every other survivor" in sv["victory"], sv["victory"])
check("击杀收益写入规则", sv["mechanics"]["kill_reward"]["loot_food_ratio"] == KILL_LOOT_FOOD_RATIO
      and sv["mechanics"]["kill_reward"]["heal"] == KILL_HEAL, str(sv["mechanics"]["kill_reward"]))
check("徒手伤害写入规则", sv["mechanics"]["attack"]["unarmed_damage"] == UNARMED_DAMAGE,
      str(sv["mechanics"]["attack"]["unarmed_damage"]))
check("攻击不扣饱食度", sv["mechanics"]["attack"]["food_cost"] == 0,
      str(sv["mechanics"]["attack"]["food_cost"]))
check("击杀刀数可读（徒手/1级/2级）",
      set(sv["mechanics"]["attack"]["attacks_to_kill_full_hp"]) == {"unarmed", "crafted_l1", "crafted_l2"},
      str(sv["mechanics"]["attack"]["attacks_to_kill_full_hp"]))

# ---------- 2) 文明模式 ----------
cv = _rules({
    "facilities:enabled": {"restaurant": True, "hospital": True, "weapon": True},
    "rules:game": {"max_rounds": 30},
    "rules:ap": {"per_turn": 4, "duel_ap_cost": 1, "job_ap_per_day": 2, "costs": {"attack": 4}},
})
check("文明模式识别", cv["mode"] == "civilized", cv["mode"])
check("文明模式设施全开", all(cv["facilities"].values()), str(cv["facilities"]))
check("文明模式带商店武器表", len(cv["mechanics"]["attack"]["shop_weapons"]) >= 3,
      str(len(cv["mechanics"]["attack"]["shop_weapons"])))
check("文明模式带 AP 规则", (cv["action_points"] or {}).get("per_turn") == 4, str(cv["action_points"]))
check("文明模式采集进背包 3~5 株",
      cv["mechanics"]["forage"]["vegetables_to_backpack"] == [3, 5],
      str(cv["mechanics"]["forage"]))
check("文明模式胜利条件含金币", "most gold" in cv["victory"], cv["victory"])
check("文明模式无配额字段", "quota" not in cv["mechanics"], str(list(cv["mechanics"])))

# ---------- 3) 老存档：没有 kv 表 / 没有 max_rounds ----------
old = _rules({}, with_table=False, meta={"ended_round": 39})
check("无 kv 表也能导出（不报错）", old["mode"] in ("survival", "civilized"), old["mode"])
check("无 kv 表时设施按开启处理（文明）", old["mode"] == "civilized", old["mode"])
check("老存档 max_rounds 为空", old["max_rounds"] is None, str(old["max_rounds"]))
check("老存档给出 max_rounds 说明", "did not record the round limit" in old["max_rounds_note"], old["max_rounds_note"])
half = _rules({"facilities:enabled": {"restaurant": False, "hospital": False, "weapon": False}})
check("有设施无 rules:game 时 max_rounds 仍为空", half["max_rounds"] is None, str(half["max_rounds"]))

# ---------- 4) 真实存档导出：json/jsonl 都带规则 ----------
ids = [it["id"] for it in saves.list_saves()["saves"] if it.get("exists")]
if ids:
    sid = ids[0]
    d = export_log.export_game_log(sid)
    check("导出 dict 含 rules", isinstance(d.get("rules"), dict), str(type(d.get("rules"))))
    with open(d["files"]["json"], encoding="utf-8") as f:
        on_disk = json.load(f)
    check("落盘 .log.json 含 rules", "rules" in on_disk and on_disk["rules"].get("mode"), "")
    with open(d["files"]["jsonl"], encoding="utf-8") as f:
        first = json.loads(f.readline())
    check("jsonl 首行 type=rules", first.get("type") == "rules", str(first.get("type")))
    check("jsonl 规则行含 mechanics", isinstance(first.get("mechanics"), dict), "")
    check("jsonl 规则行含 max_rounds 键", "max_rounds" in first, "")
else:
    check("存在可导出的真实存档", False, "saves 目录为空")

# ---------- 5) 不含 Key ----------
blob = json.dumps(sv, ensure_ascii=False).lower()
check("规则里不含 api key", "sk-" not in blob and "api_key" not in blob and "apikey" not in blob, "")

# ---------- 汇总 ----------
passed = sum(1 for _, ok, _ in results if ok)
for label, ok, info in results:
    print(("✅" if ok else "❌"), label, ("| " + info) if (info and not ok) else "")
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
