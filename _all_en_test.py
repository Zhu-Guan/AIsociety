"""隔离测试：全英文（提示词 / 工具 / 规则 / 导出日志）+ 血量上限 120

覆盖：
 1) MAX_HP / INIT_HP = 120，且所有提示词里的「几刀杀一人」跟随常量
 2) 系统提示词（build_system_prompt / build_evaluate_prompt）无中文
 3) 工具描述（survival / 文明双模式）无中文
 4) observation.rules 无中文
 5) Mock 素材无中文
 6) 跑一局（Mock）→ 导出 .log.json / .log.jsonl / .timeline.html 三者均无中文
 7) 旧存档的英文映射表（物品名 / 目标 / 事件 type / 死因）可用
"""
import asyncio
import glob
import json
import os
import re
import shutil
import sys

sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_en_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_en_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"

for p in glob.glob("_en_test.db*"):
    try:
        os.remove(p)
    except OSError:
        pass
if os.path.isdir("_en_saves"):
    shutil.rmtree("_en_saves")

from app import export_log, saves
from app import rules as ap_rules
from app.agents.agent import Agent
from app.agents.llm import Decision, LLMFactory, MockLLM
from app.agents.prompt import build_evaluate_prompt, build_system_prompt
from app.agents.tools import build_tool_specs
from app.config import (CAMPS, INIT_HP, ITEM_NAME_ZH_TO_EN, MAX_FOOD,
                        MAX_HP, UNARMED_DAMAGE, CRAFT_L1_DAMAGE, CRAFT_L2_DAMAGE)
from app.db import Character, Round, SessionLocal, init_db, save_facilities
from app.engine.world import make_engine

init_db()
results = []


def check(name, cond, extra=""):
    results.append((name, cond, extra))
    print(("✅" if cond else "❌"), name, extra)


# 任何 CJK 汉字 / 中文标点都算「不是英文」（保留 · ★ ① 这类非汉字符号不管）
CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff01-\uff60]")


def cjk_in(obj, path="") -> list:
    """递归找出 obj 里所有含中文的字符串，返回 [(path, snippet)]。"""
    hits = []
    if isinstance(obj, str):
        m = CJK.search(obj)
        if m:
            s = max(0, m.start() - 18)
            hits.append((path, obj[s:m.start() + 18].replace("\n", " ")))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                m = CJK.search(k)
                if m:
                    hits.append((f"{path}.<key>", k))
            hits += cjk_in(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            hits += cjk_in(v, f"{path}[{i}]")
    return hits


def show(hits, n=3):
    return " | ".join(f"{p}:{s}" for p, s in hits[:n])


# ================= 1) 血量 =================
check("MAX_HP = 120", MAX_HP == 120, str(MAX_HP))
check("INIT_HP = 120", INIT_HP == 120, str(INIT_HP))
check("徒手 10 / L1 11 / L2 13（平衡后）",
      (UNARMED_DAMAGE, CRAFT_L1_DAMAGE, CRAFT_L2_DAMAGE) == (10, 11, 13),
      f"{UNARMED_DAMAGE}/{CRAFT_L1_DAMAGE}/{CRAFT_L2_DAMAGE}")

# ================= 2) 世界与角色 =================
s = SessionLocal()
save_facilities(s, {"restaurant": False, "hospital": False, "weapon": False})   # 生存模式
eng = make_engine(s, Agent(LLMFactory()))
eng.initialize()
s.commit()

chars = s.query(Character).all()
check(f"初始化 {sum(i['count'] for i in CAMPS.values())} 角色", len(chars) > 0, f"实际 {len(chars)}")
c0 = chars[0]
check("角色初始血量 = 120", c0.hp == 120, str(c0.hp))

obs = eng._build_observation(c0, 1)   # noqa: SLF001

# ================= 3) 系统提示词 =================
sys_prompt = build_system_prompt(c0, obs)
hits = cjk_in(sys_prompt, "prompt")
check("系统提示词无中文", not hits, show(hits))
check("系统提示词以英文语言铁律开头", "LANGUAGE" in sys_prompt[:200], sys_prompt[:60])
check("系统提示词写明血量上限 120", str(MAX_HP) in sys_prompt)
check(f"系统提示词写明 L2 需 {max(1, -(-MAX_HP // CRAFT_L2_DAMAGE))} 刀",
      f"{max(1, -(-MAX_HP // CRAFT_L2_DAMAGE))} hits" in sys_prompt or
      f"needs about {max(1, -(-MAX_HP // CRAFT_L2_DAMAGE))}" in sys_prompt)

ev_prompt = build_evaluate_prompt(c0, {"winner": "GPT-01", "reason": "last_alive", "rounds": 3})
hits = cjk_in(ev_prompt, "eval_prompt")
check("复盘提示词无中文", not hits, show(hits))

# ================= 4) 工具描述 =================
for survival in (True, False):
    specs = build_tool_specs(survival=survival)
    hits = cjk_in(specs, f"tools(survival={survival})")
    check(f"工具描述无中文（survival={survival}）", not hits, show(hits))
    check(f"工具数量合理（survival={survival}）", len(specs) >= 10, str(len(specs)))

# ================= 5) observation.rules =================
hits = cjk_in(obs.get("rules", {}), "rules")
check("observation.rules 无中文", not hits, show(hits))
hits = cjk_in({k: v for k, v in obs.items() if k != "rules"}, "obs")
check("observation 其余部分无中文", not hits, show(hits))
check("rules 里血量是 120",
      str(MAX_HP) in json.dumps(obs["rules"], ensure_ascii=False))

# ================= 6) Mock 素材 =================
mock = MockLLM()
check("Mock 发言素材无中文", not cjk_in(mock._LINES_CUR if hasattr(mock, "_LINES_CUR") else [], "mock"))
from app.agents import llm as llm_mod
check("Mock 英文素材非空", len(llm_mod._LINES_EN) >= 5, str(len(llm_mod._LINES_EN)))
check("Mock 英文素材无中文", not cjk_in(llm_mod._LINES_EN, "LINES_EN"))

# ================= 7) 跑一局并导出 =================
save_facilities(s, {"restaurant": True, "hospital": True, "weapon": True})      # 文明模式（设施全开）
ap_rules.apply_game_settings(s, {"max_rounds": 3})
eng2 = make_engine(s, Agent(LLMFactory()))
sid = None


async def run_game():
    global sid
    sv = saves.create("English verification run")
    sid = sv["id"]
    eng2.bind_save(sv)
    for _ in range(3):
        await eng2.step()


asyncio.get_event_loop().run_until_complete(run_game())
s.commit()

saved = [x for x in saves.list_saves().get("saves", []) if x["id"] == sid]
check("存档已写入", bool(saved), str(sid))

data = export_log.export_game_log(sid)
files = data["files"]
check("导出文件存在", all(os.path.isfile(p) for p in files.values()), str(files))

# --- .log.json ---
js = json.load(open(files["json"], encoding="utf-8"))
hits = cjk_in(js, "log.json")
check("log.json 无中文", not hits, show(hits))
check("log.json 规则段为英文模式标签",
      js["rules"]["mode_label"] in ("Survival", "Civilized"), js["rules"]["mode_label"])
check("log.json 记录 max_hp=120", js["rules"].get("mechanics", {}).get("hp", {}).get("max") == 120,
      str(js["rules"].get("mechanics", {}).get("hp")))
check("log.json 有 sequence", len(js.get("sequence", [])) > 0, str(len(js.get("sequence", []))))

# --- .log.jsonl ---
lines = [json.loads(l) for l in open(files["jsonl"], encoding="utf-8") if l.strip()]
hits = cjk_in(lines, "log.jsonl")
check("log.jsonl 无中文", not hits, show(hits))
types = {r.get("event_type") for r in lines if r.get("event_type")}
check("事件 type 全英文", all(t in {"War", "Elimination", "Alliance", "Betrayal",
                                   "Duel", "Job", "Auction", "Loot"} for t in types),
      str(sorted(types)))

# --- .timeline.html ---
html = open(files["html"], encoding="utf-8").read()
hits = cjk_in(html, "timeline.html")
check("timeline.html 无中文", not hits, show(hits))
check("timeline.html 是英文界面", 'lang="en"' in html and "Timeline" in html)
check("timeline.html 显示血量上限 120", "120" in html)

# ================= 8) 旧存档映射表 =================
check("旧中文物品名可映射", ITEM_NAME_ZH_TO_EN.get("野菜") in ("Wild Greens", "wild greens"),
      str(ITEM_NAME_ZH_TO_EN.get("野菜")))
check("旧事件 type 可映射", export_log._event_type("决斗") == "Duel", export_log._event_type("决斗"))
check("旧死因可翻译",
      "starved" in export_log._death_cause("饿死").lower(),
      export_log._death_cause("饿死"))

passed = sum(1 for _, ok, _ in results if ok)
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
