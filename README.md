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
├── generate_video.py                         # 零依赖 Python 3.9+ 状态机 CLI（start / reply / status / list）
├── .agents/
│   └── skills/
│       └── knowledge-video/
│           └── SKILL.md                      # 豆包工作 / Codex / Antigravity 通用多轮协作 Skill
├── .env.example                              # 环境变量模板（复制为 .env 后填入真实 API Key）
├── .gitignore                                # 忽略 .env、.kv_state.json、outputs/ 等本地敏感与生成文件
└── README.md                                 # 项目说明与安装使用指南
```

运行时自动生成（已被 `.gitignore` 忽略，不会提交到仓库）：
- `.env`：存放你本人的 `ARK_API_KEY` 与 `ARK_BASE_URL`
- `.kv_state.json`：本地会话状态缓存（记录 `latest_session_id`、已展示事件去重、自适应退避档位、已下载视频与预览图映射）
- `outputs/`：自动下载的风格预览图（`outputs/<session_id>/previews/`）与多版本成片（`outputs/<session_id>_v1.mp4`、`_v2.mp4`…）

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

编辑 `.env`，填入你的真实方舟 API Key：

```dotenv
ARK_API_KEY=你的方舟API_KEY
ARK_BASE_URL=https://ark.cn-beijing.volces.com/api/v3
```

### 第二步：验证本地环境（可选）

```bash
python3 generate_video.py list
```

正常会输出：

```json
{
  "ok": true,
  "latest_session_id": null,
  "sessions": []
}
```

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
# 1. 发起新视频制作
python3 generate_video.py start "做一条约 60 秒的中文科普视频，用生活中的例子讲清楚什么是缓存。"

# 2. 查看进度（默认自适应等待；加 --wait 0 表示立即查一次当前快照）
python3 generate_video.py status --wait 0

# 3. 回复风格选择、补充说明或成片修改意见（自动复用最近会话，也可用 --session-id 指定）
python3 generate_video.py reply "选择 B 风格，旁白节奏稍微轻快一点。"

# 4. 查看本地会话历史与已下载成片
python3 generate_video.py list
```

---

## 常见问题排查

- **提示 `ARK_API_KEY` 缺失**：确认项目根目录下已创建 `.env` 且变量名拼写正确。
- **提示 401 / 403 鉴权或权限错误**：核对 API Key 是否有效、账号是否已完成 `knowledge-video` 开白以及 5 个配套模型是否全部开通。
- **单轮耗时较长**：实测 6 套真实风格预览耗时约 15–26 分钟，正式成片渲染约 20–60 分钟；脚本已默认启用 `120s/10s → 300s/15s → 600s/20s` 自适应退避，不会中断云端任务，也不会刷屏。
