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
├── .github/
│   └── workflows/
│       └── release-skill.yml                            # 推送 v* 标签时自动构建并发布纯 Skill 包到 GitHub Releases
├── tests/                                               # 单元测试（仅放仓库根目录，不随 Skill 包分发）
├── .agents/
│   └── skills/
│       └── knowledge-video/                             # 标准自包含 Agent Skill 目录（Release 纯 Skill 包内容）
│           ├── SKILL.md                                 # 豆包工作 / Codex / Antigravity 通用多轮协作与升级协议
│           ├── .env.example                             # 环境变量模板（复制为 .env 后填入真实 API Key）
│           └── scripts/
│               ├── generate_video.py                    # 唯一 CLI 入口（check / upload / start / reply / status / list / version / upgrade）
│               └── kv/                                  # 按业务领域拆分的纯标准库模块包
│                   ├── __init__.py                      # 版本号 VERSION 与仓库元数据
│                   ├── config.py                        # Provider 配置、必需模型清单、APP_DIR 定位、.env 加载
│                   ├── client.py                        # HTTP 客户端、流式 multipart 上传、Session/Event/模型权限探测
│                   ├── files.py                         # Files API 上传、active 轮询、本地缓存复用与内容块构建
│                   ├── state.py                         # .kv_state*.json 读写与会话状态记录
│                   ├── preflight.py                     # check 自检、start 自动门禁与用户结论生成
│                   ├── poller.py                        # 自适应轮询、签名 URL 去重、成片与预览图下载
│                   └── updater.py                       # upgrade 自升级引擎（整目录同步 scripts/ + 失败回滚）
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

### 方式一：终端用户推荐 —— 在豆包工作等 Agent 对话中 2 步自动安装（零解压、零找目录）

纯 Skill 压缩包（`knowledge-video-skill-v0.5.3.zip`）解压后顶层即为标准自包含目录 `knowledge-video/`，**无需用户手动解压缩，也无需自己查找全局 skills 目录**：

1. **提供安装包（二选一）**：
   - **直接上传 zip（推荐，内网/受限网络同样适用）**：前往 [GitHub Releases 最新版本](https://github.com/liubingm/knowledge-video-integration-with-doubao-work/releases/latest) 下载 `knowledge-video-skill-v0.5.3.zip`（或使用团队分发的压缩包），直接拖入/上传到豆包工作（或 Codex / Antigravity）对话框；
   - **直接粘贴 GitHub 直链（需本机可访问 GitHub）**：直接在对话框粘贴直链：
     `https://github.com/liubingm/knowledge-video-integration-with-doubao-work/releases/download/v0.5.3/knowledge-video-skill-v0.5.3.zip`
2. **发送一句安装提示词**（Agent 会自动完成下载/解压并安装到全局 skills 目录）：
   > 请帮我安装「知识视频 skill（`knowledge-video`）」到豆包工作全局 skills 目录（如已存在旧版请保留原有 `.env`、`.kv_state*.json` 和 `outputs/`）。
3. **配置 API Key 并自检**：
   - 在同一对话框发送：把刚安装的 `knowledge-video` 目录内 `.env.example` 复制为 `.env` 并写入你的 `ARK_API_KEY`（海外版填 `KV_PROVIDER=byteplus` 和 `BYTEPLUS_ARK_API_KEY`）；
   - **新开一个对话**加载新 Skill，输入 **「检查知识视频环境」**（零费用校验场景权限与必需模型权限），看到「恭喜您安装成功」即可直接对话制作视频。

### 方式二：开发者 / 整仓 Git 克隆部署（可选）

#### 第一步：克隆项目并配置 API Key

```bash
git clone https://github.com/liubingm/knowledge-video-integration-with-doubao-work.git
cd knowledge-video-integration-with-doubao-work
cp .agents/skills/knowledge-video/.env.example .env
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

#### 第二步：运行安装自检（推荐）

```bash
# 自检火山方舟（Key 配置、knowledge-video 场景权限、Key 对 3 个必需模型的访问权限，零费用）
python3 .agents/skills/knowledge-video/scripts/generate_video.py check

# 自检 BytePlus ModelArk（Key 配置、场景权限、Key 对 2 个必需模型的访问权限）
python3 .agents/skills/knowledge-video/scripts/generate_video.py check --provider byteplus
```

返回 `"ok": true, "status": "ready"` 即表示环境就绪（即便跳过手动 `check`，首次执行 `start` 时也会自动触发一次自检门禁）。

#### 第三步：接入你的 Code Agent（豆包工作 / Codex / Antigravity）

本项目已内置标准 `.agents/skills/knowledge-video/SKILL.md`：

- **Antigravity / 豆包工作 / Codex（支持 `.agents/skills/` 自动发现）**：
  - 直接将本项目目录作为工作区打开即可自动生效（如希望全局使用，请优先采用上方「方式一」在对话中一键安装纯 Skill 包）。
- **使用方式（自然语言直接对话）**：
  1. 在对话框中直接输入：
     > 生成一份 60 秒的中文科普视频，讲清楚什么是 TPU
     （或结合已加载的飞书项目进展文档说：「基于这份进展文档生成一条 60 秒项目汇报视频」）
  2. Agent 会自动执行 `start` 并按自适应退避（`120s → 300s → 600s`）接力跟踪进度。
  3. 约 15–25 分钟生成 6 套真实风格预览后，Agent 会停下来把对比图与说明交给你，你直接回复 **A–F**（或补充要求）。
  4. 约 20–60 分钟正式渲染完成后，视频会自动下载到 `outputs/<session_id>_v1.mp4`。
  5. 看完视频后如不满意，直接在对话框提修改意见，Agent 会自动向同一会话发送 `reply` 迭代出 `_v2.mp4`。

#### 第四步：也可以直接在终端手动使用 CLI

```bash
# 以下示例在仓库根目录执行（若在独立 Skill 目录执行，路径简写为 scripts/generate_video.py）
CLI=.agents/skills/knowledge-video/scripts/generate_video.py

# 1. 发起新视频制作（默认走火山方舟；加 --provider byteplus 切换为 BytePlus）
python3 "$CLI" start "做一条约 60 秒的中文科普视频，用生活中的例子讲清楚什么是缓存。"
python3 "$CLI" start "Make a 60-second English explainer about how caching works." --provider byteplus

# 1b. 附带本地 PDF / 图片 / 视频材料发起制作（自动经 Files API 上传取得 download_url）
python3 "$CLI" start "根据所附 PDF 制作 60 秒讲解视频，参考图用于第 1 镜配色" \
  --file /abs/path/facts.pdf --file /abs/path/ref.png --doc-title "事实材料"

# 1c. 单独上传文件或导入外部 HTTPS 链接到 Files API（查看 file_id 与 download_url）
python3 "$CLI" upload /abs/path/facts.pdf
python3 "$CLI" upload --url https://example.com/facts.pdf

# 2. 查看进度（默认自适应等待；加 --wait 0 表示立即查一次当前快照）
python3 "$CLI" status --wait 0
python3 "$CLI" status --provider byteplus --wait 0

# 3. 回复风格选择、补充说明或成片修改意见（自动复用最近会话，也可用 --session-id 指定）
python3 "$CLI" reply "选择 B 风格，旁白节奏稍微轻快一点。"

# 4. 查看本地会话历史与已下载成片
python3 "$CLI" list
python3 "$CLI" list --provider byteplus
```

---

## 常见问题排查

- **提示 `ARK_API_KEY` 缺失**：确认项目根目录下已创建 `.env` 且变量名拼写正确。
- **提示 401 / 403 鉴权或权限错误**：先运行 `check` 定位。知识视频服务制作时使用调用方 API Key 的模型权限，Key 需同时具备 `knowledge-video` 场景权限和必需模型的访问权限。
- **生成十几秒内失败、事件中出现 `model_request_failed_error`**：通常是 Key 未授权必需模型，`check` 的 `model_access` 会列出具体缺失的模型。
- **单轮耗时较长**：实测 6 套真实风格预览耗时约 15–26 分钟，正式成片渲染约 20–60 分钟；脚本已默认启用 `120s/10s → 300s/15s → 600s/20s` 自适应退避，不会中断云端任务，也不会刷屏。

---

## 版本记录

### v0.5.3（稳定性与安全加固）

**版本更新说明**：
- **安全与升级链路加固（`updater.py`）**：修复 Zip Slip 路径校验同前缀绕过漏洞（改用 `Path.relative_to`）；在线 `upgrade` 优先通过 `github.com/<repo>/releases/latest` 302 重定向解析最新 tag 并下载纯 Skill 包，避免共享出口 IP 触发匿名 `api.github.com` 403 限流；临时目录命名加随机后缀并在回滚时同步清理 staging 目录。
- **状态与媒体落盘原子化（`state.py` / `poller.py`）**：`.kv_state*.json` 与成片/预览图下载均改为先写临时文件再 `os.replace()` 原子落盘，下载增加瞬时网络重试；修复普通 `session.status_idle` 未入 `seen_events` 导致轮询多余翻页的问题；归一化下载映射 key 并按真实视频扩展名落盘。
- **边界与工程优化（`client.py` / `files.py` / `generate_video.py` / CI / `SKILL.md`）**：
  - `client.py` 支持带 Basic Auth 鉴权的 HTTP 代理并显式拦截 SOCKS 代理，`probe_model_access` 增加 429/503 重试；
  - `files.py` 按 `key_fingerprint` + `base_url` 隔离上传缓存并自动清理过期缓存，支持多 PDF 重复传 `--doc-title`（数量不匹配时明确报错）；
  - `start` 在 `create_session` 后立即持久化 `session_id`，异常时在 JSON 中回传已建会话 ID；
  - GitHub Actions 发包前自动执行全量单元测试并修复 `workflow_dispatch` 检出指定 `tag` 的问题；补全 `SKILL.md` 命令列表与步骤编号。

### v0.5.2（明确禁用 `read_file` 等本地文件读取工具预览 PDF/媒体附件）

**版本更新说明**：
- 在 `SKILL.md` 的「运行约定」与「发起新视频」中进一步强化附件透传规则：使用本 Skill 处理本地 PDF / 图片 / 视频附件时，明确**禁用 `read_file` / `view_file` 等通用文件读取工具**（即便只指定起止行号，部分宿主仍会将整份 PDF 二进制加载进上下文，导致 token 预算溢出报错），以及 `pdftotext`、Python、OCR 和图片/视频读取工具，统一直接透传 `--file` 交由服务端多模态原生解析；保留先共创大纲、`.docx`/`.pptx` 转 PDF、`.txt`/`.md` 读正文三类例外。

### v0.5.1（明确 `SKILL.md` 防重复解析边界）

**版本更新说明**：
- 在 `SKILL.md` 新增**禁止本地重复解析附件**约定：用户提供本地 PDF / 图片 / 视频直接做视频时，Code Agent 直接透传用户要求 + `--file` 交由知识视频服务端做多模态图文解析，不再本地运行 `pdftotext` 重复抽取全文；仅在用户明确要求先共创大纲、或处理 `.docx`/`.pptx` 转 PDF 与 `.txt`/`.md` 读正文时才本地读取文件。

### v0.5.0（支持上传本地 PDF / 图片 / 视频材料至 Files API）

**版本更新说明**：
- **新增 `scripts/kv/files.py` 模块（零第三方依赖）**：
  - 使用 Python 标准库 `http.client` 分块流式发送 `multipart/form-data`（支持 256 KiB 分块流式上传大文件不爆内存，支持代理与 HTTP 413 非 JSON 错误精准识别）；
  - 统一走 Files API（`POST /files` `purpose=agent` → 轮询 `GET /files/{file_id}` 至 `status=active` 取得 `download_url` → 填入 `source.type="url"`），同时支持国内火山方舟（含最小权限 Key）与海外 BytePlus ModelArk；
  - 支持官方文档全部材料格式：PDF（`document`，可选 `--doc-title` / `--doc-context`）、13 种图片格式（`image`）、MP4/AVI/MOV 视频（`video`，可选 `--video-fps 0.2–5`），前置拦截 `.docx`/`.pptx` 并提示导出 PDF，严格校验 1–20 内容块与 32,000 字符上限；
  - 支持基于 SHA256 的本地已上传文件缓存复用（跨轮复用前自动调用 `GET /files/{id}` 校验仍为 `active` 并取有效 `download_url`，支持 `--no-file-cache` 强制重传）。
- **CLI 与 Skill 扩展**：
  - `start` 与 `reply` 新增 `--file`、`--url`、`--import-urls`、`--doc-title`、`--doc-context`、`--video-fps`、`--file-expire-days`、`--file-timeout`、`--no-file-cache`；
  - 新增 `upload` 子命令，支持本地上传、`--url` 外部链接导入与 `--file-id` 状态查询；
  - 已验证 `v0.4.1` 独立安装目录可直接通过 `upgrade` 自动同步新增的 `scripts/kv/files.py` 模块且零数据丢失。

### v0.4.1（精简仓库根目录，仅保留标准工程文件）

**版本更新说明**：
- 移除仓库根目录的历史兼容转发脚本 `generate_video.py` 与重复的 `.env.example`，根目录仅保留标准的 GitHub 工程文件（`README.md`、`.gitignore`、`.github/workflows/release-skill.yml`、`tests/`）与 `.agents/skills/knowledge-video/`。
- 优化 `kv/config.py` 的运行目录识别：在整仓模式下无需根目录转发脚本，通过 `.env` 或 `.git` 自动复用仓库根目录的配置与输出目录。

### v0.4.0（模块化拆分 `scripts/kv/` + `upgrade` 自升级 + GitHub Release 纯 Skill 包）

**版本更新说明**：
- **按业务领域拆分 `scripts/kv/` 模块包**：将原近千行单文件 `generate_video.py` 拆分为 `config.py`、`client.py`、`state.py`、`preflight.py`、`poller.py`、`updater.py` 六个职责清晰的纯标准库模块，对外保持唯一的 `scripts/generate_video.py` CLI 入口与 100% 命令兼容，为后续扩展文件上传（`files.py`）、飞书文档（`feishu.py`）预留扩展位。
- **新增 `upgrade` 自升级与 `version` 子命令**：
  - 在线一键升级：`python3 scripts/generate_video.py upgrade`（优先从 GitHub Releases 拉取纯 Skill 包，失败自动回退）；
  - 离线包升级：`python3 scripts/generate_video.py upgrade --from-zip <zip路径>`（同时兼容纯 Skill zip 与 GitHub 整仓 zip）；
  - 整目录原子替换 `scripts/`（确保未来新增、重命名或删除任意 `.py` 模块都能完整同步且不留残留），严格保护 `.env`、`.kv_state*.json`、`outputs/` 不被触碰；升级前做 `py_compile` 语法校验，升级后拉起新进程自检，异常自动回滚。
- **GitHub Release 自动构建纯 Skill 压缩包**：新增 `.github/workflows/release-skill.yml`，每次推送 `v*` 标签自动打包 `knowledge-video-skill-vX.Y.Z.zip`（解压即顶层 `knowledge-video/`，无需从整仓深层目录提取）并附带 `SHA256SUMS.txt` 发布到 GitHub Releases。

### v0.3.1（按官方文档完善 `check` 权限校验 + 结论提示 + 修复签名 URL 重复问题）

**版本更新说明**：
- **按官方文档前置条件完善 `check`（全程零费用）**：
  1. API Key 已配置且非占位符；
  2. `POST /sessions`（`scene="knowledge-video"`）可创建并立即 `DELETE`，并区分 401（Key 无效）与 403（场景无权限）；
  3. **Key 对必需模型的访问权限**：实测确认知识视频制作时使用调用方 API Key 的模型权限（`deepseek-v4-1-flash-261017`、`doubao-seedream-5-0-pro-260628`、`doubao-seedance-2-5-260628`；BytePlus 为 `dola-seedream-5-0-pro-260628`、`dreamina-seedance-2-5-260628`）。改为故意传无效参数做零费用探测：400=有权限、403=Key 未授权、404=账号未开通，移除会造成受限 Key 假通过的 `GET /models` 检查。
- **新增面向用户的 `conclusion` 结论字段**：通过时明确提示安装成功及示例一句话用法；不通过时给出原因并提示联系提供 API Key 的相关同事；失败时清除旧校验记录以触发 `start` 门禁。
- **修复签名 URL 刷新导致的轮询重复问题（自 `v0.1.0` 存在）**：去重判断消息与下载链接时忽略签名查询参数，彻底解决预览图被重复下载几十上百次、旧消息反复刷屏、同会话返修误判旧成片为新版以及 `.kv_state*.json` 膨胀的问题。

---

## 如何安装纯 Skill 包与升级

### 终端用户一键自动安装纯 Skill 包（推荐，无需手工解压、无需查找全局 skills 目录）
`knowledge-video-skill-v0.5.3.zip` 解压后顶层即为标准自包含 `knowledge-video/` 目录。在豆包工作等 Agent 对话中只需 **2 步**：
1. **上传 zip 文件**（从 [GitHub Releases 最新版本](https://github.com/liubingm/knowledge-video-integration-with-doubao-work/releases/latest) 下载或由团队分发），**或直接粘贴 GitHub 直链**：
   `https://github.com/liubingm/knowledge-video-integration-with-doubao-work/releases/download/v0.5.3/knowledge-video-skill-v0.5.3.zip`（需本机可访问 GitHub）；
2. **发送提示词**：`请帮我安装「知识视频 skill（knowledge-video）」到豆包工作全局 skills 目录（如已存在旧版请保留原有 .env、.kv_state*.json 和 outputs/）。`

安装完成后，在对话框让 Agent 将 `.env.example` 复制为 `.env` 并写入 API Key，**新开对话**输入「检查知识视频环境」，看到「恭喜您安装成功」即可使用。（如需手动解压，仅作备用：解压后把顶层 `knowledge-video/` 放入全局 skills 目录，配置 `.env` 后运行 `python3 scripts/generate_video.py check`。）

### 场景 1：独立安装在全局 Skills 目录的升级（推荐）
直接在对话框说 **「升级知识视频 skill」**，或把下载好的新版 zip 上传给 Agent，Agent 会自动调用：
```bash
# 方式 A：在线自动拉取最新 Release 纯 Skill 包（经 GitHub 302 重定向免限流）
python3 scripts/generate_video.py upgrade

# 方式 B：使用本地下载的 zip 离线升级（同时兼容纯 Skill 包与整仓 zip）
python3 scripts/generate_video.py upgrade --from-zip /path/to/knowledge-video-skill-v0.5.3.zip
```
`upgrade` 会自动整目录同步 `scripts/`（含所有 `.py` 模块）、`SKILL.md` 和 `.env.example`，清理旧版平铺的 `generate_video.py`，并**严格保留**你的 `.env`、`.kv_state*.json` 和 `outputs/`；升级后新开对话即可生效。

*(注：若你当前是从 `v0.1.0` / `v0.2.0` / `v0.3.x` 首次升级到 `v0.4.0+`，旧版脚本尚未内置 `upgrade` 命令，可上传新版 `knowledge-video-skill-v0.5.3.zip` 并让 Agent 保留原 `.env`、`.kv_state*.json`、`outputs/` 替换 `SKILL.md`、`.env.example` 与 `scripts/`；升级后后续所有版本均可一键 `upgrade`。)*

### 场景 2：整仓使用（Git 克隆目录）
```bash
git pull
python3 .agents/skills/knowledge-video/scripts/generate_video.py check
```
本地 `.env`、`.kv_state*.json` 和 `outputs/` 已被 `.gitignore` 忽略，升级不会覆盖你的 API Key 和历史会话。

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
