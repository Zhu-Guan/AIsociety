"""FastAPI 应用入口：装配引擎、API、静态前端。"""
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import rules as ap_rules, saves
from .agents.agent import Agent
from .agents.llm import LLMFactory
from .api import register_routes
from .db import Character, SessionLocal, engine as db_engine, init_db
from .engine.world import make_engine

log = logging.getLogger("world.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()

    # 0) 规则保活：AP 消耗表 / 本局设置是「全局调参」，只写进活跃库 KV，
    #    要等下一回合 archive 才会落进存档文件。而下面第 1 步会用存档文件整库覆盖
    #    活跃库——用户刚调好、还没跑回合就重启时，规则会被旧存档静默回滚。
    #    因此覆盖前先暂存这两条 KV，恢复后原样写回（不改动任何局内状态）。
    from .db import KV
    _keep: dict = {}
    _boot = SessionLocal()
    try:
        for _k in ("rules:ap", "rules:game"):
            _row = _boot.get(KV, _k)
            if _row is not None and _row.value:
                _keep[_k] = _row.value
    finally:
        _boot.close()

    # 1) 恢复「上次没玩完的那一局」：把它的存档文件复制回活跃库。
    #    每回合都会自动归档，所以存档文件＝最后一次落盘的世界，复制回来即可原样继续。
    sid = saves.active_id()
    if sid:
        try:
            if os.path.isfile(saves.save_path(sid)):
                db_engine.dispose()          # 先断开旧句柄，否则 Windows 上复制过去还是旧内容
                saves.load_into_live(sid)
                log.info("[saves] 已恢复上一局 %s", sid)
        except Exception as ex:  # noqa: BLE001
            log.warning("[saves] 恢复存档失败 %s：%s", sid, ex)

    session = SessionLocal()
    # 把第 0 步暂存的用户调参写回，抵消存档覆盖造成的回滚；随后统一按 0.2 分度归一化
    if _keep:
        for _k, _v in _keep.items():
            session.merge(KV(key=_k, value=_v))
        session.commit()
    # 恢复上次调好的行动点规则与游戏设置（均随存档存在活跃库 KV 里，必须在存档复制回来之后读）
    ap_rules.load_rules(session)
    ap_rules.load_game_settings(session)
    factory = LLMFactory()
    agent = Agent(factory)
    engine = make_engine(session, agent)
    app.state.engine = engine
    app.state.sim_task = None

    # 2) 绑定当前局；从没存过档就自动开一局，保证「每回合都在归档」这条规则没有例外。
    try:
        meta = saves.get_meta(saves.active_id()) if saves.active_id() else None
    except KeyError:
        meta = None
    if not meta or not os.path.isfile(saves.save_path(meta.get("id", ""))):
        from datetime import datetime
        meta = saves.create(f"未命名局 {datetime.now().strftime('%m-%d %H:%M')}",
                            roster_n=session.query(Character).count())
        engine.bind_save(meta)
        engine._archive_now(engine.current_round)      # noqa: SLF001
    else:
        engine.bind_save(meta)
    session.close()

    try:
        yield
    finally:
        # 3) 关机前再归档一次，收掉最后一回合
        try:
            engine._archive_now(engine.current_round)  # noqa: SLF001
        except Exception:  # noqa: BLE001
            pass


app = FastAPI(title="AI 虚拟社会模拟系统", lifespan=lifespan)
register_routes(app)


@app.middleware("http")
async def no_cache_html(request, call_next):
    """前端每次改完都要能立刻看到：HTML 不做强缓存，避免浏览器端着旧页面。"""
    resp = await call_next(request)
    path = request.url.path
    if path in ("/", "/play", "/replay", "/index.html") or path.endswith(".html"):
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
    return resp


STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
