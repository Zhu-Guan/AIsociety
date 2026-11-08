"""REST 控制 + 查询接口 + WebSocket 实时推送。"""
import asyncio
import logging
import os

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response

from . import rules as ap_rules, saves
from .config import FORAGE_FOOD_GAIN, KILL_HEAL, KILL_LOOT_FOOD_RATIO, UNARMED_DAMAGE
from .bus import bus
from .db import (
    Alliance, Character, Event, Message, Round, SessionLocal, clear_roster, fill_stock,
    DEFAULT_FACILITIES, is_survival_mode, load_facilities, load_roster,
    save_facilities, save_roster,
)

log = logging.getLogger("world.api")


def _config_snapshot() -> dict:
    """各阵营 API Key 的配置状态（绝不回显完整密钥）。"""
    from .config import CAMPS, ENV_FILE, is_force_mock
    camps = []
    for camp, info in CAMPS.items():
        key = os.environ.get(info["key_env"], "")
        masked = ("••••" + key[-4:]) if len(key) > 4 else ("已设置" if key else "")
        camps.append({"camp": camp, "model": info["model"],
                      "base_url": info["base_url"], "key_env": info["key_env"],
                      "configured": bool(key), "masked": masked})
    return {"force_mock": is_force_mock(), "env_file": ENV_FILE, "camps": camps}


def _write_env(updates: dict) -> None:
    """把配置写回 backend/.env（保留其他已有行）。"""
    from .config import ENV_FILE
    lines = []
    if os.path.isfile(ENV_FILE):
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    seen, out = set(), []
    for line in lines:
        s = line.strip()
        if "=" in s and not s.startswith("#"):
            k = s.split("=", 1)[0].strip()
            if k in updates:
                out.append(f'{k}="{updates[k]}"')
                seen.add(k)
                continue
        out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append(f'{k}="{v}"')
    with open(ENV_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def _catalog_map(kind: str):
    """把通用目录类型映射到 (读取函数, 写入函数, 默认列表)。类型：food/medicine/weapon/job。"""
    from .config import JOBS, MEDICINE_MENU, RESTAURANT_MENU, WEAPON_MENU
    from .db import (load_jobs, load_menu, load_medicine, load_weapons,
                     save_jobs, save_menu, save_medicine, save_weapons)
    if kind == "food":
        return (load_menu, save_menu, RESTAURANT_MENU)
    if kind == "medicine":
        return (load_medicine, save_medicine, MEDICINE_MENU)
    if kind == "weapon":
        return (load_weapons, save_weapons, WEAPON_MENU)
    if kind == "job":
        return (load_jobs, save_jobs, JOBS)
    raise HTTPException(400, f"未知目录类型：{kind}（可选 food/medicine/weapon/job）")


def register_routes(app: FastAPI) -> None:
    eng = lambda: app.state.engine  # noqa: E731

    # ---------- 控制 ----------
    @app.post("/api/sim/start")
    async def start_sim():
        e = eng()
        task = app.state.sim_task
        # 幂等：正在跑 / 已经有一个活着的循环任务时直接返回。
        # 注意 running 过去是在 run_loop() 内部才置 True，两次快速点击会双双通过检查、
        # 各自起一个循环并行跑回合（回合号乱序、历史缺回合的根源之一）。
        if e.running or (task is not None and not task.done()):
            return {"ok": True, "msg": "已在运行中"}
        e.step_mode = False   # 进入连续模拟即退出逐过程单步
        e.running = True      # 先同步置位，再建任务
        app.state.sim_task = asyncio.create_task(e.run_loop())
        return {"ok": True, "msg": "已开始实时模拟"}

    @app.post("/api/sim/pause")
    async def pause_sim():
        e = eng()
        if not e.running:
            return {"ok": True, "msg": "已是暂停状态"}
        # 不强行 cancel 正在执行的那一回合：取消会把它砍在半路（回合号已 +1、数据没落库，
        # 历史里就出现缺回合、界面跳号）。这里只放倒 running 标志，
        # 当前回合跑完后 run_loop 自然退出。
        e.running = False
        msg = "已暂停（当前回合正在执行，会在本回合结束后停下）" if e.stepping else "已暂停"
        return {"ok": True, "msg": msg}

    @app.post("/api/sim/step")
    async def step_sim():
        e = eng()
        if e.running:
            raise HTTPException(400, "模拟运行中，请先暂停再单步")
        if e.stepping:
            raise HTTPException(409, "上一回合还在执行（正在等模型返回），请稍后再单步")
        r = await e.step()
        if e.step_mode:
            return {"ok": True, "round": r, "step_mode": True,
                    "frame_index": e.frame_index, "total": len(e.frames),
                    "msg": "已生成逐过程帧；点『下一步』逐步查看"}
        return {"ok": True, "round": r, "state": e.state_summary()}

    @app.post("/api/sim/step_mode")
    async def set_step_mode(request: Request):
        e = eng()
        try:
            data = await request.json()
        except Exception:
            data = {}
        on = bool(data.get("on", False)) if isinstance(data, dict) else False
        e.step_mode = on
        return {"ok": True, "step_mode": on,
                "msg": ("已开启逐过程（手动单步）：点『单步』跑一回合，再点『下一步』逐帧查看 AI 决策与决斗细节"
                        if on else "已关闭逐过程，恢复连续模拟")}

    @app.post("/api/sim/step_next")
    async def step_next():
        e = eng()
        if e.running:
            raise HTTPException(400, "模拟运行中，请先暂停再单步")
        if not e.frames:
            raise HTTPException(400, "当前没有可逐步查看的帧：请先点『单步』生成一回合的分帧")
        return await e.step_next()

    @app.get("/api/sim/step_state")
    async def step_state():
        e = eng()
        return {"step_mode": e.step_mode, "frame_index": e.frame_index,
                "total": len(e.frames), "has_frames": bool(e.frames), "running": e.running}

    @app.post("/api/sim/reset")
    async def reset_sim():
        await _stop_sim()
        e = eng()
        e.step_mode = False
        e.frames = []
        e.reset()
        return {"ok": True, "msg": f"世界已重置，并新开一局「{e.save_name}」",
                "save": e.save_info(), "state": e.state_summary()}

    # ---------- 本局存档（游玩 / 回放）----------
    async def _stop_sim():
        """停掉后台模拟；换局/重置前必须先停，否则旧循环会继续往（换过的）库里写。"""
        e = eng()
        e.running = False
        task = app.state.sim_task
        if task is not None:
            task.cancel()
            app.state.sim_task = None
            try:
                await asyncio.wait_for(task, timeout=15)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception:  # noqa: BLE001
                pass
        # 取消点不一定立刻生效：等回合锁真正空出来再继续，避免旧回合写到新库里
        await e.wait_idle(timeout=15)

    @app.get("/api/saves")
    async def saves_list():
        data = saves.list_saves()
        data["current"] = eng().save_info()
        return data

    @app.post("/api/saves/start")
    async def saves_start(request: Request):
        """开始本剧：按用户填的剧名重开一局（旧局自动归档保留）。"""
        try:
            data = await request.json()
        except Exception:
            data = {}
        name = str((data or {}).get("name") or "").strip()
        if not name:
            raise HTTPException(400, "请填写本局名称")
        await _stop_sim()
        e = eng()
        e.step_mode = False
        e.frames = []
        e.reset(new_name=name)
        return {"ok": True, "msg": f"已开始新的一局「{e.save_name}」",
                "save": e.save_info(), "state": e.state_summary()}

    @app.post("/api/saves/{save_id}/load")
    async def saves_load(save_id: str):
        """调取本地存档继续玩：把存档文件复制回活跃库并重建引擎。"""
        from .db import SessionLocal, engine as db_engine
        from .engine.world import make_engine

        try:
            meta = saves.get_meta(save_id)
        except KeyError:
            raise HTTPException(404, "存档不存在")
        if not os.path.isfile(saves.save_path(save_id)):
            raise HTTPException(404, "存档文件缺失")
        await _stop_sim()
        e = eng()
        if e.save_id == save_id:
            return {"ok": True, "msg": "已经是当前这一局", "save": e.save_info(),
                    "state": e.state_summary()}
        e.step_mode = False
        e.frames = []
        e._archive_now(e.current_round)      # noqa: SLF001  先把当前局收尾
        try:
            e.session.close()
        except Exception:
            pass
        db_engine.dispose()                  # 断开句柄，否则 Windows 上复制后仍读旧文件
        saves.load_into_live(save_id)
        new_engine = make_engine(SessionLocal(), e.agent)
        new_engine.bind_save(saves.get_meta(save_id))
        # 存档里带着当时的 AP 规则与游戏设置（KV 一并被覆盖），进程级配置要跟着切回去
        ap_rules.load_rules(new_engine.session)
        ap_rules.load_game_settings(new_engine.session)
        new_engine.max_rounds = ap_rules.max_rounds(new_engine.current_round)
        app.state.engine = new_engine
        return {"ok": True, "msg": f"已载入「{new_engine.save_name}」，从第 {new_engine.current_round} 回合继续",
                "save": new_engine.save_info(), "state": new_engine.state_summary()}

    @app.post("/api/saves/{save_id}/rename")
    async def saves_rename(save_id: str, request: Request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        try:
            meta = saves.rename(save_id, str((data or {}).get("name") or ""))
        except KeyError:
            raise HTTPException(404, "存档不存在")
        except ValueError as ex:
            raise HTTPException(400, str(ex))
        e = eng()
        if e.save_id == save_id:
            e.save_name = meta["name"]
        return {"ok": True, "save": meta}

    @app.delete("/api/saves/{save_id}")
    async def saves_delete(save_id: str):
        e = eng()
        if e.save_id == save_id:
            raise HTTPException(400, "当前正在玩的这一局不能删除，请先开始新的一局或载入其他存档")
        ok = saves.delete(save_id)
        if not ok:
            raise HTTPException(404, "存档不存在")
        return {"ok": True, "msg": "存档已删除"}

    # ---------- 回放（只读读存档文件，不动活跃库）----------
    @app.get("/api/replay/{save_id}")
    async def replay_meta(save_id: str):
        try:
            return saves.read_meta(save_id)
        except KeyError:
            raise HTTPException(404, "存档不存在")
        except FileNotFoundError:
            raise HTTPException(404, "存档文件缺失")

    @app.get("/api/replay/{save_id}/round/{round_no}")
    async def replay_round(save_id: str, round_no: int):
        try:
            return saves.read_round(save_id, round_no)
        except FileNotFoundError:
            raise HTTPException(404, "存档文件缺失")

    # ---------- 状态 / 角色 ----------
    @app.get("/api/state")
    async def get_state():
        return eng().state_summary()

    @app.get("/api/ap_costs")
    async def get_ap_costs():
        """完整的行动点(AP)消耗清单——供前端实时核查与编辑。

        所有数值一律取 rules 的「当前值」，不读静态常量，保证界面、引擎扣点、模型提示三者一致。
        """
        rows = [
            ("speak",           "说话",              "可指定听众：to='all' 全体公开 / 某个角色名 悄悄话（仅你与对方可见）/ 'self' 自言自语；正文默认只有自己可见"),
            ("send_message",     "私聊（旧接口）",     "等价于 speak(to=某角色名)，保留兼容旧存档"),
            ("announce",         "公开喊话（旧接口）", "等价于 speak(to='all')，保留兼容旧存档"),
            ("remember",         "写私人记忆",        "记录一条私人笔记"),
            ("respond_alliance", "回应结盟",          "接受/拒绝发给自己的结盟提议"),
            ("eat",              "进食",              "消耗背包食物，回复饱食度"),
            ("use_medicine",     "用药",              "消耗背包药品，回复生命"),
            ("duel",             "发起决斗",          "向任意角色主动发起回合制决斗"),
            ("transfer_gold",    "转账",              "转账金币给另一角色"),
            ("propose_alliance", "提议结盟",          "向另一角色提议结盟"),
            ("forage",           "采集",              f"去森林采集（普通：3~5 株野菜入背包；纯生存：当场吃掉野菜 +{FORAGE_FOOD_GAIN[0]}~{FORAGE_FOOD_GAIN[1]} 饱食度、不进背包，另得 0~2 材料）"),
            ("start_job",        "开始工作",          "接下城镇工作，当天即第 1 个工作日"),
            ("buy_food",         "餐厅购买意向",      "登记餐厅购买意向，回合末统一裁决"),
            ("buy_medicine",     "医院购买意向",      "登记医院购买意向，回合末统一裁决"),
            ("buy_weapon",       "武器库购买意向",    "登记武器库购买意向（可买 1 把或多把），回合末统一裁决"),
            ("attack",           "攻击",              f"攻击另一角色，即时造成伤害、打断对方工作；徒手 {UNARMED_DAMAGE} 伤害，持武器按武器伤害；"
                                                  f"击杀掠夺对方背包 + 抢粮 {int(KILL_LOOT_FOOD_RATIO*100)}% + 自身回血 {KILL_HEAL}"),
        ]
        costs = [{"tool": t, "name": n, "ap": ap_rules.ap_cost(t),
                  "note": d, "kind": "tool", "editable": True} for t, n, d in rows]
        buy_ap = ap_rules.ap_cost("buy_food")
        extra = ap_rules.duel_ap_cost()
        costs += [
            {"tool": "job_daily", "name": "工作期间每工作日（自动扣）", "ap": ap_rules.job_ap_per_day(),
             "note": "由 process_jobs 在回合开始自动扣除，不经过工具；被决斗打断后不再扣",
             "kind": "auto", "editable": True},
            {"tool": "duel_mode", "name": "抢购选 mode=duel（额外扣）", "ap": extra,
             "note": f"在 buy_food/buy_medicine/buy_weapon 的 {buy_ap} AP 之上再加，"
                     f"该次购买共 {buy_ap + extra} AP；AP 不足则自动改为竞价",
             "kind": "extra", "editable": True},
            {"tool": "speech", "name": "回复正文（dec.text）", "ap": 0,
             "note": "相当于心里话/独白，只有自己可见；固定不消耗 AP，要公开或私聊需调用 speak",
             "kind": "free", "editable": False},
        ]
        return {"per_turn": ap_rules.per_turn(), "duel_ap_cost": extra,
                "job_ap_per_day": ap_rules.job_ap_per_day(), "costs": costs,
                "bounds": ap_rules.bounds(), "editable": True}

    @app.get("/api/ap_rules")
    async def get_ap_rules():
        """可编辑的规则原值 + 内置默认值 + 合法范围（供弹窗与「恢复默认」使用）。"""
        return {"rules": ap_rules.get_rules(), "defaults": ap_rules.defaults(),
                "bounds": ap_rules.bounds()}

    @app.post("/api/ap_rules")
    async def update_ap_rules(request: Request):
        """保存用户修改的行动点规则：校验 → 持久化 → 立即对引擎生效 → 广播给前端。"""
        try:
            data = await request.json()
        except Exception:
            data = {}
        patch = data.get("rules", data) if isinstance(data, dict) else {}
        s = SessionLocal()
        try:
            try:
                new = ap_rules.apply_rules(s, patch)
            except ValueError as ex:
                raise HTTPException(400, str(ex))
        finally:
            s.close()
        # 引擎持有长生命周期 session，identity map 里可能还缓存着旧的 action_points_max
        try:
            eng().session.expire_all()
        except Exception:
            pass
        await bus.publish({"type": "ap_rules", "rules": new})
        return {"ok": True, "rules": new, "msg": "行动点规则已更新，下一回合起按新值回满与扣点"}

    @app.post("/api/ap_rules/reset")
    async def reset_ap_rules():
        s = SessionLocal()
        try:
            new = ap_rules.reset_rules(s)
        finally:
            s.close()
        try:
            eng().session.expire_all()
        except Exception:
            pass
        await bus.publish({"type": "ap_rules", "rules": new})
        return {"ok": True, "rules": new, "msg": "已恢复默认行动点规则"}

    # ---------- 本局游戏设置（总回合数 / 胜负条件）----------
    @app.get("/api/game_config")
    async def get_game_config():
        """读取本局游戏设置：总回合数、两种胜利条件的开关状态。"""
        return {
            "max_rounds": ap_rules.max_rounds(eng().current_round),
            "win_conditions": {
                "last_alive": True,   # 回合结束前成为最后一个活着的人 → 立即胜利
                "wealth": True,       # 全部回合数结束时金币最多 → 胜利
            },
            "bounds": {"max_rounds": [1, 500]},
        }

    @app.post("/api/game_config")
    async def update_game_config(request: Request):
        """保存总回合数等本局设置：校验 → 持久化 → 立即对引擎生效。"""
        try:
            data = await request.json()
        except Exception:
            data = {}
        patch = data.get("config", data) if isinstance(data, dict) else {}
        s = SessionLocal()
        try:
            try:
                new = ap_rules.apply_game_settings(s, patch)
            except ValueError as ex:
                raise HTTPException(400, str(ex))
        finally:
            s.close()
        e = eng()
        e.max_rounds = ap_rules.max_rounds(e.current_round)
        # 提高总回合数后，若此前已判定结束，则解除结束状态（允许继续玩）
        if e.game_over and e.current_round < e.max_rounds:
            e.game_over = False
            e.winner = None
            e.win_reason = ""
        try:
            e._archive_now(e.current_round)   # noqa: SLF001
        except Exception:
            pass
        await bus.publish({"type": "round", **e.state_summary()})
        return {"ok": True, "config": new,
                "msg": f"总回合数已设为 {new['max_rounds']}"}

    # ---------- 对局日志导出（供后续做成视频）----------
    @app.get("/api/saves/{save_id}/export_log")
    async def export_save_log(save_id: str, download: bool = False):
        """(重新)导出一局的结构化日志：<id>.log.json + <id>.log.jsonl。

        download=true 时直接返回文件下载，否则返回日志内容本身（便于前端预览）。
        """
        try:
            from . import export_log
            data = export_log.export_game_log(save_id)
        except KeyError:
            raise HTTPException(404, "存档不存在")
        except FileNotFoundError:
            raise HTTPException(404, "存档文件缺失")
        except Exception as ex:  # noqa: BLE001
            raise HTTPException(500, f"导出失败：{ex}")
        if download:
            return FileResponse(data["files"]["json"],
                               filename=f"{save_id}.log.json",
                               media_type="application/json")
        return data

    @app.get("/api/saves/{save_id}/timeline_html")
    async def save_timeline_html(save_id: str):
        """生成并打开「时间线」页面：按时间顺序列出每个角色干了什么 + 每回合状态。

        每次访问都会重新导出（顺带刷新 .log.json/.jsonl），所以看到的永远是最新进度。
        """
        import os
        from fastapi.responses import FileResponse
        try:
            from . import export_log
            data = export_log.export_game_log(save_id)
        except KeyError:
            raise HTTPException(404, "存档不存在")
        except FileNotFoundError:
            raise HTTPException(404, "存档文件缺失")
        except Exception as ex:  # noqa: BLE001
            raise HTTPException(500, f"生成时间线失败：{ex}")
        p = (data.get("files") or {}).get("html")
        if not p or not os.path.isfile(p):
            raise HTTPException(500, "时间线页面生成失败")
        return FileResponse(p, media_type="text/html; charset=utf-8")

    @app.get("/api/saves/{save_id}/log")
    async def get_save_log(save_id: str):
        """读取已导出的日志 JSON（不重新生成）。不存在则返回 404 提示先导出。"""
        import os
        p = saves.save_path(save_id).replace(".db", ".log.json")
        if not os.path.isfile(p):
            raise HTTPException(404, "尚未导出日志，请先调用 /export_log")
        from fastapi.responses import FileResponse
        return FileResponse(p, media_type="application/json",
                           filename=f"{save_id}.log.json")

    @app.get("/api/characters/{name}")
    async def get_character(name: str):
        s = SessionLocal()
        try:
            c = s.query(Character).filter_by(name=name).first()
            if not c:
                raise HTTPException(404, "角色不存在")
            inbox = (s.query(Message)
                     .filter((Message.to_name == name) | (Message.to_name == "all"))
                     .order_by(Message.id.desc()).limit(40).all())
            alliances = (s.query(Alliance)
                         .filter((Alliance.a_name == name) | (Alliance.b_name == name)).all())
            return {
                "name": c.name, "camp": c.camp, "model": c.model,
                "personality": c.personality, "goals": c.goals,
                "gold": c.gold, "food": c.food, "hp": c.hp,
                "status": c.status, "alive": c.alive,
                "death_cause": c.death_cause or "",
                "api_base_url": c.api_base_url or "",
                "api_key_set": bool((c.api_key or "").strip()),
                "action_points": c.action_points,
                "action_points_max": c.action_points_max,
                "pos_x": c.pos_x, "pos_y": c.pos_y,
                "current_action": c.current_action,
                "backpack": c.backpack or [],
                "job": c.job or {},
                "trust": c.trust, "notes": c.notes,
                "inbox": [{"round": m.round, "from": m.from_name, "to": m.to_name,
                           "content": m.content, "private": m.is_private,
                           "system": m.is_system} for m in inbox],
                "alliances": [{"id": a.id,
                               "with": a.b_name if a.a_name == name else a.a_name,
                               "status": a.status, "terms": a.terms,
                               "round": a.round} for a in alliances],
            }
        finally:
            s.close()

    # ---------- 单个角色专属 API 配置（在角色详情里填写/修改）----------
    @app.post("/api/characters/{name}/api")
    async def update_character_api(name: str, request: Request):
        """保存某角色专属的模型 / Base URL / API Key。

        - 留空字段表示「不修改」；`clear_key=true` 明确清除已存的 Key。
        - Key 只写入本地 SQLite（已被 .gitignore 排除），接口不回显明文，仅返回是否已设置。
        - 保存后清空 LLM 客户端缓存，下一次决策立即使用新配置。
        """
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        s = SessionLocal()
        try:
            c = s.query(Character).filter_by(name=name).first()
            if not c:
                raise HTTPException(404, "角色不存在")
            if "model" in data:
                m = str(data.get("model") or "").strip()
                if m:
                    c.model = m[:40]
            if "base_url" in data:
                c.api_base_url = str(data.get("base_url") or "").strip()[:300]
            if data.get("clear_key"):
                c.api_key = ""
            elif str(data.get("api_key") or "").strip():
                c.api_key = str(data.get("api_key")).strip()[:400]
            s.commit()
            saved_key = bool((c.api_key or "").strip())
            out = {"name": name, "model": c.model,
                   "api_base_url": c.api_base_url or "",
                   "api_key_set": saved_key}
        finally:
            s.close()
        # 填了 Key 就代表「我要用真实模型」——自动解除全局强制 Mock，
        # 否则 Key 写进库里也永远不会被调用（这就是之前最坑的地方）。
        auto_live = False
        if saved_key:
            from .config import is_force_mock as _ffm
            if _ffm():
                os.environ["WORLD_FORCE_MOCK"] = "0"
                try:
                    _write_env({"WORLD_FORCE_MOCK": "0"})
                except OSError:
                    pass
                auto_live = True
        try:
            e = eng()
            # 让长连接 session 立即丢弃旧对象缓存，否则本回合仍在用旧的空 Key
            e.session.expire_all()
            e.agent.factory.reset_cache()
        except Exception:
            pass
        from .config import is_force_mock
        return {"ok": True, **out,
                "force_mock": is_force_mock(),
                "auto_live": auto_live,
                "note": ("已自动关闭「强制 Mock」，下一回合起由真实模型决策"
                         if auto_live else "")}

    @app.get("/api/llm/status")
    async def llm_status():
        """诊断每个角色「实际会走哪条路径」：真实 LLM 还是 Mock，以及原因/最近错误。

        这是排查「我填了 Key 怎么没调用」最快的地方：
        mode=mock 时会给出 reason（force_mock / no_api_key / call_failed），
        call_failed 会附带异常摘要（如 401、超时、base_url 写错等）。
        """
        from .agents.llm import (RECENT_CALLS, RUNTIME, _key_for, any_live_available,
                                 sdk_available)
        from .config import CAMPS, is_force_mock
        s = SessionLocal()
        try:
            rows = []
            for c in s.query(Character).all():
                camp = CAMPS.get(c.camp, {})
                own = bool((c.api_key or "").strip())
                key = _key_for(c)
                base_url = (c.api_base_url or "").strip() or camp.get("base_url", "")
                rows.append({
                    "name": c.name, "camp": c.camp,
                    "model": (c.model or "").strip() or camp.get("model", ""),
                    "base_url": base_url,
                    "key_set": bool(key),
                    "key_source": "角色专属" if own else ("阵营环境变量" if key else "无"),
                    "effective": "live" if (key and not is_force_mock()) else "mock",
                    "last": RUNTIME.get(c.name, {}),
                })
            total_ok = sum(1 for x in RECENT_CALLS if x.get("ok"))
            total_fail = sum(1 for x in RECENT_CALLS if not x.get("ok"))
            return {"force_mock": is_force_mock(),
                    "sdk_ok": sdk_available(),
                    "any_live": any_live_available(s),
                    "calls_ok": total_ok, "calls_failed": total_fail,
                    "recent": list(RECENT_CALLS)[-15:],
                    "characters": rows}
        finally:
            s.close()

    # ---------- 日志查询 ----------
    @app.get("/api/messages")
    async def get_messages(round: int = 0, limit: int = 200, scope: str = "all"):
        s = SessionLocal()
        try:
            q = s.query(Message)
            if round > 0:
                q = q.filter(Message.round == round)
            if scope == "private":
                q = q.filter(Message.is_private == True,        # noqa: E712
                             Message.is_system == False,         # noqa: E712
                             Message.from_name != Message.to_name)
            elif scope == "self":
                q = q.filter(Message.from_name == Message.to_name,
                             Message.is_system == False)         # noqa: E712
            elif scope == "public":
                q = q.filter(Message.is_private == False)  # noqa: E712
            msgs = q.order_by(Message.id.desc()).limit(limit).all()
            return [{"round": m.round, "from": m.from_name, "to": m.to_name,
                     "content": m.content, "private": m.is_private,
                     "system": m.is_system} for m in msgs]
        finally:
            s.close()

    @app.get("/api/leaderboard")
    async def get_leaderboard():
        s = SessionLocal()
        try:
            chars = s.query(Character).all()
            current = sorted(
                [{"name": c.name, "camp": c.camp, "gold": c.gold, "hp": c.hp,
                  "status": c.status, "alive": c.alive} for c in chars],
                key=lambda x: (-x["gold"], -x["hp"]))
            history = s.query(Round).order_by(Round.round_no).all()
            hist = [{"round": r.round_no, "alive": r.alive_count,
                     "snapshot": r.snapshot} for r in history]
            return {"current": current, "history": hist}
        finally:
            s.close()

    @app.get("/api/events")
    async def get_events(limit: int = 100):
        s = SessionLocal()
        try:
            evs = s.query(Event).order_by(Event.id.desc()).limit(limit).all()
            return [{"round": e.round, "type": e.type, "title": e.title,
                     "detail": e.detail, "involved": e.involved,
                     "created_at": e.created_at.isoformat()} for e in evs]
        finally:
            s.close()

    @app.get("/api/alliances")
    async def get_alliances():
        s = SessionLocal()
        try:
            als = s.query(Alliance).all()
            return [{"id": a.id, "a": a.a_name, "b": a.b_name, "status": a.status,
                     "terms": a.terms, "round": a.round} for a in als]
        finally:
            s.close()

    @app.get("/api/market")
    async def get_market():
        from .config import DAILY_STOCK, MAX_FOOD, MAX_HP, MED_DAILY_STOCK, WEAPON_DAILY_STOCK
        from .db import load_menu, load_medicine, load_weapons
        s = SessionLocal()
        try:
            return {"max_food": MAX_FOOD, "max_hp": MAX_HP,
                    "menu": load_menu(s), "medicine_menu": load_medicine(s),
                    "weapons_menu": load_weapons(s),
                    "daily_stock": DAILY_STOCK, "med_stock": MED_DAILY_STOCK,
                    "weapon_stock": WEAPON_DAILY_STOCK,
                    "market_status": eng().market_status}
        finally:
            s.close()

    @app.get("/api/hospital")
    async def get_hospital():
        """医院药品菜单 + 每日限量 + 本回合裁决战报。"""
        from .config import MAX_HP, MED_DAILY_STOCK
        from .db import load_medicine
        s = SessionLocal()
        try:
            ms = eng().market_status or {}
            return {"max_hp": MAX_HP, "menu": load_medicine(s),
                    "med_stock": MED_DAILY_STOCK,
                    "medicines": ms.get("medicines", []),
                    "duels": ms.get("duels", [])}
        finally:
            s.close()

    @app.get("/api/medicine/defaults")
    async def get_medicine_defaults():
        from .config import MEDICINE_MENU
        return {"menu": [dict(d) for d in MEDICINE_MENU]}

    @app.post("/api/medicine")
    async def update_medicine(request: Request):
        from .db import load_medicine, save_medicine
        data = await request.json()
        items = data.get("items", []) if isinstance(data, dict) else []
        s = SessionLocal()
        try:
            if items:
                save_medicine(s, items)
            menu = load_medicine(s)
        finally:
            s.close()
        await bus.publish({"type": "medicine_menu", "menu": menu})
        return {"ok": True, "menu": menu}

    @app.get("/api/town")
    async def get_town():
        """城镇职位表 + 当前在岗角色 + 本回合工作战报。"""
        from .config import JOBS
        s = SessionLocal()
        try:
            working = []
            for c in s.query(Character).filter_by(alive=True).all():
                j = c.job or {}
                if j.get("remaining", 0) > 0:
                    working.append({"name": c.name, "job": j.get("name"),
                                    "icon": j.get("icon"), "done": j.get("done"),
                                    "duration": j.get("duration"),
                                    "remaining": j.get("remaining")})
            return {"jobs": [dict(x) for x in JOBS], "job_ap_per_day": ap_rules.job_ap_per_day(),
                    "working": working, "job_report": eng().job_report}
        finally:
            s.close()

    # ---------- 模型 / API Key 配置（在前端「⚙ 模型配置」里填）----------
    @app.get("/api/config")
    async def get_config():
        return _config_snapshot()

    @app.post("/api/config")
    async def update_config(request: Request):
        from .config import CAMPS
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        allowed = {info["key_env"] for info in CAMPS.values()}
        keys = data.get("keys", {}) or {}
        updates = {}
        for env, val in keys.items():
            if env in allowed:
                updates[env] = str(val).strip()
        if "force_mock" in data:
            updates["WORLD_FORCE_MOCK"] = "1" if data["force_mock"] else "0"
        if updates:
            try:
                _write_env(updates)
            except OSError as ex:
                raise HTTPException(500, f"写入 .env 失败：{ex}")
            for k, v in updates.items():
                os.environ[k] = v
            # 让新凭据立即生效（清空 LLM 客户端缓存）
            try:
                app.state.engine.agent.factory.reset_cache()
            except Exception:
                pass
            # 广播最新状态，前端「决策模式」提示实时更新
            await bus.publish({"type": "state", **eng().state_summary()})
        return {"ok": True, "config": _config_snapshot(),
                "msg": "已保存并立即生效；重启服务后依然有效（配置保存在 backend/.env）"}

    # ---------- 设施开关（管理员可关闭餐厅 / 医院 / 武器库，关闭后 AI 进入纯博弈生存模式）----------
    @app.get("/api/facilities")
    async def get_facilities():
        s = SessionLocal()
        try:
            f = load_facilities(s)
        finally:
            s.close()
        return {"facilities": f, "defaults": dict(DEFAULT_FACILITIES),
                "game_mode": "survival" if is_survival_mode(f) else "civilized"}

    @app.post("/api/facilities")
    async def update_facilities(request: Request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        facs = data.get("facilities") if isinstance(data, dict) else None
        s = SessionLocal()
        try:
            save_facilities(s, facs or {})
            f = load_facilities(s)
        finally:
            s.close()
        # 广播最新状态，前端地图/面板/模式指示实时更新
        await bus.publish({"type": "state", **eng().state_summary()})
        return {"ok": True, "facilities": f,
                "game_mode": "survival" if is_survival_mode(f) else "civilized"}

    @app.get("/api/menu/defaults")
    async def get_menu_defaults():
        from .config import RESTAURANT_MENU
        return {"menu": [dict(d) for d in RESTAURANT_MENU]}

    @app.post("/api/menu")
    async def update_menu(request: Request):
        from .db import load_menu, save_menu
        data = await request.json()
        items = data.get("items", []) if isinstance(data, dict) else []
        s = SessionLocal()
        try:
            if items:
                save_menu(s, items)
            menu = load_menu(s)
        finally:
            s.close()
        await bus.publish({"type": "menu", "menu": menu})
        return {"ok": True, "menu": menu}

    # ---------- 通用目录（餐厅/医院/武器库/工种）增删改，前端"编辑"按钮统一走这里 ----------
    @app.get("/api/catalog/{kind}")
    async def get_catalog(kind: str):
        loader, _, defaults = _catalog_map(kind)
        s = SessionLocal()
        try:
            return {"kind": kind, "items": loader(s),
                    "defaults": fill_stock(kind, [dict(d) for d in defaults])}
        finally:
            s.close()

    @app.get("/api/catalog/{kind}/defaults")
    async def get_catalog_defaults(kind: str):
        _, _, defaults = _catalog_map(kind)
        return {"kind": kind, "items": fill_stock(kind, [dict(d) for d in defaults])}

    @app.post("/api/catalog/{kind}")
    async def update_catalog(kind: str, request: Request):
        loader, saver, _ = _catalog_map(kind)
        try:
            data = await request.json()
        except Exception:
            data = {}
        items = data.get("items", []) if isinstance(data, dict) else []
        s = SessionLocal()
        try:
            if items:
                saver(s, items)
            items = loader(s)
        finally:
            s.close()
        # 广播给前端；食物/药品额外沿用旧广播类型以兼容既有监听
        await bus.publish({"type": "catalog", "kind": kind, "items": items})
        if kind == "food":
            await bus.publish({"type": "menu", "menu": items})
        elif kind == "medicine":
            await bus.publish({"type": "medicine_menu", "menu": items})
        return {"ok": True, "kind": kind, "items": items}

    # ---------- 角色完整对话历史（发出 + 收到 + 广播）----------
    @app.get("/api/characters/{name}/history")
    async def get_character_history(name: str, scope: str = "all", limit: int = 2000):
        s = SessionLocal()
        try:
            q = s.query(Message).filter(
                (Message.from_name == name) | (Message.to_name == name) | (Message.to_name == "all")
            )
            if scope == "sent":
                q = q.filter(Message.from_name == name)
            elif scope == "received":
                q = q.filter((Message.to_name == name) | (Message.to_name == "all"))
            elif scope == "public":
                q = q.filter(Message.is_private == False)  # noqa: E712
            elif scope == "private":
                q = q.filter(Message.is_private == True,       # noqa: E712
                             Message.is_system == False,        # noqa: E712
                             Message.from_name != Message.to_name)
            elif scope == "self":
                q = q.filter(Message.from_name == Message.to_name,
                             Message.is_system == False)        # noqa: E712
            elif scope == "system":
                q = q.filter(Message.is_system == True)  # noqa: E712
            total = q.count()
            msgs = q.order_by(Message.id.asc()).limit(limit).all()
            return {
                "name": name,
                "scope": scope,
                "total": total,
                "messages": [{"round": m.round, "from": m.from_name, "to": m.to_name,
                              "content": m.content, "private": m.is_private,
                              "system": m.is_system} for m in msgs],
            }
        finally:
            s.close()

    # ---------- 名册（阵容）：把当前角色列表保存为默认，重置时按它重建 ----------
    @app.get("/api/roster")
    async def get_roster():
        s = SessionLocal()
        try:
            saved = load_roster(s)
            cur = [{"name": c.name, "camp": c.camp, "model": c.model or "",
                    "alive": c.alive, "status": c.status}
                   for c in s.query(Character).order_by(Character.id).all()]
            return {"saved": saved, "saved_count": len(saved), "is_custom": bool(saved),
                    "current": cur, "current_count": len(cur)}
        finally:
            s.close()

    @app.post("/api/roster/save")
    async def save_roster_endpoint():
        """把当前角色（含已淘汰的，重置会全部复活）保存成默认阵容。"""
        s = SessionLocal()
        try:
            chars = s.query(Character).order_by(Character.id).all()
            if not chars:
                raise HTTPException(400, "当前没有任何角色，无法保存阵容")
            items = [{
                "name": c.name, "camp": c.camp, "model": c.model or "",
                "base_url": c.api_base_url or "",
                "personality": c.personality or {}, "goals": c.goals or [],
            } for c in chars]
            save_roster(s, items)
            return {"ok": True, "count": len(items),
                    "names": [i["name"] for i in items],
                    "msg": f"已保存 {len(items)} 个角色的阵容，下次重置将按此重建"}
        finally:
            s.close()

    @app.post("/api/roster/clear")
    async def clear_roster_endpoint():
        """清除已保存阵容，重置时回到内置名册（按 CAMPS 默认人数重建，当前 18 人）。"""
        s = SessionLocal()
        try:
            clear_roster(s)
            return {"ok": True, "msg": "已清除保存的阵容，重置将回到内置默认名册"}
        finally:
            s.close()

    # ---------- 模型预设（前端下拉选择用）----------
    @app.get("/api/models")
    async def get_models():
        from .config import CAMPS, MODEL_PRESETS
        return {"defaults": {k: v.get("model", "") for k, v in CAMPS.items()},
                "presets": MODEL_PRESETS}

    # ---------- 角色增删（仅模拟暂停时允许）----------
    @app.get("/api/characters")
    async def list_characters():
        s = SessionLocal()
        try:
            return [{"name": c.name, "camp": c.camp, "model": c.model,
                     "status": c.status, "alive": c.alive} for c in s.query(Character).all()]
        finally:
            s.close()

    @app.post("/api/characters")
    async def add_character(request: Request):
        import random
        from .config import CAMPS, GOALS_POOL, INIT_FOOD, INIT_GOLD_RANGE, INIT_HP
        e = eng()
        if e.running:
            raise HTTPException(400, "模拟运行中，请先「⏸ 暂停」再增删角色")
        try:
            data = await request.json()
        except Exception:
            data = {}
        name = str(data.get("name", "")).strip()
        camp = str(data.get("camp", "")).strip()
        if not name:
            raise HTTPException(400, "角色名不能为空")
        if len(name) > 40:
            raise HTTPException(400, "角色名过长（最多 40 字）")
        if camp not in CAMPS:
            raise HTTPException(400, f"未知阵营：{camp}（可选：{'、'.join(CAMPS)}）")
        rng = random.Random()
        p = data.get("personality") or {}
        try:
            personality = {
                "ambition": round(float(p.get("ambition", rng.uniform(0.2, 1.0))), 2),
                "risk": round(float(p.get("risk", rng.uniform(0.1, 1.0))), 2),
                "cooperation": round(float(p.get("cooperation", rng.uniform(0.1, 1.0))), 2),
            }
        except (TypeError, ValueError):
            raise HTTPException(400, "性格数值无效")
        goals = data.get("goals")
        if isinstance(goals, str):
            goals = [g.strip() for g in goals.split(",") if g.strip()]
        if not isinstance(goals, list) or not goals:
            goals = rng.sample(GOALS_POOL, k=rng.randint(2, 3))
        model = str(data.get("model") or CAMPS[camp]["model"])
        base_url = str(data.get("base_url") or "").strip()
        s = SessionLocal()
        try:
            if s.query(Character).filter_by(name=name).first():
                raise HTTPException(400, f"角色名 '{name}' 已存在")
            c = Character(
                name=name, camp=camp, model=model,
                personality=personality, goals=goals,
                gold=rng.randint(*INIT_GOLD_RANGE), food=INIT_FOOD, hp=INIT_HP,
                status="alive", alive=True, trust={}, notes=[], backpack=[], job={},
                action_points=ap_rules.per_turn(), action_points_max=ap_rules.per_turn(),
                pos_x=50 + 30 * rng.uniform(-1, 1), pos_y=50 + 30 * rng.uniform(-1, 1),
                current_action="😶 静观",
            )
            c.api_base_url = base_url
            s.add(c)
            s.commit()
            e.session.expire_all()
            payload = {"name": c.name, "camp": c.camp, "model": c.model,
                       "api_base_url": c.api_base_url or ""}
        finally:
            s.close()
        await bus.publish({"type": "state", **e.state_summary()})
        return {"ok": True, "msg": f"已添加角色 {name}", "character": payload,
                "state": e.state_summary()}

    @app.patch("/api/characters/{name}")
    async def update_character(name: str, request: Request):
        """修改角色资料：阵营 / 模型 / Base URL / 目标 / 性格，可选改名。

        - **只改请求里出现的字段**，没传的一律保持原样；性格按字段合并（0~1 截断）。
        - `goals` 既接受数组也接受「逗号 / 顿号分隔」的文本；空值视为非法（至少留一个目标）。
        - 改名用 `new_name`，会同步改写历史消息、事件、联盟与所有角色的信任表，
          不会留下指向旧名字的断链。
        - **不需要暂停**：改动立即落库，下一回合的决策就会读到新性格。
        - 若该角色在「已保存阵容」里，会一并同步，避免重置后又变回旧资料。
        """
        import json as _json
        from .config import CAMPS
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}

        changed = []
        s = SessionLocal()
        try:
            c = s.query(Character).filter_by(name=name).first()
            if not c:
                raise HTTPException(404, "角色不存在")

            # ---- 阵营 ----
            if "camp" in data:
                camp = str(data.get("camp") or "").strip()
                if camp not in CAMPS:
                    raise HTTPException(400, f"未知阵营：{camp}（可选：{'、'.join(CAMPS)}）")
                if camp != c.camp:
                    c.camp = camp
                    changed.append(f"阵营 → {camp}")

            # ---- 模型 / Base URL（模型留空 = 不改；Base URL 留空 = 清空）----
            if "model" in data:
                m = str(data.get("model") or "").strip()[:40]
                if m and m != (c.model or ""):
                    c.model = m
                    changed.append("模型")
            if "base_url" in data:
                u = str(data.get("base_url") or "").strip()[:300]
                if u != (c.api_base_url or ""):
                    c.api_base_url = u
                    changed.append("Base URL")

            # ---- 目标 ----
            if "goals" in data:
                g = data.get("goals")
                if isinstance(g, str):
                    g = [x for x in g.replace("，", ",").replace("、", ",").split(",")]
                if not isinstance(g, list):
                    raise HTTPException(400, "目标格式无效（应为数组，或用逗号分隔的文本）")
                g = [str(x).strip()[:30] for x in g if str(x).strip()]
                if not g:
                    raise HTTPException(400, "目标不能为空，至少保留一个")
                if g != (c.goals or []):
                    c.goals = g[:8]
                    changed.append("目标")

            # ---- 性格（按字段合并，其余维度保持不变）----
            if "personality" in data:
                p = data.get("personality") or {}
                if not isinstance(p, dict):
                    raise HTTPException(400, "性格格式无效")
                cur = dict(c.personality or {})
                for k in ("ambition", "risk", "cooperation"):
                    if k not in p:
                        continue
                    try:
                        v = float(p[k])
                    except (TypeError, ValueError):
                        raise HTTPException(400, f"性格 {k} 必须是 0~1 的数字")
                    cur[k] = round(max(0.0, min(1.0, v)), 2)
                if cur != (c.personality or {}):
                    c.personality = cur
                    changed.append("性格")

            # ---- 改名（连带修复所有引用）----
            new_name = str(data.get("new_name") or "").strip()
            if new_name and new_name != name:
                if len(new_name) > 40:
                    raise HTTPException(400, "角色名过长（最多 40 字）")
                if s.query(Character).filter_by(name=new_name).first():
                    raise HTTPException(400, f"角色名 '{new_name}' 已存在")
                c.name = new_name
                s.query(Message).filter(Message.from_name == name).update(
                    {Message.from_name: new_name}, synchronize_session=False)
                s.query(Message).filter(Message.to_name == name).update(
                    {Message.to_name: new_name}, synchronize_session=False)
                s.query(Alliance).filter(Alliance.a_name == name).update(
                    {Alliance.a_name: new_name}, synchronize_session=False)
                s.query(Alliance).filter(Alliance.b_name == name).update(
                    {Alliance.b_name: new_name}, synchronize_session=False)
                for ev in s.query(Event).all():
                    inv = ev.involved or []
                    if isinstance(inv, str):
                        try:
                            inv = _json.loads(inv)
                        except (ValueError, TypeError):
                            inv = []
                    if isinstance(inv, list) and name in inv:
                        ev.involved = [new_name if x == name else x for x in inv]
                for o in s.query(Character).all():
                    t = dict(o.trust or {})
                    if name in t:
                        t[new_name] = t.pop(name)
                        o.trust = t
                changed.append(f"改名 → {new_name}")

            s.commit()
            final_name = c.name
            out = {"name": c.name, "camp": c.camp, "model": c.model or "",
                   "base_url": c.api_base_url or "", "goals": c.goals or [],
                   "personality": c.personality or {}}
        finally:
            s.close()

        # 已保存阵容同步：否则下次「重置」会按旧阵容把性格改回去
        roster_synced = False
        try:
            s2 = SessionLocal()
            try:
                saved = load_roster(s2)
                hit = False
                for it in saved:
                    if it.get("name") in (name, final_name):
                        it.update({"name": final_name, "camp": out["camp"],
                                   "model": out["model"], "base_url": out["base_url"],
                                   "personality": out["personality"], "goals": out["goals"]})
                        hit = True
                if hit:
                    save_roster(s2, saved)
                    roster_synced = True
            finally:
                s2.close()
        except Exception:
            pass

        # 让长连接 session 丢掉旧对象缓存：下一个回合立即用新性格 / 新模型
        try:
            e = eng()
            e.session.expire_all()
            e.agent.factory.reset_cache()
        except Exception:
            pass

        try:
            summ = eng().state_summary()
            await bus.publish({"type": "state", **summ})
        except Exception:
            summ = None

        msg = (f"已更新 {final_name}：" + "、".join(changed)) if changed \
            else f"{final_name} 没有任何改动"
        if roster_synced:
            msg += "（已同步到保存的阵容）"
        return {"ok": True, "character": out, "changed": changed,
                "roster_synced": roster_synced, "msg": msg,
                "state": summ or eng().state_summary()}

    @app.delete("/api/characters/{name}")
    async def delete_character(name: str):
        e = eng()
        if e.running:
            raise HTTPException(400, "模拟运行中，请先「⏸ 暂停」再增删角色")
        s = SessionLocal()
        try:
            c = s.query(Character).filter_by(name=name).first()
            if not c:
                raise HTTPException(404, "角色不存在")
            s.query(Alliance).filter(
                (Alliance.a_name == name) | (Alliance.b_name == name)
            ).delete(synchronize_session=False)
            s.delete(c)
            s.commit()
            e.session.expire_all()
        finally:
            s.close()
        await bus.publish({"type": "state", **e.state_summary()})
        return {"ok": True, "msg": f"已删除角色 {name}（历史消息保留）",
                "state": e.state_summary()}

    # ---------- 页面：首页 / 游玩（仪表盘）/ 回放 ----------
    # 项目用 StaticFiles 挂在 "/"，这里在挂载之前注册三个入口，优先级更高。
    _STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    # 禁用缓存由 main.py 的全局 no_cache_html 中间件统一处理，此处不重复设置响应头。

    @app.get("/", include_in_schema=False)
    async def page_home():
        return FileResponse(os.path.join(_STATIC, "home.html"))

    @app.get("/play", include_in_schema=False)
    async def page_play():
        return FileResponse(os.path.join(_STATIC, "index.html"))

    @app.get("/replay", include_in_schema=False)
    async def page_replay():
        return FileResponse(os.path.join(_STATIC, "replay.html"))

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        # 浏览器会自动请求 /favicon.ico；这里返回一个内联 SVG 图标，避免 404 噪声。
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            '<rect width="64" height="64" rx="14" fill="#0e1116"/>'
            '<text x="32" y="44" font-size="38" text-anchor="middle">🤖</text>'
            '</svg>'
        )
        return Response(content=svg, media_type="image/svg+xml")

    # ---------- WebSocket 实时推送 ----------
    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket):
        await websocket.accept()
        q = bus.subscribe()
        try:
            await websocket.send_json({"type": "state", **eng().state_summary()})
            while True:
                payload = await q.get()
                await websocket.send_json(payload)
        except WebSocketDisconnect:
            # 浏览器刷新 / 关标签页 / 切网络：正常断开，不记为错误
            pass
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, RuntimeError) as ex:
            # 对端在发送途中被重置：连接已失效，安静收尾即可，不要污染控制台
            log.debug("[ws] 连接已断开：%s", ex)
        finally:
            bus.unsubscribe(q)
