# 验证记录

## 2026-12-15 · Windows

- 全量回归 162 项通过。覆盖账号、订阅与定时扫描、批量下载与分页、任务重试和红点提醒、限流、依赖诊断及数据库迁移。包含 6 项真实 yt-dlp 和 FFmpeg 的本地媒体集成测试，验证 MP4、MKV、WebM、MP3、M4A 和单条视频保存目录。
- 使用隔离数据在浏览器验证中文账号错误提示、单条 Shorts 解析与入队、频道 Shorts 和播放列表切换、播放列表全部入队、红点标记和每周批量扫描计划。
- 独立实例通过 Windows 后台启动、重复启动识别、含空格数据目录下的重启、会话保留和关闭检查。
- Python、JavaScript、PowerShell 和 Ubuntu 安装脚本语法检查通过。锁定的 Python 包版本与测试环境一致，`pip check` 通过。
- 使用 yt-dlp 2026.12.12 读取公开视频《Me at the zoo》，返回 25 个格式。媒体下载与转码使用本地测试源。Ubuntu 的 systemd 部署和 Windows 实际登录自启留待对应系统环境验证。

## 2026-09-18 · 历史记录

Windows，Python 3.12.7、Node.js 22.19.0、yt-dlp 2026.8.19。

### 已通过

- `python -m pytest -q`：**90 passed**。覆盖核心调度/API、定时运行、Cookies 导入、跨平台目录浏览、并发目录命名、会话登录、跨队列公平领取、后台线程恢复、解析并发限制、扫描深度，以及 5 个真实 yt-dlp + FFmpeg 媒体下载/转换测试。
- `node --check app/static/app.js`、`node --check app/static/login.js`：JavaScript 语法检查通过。
- `python -m compileall -q app run.py`：Python 编译检查通过。
- `python -m pip check`：No broken requirements found。
- 浏览器人工交互：空状态、非法 URL 错误、编辑名称/格式/分辨率、任务重试、任务取消、环境诊断。
- 正常桌面视口与 390 × 844 窄屏检查：布局可用，无横向页面溢出；窄屏设置栏改为单列。
- 测试订阅和任务位于 `artifacts/ui-test`，正式数据目录不包含演示订阅。
- 最终服务烟雾测试：重复启动识别已有实例，`/api/shutdown` 触发正常生命周期关闭，重新启动后状态接口和页面正常。
- Ubuntu 24.04 服务器曾于 2026-09-17 验证 systemd 用户服务及依赖；本次优化尚未同步到服务器或重新验证服务器端行为。

真实媒体测试使用本机 FFmpeg 生成 1 秒带声音的片段，经临时 HTTP 服务提供给 yt-dlp。保留生产中的格式选择、进度解析、下载及后处理参数，仅用本地信息文件替代 YouTube 提取。实际生成 MP4、MKV、WebM、MP3、M4A，通过 ffprobe 验证音视频流与画质。

### 外部条件限制

真实 YouTube 测试未完成下载。旧 yt-dlp 测试视频 `BaW_jenozKc` 返回 unavailable；公开短视频 `jNQXAC9IVRw` 返回 `Sign in to confirm you’re not a bot`。没有读取用户浏览器 Cookies 或登录账户，没有尝试绕过验证。可由用户在工具设置中提供自己的有效 Cookies 文件后再测试。

未实际启用 Windows 登录自启，也未验证重启 Windows 后的自启行为；交付了可选创建/移除登录启动快捷方式脚本。

测试依赖输出了两条上游弃用警告（Starlette TestClient 的 httpx 兼容层、AnyIO 别名），没有测试失败，不影响运行服务。
