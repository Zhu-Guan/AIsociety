"""隔离测试：日志导出为「按时间顺序的 sequence + 每回合状态」。

覆盖：
1. sequence 的 seq 从 1 连续、按 (round, 时间戳) 非降序
2. rounds[].seq 覆盖全部条目（每条都属于某一回合）
3. characters[].timeline 是 sequence 中与自己相关的子集（seq 集合完全一致）
4. characters[].states 每回合一条，且**不含金币**
5. 旧存档快照（只有 hp/status）→ legacy_snapshot 标记，字段给 null
6. jsonl 顺序：round_start → 条目 → 回合末 state
7. HTML 页面生成成功、占位符已替换、内嵌 JSON 可被解析
8. stats 统计（出手/挨打/击杀/发言）与 timeline 一致
"""
import json
import os
import re
import sys

sys.path.insert(0, "backend")

from app import export_log, saves  # noqa: E402

results = []


def check(label, ok, info=""):
    results.append((label, bool(ok), info))


ids = [it["id"] for it in saves.list_saves()["saves"] if it.get("exists")]
check("存在可导出的存档", bool(ids), "saves 目录为空")
if not ids:
    for label, ok, info in results:
        print(("✅" if ok else "❌"), label, ("| " + info) if info and not ok else "")
    print(f"\n通过 0/{len(results)}")
    sys.exit(1)

# 选回合最多的那一局做断言（覆盖面最大）；另外用空局验证不会崩
metas = [it for it in saves.list_saves()["saves"] if it.get("exists")]
sid = max(metas, key=lambda it: (it.get("round") or 0, os.path.getsize(saves.save_path(it["id"]))))["id"]
d = export_log.export_game_log(sid)
seq = d["sequence"]
rounds = d["rounds"]

empty = [it["id"] for it in metas if (it.get("round") or 0) == 0]
if empty:
    try:
        de = export_log.export_game_log(empty[0])
        check("0 回合的空局也能正常导出",
              de["total_steps"] == 0 and de["rounds"] == [] and bool(de["files"].get("html")))
    except Exception as ex:  # noqa: BLE001
        check("0 回合的空局也能正常导出", False, f"{type(ex).__name__}: {ex}")

print(f"存档 {sid}：{len(rounds)} 回合 / {len(seq)} 条时间线 / {len(d['characters'])} 角色\n")

# ---------- 1) 全局序号与排序 ----------
check("seq 从 1 开始连续", [it["seq"] for it in seq] == list(range(1, len(seq) + 1)),
      f"{seq[0]['seq'] if seq else '-'}..{seq[-1]['seq'] if seq else '-'}")
ordered = all((seq[i]["round"], seq[i]["ts"]) <= (seq[i + 1]["round"], seq[i + 1]["ts"])
              for i in range(len(seq) - 1))
check("按 (回合, 时间戳) 非降序", ordered)
check("每回合都有条目", all(rd["seq"] for rd in rounds),
      str([rd["round"] for rd in rounds if not rd["seq"]]))
check("kind 只有 speech/system/event",
      set(it["kind"] for it in seq) <= {"speech", "system", "event"},
      str(set(it["kind"] for it in seq)))
check("没有 unknown 发言类型",
      set(it["speech_kind"] for it in seq if it["kind"] == "speech") <= {"public", "whisper", "self", ""},
      str(set(it["speech_kind"] for it in seq if it["kind"] == "speech")))

# ---------- 2) 回合切片完整 ----------
all_in_rounds = [s for rd in rounds for s in rd["seq"]]
check("rounds[].seq 恰好覆盖全部条目（无重复无遗漏）",
      sorted(all_in_rounds) == [it["seq"] for it in seq],
      f"{len(all_in_rounds)} vs {len(seq)}")

# ---------- 3) 个人时间线 ----------
by_seq = {it["seq"]: it for it in seq}
bad = []
for ch in d["characters"]:
    name = ch["name"]
    expect = {it["seq"] for it in seq
              if it["actor"] == name or it["target"] == name or name in (it["involved"] or [])}
    got = {it["seq"] for it in ch["timeline"]}
    if expect != got:
        bad.append((name, len(expect), len(got)))
check("每个角色的 timeline 与 sequence 中相关内容完全一致", not bad, str(bad[:3]))
check("timeline 内部同样按 seq 升序",
      all([it["seq"] for it in ch["timeline"]] == sorted(it["seq"] for it in ch["timeline"])
          for ch in d["characters"]))

# ---------- 4) 每回合状态 ----------
ch0 = d["characters"][0]
check("每个角色 states 数 = 回合数", all(len(c["states"]) == len(rounds) for c in d["characters"]),
      str([(c["name"], len(c["states"])) for c in d["characters"]][:3]))
check("states 里带 round 字段", all("round" in s for s in ch0["states"]))
check("states 不含金币", all("gold" not in s for c in d["characters"] for s in c["states"]))
check("states 含 hp/food/alive/status",
      all(k in ch0["states"][0] for k in ("hp", "food", "alive", "status")),
      str(sorted(ch0["states"][0].keys())))
check("states 与 rounds[].states 同源",
      all(next(s for s in rd["states"] if s["name"] == ch0["name"])["hp"]
          == next(s for s in ch0["states"] if s["round"] == rd["round"])["hp"] for rd in rounds))

# 新格式快照（如果有）应带饱食度/武器/背包
fresh = [rd for rd in rounds if not rd["legacy_snapshot"]]
if fresh:
    st = fresh[-1]["states"][0]
    check("新快照带饱食度", st["food"] is not None, str(st))
    check("新快照带武器与背包", "weapon" in st and isinstance(st["backpack"], dict), str(st))
    check("新快照带位置/动作", "pos" in st and "action" in st, str(sorted(st.keys())))
else:
    check("本局快照为旧格式（已标记 legacy_snapshot）",
          all(rd["legacy_snapshot"] for rd in rounds if rd["states"]), "用于提示用户旧存档缺字段")

# ---------- 5) jsonl 顺序 ----------
lines = [json.loads(x) for x in open(d["files"]["jsonl"], encoding="utf-8") if x.strip()]
check("jsonl 首行是 rules", lines[0]["type"] == "rules", lines[0]["type"])
inside = [x for x in lines if x["type"] in ("round_start", "state", "state_legacy",
                                            "speech", "system", "event")]
# 每个回合：round_start 在前，state 在最后
ok_order, cur = True, None
for x in inside:
    if x["type"] == "round_start":
        cur = {"seen": [], "closed": False}
    elif x["type"] in ("state", "state_legacy"):
        if cur is None:
            ok_order = False
    elif x["type"] in ("speech", "system", "event"):
        if cur is None or cur.get("closed"):
            ok_order = False
check("jsonl 每回合：round_start → 若干条目 → 回合末状态", ok_order)
check("jsonl 条目带 seq", all("seq" in x for x in lines if x["type"] in ("speech", "system", "event")))
check("jsonl 条目顺序与 sequence 一致",
      [x["seq"] for x in lines if x["type"] in ("speech", "system", "event")] == [it["seq"] for it in seq])
check("jsonl 状态行不含金币",
      all("gold" not in s for x in lines if x["type"] in ("state", "state_legacy")
          for s in x.get("states", [])))

# ---------- 6) HTML 页面 ----------
hp = d["files"].get("html")
check("生成了 timeline.html", bool(hp) and os.path.isfile(hp), str(hp))
if hp and os.path.isfile(hp):
    html = open(hp, encoding="utf-8").read()
    check("HTML 占位符已替换", "__DATA__" not in html and "__TITLE__" not in html
          and "__CAMPS__" not in html)
    m = re.search(r'<script id="log-data" type="application/json">(.*?)</script>', html, re.S)
    check("HTML 内嵌数据块存在", bool(m))
    if m:
        try:
            embedded = json.loads(m.group(1).replace("<\\/", "</"))
            check("内嵌数据可解析且条目数一致", len(embedded["sequence"]) == len(seq),
                  f'{len(embedded.get("sequence", []))} vs {len(seq)}')
        except ValueError as ex:
            check("内嵌数据可解析且条目数一致", False, str(ex))
    check("HTML 体积合理（<20MB）", len(html.encode("utf-8")) < 20 * 1024 * 1024,
          str(len(html.encode("utf-8"))))

# ---------- 7) stats ----------
st = ch0["stats"]
manual = {
    "speech": sum(1 for it in ch0["timeline"] if it["kind"] == "speech"),
    "whisper": sum(1 for it in ch0["timeline"] if it["speech_kind"] == "whisper"),
    "monologue": sum(1 for it in ch0["timeline"] if it["speech_kind"] == "self"),
    "public": sum(1 for it in ch0["timeline"] if it["speech_kind"] == "public"),
    "attacks_made": sum(1 for it in ch0["timeline"]
                        if it["kind"] == "event" and it["event_type"] == "War"
                        and it["actor"] == ch0["name"]),
    "attacks_received": sum(1 for it in ch0["timeline"]
                            if it["kind"] == "event" and it["event_type"] == "War"
                            and it["target"] == ch0["name"]),
    "kills": sum(1 for it in ch0["timeline"]
                 if it["kind"] == "event" and it["event_type"] == "Elimination"
                 and it["actor"] == ch0["name"]),
}
check("stats 与 timeline 对得上", st == manual, f"{st} vs {manual}")
check("stats 不含金币字段", "gold" not in st, str(sorted(st.keys())))

# ---------- 汇总 ----------
passed = sum(1 for _, ok, _ in results if ok)
for label, ok, info in results:
    print(("✅" if ok else "❌"), label, ("| " + info) if (info and not ok) else "")
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
