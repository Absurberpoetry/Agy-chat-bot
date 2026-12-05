# Agy Chat Bot

> 111觉得好用的话给项目点个star

基于官方原生 Antigravity CLI（`agy`）的轻量多平台聊天机器人，可将 Antigravity CLI 中的 Gemini 能力无缝接入日常聊天客户端，把 `agy` 当作群聊与私聊 AI 助手使用。

它直接调用官方 `agy` CLI 的 `stream-json` 协议，无需中间桥接层，支持同时接入 **QQ（NapCat / LLBot OneBot v11）**、**个人微信（官方 iLink / ClawBot 扫码直连）**、**Telegram Bot** 及自定义 WebSocket 客户端，自带 **WebUI 可视化控制台** 与 **跨平台桌面控制台（Windows / Ubuntu，`--gui`）**，支持 Windows 与 Linux / Ubuntu 一键部署。

## 主要功能

- **原生接入官方 `agy` CLI**：完整支持 Skill、MCP 与本地工作区权限隔离，按会话复用常驻进程。
- **多平台同时接入与转发记录深度解析**：
  - **QQ（OneBot v11）**：兼容 NapCat / LLBot 正向 WebSocket，支持私聊、群聊、引用回复、图片/语音等多模态消息，以及**合并转发聊天记录深度解析**（原生 `forward` 节点、`com.tencent.multimsg` JSON / `viewMultiMsg` XML 卡片自动拉取展开、多层嵌套转发、内置图片提取与过期预览回退、普通分享卡片解析）。
  - **个人微信（官方 iLink / ClawBot）**：原生支持官方 `weixin_ilink` 协议，在 WebUI 中一键生成二维码扫码登录，支持合并转发聊天记录 XML（`<recorditem>` / `<recordinfo>` 嵌套展开）与结构化转发项解析。
  - **Telegram Bot & 通用 WebSocket**：开箱支持长轮询、代理复用、转发来源（群聊/频道/用户）解析及自定义协议接入。
- **长期记忆与混合 RAG 知识库**：
  - 内置 SQLite FTS5（BM25）长期记忆与知识库检索，零额外依赖开箱即用；支持全局 / 群聊 / 私聊 / 用户四级作用域隔离。
  - 支持上下文自动压缩时**自动提炼长期记忆**，并通过原生 MCP（`agy_memory`）允许模型主动读写记忆、检索知识库。
  - 可选开启 **Vector 向量召回 + 交叉编码器精排（2-Stage RAG）**，内置轻量 ONNX 本地推理服务（`python -m agy_chat_bot.rag_local_service`，支持 4GB 显存 DirectML / CUDA 或纯 CPU），也兼容 OpenAI-Compatible / Gemini Embedding 与外部 Rerank API。
- **精细化触发与四层能力权限控制**：
  - 支持 `@`、引用回复、关键词/正则、随机插话、定时任务及 LLM 上下文智能判断等多种触发方式，支持**按群独立覆写**触发与上下文压缩策略。
  - 支持 `客户端 > 会话(群/私聊) > 模型预设 > 全局` 四层插件 / MCP / Skill 能力开关优先级与身份权限策略。
- **后台子代理与高可用保障**：耗时工具任务自动交给后台子代理并发执行，不阻塞正常聊天；支持模型故障降级、会话重启恢复与流式分段回复。
- **双形态可视化控制台**：
  - **WebUI 控制台**（默认 `http://127.0.0.1:8618`）：工作台测试、人设工坊、模型预设、记忆与 RAG 管理、微信扫码登录、插件中心、实时日志与内置 CLI 终端。
  - **跨平台桌面控制台（`start_gui.bat` / `bash scripts/linux/start.sh --gui`）**：基于 `pywebview` 的圆角极简 Antigravity 风格独立窗口（支持日/夜极光切换、一键启停、直达 WebUI 与实时日志监控）。
- **轻量 Python 插件系统**：支持扩展自定义命令与聊天网关插件，详见 [plugins/README.md](plugins/README.md)。

## 快速开始

详细安装、平台接入、长期记忆 / 本地 ONNX RAG 部署与排障教程见 [docs/使用说明.md](docs/使用说明.md)。

### Windows（双击即可）

```cmd
install.bat
start.bat
```

- **桌面图形控制台启动**：双击 `start_gui.bat`（或执行 `python run.py --gui`）
- **服务器后台持久保活**：双击 `start_background.bat`（停止请运行 `stop.bat`）

### Linux / Ubuntu

```bash
bash scripts/linux/install.sh
bash scripts/linux/start.sh
```

- **后台持久常驻（Ubuntu Server 推荐）**：`bash scripts/linux/start.sh -d`（停止：`bash scripts/linux/start.sh stop`）
- **桌面图形控制台启动（Ubuntu 桌面版，可选）**：
  ```bash
  sudo apt install -y python3-gi gir1.2-webkit2-4.1
  ./.venv/bin/python -m pip install pywebview
  bash scripts/linux/start.sh --gui
  ```

首次运行启动脚本时会提示设置 WebUI 登录账号和密码。启动后访问 `http://127.0.0.1:8618`，在 WebUI 中完成 `agy` 登录与平台配置即可使用。

### 可选：启动本地 ONNX Embedding + Reranker 精排服务

如需为长期记忆与 RAG 开启「向量召回 + 交叉编码器精排」（适合 4GB 显存 GPU 或纯 CPU）：

```bash
# 安装可选本地推理依赖（Windows GPU 可选 onnxruntime-directml，CPU 直接装 fastembed 即可）
pip install fastembed

# 启动本地推理微服务（默认监听 http://127.0.0.1:8620）
python -m agy_chat_bot.rag_local_service --preload
```

启动后在 WebUI **「记忆与 RAG」** 页面开启向量检索与精排并填入 `http://127.0.0.1:8620/v1` 即可生效。

## 开源与社区

- 许可协议：[PolyForm Noncommercial License 1.0.0](LICENSE)（详见 [NOTICE](NOTICE)，**仅限非商业用途，未经作者书面授权禁止任何直接商业使用、收费部署或转售**）
- 社区交流：[LINUX DO](https://linux.do/)

111觉得好用的话给项目点个star
