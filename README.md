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

打开浏览器访问 **http://127.0.0.1:8000** 即可看到首页。

> 默认 **自动模式**：没配 Key 的角色走离线 Mock（不调用任何外部 API，离线即可完整运行与演示），
> 配了 Key 的角色自动走真实模型——无需再手动开关 Mock。

## 首页：游玩 / 回放

`/` 是首页，两个入口：

- **⚔ 游玩** → 弹窗里可以「开始本剧」（给这一局起名字）或「调取本地存档继续玩」。
- **🎬 回放** → 选任意一局本地存档，逐回合重看当时的对话、事件与财富榜。

存档就是一个独立的 SQLite 文件，放在 `backend/app/data/saves/<id>.db`：

| 机制 | 说明 |
|---|---|
| 自动归档 | 每跑完一回合，整库（角色/消息/事件/快照）自动落盘到本局存档，关掉服务也不丢进度 |
| 重开一局 | 开始新剧会先给当前局收尾归档，再开新的；旧局文件原地保留 |
| 重置世界 | 同样先归档再重开，**历史永远不会被删除**，随时能回放 |
| 回放 | 只读打开存档文件，完全不影响正在玩的那一局 |

> 存档目录已被 `.gitignore` 排除——里面有角色表（含你填的 API Key），不会上传到仓库。

## 控制台操作（仪表盘右上角）

| 按钮 | 作用 |
|---|---|
| ▶ 开始 | 启动实时流式模拟（每 2 秒一回合，可在 `config.py` 调 `TICK_INTERVAL`） |
| ⏸ 暂停 | 暂停模拟 |
| ⏭ 单步 | 手动推进一回合（需先暂停） |
| ⟲ 重置 | 清空世界重新开局（当前局自动归档，历史保留） |
| 🏠 首页 | 回到首页，切换存档或回放 |

### ⚡ 行动点规则可以在界面上改

中间栏最下面的「行动点消耗表」标题右侧有 **✏️ 编辑数值**，弹窗里可以改：

- **每回合回满**：所有角色每回合开始回满到这个 AP（1–20）
- **决斗附加**：抢购选 `mode=duel`、或主动发起决斗时额外扣的点数
- **工作每日**：工作期间每工作日自动扣的点数
- **每个工具各自的消耗**：说话 / 转账 / 结盟 / 采集 / 开工 / 三种购买 / 攻击 …（0–20，填 0 即免费）

保存后**立即生效**：引擎按新值扣点、每回合按新值回满，同时下发给模型的工具描述与系统提示也会用新数字重新生成，不会出现「界面写 2 点、实际扣 4 点」的错位。规则存在数据库 KV 里，随每回合归档进存档，**重置世界不会清空**，载入旧存档时也会切回那一局当时的规则。点「↺ 填入默认值」可一键还原内置数值。

> 注意：「回复正文（独白）」固定不消耗 AP，不参与编辑。

## 接入真实多阵营大模型

系统已内置 **OpenAI 兼容接口适配器**（GPT / DeepSeek / Kimi / Qwen / Gemini 等通用）。
两种接法，可混用：

**① 角色级（推荐）**：左侧点开角色 →「🔑 角色 API 接入」填 **模型 / Base URL / API Key**
（例如 DeepSeek：`deepseek-chat` + `https://api.deepseek.com`）。保存即刻生效，且重置世界不会丢。

**② 阵营级**：仪表盘右上角 ⚙ 设置里按阵营填 Key，或写在环境变量里：

```bash
export OPENAI_API_KEY=sk-xxx
export DEEPSEEK_API_KEY=sk-xxx
export KIMI_API_KEY=sk-xxx
export QWEN_API_KEY=sk-xxx
# ... 需要哪个阵营就填哪个
export WORLD_FORCE_MOCK=0      # 0 = 允许调用真实模型（缺 Key 的角色自动回退 Mock）
python run.py
```

没填 Key 的角色会自动回退到 Mock，所以你可以只接其中几个模型做混合实验。

### 填了 Key 却没看到调用？按这三步查

1. **⚙ 设置 → 🔍 谁真的在调用 API**：这里会列出每个角色实际走的是真实模型还是 Mock，
   以及降级原因（`全局强制 Mock` / `未配置 Key` / `调用失败已降级` / `未安装 openai 包`），
   失败时还会显示原始异常（如 401、超时、base_url 写错）。
   也可以直接看接口：`curl http://127.0.0.1:8000/api/llm/status`。
2. **确认跑服务的是装了 `openai` 的那个 Python**。本项目虚拟环境在 `Aisocial/`，
   用它启动：`Aisocial/Scripts/python.exe -m uvicorn app.main:app --port 8000`
   （用系统自带的 python 启动会因缺少 SDK 而只能走 Mock）。
3. **确认「强制使用 Mock」未被勾选**。勾选后所有 Key 都会被忽略（旧版本默认就是勾上的，
   现在默认关闭，且保存角色 Key 时会自动关闭它）。

## 核心设计（满足你的要求）

- **说话 ≠ 行动**：角色的自然语言文本只是"说"，只有调用工具（`transfer_gold` / `propose_alliance` / `attack` …）才经 Python 校验后真正改变世界；非法动作（金币不足等）会把失败原因回写其收件箱。
- **说话有三种听众**：统一用 `speak`（0 AP）——`to='all'` 全体公开、`to=某个角色名` 悄悄话（只有你和对方能看到，第三方看不到）、`to='self'` 自言自语（只有自己可见）。模型回复正文（`content`）默认只算「心里话/独白」，**不会外泄**；想让别人听到必须显式调用 `speak`。因此策略、底牌、真实评价不会被全体捕获。
- **信息隔离**：每个角色每回合只观察——自己的档案/记忆/新消息 + **公开榜单（仅名字/阵营/金币，不暴露 HP/食物/秘密）** + 公开事件。收件箱只包含「全体广播 / 发给我的 / 我发出的」三类，别人之间的悄悄话既看不到、也无法据此推断。AI 无法偷看他人内部状态，因此情报不同、会互相欺骗。
- **独立人格**：16 个角色各有身份、性格（野心/风险/合作）、目标、状态、记忆（谁帮过/骗过/协议）、独立收件箱。
- **全程留痕**：每轮自然语言对话（公开 / 悄悄话 / 独白分色显示）、交易/联盟/资源变化、财富榜快照、淘汰记录、重大事件全部写入 SQLite，并可在仪表盘回放。

## 目录结构

```
backend/
  app/
    config.py          # 世界参数 + 16 角色阵营名册（AP 常量为内置默认值）
    rules.py           # 行动点规则唯一真相源：校验 / 持久化 / 运行时访问器
    db.py              # SQLAlchemy 模型（characters/messages/transactions/alliances/events/rounds）
    bus.py             # WebSocket 发布订阅
    agents/
      tools.py         # 可供 LLM 调用的"动作工具"定义
      llm.py           # MockLLM + OpenAI 兼容真实客户端 + 工厂（可插拔）
      agent.py         # 角色决策包装
    engine/
      actions.py       # 动作校验与执行（说话≠行动落地处）
      world.py         # 游戏循环、观察构造、淘汰、快照、实时推送
    api.py             # REST 控制/查询 + WebSocket + 存档/回放接口
    saves.py           # 本地存档：每回合归档、载入、回放读取
    main.py            # FastAPI 装配 + 托管前端
    static/home.html   # 首页：游玩（开始本剧 / 读取存档）与回放
    static/index.html  # 仪表盘（零构建原生 JS + SVG）
    static/replay.html # 回放播放器
  run.py               # 启动入口
  test_headless.py     # 无头验证脚本（python test_headless.py）
  app/data/world.db    # SQLite 活跃库（自动生成）
  app/data/saves/      # 每局一个 .db 存档（自动生成，git 忽略）
docs/DESIGN.md         # 完整设计梳理
```

## 调参入口（`backend/app/config.py`）

- `SEED`：随机种子（复现实验）
- `MAX_ROUNDS`：最大回合数
- `TICK_INTERVAL`：实时模式每回合间隔（秒）
- `CAMPS`：阵营与模型映射、各阵营角色数量
- `FOOD_PER_ROUND` / `HP_LOSS_NO_FOOD` / `FORAGE_GAIN` / `WORK_GAIN` / `ATTACK_POWER_RANGE`：资源与战斗规则
- `AP_PER_TURN` / `DUEL_AP_COST` / `JOB_AP_PER_DAY`：行动点的**内置默认值**。运行时以 `app/rules.py` 为准，可在仪表盘编辑（见上一节），不必改代码或重启

## 数据导出 / 分析

所有日志都在 `data/world.db`（SQLite）。可用任意 SQLite 工具或直接读 API：
`/api/messages`、`/api/transactions`（代码内）、`/api/events`、`/api/leaderboard`、`/api/alliances` 进行复盘与可视化分析。

## 已知限制 / 后续可扩展

- 并发：当前角色决策顺序落地（LLM 调用可并发），接入真实多模型时可按需提升并发与速率限制。
- 前端为单文件 React（CDN 加载），如需工程化可迁移到 Vite 项目（已预留结构）。
- 重大事件"转折"目前由规则（淘汰/结盟/背叛/战争）标记，可后续引入 LLM 自评亮点事件。
