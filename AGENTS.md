# AGENTS.md

本文件为在 **Y2A-Auto** 仓库中工作的 AI 编码助手与开发者提供环境规范、架构说明、常用命令及工程约束。

---

## 1. Python 环境规范（必须遵守）

本项目使用根目录 `env/` 下的本地 Python 虚拟环境，**禁止**直接使用系统的 `python`、`python3`、`pip` 或 `pip3` 执行项目命令。

- Python 解释器：`./env/bin/python`
- 包管理器：`./env/bin/pip`

执行 Python 脚本或测试时，统一使用：

```bash
./env/bin/python ...
```

安装依赖时，统一使用：

```bash
./env/bin/pip install ...
```

如果 `env` 虚拟环境尚不存在，先创建环境：

```bash
python3 -m venv env
```

创建完成后，所有项目内的 Python 运行与依赖安装必须切换为 `./env/bin/python` 和 `./env/bin/pip`。

---

## 2. 项目概览

**Y2A-Auto** 是将 YouTube 视频自动搬运到 AcFun / bilibili 的一体化 Web 应用，核心流水线覆盖：

- 视频与封面下载（`yt-dlp` + `bgutil-ytdlp-pot-provider`，支持 Cookie 与代理）
- 语音识别（Whisper / Voxtral + Silero VAD）与字幕处理（转换、翻译、AI 分段、质检 QC、变换引擎、烧录）
- AI 元信息增强（标题/简介翻译、标签生成、分区推荐，兼容 OpenAI Chat Completions 接口与逐级降级协商）
- 阿里云内容安全审核（Green）
- FFmpeg 视频转码（CPU / NVIDIA / Intel / AMD 硬件编码）
- AcFun / bilibili 扫码登录与自动投稿（含合集、强制上传、人工审核）
- YouTube 频道 / 关键词 / 播放列表定时监控与异步消息推送（企业微信、Server酱、message-pusher）

### 技术栈

- **后端**：Python（Flask、Flask-CORS、SQLite、APScheduler、yt-dlp、FFmpeg、OpenAI SDK）
- **前端**：
  - `web/`：现代 React 19 + Vite SPA（通过 `/api/*` 与后端通信，**主前端**）
  - `templates/` + `static/`：传统 Jinja2 服务端渲染旧版页面（除非明确说明，默认不更新）

---

## 3. 目录结构与核心模块

```text
Y2A-Auto/
├── app.py                     # Flask 主入口：传统 Web 路由、登录安全、定时维护、注册 api_bp、服务启动
├── api.py                     # RESTful API 蓝图（/api/*）：认证、任务管理、Bilibili 分区/合集/直传等
├── requirements.txt           # Python 依赖清单
├── Dockerfile                 # 多阶段构建（Python 依赖、FFmpeg、web 前端、运行镜像含 Deno）
├── docker-compose.yml         # 预构建镜像部署配置
├── docker-compose-build.yml   # 本地构建部署配置
├── Makefile                   # Docker 管理与健康检查快捷命令
├── modules/                   # 核心业务模块
│   ├── task_manager.py        # 任务调度、并发控制、状态机（TASK_STATES）、断点续跑、SQLite（db/tasks.db）
│   ├── config_manager.py      # 配置加载/保存/默认值与迁移（config/config.json）
│   ├── youtube_handler.py     # yt-dlp 下载、播放列表解析、字幕与封面抓取、Cookie 回退
│   ├── youtube_monitor.py     # YouTube Data API v3 频道/关键词监控（db/youtube_monitor.db）
│   ├── playlist_monitor.py    # 播放列表与频道监控（正则过滤、定时轮询、自动创建任务）
│   ├── ffmpeg_manager.py      # FFmpeg/FFprobe 定位与按需自动补齐
│   ├── speech_recognition.py  # ASR 调度与转写入口
│   ├── asr_api_client.py      # Whisper / Voxtral ASR 接口封装
│   ├── vad_processor.py       # Silero VAD 语音活动检测与分段
│   ├── speech_pipeline_settings.py  # 语音/字幕流水线配置字段与迁移
│   ├── subtitle_translator.py # 字幕批量翻译与并发重试
│   ├── subtitle_qc.py         # 字幕质检（QC）与超时处理
│   ├── srt_transform_engine.py # SRT 清洗、拆分、标点规范、时间轴后处理
│   ├── ai_segmentation.py     # AI 字幕智能断句与分段
│   ├── subtitle_pipeline_types.py # 字幕流水线公共数据结构
│   ├── whisper_languages.py   # Whisper 支持语言定义
│   ├── ai_enhancer.py         # AI 标题/简介/标签/分区推荐
│   ├── ai_fallback_client.py  # OpenAI 兼容接口能力探测与自动降级客户端
│   ├── prompt_manager.py      # 提示词模板管理与默认配置
│   ├── content_moderator.py   # 阿里云内容审核封装
│   ├── acfun_auth.py          # AcFun 扫码登录会话
│   ├── acfun_uploader.py      # AcFun 投稿上传
│   ├── bilibili_auth.py       # bilibili 扫码登录与 Cookie 处理
│   ├── bilibili_uploader.py   # bilibili 投稿上传
│   ├── bilibili_season.py     # bilibili 合集查询与管理
│   ├── bilibili_runtime.py    # bilibili 运行时/投稿能力辅助
│   ├── bilibili_zones.py      # bilibili 分区定义
│   ├── bili_sdk/              # bilibili 底层上传与登录 SDK
│   ├── cookiecloud.py         # CookieCloud 同步与解密
│   ├── notifications/         # 异步通知推送服务（wecom / serverchan / message_pusher）
│   ├── tools/convert_cookies.py # Cookie 格式转换工具
│   └── utils.py               # 应用路径解析等通用工具
├── web/                       # React + Vite 前端工程（src/ 源码，dist/ 构建产物）
├── templates/                 # Jinja2 页面模板
├── static/                    # 传统页面静态资源（css/js/img/lib）
├── tests/                     # 单元测试（unittest）与 tests/js/ 前端 DOM 桩回归脚本
├── docs/                      # 项目文档（如 docs/api.md）
├── tools/                     # 运维诊断与调试脚本（diagnose_env.py 等）
├── build-tools/               # Windows 便携包构建工具
├── fonts/                     # 字幕烧录内置字体
├── acfunid/                   # AcFun 分区 ID 映射数据
└── config/ cookies/ db/ downloads/ logs/ temp/  # 运行时持久化目录
```

---

## 4. 常用开发、测试与构建命令

### 启动后端服务

```bash
# 默认监听 5000 端口（或读取环境变量 PORT）
./env/bin/python app.py

# 指定端口启动（与 web/vite.config.js 默认代理目标 127.0.0.1:5002 对齐）
./env/bin/python app.py 5002
# 或
./env/bin/python app.py --port 5002
```

### 运行测试

项目测试基于 Python 标准库 `unittest`（本地虚拟环境默认未安装 `pytest`）：

```bash
# 运行单个测试文件
./env/bin/python -m unittest tests/test_restful_api.py -v

# 运行全部单元测试
./env/bin/python -m unittest discover -s tests -p "test_*.py"
```

### 前端开发与检查（`web/`）

```bash
cd web
npm run dev      # 启动 Vite 开发服务器（端口 3000，/api 代理至 127.0.0.1:5002）
npm run lint     # 使用 oxlint 进行静态检查
npm run build    # 构建生产产物至 web/dist/
```

### 环境诊断与 Docker

```bash
# 运行本地环境诊断
./env/bin/python tools/diagnose_env.py

# Docker 常用命令
docker compose up -d
docker compose -f docker-compose-build.yml up -d --build
make health-check
```

---

## 5. 编码与协作约定

1. **语言与命名**
   - 文档、注释、提交说明及对外提示优先使用简体中文。
   - 代码中的变量、函数、类、模块与配置键名使用规范英文，不使用拼音。
   - 日志与底层错误信息允许使用英文。

2. **大文件谨慎修改**
   - `app.py`、`modules/task_manager.py`、`modules/youtube_monitor.py`、`modules/playlist_monitor.py` 等文件体量较大；修改前先检索定位目标符号及关联测试，保持改动最小化、职责单一。
   - 注意避免模块间循环导入（`modules/task_manager.py` 中部分跨模块引用采用函数内延迟导入）。

3. **任务状态机与数据库一致性**
   - 任务持久化位于 `db/tasks.db`，监控持久化位于 `db/youtube_monitor.db`。
   - 修改任务流程或新增状态时，需同步维护 `TASK_STATES`、`PROCESSING_STATES` 与断点续跑字段 `pipeline_checkpoint`，并兼容存量 SQLite 表结构迁移与写重试机制。

4. **前端开发以 `web/` 为主（默认不改 `templates/`）**
   - 所有新增或调整前端功能、页面与交互，默认仅在 `web/`（React + Vite SPA）中实现。
   - **除非用户明确说明需要同步或修改旧版页面，否则默认不要更新 `templates/`（及对应的传统 `static/`）中的前端代码。**

5. **配置项与设置页联动**
   - 新增或修改配置项时，需同步更新：
     - `modules/config_manager.py` 的 `DEFAULT_CONFIG` 及规范化/迁移逻辑；
     - `app.py` 的配置读取、保存与启动日志脱敏摘要；
     - `web/` 中对应的前端设置界面（仅当明确要求修改旧版页面时，才同步更新 `templates/settings.html` 并留意 `tests/js/` 下的设置页回归脚本）。

6. **RESTful API 与前端同步**
   - 所有 `/api/*` 路由集中在 `api.py`（少量历史接口仍在 `app.py`），受保护接口需通过 `api_login_required` / `login_required` 校验，并同时兼容 Session Cookie 与 `Authorization: Bearer <TG_BOT_API_TOKEN>`。
   - 变更 API 契约时，同步更新 `docs/api.md` 与 `web/src/api.js`。

7. **安全与敏感数据保护**
   - 严禁向版本库提交真实凭据或运行态文件，包括但不限于：`cookies/*`、`config/config.json`、`db/*.db`、`db/security_state.json`、`downloads/*`、`logs/*`、`temp/*`。
   - 涉及本地文件下载、封面替换或路径拼接时，使用 `werkzeug.security.safe_join` 或严格的根目录边界检查，防止路径遍历。

8. **验证要求**
   - 修复缺陷或新增功能时，优先在 `tests/` 补充对应的 `unittest` 回归测试，并在交付前运行相关测试；修改 `web/` 代码后需执行 `npm run lint`（必要时执行 `npm run build`）确认无报错。
