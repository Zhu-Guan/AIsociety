# AI 虚拟社会模拟系统

一个本地全栈应用：用 Python 搭本地服务器，让 **16 个由不同大语言模型驱动的 AI 角色**在一个虚拟世界里**自主**生活、交流、竞争。
AI 负责思考与决策，Python 负责世界规则与执行，日志系统记录发生的一切。无手动操控、无预设剧情，行为完全涌现。

## 快速开始

```bash
# 1) 安装依赖
cd backend
pip install -r requirements.txt

# 2) 启动本地服务器（默认 http://127.0.0.1:8000）
python run.py
```

打开浏览器访问 **http://127.0.0.1:8000** 即可看到仪表盘。

> 默认是 **Mock 模式**：不调用任何外部 API，用规则模拟 16 个角色，离线即可完整运行与演示。

## 控制台操作（仪表盘右上角）

| 按钮 | 作用 |
|---|---|
| ▶ 开始 | 启动实时流式模拟（每 2 秒一回合，可在 `config.py` 调 `TICK_INTERVAL`） |
| ⏸ 暂停 | 暂停模拟 |
| ⏭ 单步 | 手动推进一回合（需先暂停） |
| ⟲ 重置 | 清空世界并重新生成 16 个角色 |

## 接入真实多阵营大模型

系统已内置 **OpenAI 兼容接口适配器**（GPT / DeepSeek / Kimi / Qwen / Gemini 等通用）。
只需设置对应 API Key，并关闭 Mock：

```bash
export OPENAI_API_KEY=sk-xxx
export DEEPSEEK_API_KEY=sk-xxx
export KIMI_API_KEY=sk-xxx
export QWEN_API_KEY=sk-xxx
# ... 需要哪个阵营就填哪个
export WORLD_FORCE_MOCK=0      # 0 = 使用真实模型（缺 Key 的阵营自动回退 Mock）
python run.py
```

没填 Key 的阵营会自动回退到 Mock，所以你也可以只接其中几个模型做混合实验。

## 核心设计（满足你的要求）

- **说话 ≠ 行动**：角色的自然语言文本只是"说"，只有调用工具（`transfer_gold` / `propose_alliance` / `attack` …）才经 Python 校验后真正改变世界；非法动作（金币不足等）会把失败原因回写其收件箱。
- **信息隔离**：每个角色每回合只观察——自己的档案/记忆/新消息 + **公开榜单（仅名字/阵营/金币，不暴露 HP/食物/秘密）** + 公开事件。AI 无法偷看他人内部状态，因此情报不同、会互相欺骗。
- **独立人格**：16 个角色各有身份、性格（野心/风险/合作）、目标、状态、记忆（谁帮过/骗过/协议）、独立收件箱。
- **全程留痕**：每轮自然语言对话、交易/联盟/资源变化、财富榜快照、淘汰记录、重大事件全部写入 SQLite，并可在仪表盘回放。

## 目录结构

```
backend/
  app/
    config.py          # 世界参数 + 16 角色阵营名册
    db.py              # SQLAlchemy 模型（characters/messages/transactions/alliances/events/rounds）
    bus.py             # WebSocket 发布订阅
    agents/
      tools.py         # 可供 LLM 调用的"动作工具"定义
      llm.py           # MockLLM + OpenAI 兼容真实客户端 + 工厂（可插拔）
      agent.py         # 角色决策包装
    engine/
      actions.py       # 动作校验与执行（说话≠行动落地处）
      world.py         # 游戏循环、观察构造、淘汰、快照、实时推送
    api.py             # REST 控制/查询 + WebSocket
    main.py            # FastAPI 装配 + 托管前端
    static/index.html  # React + ECharts 仪表盘（零构建）
  run.py               # 启动入口
  test_headless.py     # 无头验证脚本（python test_headless.py）
data/world.db          # SQLite 数据库（自动生成）
docs/DESIGN.md         # 完整设计梳理
```

## 调参入口（`backend/app/config.py`）

- `SEED`：随机种子（复现实验）
- `MAX_ROUNDS`：最大回合数
- `TICK_INTERVAL`：实时模式每回合间隔（秒）
- `CAMPS`：阵营与模型映射、各阵营角色数量
- `FOOD_PER_ROUND` / `HP_LOSS_NO_FOOD` / `FORAGE_GAIN` / `WORK_GAIN` / `ATTACK_POWER_RANGE`：资源与战斗规则

## 数据导出 / 分析

所有日志都在 `data/world.db`（SQLite）。可用任意 SQLite 工具或直接读 API：
`/api/messages`、`/api/transactions`（代码内）、`/api/events`、`/api/leaderboard`、`/api/alliances` 进行复盘与可视化分析。

## 已知限制 / 后续可扩展

- 并发：当前角色决策顺序落地（LLM 调用可并发），接入真实多模型时可按需提升并发与速率限制。
- 前端为单文件 React（CDN 加载），如需工程化可迁移到 Vite 项目（已预留结构）。
- 重大事件"转折"目前由规则（淘汰/结盟/背叛/战争）标记，可后续引入 LLM 自评亮点事件。
