"""数据库模型与会话（SQLAlchemy 2.0）。"""
import json
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Text, create_engine, text,
)
from sqlalchemy import event
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker,
)

from .config import (
    DAILY_STOCK, DB_URL, JOBS, MED_DAILY_STOCK, MEDICINE_MENU,
    RESTAURANT_MENU, WEAPON_DAILY_STOCK, WEAPON_MENU,
)

engine = create_engine(DB_URL, future=True, connect_args={"check_same_thread": False, "timeout": 30})
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_conn, conn_record):  # noqa: ANN001
    cur = dbapi_conn.cursor()
    try:
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA busy_timeout=30000;")
    finally:
        cur.close()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Character(Base):
    __tablename__ = "characters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    camp: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(40))
    personality: Mapped[dict] = mapped_column(JSON, default=dict)   # {ambition,risk,cooperation}
    goals: Mapped[list] = mapped_column(JSON, default=list)
    gold: Mapped[int] = mapped_column(Integer, default=0)
    food: Mapped[int] = mapped_column(Integer, default=0)
    hp: Mapped[int] = mapped_column(Integer, default=100)
    status: Mapped[str] = mapped_column(String(10), default="alive")  # alive / dead
    alive: Mapped[bool] = mapped_column(Boolean, default=True)
    trust: Mapped[dict] = mapped_column(JSON, default=dict)   # {other_name: int}
    notes: Mapped[list] = mapped_column(JSON, default=list)   # 私有记忆笔记
    action_points: Mapped[float] = mapped_column(Float, default=4.0)      # 当前可用行动点（支持小数，如 0.5）
    action_points_max: Mapped[float] = mapped_column(Float, default=4.0)  # 每回合回满上限
    pos_x: Mapped[float] = mapped_column(Float, default=50.0)             # 小地图横坐标 0~100
    pos_y: Mapped[float] = mapped_column(Float, default=50.0)             # 小地图纵坐标 0~100
    current_action: Mapped[str] = mapped_column(String(40), default="😶 静观")  # 当前回合正在做的事
    backpack: Mapped[list] = mapped_column(JSON, default=list)            # 背包格子：[{name,icon,restore,count}, ...]，最多 BACKPACK_SLOTS 格，单格 count<=STACK_MAX
    job: Mapped[dict] = mapped_column(JSON, default=dict)                 # 当前工作：{name,icon,duration,daily_wage,bonus,food_cost,done,remaining}；空 {} 表示无工作
    death_cause: Mapped[str] = mapped_column(String(160), default="")     # 死因（被谁击杀 / 饿死 / 力竭等），仅淘汰角色有意义
    api_base_url: Mapped[str] = mapped_column(String(300), default="")    # 该角色专属 API Base URL（留空则用阵营默认）
    api_key: Mapped[str] = mapped_column(String(400), default="")         # 该角色专属 API Key（留空则用环境变量）
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    round: Mapped[int] = mapped_column(Integer, index=True)
    from_name: Mapped[str] = mapped_column(String(40), index=True)
    to_name: Mapped[str] = mapped_column(String(40), index=True)  # 收件人名字 或 "all" 广播
    content: Mapped[str] = mapped_column(Text)
    is_private: Mapped[bool] = mapped_column(Boolean, default=True)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    round: Mapped[int] = mapped_column(Integer, index=True)
    from_name: Mapped[str] = mapped_column(String(40))
    to_name: Mapped[str] = mapped_column(String(40))
    amount: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20), default="transfer")  # transfer/reward/forage/work/attack
    note: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(10), default="success")  # success/failed
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Alliance(Base):
    __tablename__ = "alliances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    round: Mapped[int] = mapped_column(Integer, index=True)
    a_name: Mapped[str] = mapped_column(String(40))
    b_name: Mapped[str] = mapped_column(String(40))
    terms: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(10), default="proposed")  # proposed/active/broken
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ended_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    round: Mapped[int] = mapped_column(Integer, index=True)
    type: Mapped[str] = mapped_column(String(20), index=True)  # 淘汰/结盟/背叛/战争/转折/系统
    title: Mapped[str] = mapped_column(String(120))
    detail: Mapped[str] = mapped_column(Text, default="")
    involved: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Round(Base):
    __tablename__ = "rounds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    round_no: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ended_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    alive_count: Mapped[int] = mapped_column(Integer, default=0)
    snapshot: Mapped[list] = mapped_column(JSON, default=list)  # 财富榜快照


class Evaluation(Base):
    """终局 AI 评价：游戏结束后每个角色写一段对自己与他人的复盘（不强制评价所有人）。"""
    __tablename__ = "evaluations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    round: Mapped[int] = mapped_column(Integer, default=0, index=True)  # 记录写入时的回合
    name: Mapped[str] = mapped_column(String(40), index=True)
    camp: Mapped[str] = mapped_column(String(20), default="")
    content: Mapped[str] = mapped_column(Text, default="")      # 评价正文（自然语言）
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class KV(Base):
    """通用键值存储：用于保存可被前端实时修改的世界参数（如餐厅定价）。"""
    __tablename__ = "kv"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


# ---------- 通用目录存储（餐厅菜单 / 医院药品 / 武器库 / 城镇工种）----------
# 整表以 JSON 存入 KV，前端可整体增删改后整体回写，从而支持「添加种类 / 删除种类」。
def _catalog_key(kind: str) -> str:
    return "catalog:" + kind


# 各可售目录的默认「今日库存」（每回合重置），用于条目未单独填写 stock 时回退
_STOCK_DEFAULTS = {"food": DAILY_STOCK, "medicine": MED_DAILY_STOCK,
                   "weapon": WEAPON_DAILY_STOCK}


def fill_stock(kind: str, items: list) -> list:
    """为可售目录条目补齐/规范化 stock（今日库存）；工作等无库存目录原样返回。

    条目自带 stock 时以条目为准，缺失或非法时回退到该目录的全局默认值。
    """
    d = _STOCK_DEFAULTS.get(kind)
    out = []
    for it in (items or []):
        it = dict(it)
        if d is not None:
            try:
                it["stock"] = max(0, int(it.get("stock", d)))
            except (TypeError, ValueError):
                it["stock"] = d
        out.append(it)
    return out


def _load_catalog(session, kind: str, defaults: list) -> list:
    row = session.get(KV, _catalog_key(kind))
    if row is not None and row.value:
        try:
            data = json.loads(row.value)
            if isinstance(data, list) and data:
                return fill_stock(kind, data)
        except (ValueError, TypeError):
            pass
    return fill_stock(kind, [dict(d) for d in defaults])


def _save_catalog(session, kind: str, items: list) -> None:
    items = [dict(it) for it in (items or [])]
    session.merge(KV(key=_catalog_key(kind), value=json.dumps(items, ensure_ascii=False)))
    session.commit()


def load_menu(session) -> list:
    return _load_catalog(session, "food", RESTAURANT_MENU)


def save_menu(session, items: list) -> None:
    _save_catalog(session, "food", items)


def load_medicine(session) -> list:
    return _load_catalog(session, "medicine", MEDICINE_MENU)


def save_medicine(session, items: list) -> None:
    _save_catalog(session, "medicine", items)


def load_weapons(session) -> list:
    return _load_catalog(session, "weapon", WEAPON_MENU)


def save_weapons(session, items: list) -> None:
    _save_catalog(session, "weapon", items)


def load_jobs(session) -> list:
    return _load_catalog(session, "job", JOBS)


def save_jobs(session, items: list) -> None:
    _save_catalog(session, "job", items)


# ---------- 行动点(AP)规则存储 ----------
# 与目录一样整表 JSON 存 KV，随每回合归档进存档；具体校验/访问由 rules.py 负责。
AP_RULES_KEY = "rules:ap"


def load_ap_rules(session) -> dict | None:
    row = session.get(KV, AP_RULES_KEY)
    if row is not None and row.value:
        try:
            data = json.loads(row.value)
            return data if isinstance(data, dict) else None
        except (ValueError, TypeError):
            pass
    return None


def save_ap_rules(session, rules: dict) -> None:
    session.merge(KV(key=AP_RULES_KEY,
                     value=json.dumps(rules, ensure_ascii=False)))
    session.commit()


# ---------- 本局游戏设置（胜负相关：总回合数等）----------
GAME_SETTINGS_KEY = "rules:game"


def load_game_settings(session) -> dict | None:
    row = session.get(KV, GAME_SETTINGS_KEY)
    if row is not None and row.value:
        try:
            data = json.loads(row.value)
            return data if isinstance(data, dict) else None
        except (ValueError, TypeError):
            pass
    return None


def save_game_settings(session, settings: dict) -> None:
    session.merge(KV(key=GAME_SETTINGS_KEY,
                     value=json.dumps(settings, ensure_ascii=False)))
    session.commit()


# ---------- 名册（阵容）存储 ----------
# 用户可以把「当前有哪些角色、各用什么模型/性格/目标」保存成自己的默认阵容，
# 「重置世界」时按这份阵容重建，而不是回到内置的 CAMPS 默认名册。
ROSTER_KEY = "roster:saved"


def load_roster(session) -> list:
    """读取用户保存的阵容；没有保存过则返回 []（调用方回退到内置 make_roster）。"""
    row = session.get(KV, ROSTER_KEY)
    if row is not None and row.value:
        try:
            data = json.loads(row.value)
            if isinstance(data, list) and data:
                return [dict(it) for it in data if isinstance(it, dict) and it.get("name")]
        except (ValueError, TypeError):
            pass
    return []


def save_roster(session, items: list) -> None:
    items = [dict(it) for it in (items or []) if it.get("name")]
    session.merge(KV(key=ROSTER_KEY, value=json.dumps(items, ensure_ascii=False)))
    session.commit()


def clear_roster(session) -> None:
    row = session.get(KV, ROSTER_KEY)
    if row is not None:
        session.delete(row)
        session.commit()


# ---------- 设施开关（管理员可关闭餐厅 / 医院 / 武器库）----------
# 关闭某设施后，对应购买工具与菜单从 AI 的观察中移除；三处全部关闭时，
# 世界进入「纯博弈生存模式」——AI 只能靠采集野菜维生、靠击败对手掠夺武器，
# 核心玩法变为结盟 / 交流 / 背叛 / 攻击。
FACILITIES_KEY = "facilities:enabled"

DEFAULT_FACILITIES = {"restaurant": True, "hospital": True, "weapon": True}


def load_facilities(session) -> dict:
    """读取设施开关；缺省/损坏时回退到全部开启。"""
    row = session.get(KV, FACILITIES_KEY)
    if row is not None and row.value:
        try:
            data = json.loads(row.value)
            if isinstance(data, dict):
                out = dict(DEFAULT_FACILITIES)
                for k, v in data.items():
                    if k in out:
                        out[k] = bool(v)
                return out
        except (ValueError, TypeError):
            pass
    return dict(DEFAULT_FACILITIES)


def save_facilities(session, facilities: dict) -> None:
    out = dict(DEFAULT_FACILITIES)
    for k, v in (facilities or {}).items():
        if k in out:
            out[k] = bool(v)
    session.merge(KV(key=FACILITIES_KEY,
                     value=json.dumps(out, ensure_ascii=False)))
    session.commit()


def is_survival_mode(facilities: dict | None) -> bool:
    """三处文明设施全部关闭时，世界进入纯博弈生存模式。"""
    f = facilities or DEFAULT_FACILITIES
    return not (f.get("restaurant", True) or f.get("hospital", True)
                or f.get("weapon", True))


def init_db() -> None:
    Base.metadata.create_all(bind=engine)
    _migrate()


def _migrate() -> None:
    """为已存在的库补充新列，避免破坏既有世界存档。"""
    with engine.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(characters)")).fetchall()]
        for col, ddl in [
            ("action_points", "FLOAT DEFAULT 4"),
            ("action_points_max", "FLOAT DEFAULT 4"),
            ("pos_x", "FLOAT DEFAULT 50"),
            ("pos_y", "FLOAT DEFAULT 50"),
            ("current_action", "TEXT DEFAULT '😶 静观'"),
            ("backpack", "TEXT DEFAULT '[]'"),
            ("job", "TEXT DEFAULT '{}'"),
            ("death_cause", "TEXT DEFAULT ''"),
            ("api_base_url", "TEXT DEFAULT ''"),
            ("api_key", "TEXT DEFAULT ''"),
        ]:
            if col not in cols:
                conn.execute(text(f"ALTER TABLE characters ADD COLUMN {col} {ddl}"))
        conn.execute(text("PRAGMA journal_mode=WAL;"))
        conn.commit()


def get_session():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
