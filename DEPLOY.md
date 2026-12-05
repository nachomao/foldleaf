# Foldleaf Linux (`systemd`) 部署与升级指南

本文以独立部署账号 `foldleaf:foldleaf`、应用目录 `/opt/foldleaf`、归档根目录 `/data/grokbot-memory-v1/store`、环境文件 `/etc/foldleaf/memory.env`、服务单元 `foldleaf.service` 为模板；如实际路径或账号不同，请同步调整命令及 `systemd/*.service` 中对应字段。

## 环境准备

在 `/etc/foldleaf/memory.env` 中配置（保持仅属主可读 `0600`，勿将密钥写入代码或日志）：

- `MEMORY_ROOT=/data/grokbot-memory-v1/store`
- `MEMORY_AUTH_TOKEN=<32-512位ASCII随机密钥>`
- `MEMORY_PORT=8765`（可选，固定监听 `127.0.0.1`）
- `MEMORY_DENIED_SECRETS=["..."]`（可选，已知敏感词 JSON 数组）
- `MEMORY_SCHEDULE_ADMIN_TOKEN=<独立调度管理员密钥>`（可选，不可与 `MEMORY_AUTH_TOKEN` 相同）
- `MEMORY_SCHEDULE_TIMEZONE=Asia/Shanghai`、`MEMORY_SCHEDULE_WINDOW=02:00-05:00`（可选，配置窗口时须同时锁定 IANA 时区）

> 注：若前置有反向代理校验 Bearer，需放行并原样透传 `MEMORY_AUTH_TOKEN` 与 `MEMORY_SCHEDULE_ADMIN_TOKEN`。

## 安装 / 更新代码与定时器

在仓库（或交付目录）根目录执行以下 Bash 命令（会自动备份现有代码与 `systemd` 配置）：

```bash
set -eu
APP=/opt/foldleaf
ROOT=/data/grokbot-memory-v1/store
MCP_UNIT=foldleaf.service
OWNER=foldleaf
GROUP=foldleaf
ENV_FILE=/etc/foldleaf/memory.env

sudo test -x "$APP/.venv/bin/python"
sudo test -r "$ENV_FILE"

BACKUP=$(sudo mktemp -d /var/backups/foldleaf.XXXXXX)
if [[ -d "$APP/memory_mcp" ]]; then
    sudo cp -a "$APP/memory_mcp" "$BACKUP/"
fi
for unit in foldleaf-review.service foldleaf-review-tick.service foldleaf-review.timer; do
    if [[ -f "/etc/systemd/system/$unit" ]]; then
        sudo cp -a "/etc/systemd/system/$unit" "$BACKUP/"
    fi
done
printf 'Backup saved at: %s\n' "$BACKUP"

sudo "$APP/.venv/bin/python" -m pip install -r requirements.txt
sudo "$APP/.venv/bin/python" -m pip check

sudo systemctl stop foldleaf-review.timer 2>/dev/null || true
sudo systemctl stop foldleaf-review.service foldleaf-review-tick.service "$MCP_UNIT" 2>/dev/null || true

sudo install -d -o "$OWNER" -g "$GROUP" -m 0755 "$APP/memory_mcp"
sudo install -m 0644 memory_mcp/{__init__,__main__,store,http,review,schedule}.py "$APP/memory_mcp/"
sudo install -d -o "$OWNER" -g "$GROUP" -m 0700 "$ROOT" "$ROOT/.review"
sudo install -m 0644 systemd/foldleaf-review.service systemd/foldleaf-review-tick.service systemd/foldleaf-review.timer /etc/systemd/system/

sudo systemd-analyze verify \
    /etc/systemd/system/foldleaf-review.service \
    /etc/systemd/system/foldleaf-review-tick.service \
    /etc/systemd/system/foldleaf-review.timer
sudo systemctl daemon-reload
sudo systemctl start "$MCP_UNIT"
sudo systemctl is-active "$MCP_UNIT"

# 立即同步生成首次预览快照（不等待定时窗口或随机延迟）
sudo systemctl start foldleaf-review.service
sudo journalctl -u foldleaf-review.service -n 10 --no-pager
sudo test -f "$ROOT/.review/latest.json"

sudo systemctl enable --now foldleaf-review.timer
sudo systemctl start foldleaf-review-tick.service
systemctl list-timers --all foldleaf-review.timer
```

## 运行说明与兼容性

- **数据库兼容性**：服务启动后会在 `BEGIN IMMEDIATE` 事务内自动检测并补充 `memories.created_at` 列，兼容旧版数据库；`index.sqlite3` 须保持 SQLite 回滚日志模式，离线评审与 `review-tick` 会拒绝 WAL 模式（`-wal`/`-shm`）。
- **定时器行为**：`foldleaf-review.timer` 每分钟触发 `foldleaf-review-tick.service` 检查是否到期（按计划时区每日最多刷新一次；`WakeSystem=false` 不唤醒休眠主机；`Persistent=true` 在恢复后按窗口补跑一次）。
- **验证**：刷新 MCP 客户端工具列表，调用 `memory_review({})` 期望返回 `status: "ready"`，调用 `memory_review_schedule_get({})` 查看计划与窗口状态。

## 回退

如需回退到备份版本（不删除归档文件、SQLite 索引或 `.review` 数据）：

```bash
sudo systemctl disable --now foldleaf-review.timer
sudo systemctl stop foldleaf-review.service foldleaf-review-tick.service "$MCP_UNIT"
sudo install -m 0644 "$BACKUP"/memory_mcp/*.py "$APP/memory_mcp/"
for unit in foldleaf-review.service foldleaf-review-tick.service foldleaf-review.timer; do
    if [[ -f "$BACKUP/$unit" ]]; then
        sudo install -m 0644 "$BACKUP/$unit" /etc/systemd/system/
    fi
done
sudo systemctl daemon-reload
sudo systemctl start "$MCP_UNIT"
```
