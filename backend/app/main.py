"""FastAPI 应用入口：装配引擎、API、静态前端。"""
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .agents.agent import Agent
from .agents.llm import LLMFactory
from .api import register_routes
from .db import SessionLocal, init_db
from .engine.world import make_engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    session = SessionLocal()
    factory = LLMFactory()
    agent = Agent(factory)
    engine = make_engine(session, agent)
    app.state.engine = engine
    app.state.sim_task = None
    session.close()
    yield


app = FastAPI(title="AI 虚拟社会模拟系统", lifespan=lifespan)
register_routes(app)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
