---
name: knowledge-video
description: >-
  通过火山方舟（Volcengine）或海外版 BytePlus ModelArk 知识视频 API 多轮对话生成和迭代讲解视频。当用户要求"生成一份 xxx 的介绍视频 / 制作科普或讲解视频 /
  调用知识视频 Agent / 用 BytePlus 生成视频 / 检查知识视频环境 / 升级知识视频 skill"，或在视频制作过程中回复风格选择、补充说明、视频修改意见时激活。
---

# 知识视频多轮对话工作流

本 Skill 让当前 Code Agent（如豆包工作、Codex、Antigravity 等）作为用户与知识视频 Agent（支持火山方舟 `volcengine` 与 BytePlus ModelArk `byteplus`）之间的实时协作代理，通过内置的零依赖 CLI 脚本 `scripts/generate_video.py` 完成**环境自检 → 发起 → 进度播报 → 交互确认 → 下载成片 → 反馈迭代**全流程。

## 运行约定

- **脚本路径（自包含）**：本 Skill 目录下的 `scripts/generate_video.py`。
  - 在独立/全局安装模式（如 `/Users/<user>/DoubaoWork/skills/knowledge-video/`）下，脚本自动以本 Skill 目录为基准读取 `.env`、`.kv_state*.json` 和 `outputs/`；
  - 在完整仓库模式下（`.agents/skills/knowledge-video/`），脚本自动复用仓库根目录的 `.env`、`.kv_state*.json` 和 `outputs/`。
- **服务商选择（`--provider`）**：
  - 默认 `volcengine`（或跟随 `.env` 中的 `KV_PROVIDER`），访问 `https://ark.cn-beijing.volces.com/api/v3`，状态与成片存于 `.kv_state.json`、`outputs/`。
  - 当用户明确要求使用 BytePlus / 海外版时，在所有命令（`check` / `upload` / `start` / `status` / `reply` / `list`）上传递 `--provider byteplus`，访问 `https://ark.ap-southeast.bytepluses.com/api/v3`，状态与成片自动隔离到 `.kv_state.byteplus.json`、`outputs/byteplus/`。
- 脚本需访问公网接口；若当前运行环境默认禁网，请允许该命令访问网络。
- **附件直接透传（禁用本地读取/解析工具）**：使用本 Skill 处理本地 PDF、图片、视频附件时，**禁用 `read_file` / `view_file` 等通用文件读取工具，以及 `pdftotext`、Python、OCR 和图片/视频读取工具**去预览或抽取内容（详见第 1 步约定），直接通过 `--file` 交由服务端原生解析。
- **所有命令的 stdout 均为严格 JSON**，核心字段为 `provider` 与 `status`：
  - `ready`：`check` 自检通过，环境就绪
  - `running`：服务端仍在执行（本轮等待窗口内未结束）
  - `waiting_user`：服务端已进入 `idle`，需要用户确认风格/方案或补充信息
  - `completed`：已产出新版 MP4 并自动下载到本地 `video_paths`
  - `failed`：执行失败，查看 `error` 与 `checks` 字段

## 标准执行流程（0–5 步）

### 0. 安装完成 / 新环境 / 更换 API Key 后的必做自检（门禁）
首次安装本 Skill、更换运行环境或更新 API Key 后，**必须先运行自检**：
```bash
python3 scripts/generate_video.py check
# 若使用 BytePlus：
python3 scripts/generate_video.py check --provider byteplus
```
- `check` 按官方文档「前置条件」逐项校验，全程零费用：
  1. **API Key**：已配置且非占位符；
  2. **知识视频场景权限**：`POST /sessions`（`scene="knowledge-video"`）可创建，并自动删除测试会话不留残留；
  3. **Key 的模型访问权限**：知识视频服务制作时使用调用方 Key 的模型权限，因此逐一探测文档列出的必需模型（Volcengine：DeepSeek / Seedream / Seedance；BytePlus：Seedream / Seedance），故意传无效参数不触发真实生成。`403` 表示 Key 未授权该模型，`404` 表示账号未开通。
  - 语音/配乐资源（`seed-tts-2.0`、`seed-audio-1.0`）无法用方舟 Key 探测，标记为 `manual_confirm`。
- **向用户展示检查结论**：`check` 输出中的 `conclusion` 字段是面向用户的结论，请原样展示给用户：
  - 通过时：「恭喜您安装成功！您可以通过一句话描述生成视频，比如“使用知识视频skill，生成一份介绍向量数据库的60s视频”。」
  - 不通过时：展示未通过原因，并提示用户联系提供 API Key 的相关同事；不要继续执行 `start`。
- **自动兜底**：即使未手动跑 `check`，每次新环境或更换 Key 后首次执行 `start` 时，脚本也会自动触发一次 `check` 门禁，不通过则立刻报错退出，避免盲等 15 分钟。
- 若 `check` 失败，直接向用户展示 `checks` 中缺失的模型 ID 或权限错误并引导去控制台开通，不要继续 `start`。

### 1. 发起新视频（支持附带本地 PDF / 图片 / 视频材料）
收到用户的一句话需求（如「生成一份 TPU 是什么的介绍」）、本地 PDF/图片/视频文件或飞书文档上下文后，运行（默认启用自适应等待窗口，无需手传 `--wait`）：
```bash
# 纯文本需求
python3 scripts/generate_video.py start "<用户的完整需求>"

# 附带本地 PDF、图片或参考视频（可多次传 --file，脚本自动经 Files API 上传取得 download_url）
python3 scripts/generate_video.py start "<需求说明：写清各附件用途与事实要求>" \
  --file "/abs/path/facts.pdf" \
  --file "/abs/path/ref_scene1.png" \
  --doc-title "事实材料" --doc-context "作为讲解内容依据"

# 附带已有公网 HTTPS 文件直链（加 --import-urls 可先经 Files API 转存）
python3 scripts/generate_video.py start "<需求说明>" --url "https://example.com/facts.pdf"
```
**材料格式与禁用本地读取约定**：
- **禁用本地读取/重复解析附件**：当用户提供本地 PDF、图片或视频并直接要求制作视频时，**直接透传用户的需求说明 + `--file <路径>`** 给 `start` / `reply`；**禁用 `read_file` / `view_file` 等通用文件读取工具（即便只指定起止行号，部分宿主仍会将整份 PDF 二进制载入上下文，导致 token 预算溢出报错），也禁用 `pdftotext`、Python、OCR 及图片/视频读取工具**抽取全文或改写长摘要——知识视频 Agent 服务端已具备完整的多模态图文解析、原页渲染与逐页事实核验能力。
- **仅以下例外情况才在本地处理文件**：① 用户明确要求先审阅/筛选章节、共创大纲确认后再做视频（处理大体积 PDF 时应避免直接用 `read_file` 加载整份二进制）；② 用户提供 `.docx` / `.pptx` 需要先协助导出为 PDF；③ 用户提供 `.txt` / `.md` 纯文本需要读取正文写入需求文本。
- 支持 **PDF**（`document`）、**图片**（JPG/JPEG/PNG/GIF/WEBP/BMP/TIFF/ICO/ICNS/SGI/JP2/HEIC/HEIF）、**视频**（MP4/AVI/MOV，可用 `--video-fps 0.2~5` 指定抽帧率），单条消息最多 19 个附件（总计 ≤ 20 内容块）。
- 传入参考图/参考视频时，把用户提到的用途（如「作为开场画面风格参考」「以附件 PDF 为唯一事实来源」）如实写入需求文本即可。
- 如需单独预上传或查文件状态，可用 `python3 scripts/generate_video.py upload <本地路径 | --url ... | --file-id ...>`。
记住返回的 `session_id`（脚本也会自动保存在 `.kv_state*.json` 的 `latest_session_id` 中）。

### 2. 按 `status` 状态机处理返回结果

- **`status == "running"`**：
  - 将 `new_messages` 中的阶段进展简明同步给用户（脚本只在 `waiting_user`/`completed`/`failed` 时提前退出，运行中会自动按 2 分钟 → 5 分钟 → 10 分钟阶梯拉长等待窗口并汇总进度，避免频繁刷屏）。
  - **无需等用户输入**，立即继续调用：
    ```bash
    python3 scripts/generate_video.py status --session-id <session_id>
    ```
  - 重复接力，直到状态变为 `waiting_user`、`completed` 或 `failed`。

- **`status == "waiting_user"`**：
  - 将 `new_messages` 中知识视频 Agent 的反馈完整、清晰地呈现给用户。
  - 若 `preview_images` 非空，附上本地预览图路径方便用户查看风格候选。
  - **结束当前轮次，等待用户在对话框回复**（不要擅自替用户做风格或内容决策）。

- **`status == "completed"`**：
  - 成片已自动下载到 `video_paths`（如 `outputs/<session_id>_v1.mp4` 或 `outputs/byteplus/<session_id>_v1.mp4`）。
  - 向用户展示本地视频路径以及知识视频 Agent 最终回复，并提示用户看完视频后可直接提出修改意见继续迭代。

- **`status == "failed"`**：
  - 如实报告 `error` 信息及 `request_id`，不要无限重试。

### 3. 接收用户反馈并继续执行（风格选择 / 补充信息或附件 / 成片修改）
当用户回复了选择、补充说明/参考文件，或看完视频后提出修改意见时，向**同一个 `session_id`** 发送回复（同样支持 `--file` / `--url`）：
```bash
python3 scripts/generate_video.py reply "<用户反馈内容>" --session-id <session_id>
# 返修时也可补充新的参考图或 PDF：
python3 scripts/generate_video.py reply "按这张新参考图调整第 2 镜配色" --file "/abs/path/new_ref.png" --session-id <session_id>
```
随后继续按第 2 步的 `status` 状态机流转（支持多轮补充与成片多版本迭代，新版视频会自动保存为 `_v2.mp4`、`_v3.mp4`）。

### 4. 查询历史会话
需要找回之前的会话时运行：
```bash
python3 scripts/generate_video.py list
```

### 5. 升级 Skill（独立/全局安装用户）
当用户要求「升级知识视频 skill」或提供了新版压缩包（纯 Skill 包或 GitHub 整仓 zip）时，执行：
```bash
# 在线自动拉取 GitHub Release 最新纯 Skill 包并安全升级
python3 scripts/generate_video.py upgrade

# 或使用用户提供的本地 zip 离线升级
python3 scripts/generate_video.py upgrade --from-zip "<zip文件路径>"
```
- `upgrade` 会整目录同步 `scripts/`（自动兼容未来新增/重命名的多 `.py` 模块）、`SKILL.md` 和 `.env.example`，**绝不触碰** `.env`、`.kv_state*.json` 和 `outputs/`，并在升级失败时自动回滚。
- 升级完成后将返回的 `conclusion` 展示给用户，并提醒用户**新开一个对话**加载新版 Skill（可顺手跑一次 `check` 复检）。

## 注意事项
- 同一 `session_id` 内**严格串行**调用 `reply`，等上一轮进入 `waiting_user` 或 `completed` 后再提交下一条。
- 默认 `--wait auto` 会在运行中自动按 120s → 300s → 600s（轮询间隔 10s / 15s / 20s）阶梯退避，直到出现 `waiting_user` / `completed` / `failed` 才立刻提前退出；如需立即查询一次当前快照可传 `--wait 0`。
