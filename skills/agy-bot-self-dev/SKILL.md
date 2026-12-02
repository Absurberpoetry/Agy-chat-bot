---
name: agy-bot-self-dev
description: >-
  当管理员在 WebUI 工作台或私聊中明确要求 Agy Chat Bot 自主编写/修改外部插件、调整机器人配置（如 TTS 音色、触发器、记忆、插件作用域）、查询项目架构或调用 WebUI REST API 时激活此 Skill。日常群聊与普通闲聊不要触发。
---

# Agy Chat Bot 自主开发与功能调用指南

你正在协助管理员对 **Agy Chat Bot** 进行功能开发、插件编写或参数配置。在动手写代码或改配置之前，**必须先按本 Skill 的步骤读取完整文档，严禁凭猜测编造接口或字段名**。

## 第一步：必读项目接口与插件文档

请优先使用 `read_file` 读取本 Skill 附带的完整参考文档（两处内容一致，优先读第一个工作区内路径）：
1. `.agents/skills/agy-bot-self-dev/references/开发者与接口文档.md`
2. 若上述文件不存在，再尝试读取项目根目录的 `../docs/开发者与接口文档.md`

## 第二步：根据需求选择执行路径

### 场景 A：编写或修改外部插件
1. 确认插件目录位置（默认是工作区上一级的 `../plugins/`，或先查看 `../config.json` 中的 `plugins.dir`）。
2. 新建或编辑 `../plugins/<plugin_id>.py`（或目录 `../plugins/<plugin_id>/main.py`）。
3. **必须使用双包名兼容导入**（兼容本地 `agy_chat_bot` 与服务器 `agy_bot`）：
   ```python
   try:
       from agy_chat_bot.plugins.sdk import BotPlugin, PluginReply, command, on_message, on_before_llm, on_after_llm
   except ImportError:
       from agy_bot.plugins.sdk import BotPlugin, PluginReply, command, on_message, on_before_llm, on_after_llm
   ```
4. 为插件声明清晰的 `id`、`name`、`version`、`description`、`default_config` 和 `config_schema`。
5. 若命令行工具已开启，先用 `python -m py_compile <插件路径>` 检查语法；随后调用本地 WebUI `POST http://127.0.0.1:<webui_port>/api/plugins/reload` 热重载，并检查返回的插件列表中该插件 `loaded == true` 且 `error == ""`。
6. 若命令行工具未开启，将完整插件代码清晰呈现给管理员，并告知保存路径与在 WebUI「插件」页点击「重载插件」即可生效。

### 场景 B：调整机器人功能配置（TTS 音色、触发器、记忆、人设等）
1. 读取 `../config.json` 确认当前 WebUI 端口（`webui.port`）及现有配置项（注意：切勿在回复中回显任何 `api_key`、`password`、`token` 等敏感凭证）。
2. 优先通过 WebUI REST API 调整配置（如 `GET /api/tts/voices` 查看可用音色、`PUT /api/config` 热更新配置、`POST /api/tts/test` 测试语音），确保内存状态与磁盘文件同步。
3. 如直接修改配置文件，修改后提醒或协助刷新对应模块。

### 场景 C：查询或调用系统功能
- 严格对照 `开发者与接口文档.md` 第 3 节的 REST API 列表调用对应端点。
- 涉及插件内调用模型、发图、回查消息时，严格使用第 2.3 节 `PluginContext` 提供的官方方法（`self.ctx.send_reply`、`self.ctx.send_image`、`self.ctx.ask_llm`、`self.ctx.get_recent_messages`）。

## 第三步：安全红线与汇报规范
- **绝对禁止**触碰 NapCat / OneBot 进程（端口 3001）或直接覆盖 `GEMINI.md`。
- **绝对禁止**泄露 `config.json` 中的密码、Token 或 API Key。
- 完成后，用简洁清晰的技术摘要向管理员汇报：**修改/新建了哪些文件、新增了什么命令/功能、热重载或验证结果如何**（此时不受日常聊天字数分段约束，以清晰准确交付为第一优先）。
