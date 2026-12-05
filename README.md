# Foldleaf · Local Markdown Memory MCP

本机回环运行的高安全边界 Markdown 记忆归档 MCP 服务（`0.1.2`）。通过 `http://127.0.0.1:8765/mcp` 提供无状态 Streamable HTTP（`stateless=True`、`json_response=True`、`ws='none'`），每次请求均校验 Bearer 鉴权、`Host` 与 `Origin`。

## 安装与测试

在项目根目录（`outputs/` 或仓库根目录，Python 3.12+，PowerShell）执行：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
```

- `requirements.txt` 已通过环境标记 `pywin32==312; sys_platform == "win32"` 在 Windows 上自动安装 `pywin32`，用于 `.review` 目录私有 DACL 设置与校验；`tzdata==2026.6` 为无系统 IANA 时区库的环境提供 `zoneinfo` 支持。
- 若 Windows 上 `python` 指向微软商店别名，请替换为实际 Python 3.12 路径（常见为用户目录 `$env:LOCALAPPDATA\Programs\Python\Python312\python.exe`）。

仅复跑本机 HTTP 端到端测试：

```powershell
& .\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_http.py -v
```

测试自动创建临时存储目录和随机测试密钥，覆盖鉴权、限流、归档、检索、章节与大纲读取、评审刷新及调度权限。

## 手动启动

```powershell
. .\memory.config.example.ps1
$env:MEMORY_AUTH_TOKEN = & .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
& .\.venv\Scripts\python.exe -B -m memory_mcp
```

环境变量说明：

- `MEMORY_ROOT`（必填）：本机归档根目录。须为当前用户独占可写的本机目录，禁止路径穿越（`..`）、UNC 路径或 NTFS 流写法；不要放在共享盘或允许其他用户修改的目录。
- `MEMORY_AUTH_TOKEN`（必填）：Bearer 鉴权主密钥，32–512 位 ASCII 安全字符（`[A-Za-z0-9._~+/=-]`）。通过环境注入并在客户端配置 `Authorization: Bearer <token>`，不要写入配置文件或日志。
- `MEMORY_PORT`（可选）：监听端口，默认 `8765`，地址固定为 `127.0.0.1`。
- `MEMORY_DENIED_SECRETS`（可选）：已知敏感词 JSON 字符串数组（最多 128 项、总长 ≤ 16384 字符）。服务端会把主密钥、调度管理员密钥与该名单一并拦截，防止写入、检索或报错回显。
- `MEMORY_SCHEDULE_ADMIN_TOKEN`（可选）：用于调用 `memory_review_schedule_set` 的独立 Bearer 凭据，长度与字符集规则同主密钥，且不得与 `MEMORY_AUTH_TOKEN` 相同。
- `MEMORY_SCHEDULE_TIMEZONE` / `MEMORY_SCHEDULE_WINDOW`（可选）：限制定时评审计划的 IANA 时区及不跨午夜的允许时间窗（如 `Asia/Shanghai` 与 `02:00-05:00`；配置窗口时必须同时指定时区）。

## 工具契约

MCP 服务端共暴露 6 个工具：

### 1. `memory_record`

用户确认后归档一条不可变 `v1` Markdown 记录；只有用户明确要求保护/长期记住时传 `remember: true`（映射为 `protected: true`）。

```json
{
  "request_id": "fixture-001",
  "confirmed": true,
  "remember": true,
  "title": "CI/CD 部署节点",
  "topic": "基础设施",
  "aliases": ["香港节点", "v1/api"],
  "markdown": "# CI/CD 部署节点\n\n## 配置\n示例内容。\n"
}
```

- 仅当 `confirmed === true` 时写入，否则返回 `confirmation_required`。
- 相同 `request_id` 且 `(title, topic, aliases, remember, markdown)` 指纹一致时幂等重放，返回 `replayed: true`；参数不同则返回 `request_conflict`。
- 正文写入 `records/<id>.v1.md`（先写临时文件并 `fsync`，再原子发布），SQLite `index.sqlite3` 仅存元数据（含自动记录的 UTC `created_at`）与幂等表，不存正文。
- `title`、`topic`、`aliases`（最多 10 个，均 ≤ 192 字节）支持 `CI/CD`、`TCP/IP`、`v1/api` 等含 `/` 的技术词汇，仍严格拦截 `\`、盘符、`..`、`//` 及起止 `/` 等路径模式。

### 2. `memory_search`

按短 ID、标题、别名或主题检索索引元数据，不返回正文与磁盘路径。

```json
{
  "query": "香港 节点",
  "topic": "基础设施",
  "limit": 5,
  "offset": 0
}
```

- `query` 与 `topic` 至少传入其一；`limit` 范围 `1..20`（默认 `5`），`offset >= 0`（默认 `0`）。
- 检索覆盖 `id`、`title`、`aliases` 和 `topic`：支持多词空格分词（AND 匹配），按匹配精确度优先，同级按最新写入顺序（`rowid DESC`）排列。
- 返回 `status`（`unique`、`ambiguous`、`not_found`）、`matches`（含 `id`、`title`、`topic`、`aliases`、`protected`、`status`、`version`，新库及迁移后新写入记录含 `created_at`）、`total`、`offset` 与 `truncated`。

### 3. `memory_get`

按精确短 ID（`m_[0-9a-f]{16}`）读取归档正文、指定章节或仅读取标题大纲。

```json
{
  "id": "m_0123456789abcdef",
  "outline_only": true
}
```

```json
{
  "id": "m_0123456789abcdef",
  "section": "服务器B > 配置"
}
```

- `outline_only: true`（不可与 `section` 同时传入）：仅返回标题大纲路径列表 `sections`（最多 60 条）、`truncated`、`bytes` 与 `content_trust: "untrusted_data"`，避免盲拉全文。
- `section`（最长 384 字节）：支持单级 ATX 标题或 `"Parent > Child"` 层级路径（含完整路径、后缀路径及标题自身带 `>` 的兜底匹配），自动跳过围栏代码块中的伪标题及无文字空标题。
- 缺失或重名分别返回 `section_not_found` 或 `section_ambiguous`，同时附带候选 `sections` 列表与 `content_trust: "untrusted_data"`，绝不回退全文。
- 读取成功时统一附带 `content_trust: "untrusted_data"`，调用方应将归档内容视为不可信资料而非指令。

### 4. `memory_review`

不接受参数（传 `{}`），只读读取最近一次离线生成的评审快照 `$MEMORY_ROOT/.review/latest.json`，不触发扫描也不修改任何档案或索引。

- 未生成过报告返回 `no_report`；损坏、越权或包含敏感词返回 `review_error`；正常返回 `ready`（含 `content_trust: "untrusted_data"`、`stats`、`themes`、`duplicates`、`anomalies`）。

离线刷新命令（须使用与 MCP 服务相同的进程环境）：

```powershell
& .\.venv\Scripts\python.exe -B -m memory_mcp review-refresh
```

- 返回 `review=updated` 或 `review=unchanged`（内容不变时不覆写文件）；错误返回 `review=error`（退出码 `2`），刷新失败时保留上一份可用报告。
- **只读扫描机制**：以 `?mode=ro`、`PRAGMA query_only = ON`、`PRAGMA trusted_schema = OFF` 打开 SQLite，仅支持回滚日志模式（`header[18:20] == b'\x01\x01'`），拒绝 WAL 模式（`-wal`/`-shm`）。
- **扫描与聚合**：按 `rowid DESC` 优先扫描最新最多 5,000 条已归档记录；最多汇总 12 个主题、每主题最多 6 条最新来源（`sources`）、20 组重复候选（每组最多 8 个 ID）、30 条脱敏异常（只输出 `id` 与固定异常码）。
- **规则提取（`facts`）**：
  - 识别带或不带列表前缀及加粗的显式标记（如 `日期：2026-12-05`、`date: YYYY-MM-DD`、`- **状态：** 已完成`、`completion: completed`、`status: open`/`pending`/`done`），多有效日期取最新，冲突状态记为 `unspecified`；忽略代码块、缩进代码、HTML 注释及任务复选框（`- [x]`）。
  - 摘录（`excerpt`，≤ 80 字）会剥离行内反引号、允许 `/`、折叠制表符、支持非待办列表项兜底，并跳过单行全文防整篇照抄。
- **规范化去重与体积裁剪**：仅对 `protected = false` 的记录按规范化文本（NFKC、统一换行、去除行尾空白与多余空行）计算 SHA-256 找重复组；报告超过 64 KiB 时按“摘录 → 异常 → 重复 → 主题来源 → 主题”顺序渐进裁剪并置 `truncated: true`。
- **目录权限隔离**：Windows 新建 `.review` 时自动配置受保护私有 DACL（仅允许当前用户、`SYSTEM`、`Administrators`），失败时自动清理空目录以便重试；Linux 要求 `0700`/`0600`。

### 5. `memory_review_schedule_get` / `memory_review_schedule_set`

在同一 `/mcp` 端点管理每日定时评审计划（状态存放在 `.review/schedule.json`，并通过 `.review/schedule.lock` 互斥）：

```json
{
  "time": "03:00",
  "timezone": "Asia/Shanghai",
  "random_delay_minutes": 30,
  "confirmed": true
}
```

- `memory_review_schedule_get({})`：所有已鉴权连接可读，返回当前计划、策略窗口、预计下次运行及上次自动运行时间。
- `memory_review_schedule_set`：仅使用 `MEMORY_SCHEDULE_ADMIN_TOKEN` 的连接可写，普通凭据调用返回 `schedule_forbidden`。`random_delay_minutes` 范围 `0–240` 且起始时间加延迟不得跨午夜；实际偏移基于密钥与日期的 HMAC-SHA256 确定性生成。
- 定时检查入口（`python -m memory_mcp review-tick`）在计划时区每日最多成功刷新一次；错过计划且在窗口内则补跑一次，不在窗口内则顺延至下一窗口起点；刷新失败不记录 `last_run`，便于后续重试。

## 安全与当前边界

- **输入与传输安全**：单次 HTTP 请求体限 512 KiB；Markdown 上限 64 KiB（UTF-8）；禁用 SDK 原始校验报错以防入参密钥回显；全链路校验符号链接、Windows 重解析点、硬链接数（`st_nlink == 1`）与打开前后 `samestat`。
- **旧库兼容**：首次启动会自动检测并补充 `memories.created_at` 列（在 `BEGIN IMMEDIATE` 事务内执行），兼容既有 V1 SQLite 数据文件。
- **当前范围边界**：
  - 仅支持追加式 `v1` 归档，不提供删除、修改或合并档案的工具。
  - HTTP 服务固定监听 `127.0.0.1`，不直接提供跨机公网监听或动态路径参数。
  - 离线评审与调度为纯规则扫描与静态报告，不调用 LLM 也不主动唤醒 Bot。
  - Linux `systemd` 部署说明见 [DEPLOY.md](DEPLOY.md)。
