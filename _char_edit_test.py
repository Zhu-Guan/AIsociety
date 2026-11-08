"""隔离测试：角色资料编辑接口 PATCH /api/characters/{name}

覆盖：性格 / 目标 / 阵营 / 模型 / BaseURL / 改名（连带引用同步）/ 阵容同步 / 各类非法输入。
"""
import os, sys, glob, shutil
sys.path.insert(0, "backend")
os.environ["WORLD_SAVE_DIR"] = "D:/student_about/youtube/_ce_saves"
os.environ["WORLD_DB_URL"] = "sqlite:///./_ce_test.db"
os.environ["WORLD_FORCE_MOCK"] = "1"

for p in glob.glob("_ce_test.db*"):
    try:
        os.remove(p)
    except OSError:
        pass
if os.path.isdir("_ce_saves"):
    shutil.rmtree("_ce_saves")

from fastapi.testclient import TestClient
from app.main import app
from app.db import SessionLocal, Character, Message, Event, Alliance, Round

results = []


def check(name, cond, extra=""):
    results.append((name, cond, extra))
    print(("✅" if cond else "❌"), name, extra)


def patch(c, name, body):
    return c.patch(f"/api/characters/{name}", json=body)


with TestClient(app) as c:
    # ---------- 1) 造一个角色 ----------
    r = c.post("/api/characters", json={"name": "测试甲", "camp": "GPT"})
    check("添加角色 200", r.status_code == 200, str(r.status_code))
    r = c.post("/api/characters", json={"name": "测试乙", "camp": "Kimi"})
    check("添加第二个角色 200", r.status_code == 200, str(r.status_code))

    # ---------- 2) 改性格（部分字段合并）----------
    r = patch(c, "测试甲", {"personality": {"ambition": 0.9}})
    j = r.json()
    check("改性格 200", r.status_code == 200, str(r.status_code))
    check("野心已改为 0.9", j["character"]["personality"]["ambition"] == 0.9,
          str(j["character"]["personality"]))
    check("风险/合作保留（未被清空）",
          {"risk", "cooperation"} <= set(j["character"]["personality"].keys()),
          str(j["character"]["personality"]))
    check("changed 里有「性格」", "性格" in j.get("changed", []), str(j.get("changed")))

    # ---------- 3) 性格越界自动截断 ----------
    r = patch(c, "测试甲", {"personality": {"risk": 5, "cooperation": -3}})
    p = r.json()["character"]["personality"]
    check("risk 超上界被截到 1", p["risk"] == 1.0, str(p))
    check("cooperation 低于 0 被截到 0", p["cooperation"] == 0.0, str(p))

    # ---------- 4) 性格非法值 ----------
    r = patch(c, "测试甲", {"personality": {"risk": "很高"}})
    check("性格非数字 → 400", r.status_code == 400, str(r.status_code))

    # ---------- 5) 目标：顿号 / 逗号文本 ----------
    r = patch(c, "测试甲", {"goals": "称霸服务器、囤满食物, 结盟"})
    g = r.json()["character"]["goals"]
    check("目标按顿号与逗号拆开", g == ["称霸服务器", "囤满食物", "结盟"], str(g))

    # ---------- 6) 目标清空 → 400 ----------
    r = patch(c, "测试甲", {"goals": "   "})
    check("目标清空 → 400", r.status_code == 400, str(r.status_code))

    # ---------- 7) 阵营非法 ----------
    r = patch(c, "测试甲", {"camp": "火星人"})
    check("未知阵营 → 400", r.status_code == 400, str(r.status_code))

    # ---------- 8) 阵营 / 模型 / BaseURL ----------
    r = patch(c, "测试甲", {"camp": "Claude", "model": "claude-3-5-sonnet",
                            "base_url": "https://api.example.com/v1"})
    ch = r.json()["character"]
    check("阵营已改为 Claude", ch["camp"] == "Claude", ch["camp"])
    check("模型已改", ch["model"] == "claude-3-5-sonnet", ch["model"])
    check("BaseURL 已写", ch["base_url"] == "https://api.example.com/v1", ch["base_url"])

    # ---------- 9) BaseURL 可以清空 ----------
    r = patch(c, "测试甲", {"base_url": ""})
    check("BaseURL 可清空", r.json()["character"]["base_url"] == "",
          r.json()["character"]["base_url"])

    # ---------- 10) 不存在的角色 ----------
    r = patch(c, "查无此人", {"personality": {"risk": 0.5}})
    check("不存在角色 → 404", r.status_code == 404, str(r.status_code))

    # ---------- 11) 改名：引用同步 ----------
    s = SessionLocal()
    try:
        a = s.query(Character).filter_by(name="测试乙").first()
        b = s.query(Character).filter_by(name="测试甲").first()
        b.trust = {"测试乙": 0.8}
        s.add(Message(round=1, from_name="测试乙", to_name="测试甲",
                      content="你好", is_private=True, is_system=False))
        s.add(Message(round=1, from_name="测试甲", to_name="all",
                      content="公开", is_private=False, is_system=False))
        s.add(Event(round=1, type="结盟", title="测试乙 与 测试甲 结盟",
                    detail="", involved='["测试乙", "测试甲"]'))
        s.add(Alliance(a_name="测试乙", b_name="测试甲", status="active", terms="", round=1))
        s.commit()
    finally:
        s.close()

    r = patch(c, "测试乙", {"new_name": "乙改名"})
    check("改名 200", r.status_code == 200, str(r.status_code))
    check("返回新名字", r.json()["character"]["name"] == "乙改名", str(r.json()["character"]))

    s = SessionLocal()
    try:
        check("角色表已改名", s.query(Character).filter_by(name="乙改名").first() is not None)
        check("旧名字已不存在", s.query(Character).filter_by(name="测试乙").first() is None)
        m1 = s.query(Message).filter(Message.from_name == "乙改名").count()
        m2 = s.query(Message).filter(Message.to_name == "测试甲").count()
        check("消息 from_name 已同步", m1 == 1, f"from={m1}")
        check("收件人名字未被误改", m2 == 1, f"to 测试甲={m2}")
        al = s.query(Alliance).first()
        check("联盟引用已同步", al and al.a_name == "乙改名", f"{al.a_name}->{al.b_name}" if al else "无")
        ev = s.query(Event).first()
        check("事件 involved 已同步", ev and "乙改名" in (ev.involved or "") and "测试乙" not in (ev.involved or ""),
              ev.involved if ev else "")
        other = s.query(Character).filter_by(name="测试甲").first()
        check("他人信任表 key 已改名", "乙改名" in (other.trust or {}) and "测试乙" not in (other.trust or {}),
              str(other.trust))
    finally:
        s.close()

    # ---------- 12) 重名 → 400 ----------
    r = patch(c, "乙改名", {"new_name": "测试甲"})
    check("改成已存在的名字 → 400", r.status_code == 400, str(r.status_code))

    # ---------- 13) 阵容同步 ----------
    r = c.post("/api/roster/save", json={})
    check("保存阵容成功", r.status_code == 200, str(r.status_code))
    patch(c, "测试甲", {"personality": {"ambition": 0.33}})
    ros = c.get("/api/roster").json()["saved"]
    hit = [it for it in ros if it["name"] == "测试甲"]
    check("阵容里的性格已同步", bool(hit) and hit[0]["personality"].get("ambition") == 0.33,
          str(hit[0]["personality"] if hit else None))

    # ---------- 14) 运行中也能改（不需要暂停）----------
    c.post("/api/sim/start", json={})
    r = patch(c, "测试甲", {"personality": {"cooperation": 0.77}})
    check("运行中改性格仍 200", r.status_code == 200, str(r.status_code))
    p = r.json()["character"]["personality"]
    check("运行中改动已生效", p["cooperation"] == 0.77, str(p))
    c.post("/api/sim/pause", json={})

    # ---------- 15) 空 body / 无改动 ----------
    r = patch(c, "测试甲", {})
    check("空 body 不报错", r.status_code == 200, str(r.status_code))
    check("空 body 提示无改动", "没有任何改动" in r.json()["msg"], r.json()["msg"])

    # ---------- 16) 详情接口能看到新性格 ----------
    d = c.get("/api/characters/测试甲").json()
    check("详情接口读到新性格", d["personality"]["cooperation"] == 0.77, str(d["personality"]))

passed = sum(1 for _, ok, _ in results if ok)
print(f"\n通过 {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
