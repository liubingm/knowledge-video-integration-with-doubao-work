---
name: knowledge-video
description: >-
  通过火山方舟（Volcengine）或海外版 BytePlus ModelArk 知识视频 API 多轮对话生成和迭代讲解视频。当用户要求"生成一份 xxx 的介绍视频 / 制作科普或讲解视频 /
  调用知识视频 Agent / 用 BytePlus 生成视频"，或在视频制作过程中回复风格选择、补充说明、视频修改意见时激活。
---

# 知识视频多轮对话工作流

本 Skill 让当前 Code Agent（如豆包工作、Codex、Antigravity 等）作为用户与知识视频 Agent（支持火山方舟 `volcengine` 与 BytePlus ModelArk `byteplus`）之间的实时协作代理，通过零依赖 CLI 脚本 `generate_video.py` 完成**发起 → 进度播报 → 交互确认 → 下载成片 → 反馈迭代**全流程。

## 运行约定

- 脚本路径：项目根目录的 `generate_video.py`（依赖同目录 `.env` 中的 `ARK_API_KEY` 或 `BYTEPLUS_ARK_API_KEY`）。
- **服务商选择（`--provider`）**：
  - 默认 `volcengine`（或跟随 `.env` 中的 `KV_PROVIDER`），访问 `https://ark.cn-beijing.volces.com/api/v3`，状态与成片存于 `.kv_state.json`、`outputs/`。
  - 当用户明确要求使用 BytePlus / 海外版时，在所有命令（`start` / `status` / `reply` / `list`）上传递 `--provider byteplus`，访问 `https://ark.ap-southeast.bytepluses.com/api/v3`，状态与成片自动隔离到 `.kv_state.byteplus.json`、`outputs/byteplus/`。
- 脚本需访问公网接口；若当前运行环境默认禁网，请允许该命令访问网络。
- **所有命令的 stdout 均为严格 JSON**，核心字段为 `provider` 与 `status`：
  - `running`：服务端仍在执行（本轮等待窗口内未结束）
  - `waiting_user`：服务端已进入 `idle`，需要用户确认风格/方案或补充信息
  - `completed`：已产出新版 MP4 并自动下载到本地 `video_paths`
  - `failed`：执行失败，查看 `error` 字段

## 标准执行流程（1–6 步）

### 1. 发起新视频
收到用户的一句话需求（如「生成一份 TPU 是什么的介绍」）或飞书文档上下文后，运行（默认启用自适应等待窗口，无需手传 `--wait`）：
```bash
python3 generate_video.py start "<用户的完整需求>"
```
记住返回的 `session_id`（脚本也会自动保存在 `.kv_state.json` 的 `latest_session_id` 中）。

### 2. 按 `status` 状态机处理返回结果

- **`status == "running"`**：
  - 将 `new_messages` 中的阶段进展简明同步给用户（脚本只在 `waiting_user`/`completed`/`failed` 时提前退出，运行中会自动按 2 分钟 → 5 分钟 → 10 分钟阶梯拉长等待窗口并汇总进度，避免频繁刷屏）。
  - **无需等用户输入**，立即继续调用：
    ```bash
    python3 generate_video.py status --session-id <session_id>
    ```
  - 重复接力，直到状态变为 `waiting_user`、`completed` 或 `failed`。

- **`status == "waiting_user"`**：
  - 将 `new_messages` 中知识视频 Agent 的反馈完整、清晰地呈现给用户。
  - 若 `preview_images` 非空，附上本地预览图路径方便用户查看风格候选。
  - **结束当前轮次，等待用户在对话框回复**（不要擅自替用户做风格或内容决策）。

- **`status == "completed"`**：
  - 成片已自动下载到 `video_paths`（如 `outputs/<session_id>_v1.mp4`）。
  - 向用户展示本地视频路径以及知识视频 Agent 最终回复，并提示用户看完视频后可直接提出修改意见继续迭代。

- **`status == "failed"`**：
  - 如实报告 `error` 信息及 `request_id`，不要无限重试。

### 3. 接收用户反馈并继续执行（风格选择 / 补充信息 / 成片修改）
当用户回复了选择、补充说明，或看完视频后提出修改意见时，向**同一个 `session_id`** 发送回复：
```bash
python3 generate_video.py reply "<用户反馈内容>" --session-id <session_id>
```
随后继续按第 2 步的 `status` 状态机流转（支持多轮补充与成片多版本迭代，新版视频会自动保存为 `_v2.mp4`、`_v3.mp4`）。

### 4. 查询历史会话
需要找回之前的会话时运行：
```bash
python3 generate_video.py list
```

## 注意事项
- 同一 `session_id` 内**严格串行**调用 `reply`，等上一轮进入 `waiting_user` 或 `completed` 后再提交下一条。
- 默认 `--wait auto` 会在运行中自动按 120s → 300s → 600s（轮询间隔 10s / 15s / 20s）阶梯退避，直到出现 `waiting_user` / `completed` / `failed` 才立刻提前退出；如需立即查询一次当前快照可传 `--wait 0`。
