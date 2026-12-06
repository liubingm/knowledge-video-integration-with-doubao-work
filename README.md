# Knowledge Video Integration with Doubao Work

将**火山方舟知识视频 API（Managed Agents `knowledge-video`）**无缝集成到 **豆包工作 / Codex / Antigravity** 等 Code Agent 对话流中的轻量化方案。

通过**零依赖 Python 状态机 CLI + Agent Skill**，用户只需在同一个对话窗口内输入一句话需求（或直接加载飞书项目进展文档上下文），即可完成 **发起制作 → 实时跟踪进度 → 查看 A–F 风格预览并选择 → 自动下载 MP4 成片 → 看片提意见继续迭代** 的完整闭环，无需切换到火山引擎控制台反复配置。

---

## 1. 项目说明与文件目录

### 核心架构

- **状态机 CLI（`generate_video.py`）**：屏蔽火山方舟知识视频 API 的异步长耗时（预览 15–26 分钟、成片 20–60 分钟）、分页去重、429/503 限流退避、内部路径等待转换与多版本成片下载等复杂度，所有命令统一向 `stdout` 输出严格 JSON（`status ∈ {"running", "waiting_user", "completed", "failed"}`）。
- **Agent Skill（`.agents/skills/knowledge-video/SKILL.md`）**：定义标准多轮对话编排协议，让豆包工作 / Codex / Antigravity 在 `running` 时自动接力轮询、在 `waiting_user` 时展示预览图并停下交还用户决策、在 `completed` 时交付本地 MP4 并支持同会话返修。

### 目录结构

```text
knowledge-video-integration-with-doubao-work/
├── generate_video.py                                    # 根目录兼容入口（转发至 Skill 内置脚本，100% 兼容原有命令）
├── .agents/
│   └── skills/
│       └── knowledge-video/                             # 标准自包含 Agent Skill 目录（可直接整包复制到全局 skills 目录）
│           ├── SKILL.md                                 # 豆包工作 / Codex / Antigravity 通用多轮协作协议
│           ├── .env.example                             # 便携安装用环境变量模板
│           └── scripts/
│               └── generate_video.py                    # 零依赖 Python 3.9+ 状态机 CLI（check / start / reply / status / list）
├── .env.example                                         # 仓库根目录环境变量模板（复制为 .env 后填入真实 API Key）
├── .gitignore                                           # 忽略 .env、.kv_state*.json、outputs/ 等本地敏感与生成文件
└── README.md                                            # 项目说明与安装使用指南
```

运行时自动生成（已被 `.gitignore` 忽略，不会提交到仓库）：
- `.env`：存放 `KV_PROVIDER`、火山方舟（`ARK_API_KEY` / `ARK_BASE_URL`）与 BytePlus（`BYTEPLUS_ARK_API_KEY` / `BYTEPLUS_ARK_BASE_URL`）配置
- `.kv_state.json` / `.kv_state.byteplus.json`：按服务商隔离的本地会话状态缓存（记录 `latest_session_id`、已展示事件去重、自适应退避档位、已下载视频与预览图映射）
- `outputs/`（火山方舟）与 `outputs/byteplus/`（BytePlus）：自动下载的风格预览图与多版本成片（`<session_id>_v1.mp4`、`_v2.mp4`…）

---

## 2. 前提条件

使用本项目前，请先在火山引擎完成以下准备：

1. **开通火山引擎账号与火山方舟（Ark）服务**
   - 注册并登录 [火山引擎控制台](https://console.volcengine.com/)，进入火山方舟（ModelArk）。
2. **申请知识视频产品开白**
   - 知识视频 API（Managed Agents `knowledge-video` 场景）当前为**开白功能**，需向火山方舟服务提供方确认账号已开通 Managed Agents 及 `knowledge-video` 场景权限。
3. **开通 5 个配套模型**（在方舟「开通管理」中逐一确认已开通）
   - `deepseek-v4-1-flash-261017`（DeepSeek 4.1 Flash 1017：理解材料、生成剧本与调度工具）
   - `doubao-seedream-5-0-pro-260628`（Seedream 5.0 Pro：生成图片素材）
   - `doubao-seedance-2-5-260628`（Seedance 2.5：生成视频素材）
   - `seed-tts-2.0`（豆包语音合成 2.0：生成旁白配音）
   - `seed-audio-1.0`（Seed Audio 1.0：按需生成纯音乐配乐）
4. **生成方舟 API Key**
   - 在火山方舟控制台创建具有对应权限的 API Key（仅限本地/服务端 `.env` 使用，切勿写入代码、前端或公开日志）。
   - 官方参考文档：[使用知识视频 API 生成讲解视频](https://docs.volcengine.com/docs/ark/knowledge-video-api-guide?lang=zh)

### 使用海外版 BytePlus ModelArk（可选）

本项目同样原生支持 BytePlus ModelArk 知识视频 API，只需：
1. 在 BytePlus ModelArk 控制台开通 Managed Agents（`knowledge-video` 场景开白）及项目对应的预置模型（`dola-seedream-5-0-pro-260628`、`dreamina-seedance-2-5-260628`、`seed-tts-2.0`、`seed-audio-1.0`）。
2. 在 `.env` 中配置 `BYTEPLUS_ARK_API_KEY` 与 `BYTEPLUS_ARK_BASE_URL=https://ark.ap-southeast.bytepluses.com/api/v3`。
3. 调用 CLI 时附加 `--provider byteplus`（或将 `.env` 中 `KV_PROVIDER` 设为 `byteplus`）。

---

## 3. 本地安装依赖

- **Python 3.9+**（macOS / Linux / Windows 均可）
- **零第三方 Python 依赖**：脚本仅使用 Python 标准库（`urllib`、`json`、`argparse`、`re`、`pathlib` 等），**无需 `pip install`，无需配置虚拟环境**。

验证本地 Python 版本：

```bash
python3 --version
```

---

## 4. 安装与部署步骤

### 第一步：克隆项目并配置 API Key

```bash
git clone https://github.com/liubingm/knowledge-video-integration-with-doubao-work.git
cd knowledge-video-integration-with-doubao-work
cp .env.example .env
```

编辑 `.env`，填入你的真实 API Key：

```dotenv
# 默认服务商：volcengine | byteplus
KV_PROVIDER=volcengine

# 火山方舟（国内）
ARK_API_KEY=你的方舟API_KEY
ARK_BASE_URL=https://ark.cn-beijing.volces.com/api/v3

# BytePlus ModelArk（海外，可选）
BYTEPLUS_ARK_API_KEY=你的BytePlus_API_KEY
BYTEPLUS_ARK_BASE_URL=https://ark.ap-southeast.bytepluses.com/api/v3
```

### 第二步：运行安装自检（推荐）

```bash
# 自检火山方舟（Key 配置、knowledge-video 场景权限、Key 对 3 个必需模型的访问权限，零费用）
python3 generate_video.py check

# 自检 BytePlus ModelArk（Key 配置、场景权限、Key 对 2 个必需模型的访问权限）
python3 generate_video.py check --provider byteplus
```

返回 `"ok": true, "status": "ready"` 即表示环境就绪（即便跳过手动 `check`，首次执行 `start` 时也会自动触发一次自检门禁）。

### 第三步：接入你的 Code Agent（豆包工作 / Codex / Antigravity）

本项目已内置标准 `.agents/skills/knowledge-video/SKILL.md`：

- **Antigravity / 豆包工作 / Codex（支持 `.agents/skills/` 自动发现）**：
  - 直接将本项目目录作为工作区打开，或将 `.agents/skills/knowledge-video/` 复制到你的工作区 / 全局 skills 目录即可自动生效。
- **使用方式（自然语言直接对话）**：
  1. 在对话框中直接输入：
     > 生成一份 60 秒的中文科普视频，讲清楚什么是 TPU
     （或结合已加载的飞书项目进展文档说：「基于这份进展文档生成一条 60 秒项目汇报视频」）
  2. Agent 会自动执行 `start` 并按自适应退避（`120s → 300s → 600s`）接力跟踪进度。
  3. 约 15–25 分钟生成 6 套真实风格预览后，Agent 会停下来把对比图与说明交给你，你直接回复 **A–F**（或补充要求）。
  4. 约 20–60 分钟正式渲染完成后，视频会自动下载到 `outputs/<session_id>_v1.mp4`。
  5. 看完视频后如不满意，直接在对话框提修改意见，Agent 会自动向同一会话发送 `reply` 迭代出 `_v2.mp4`。

### 第四步：也可以直接在终端手动使用 CLI

```bash
# 1. 发起新视频制作（默认走火山方舟；加 --provider byteplus 切换为 BytePlus）
python3 generate_video.py start "做一条约 60 秒的中文科普视频，用生活中的例子讲清楚什么是缓存。"
python3 generate_video.py start "Make a 60-second English explainer about how caching works." --provider byteplus

# 2. 查看进度（默认自适应等待；加 --wait 0 表示立即查一次当前快照）
python3 generate_video.py status --wait 0
python3 generate_video.py status --provider byteplus --wait 0

# 3. 回复风格选择、补充说明或成片修改意见（自动复用最近会话，也可用 --session-id 指定）
python3 generate_video.py reply "选择 B 风格，旁白节奏稍微轻快一点。"

# 4. 查看本地会话历史与已下载成片
python3 generate_video.py list
python3 generate_video.py list --provider byteplus
```

---

## 常见问题排查

- **提示 `ARK_API_KEY` 缺失**：确认项目根目录下已创建 `.env` 且变量名拼写正确。
- **提示 401 / 403 鉴权或权限错误**：先运行 `check` 定位。知识视频服务制作时使用调用方 API Key 的模型权限，Key 需同时具备 `knowledge-video` 场景权限和必需模型的访问权限。
- **生成十几秒内失败、事件中出现 `model_request_failed_error`**：通常是 Key 未授权必需模型，`check` 的 `model_access` 会列出具体缺失的模型。
- **单轮耗时较长**：实测 6 套真实风格预览耗时约 15–26 分钟，正式成片渲染约 20–60 分钟；脚本已默认启用 `120s/10s → 300s/15s → 600s/20s` 自适应退避，不会中断云端任务，也不会刷屏。

---

## 版本记录

### v0.3.1（按官方文档完善 `check` 权限校验 + 结论提示 + 修复签名 URL 重复问题）

**版本更新说明**：
- **按官方文档前置条件完善 `check`（全程零费用）**：
  1. API Key 已配置且非占位符；
  2. `POST /sessions`（`scene="knowledge-video"`）可创建并立即 `DELETE`，并区分 401（Key 无效）与 403（场景无权限）；
  3. **Key 对必需模型的访问权限**：实测确认知识视频制作时使用调用方 API Key 的模型权限（`deepseek-v4-1-flash-261017`、`doubao-seedream-5-0-pro-260628`、`doubao-seedance-2-5-260628`；BytePlus 为 `dola-seedream-5-0-pro-260628`、`dreamina-seedance-2-5-260628`）。改为故意传无效参数做零费用探测：400=有权限、403=Key 未授权、404=账号未开通，移除会造成受限 Key 假通过的 `GET /models` 检查。
- **新增面向用户的 `conclusion` 结论字段**：通过时明确提示安装成功及示例一句话用法；不通过时给出原因并提示联系提供 API Key 的相关同事；失败时清除旧校验记录以触发 `start` 门禁。
- **修复签名 URL 刷新导致的轮询重复问题（自 `v0.1.0` 存在）**：去重判断消息与下载链接时忽略签名查询参数，彻底解决预览图被重复下载几十上百次、旧消息反复刷屏、同会话返修误判旧成片为新版以及 `.kv_state*.json` 膨胀的问题。

---

## 如何升级 Skill

### 场景 1：整仓使用（Git 克隆目录）
```bash
git pull
python3 generate_video.py check
```
本地 `.env`、`.kv_state*.json` 和 `outputs/` 已被 `.gitignore` 忽略，升级不会覆盖你的 API Key 和历史会话。

### 场景 2：独立安装在全局 Skills 目录（如豆包工作 `/Users/<user>/DoubaoWork/skills/knowledge-video/`）
- **从 `v0.3.0` 升级到 `v0.3.1`**（目录结构相同）：
  1. 保留现有目录中的 `.env`、`.kv_state*.json`、`outputs/`；
  2. 用新版覆盖 `SKILL.md` 和 `scripts/generate_video.py`；
  3. 运行 `python3 scripts/generate_video.py check` 复检，并新开对话加载新版 Skill。
- **从 `v0.1.0` / `v0.2.0` 升级到 `v0.3.1`**（脚本迁入了 `scripts/` 子目录）：
  1. 备份旧目录里的 `.env`（以及需要保留的 `.kv_state*.json`、`outputs/`）；
  2. 用新版 `.agents/skills/knowledge-video/` 替换旧的 `knowledge-video/` 目录（移除旧版平铺在顶层的 `generate_video.py`）；
  3. 把 `.env`（及历史数据）放回 `knowledge-video/` 目录，运行 `python3 scripts/generate_video.py check` 确认返回「恭喜您安装成功」，再新开对话即可。

### v0.3.0（标准自包含 Skill 结构 + `check` 环境自检与 `start` 首次门禁）

**版本更新说明**：
- **标准便携 Agent Skill 目录结构**：将核心脚本收敛至 `.agents/skills/knowledge-video/scripts/generate_video.py`，并在 Skill 目录内附带 `.env.example`；仓库根目录保留 `generate_video.py` 兼容入口（自动转发，100% 兼容原有命令行与整仓工作区用法）。现在将 `.agents/skills/knowledge-video/` 整体复制到豆包工作 / Codex / Antigravity 的全局 skills 目录即可开箱即用，不再丢脚本、无需手工改路径。
- **新增 `check` 环境自检子命令**：
  - 自动校验对应 provider 的 API Key 非占位符、网络与鉴权可用；
  - 自动调用 `GET /models` 检查核心配套模型是否已开通：
    - `volcengine`：`deepseek-v4-1-flash-261017`、`doubao-seedream-5-0-pro-260628`、`doubao-seedance-2-5-260628`
    - `byteplus`：`dola-seedream-5-0-pro-260628`、`dreamina-seedance-2-5-260628`
  - 语音/配乐资源（`seed-tts-2.0`、`seed-audio-1.0`）不出现在 `/models` 目录中，统一标注为 `manual_confirm` 提示而不误拦截；
  - 自动调用 `POST /sessions`（`scene="knowledge-video"`）校验场景开白权限，并立即 `DELETE` 清理测试会话。
- **`start` 首次运行自动门禁**：自检通过后在 `.kv_state*.json` 记录当前 API Key 指纹（SHA256 前 8 位，不存明文）；每次换新环境或更换 Key 后首次执行 `start` 时自动先跑 `check`，不通过直接报错拦截（已验过的环境零额外耗时，支持 `--force-check` / `--skip-check`）。

### v0.2.0（支持火山方舟 / BytePlus ModelArk 多 Provider 切换）

**版本更新说明**：
- 新增多服务商路由机制：同一套 `generate_video.py` 与 `SKILL.md` 同时支持国内 **火山方舟（`volcengine`）** 与海外 **BytePlus ModelArk（`byteplus`）** 知识视频 API，100% 向后兼容原有火山方舟配置与历史会话。
- 按服务商自动隔离本地状态与输出目录：
  - `volcengine`（默认）：状态文件 `.kv_state.json`，成片与预览图存于 `outputs/`。
  - `byteplus`：状态文件 `.kv_state.byteplus.json`，成片与预览图存于 `outputs/byteplus/`。
- 所有 CLI 输出 JSON 新增 `"provider"` 字段，便于 Agent 多轮协作时准确接力。
- `.env.example` 与 `.gitignore` 同步支持 `KV_PROVIDER`、`BYTEPLUS_ARK_API_KEY`、`BYTEPLUS_ARK_BASE_URL` 及 `.kv_state*.json` 忽略规则。

**`provider` 用法速查**：

| 服务商 | `--provider` 参数 | 读取的环境变量 | 默认 Base URL | 状态文件 / 输出目录 |
|---|---|---|---|---|
| 火山方舟（默认） | `volcengine` | `ARK_API_KEY` / `ARK_BASE_URL` | `https://ark.cn-beijing.volces.com/api/v3` | `.kv_state.json` / `outputs/` |
| BytePlus ModelArk | `byteplus` | `BYTEPLUS_ARK_API_KEY` / `BYTEPLUS_ARK_BASE_URL` | `https://ark.ap-southeast.bytepluses.com/api/v3` | `.kv_state.byteplus.json` / `outputs/byteplus/` |

切换方式（CLI 参数优先于 `.env` 默认值）：
```bash
# 方式 1：通过命令行 --provider 参数指定（放在子命令前后均可）
python3 generate_video.py start "Make a 60-second English explainer about how caching works." --provider byteplus
python3 generate_video.py --provider byteplus status --wait 0
python3 generate_video.py reply "Choose style B." --provider byteplus
python3 generate_video.py list --provider byteplus

# 方式 2：在 .env 中设置默认服务商（不传 --provider 时生效）
KV_PROVIDER=byteplus
```

在 Code Agent 对话框中使用时，直接说明「用 BytePlus 生成一份 xxx 介绍视频」即可自动路由到 `--provider byteplus`。

### v0.1.0（初始版本）

- 发布零依赖 Python 3.9+ 状态机 CLI（`generate_video.py`）与通用多轮协作 Skill（`.agents/skills/knowledge-video/SKILL.md`），打通火山方舟知识视频 API 端到端闭环。
