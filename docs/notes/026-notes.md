# Story 026 D1 请求失败日志

## 实现与决策

- `spamdet/d1.py` 在重试结束且请求仍失败时记录一条 `WARNING`。非 2xx 响应使用 `http_status`，没有收到可用响应的请求异常使用 `error_type`，两种情况都记录 `attempts`。
- 既有超时、网络及 HTTP 状态码重试策略继续生效。此前可能直接抛出的 `RemoteProtocolError` 等 `httpx.RequestError` 现在记录告警，并统一交给已有 `D1Error` 处理。告警省略 URL、请求头、SQL、响应体和异常原文，网络异常转换时也隐藏原始 traceback 链。
- `main.py` 将 `httpx` 日志级别设为 `WARNING`，避免默认 `INFO` 请求日志输出完整数据库 URL。`tests/test_d1.py` 增加或扩展故障及脱敏回归。Story、共享契约和进度记录已同步。
- 沿用现有功能开关和配置。无需添加环境变量、依赖或 D1 Migration。

## 验证和交接

- `venv/bin/python -m unittest discover -q` 共 126 项通过。D1 响应定向测试共 5 项通过，覆盖 HTTP 403、503 耗尽重试、503 重试成功、网络超时、协议异常和敏感信息未进入告警。
- 用模拟 D1 响应执行真实 Bot `/dataset` 和管理员转发 Handler，分别验证 `http_status=403 attempts=1` 和 `error_type=ReadTimeout attempts=2`。Bot 日志未输出模拟 Token、消息正文或 D1 URL，两个 Handler 均返回原有失败提示。
- Python 编译、D1 Migration 本地校验和 `git diff --check` 均通过。未使用生产凭证、部署镜像或重启线上 Bot。
- 更新运行中的 Bot 后，可在日志中搜索 `spamdet.d1` 的 `D1 请求失败`。HTTP 成功但 D1 业务失败时，继续由调用入口记录 `D1APIError`。

## Git Commit / PR

尚未提交，未创建 PR。
