"""本地存档（局）管理。

设计要点
--------
1. **每局一个独立 SQLite 文件**：`data/saves/<id>.db` 就是那一局的完整世界
   （角色、消息、事件、回合快照全在里面），可以直接当游戏存档来理解。
2. **每回合自动归档**：`WorldEngine.step()` 结束时把活跃库整份复制到存档文件，
   所以「玩到一半关掉」不会丢进度，下次可以接着玩。
3. **重置不会删除历史**：`reset()` 只会清空活跃库里的数据行，并**换一个新的
   save_id** 重新开一局；旧局的 `.db` 文件原封不动，随时可以回放。
4. 归档前先 `PRAGMA wal_checkpoint(TRUNCATE)`，避免 WAL 里还有没落盘的数据
   被复制成半个文件。
"""
import json
import os
import shutil
import time
import uuid
from datetime import datetime

from .config import DATA_DIR, DB_URL

# 允许用环境变量把存档目录挪走（隔离测试用，避免污染真实存档）
SAVE_DIR = os.environ.get("WORLD_SAVE_DIR") or os.path.join(DATA_DIR, "saves")
INDEX_FILE = os.path.join(SAVE_DIR, "index.json")


def _ensure_dir() -> None:
    os.makedirs(SAVE_DIR, exist_ok=True)


def db_path() -> str:
    """活跃数据库的文件路径（sqlite 专用）。"""
    url = DB_URL
    if url.startswith("sqlite:///"):
        return os.path.abspath(url[len("sqlite:///"):])
    raise RuntimeError("存档功能只支持 sqlite 数据库")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


# ---------------- 索引 ----------------
def _read_index() -> dict:
    _ensure_dir()
    if not os.path.isfile(INDEX_FILE):
        return {"active": "", "saves": []}
    try:
        with open(INDEX_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("bad index")
        data.setdefault("active", "")
        data.setdefault("saves", [])
        return data
    except (ValueError, OSError):
        return {"active": "", "saves": []}


def _write_index(data: dict) -> None:
    _ensure_dir()
    tmp = INDEX_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, INDEX_FILE)


def save_path(save_id: str) -> str:
    return os.path.join(SAVE_DIR, f"{save_id}.db")


def _find(data: dict, save_id: str):
    for it in data.get("saves") or []:
        if it.get("id") == save_id:
            return it
    return None


# ---------------- 查询 ----------------
def list_saves() -> dict:
    """返回 {active, saves:[...]}；按最近更新倒序，标出当前局。"""
    data = _read_index()
    items = []
    for it in data.get("saves") or []:
        sid = it.get("id")
        if not sid:
            continue
        it = dict(it)
        it["exists"] = os.path.isfile(save_path(sid))
        try:
            it["size"] = os.path.getsize(save_path(sid)) if it["exists"] else 0
        except OSError:
            it["size"] = 0
        it["active"] = (sid == data.get("active"))
        items.append(it)
    items.sort(key=lambda x: (x.get("updated_at") or "", x.get("created_at") or ""), reverse=True)
    return {"active": data.get("active") or "", "saves": items}


def get_meta(save_id: str) -> dict:
    it = _find(_read_index(), save_id)
    if not it:
        raise KeyError(save_id)
    it = dict(it)
    it["exists"] = os.path.isfile(save_path(save_id))
    return it


def set_result(save_id: str, winner: dict | None = None, win_reason: str = "",
               ended_round: int = 0) -> None:
    """记录一局的最终结果（获胜者/理由/结束回合）到索引侧卡，便于回放与日志导出读取。"""
    data = _read_index()
    it = _find(data, save_id)
    if not it:
        return
    it["winner"] = winner
    it["win_reason"] = win_reason
    it["ended_round"] = int(ended_round)
    it["game_over"] = bool(winner or win_reason)
    _write_index(data)


def active_id() -> str:
    return _read_index().get("active") or ""


def set_active(save_id: str) -> None:
    data = _read_index()
    data["active"] = save_id or ""
    _write_index(data)


# ---------------- 新建 / 改名 / 删除 ----------------
def new_id() -> str:
    return "s_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]


def create(name: str, roster_n: int = 0) -> dict:
    """登记一局（文件由第一次 archive 落盘）。自动设为当前局。"""
    name = (name or "").strip()[:40] or f"未命名局 {datetime.now().strftime('%m-%d %H:%M')}"
    sid = new_id()
    now = _now()
    meta = {"id": sid, "name": name, "round": 0, "alive": roster_n, "total": roster_n,
            "created_at": now, "updated_at": now, "note": ""}
    data = _read_index()
    data.setdefault("saves", []).append(meta)
    data["active"] = sid
    _write_index(data)
    return meta


def rename(save_id: str, name: str) -> dict:
    name = (name or "").strip()[:40]
    if not name:
        raise ValueError("名称不能为空")
    data = _read_index()
    it = _find(data, save_id)
    if not it:
        raise KeyError(save_id)
    it["name"] = name
    it["updated_at"] = _now()
    _write_index(data)
    return dict(it)


def delete(save_id: str) -> bool:
    data = _read_index()
    before = len(data.get("saves") or [])
    data["saves"] = [it for it in (data.get("saves") or []) if it.get("id") != save_id]
    if len(data["saves"]) == before:
        return False
    if data.get("active") == save_id:
        data["active"] = ""
    _write_index(data)
    for suffix in ("", "-wal", "-shm"):
        p = save_path(save_id) + suffix
        if os.path.isfile(p):
            os.remove(p)
    return True


# ---------------- 归档 / 载入 ----------------
def archive(save_id: str, round_no: int, alive: int = 0, total: int = 0) -> dict:
    """把活跃库整份复制成该局的存档文件（覆盖）。返回更新后的 meta。

    用 SQLite 官方的 online backup API 而不是直接 copy 文件：它会自己处理 WAL，
    复制出来的一定是「某个一致时刻」的完整库，不会出现半截数据或漏掉未落盘的记录。
    """
    if not save_id:
        raise ValueError("save_id 为空")
    _ensure_dir()
    src = db_path()
    if not os.path.isfile(src):
        raise FileNotFoundError(src)
    dst = save_path(save_id)
    tmp = dst + ".tmp"
    if os.path.isfile(tmp):
        os.remove(tmp)
    import sqlite3
    s = sqlite3.connect(src, timeout=20)
    try:
        d = sqlite3.connect(tmp)
        try:
            s.backup(d)          # 事务一致的整体快照（含 WAL 里尚未 checkpoint 的部分）
        finally:
            d.close()
    finally:
        s.close()
    os.replace(tmp, dst)

    data = _read_index()
    it = _find(data, save_id)
    if not it:
        it = {"id": save_id, "name": save_id, "created_at": _now()}
        data.setdefault("saves", []).append(it)
    it["round"] = int(round_no)
    if alive:
        it["alive"] = int(alive)
    if total:
        it["total"] = int(total)
    it["updated_at"] = _now()
    _write_index(data)
    return dict(it)


def load_into_live(save_id: str) -> dict:
    """把存档文件复制回活跃库（调用方负责先 dispose 引擎 / 停模拟）。

    会删掉活跃库的 -wal/-shm，避免旧日志把恢复的数据盖回去。
    """
    src = save_path(save_id)
    if not os.path.isfile(src):
        raise FileNotFoundError(save_id)
    dst = db_path()
    # 存档由 backup API 生成，本身是干净的（无 WAL 尾巴），直接覆盖即可
    for suffix in ("-wal", "-shm"):
        p = dst + suffix
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    shutil.copy2(src, dst + ".restoring")
    os.replace(dst + ".restoring", dst)
    data = _read_index()
    data["active"] = save_id
    _write_index(data)
    it = _find(data, save_id) or {}
    return dict(it)


# ---------------- 只读读取（回放用） ----------------
def read_round(save_id: str, round_no: int) -> dict:
    import sqlite3
    p = save_path(save_id)
    if not os.path.isfile(p):
        raise FileNotFoundError(save_id)
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        msgs = c.execute(
            "select round, from_name, to_name, content, is_private, is_system "
            "from messages where round=? order by id", (round_no,)).fetchall()
        evs = c.execute(
            "select round, type, title, detail, involved from events where round=? order by id",
            (round_no,)).fetchall()
        rw = c.execute(
            "select round_no, alive_count, snapshot from rounds where round_no=?",
            (round_no,)).fetchone()
    finally:
        c.close()
    snapshot = []
    alive = 0
    if rw:
        alive = rw[1] or 0
        try:
            snapshot = json.loads(rw[2] or "[]")
        except (ValueError, TypeError):
            snapshot = []
    return {
        "round": round_no,
        "alive": alive,
        "snapshot": snapshot,
        "messages": [{"round": r[0], "from": r[1], "to": r[2], "content": r[3],
                      "private": bool(r[4]), "system": bool(r[5])} for r in msgs],
        "events": [{"round": r[0], "type": r[1], "title": r[2],
                    "detail": r[3] or "", "involved": json.loads(r[4] or "[]")} for r in evs],
    }


def read_meta(save_id: str) -> dict:
    """回放页需要的元信息：名字、总回合、角色终态、每回合摘要。"""
    import sqlite3
    p = save_path(save_id)
    if not os.path.isfile(p):
        raise FileNotFoundError(save_id)
    meta = get_meta(save_id)
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        # 旧存档可能少一些后来加的列（如 death_cause），按实际表结构挑选，避免整页报错
        cols = [r[1] for r in c.execute("PRAGMA table_info(characters)").fetchall()]
        death = "death_cause" if "death_cause" in cols else "''"
        chars = c.execute(
            f"select name, camp, gold, hp, status, alive, {death} from characters order by id").fetchall()
        rounds = c.execute(
            "select round_no, alive_count, snapshot from rounds order by round_no").fetchall()
        msg_max = c.execute("select max(round) from messages").fetchone()[0] or 0
        ev_count = c.execute("select count(*) from events").fetchone()[0] or 0
        msg_count = c.execute("select count(*) from messages").fetchone()[0] or 0
    finally:
        c.close()
    timeline = []
    for r, alive, snap in rounds:
        top = []
        try:
            top = json.loads(snap or "[]")[:3]
        except (ValueError, TypeError):
            pass
        timeline.append({"round": r, "alive": alive,
                         "top": [{"name": x.get("name"), "gold": x.get("gold")} for x in top]})
    return {
        "id": save_id, "name": meta.get("name") or save_id,
        "created_at": meta.get("created_at", ""), "updated_at": meta.get("updated_at", ""),
        "rounds": max(msg_max, meta.get("round") or 0),
        "events": ev_count, "messages": msg_count,
        "characters": [{"name": x[0], "camp": x[1], "gold": x[2], "hp": x[3],
                        "status": x[4], "alive": bool(x[5]), "death_cause": x[6] or ""}
                       for x in chars],
        "timeline": timeline,
    }
