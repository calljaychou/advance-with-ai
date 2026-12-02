---
name: sync-rds-mysql
description: "将有赞云应用的 MySQL 表结构和数据全量同步到本地 MySQL。默认从当前项目上下文解析应用，环境默认 dev；本地配置来源需确认，写入前不再确认。"
---

# Sync RDS MySQL 本地同步

## 适用场景

- 需要把有赞云测试应用的 MySQL 表结构和最新数据同步到本地开发库。
- 需要重建本地库、拉取新表，或核对远端与本地数据是否一致。

不要默认任何应用。应用、环境与远端库必须来自当前项目上下文，或来自用户明确指定。

仅用于测试/开发环境。脚本会拒绝 `prod` 环境；如果用户要求生产库，停止并说明风险。

## 默认执行策略

调用本技能即视为本次写入已授权。应用、环境和远端库解析成功后，确认本地 MySQL 配置来源即可直接执行，不输出同步计划等待写入确认。

### 1. 解析目标应用

在目标项目根目录执行只读上下文解析：

```bash
SKILL_DIR="${CODEX_HOME:-$HOME/.codex}/skills/sync-rds-mysql"
"$SKILL_DIR/scripts/sync-rds-to-local.sh" --show-context --env dev
```

- 未指定环境时默认使用 `dev`；用户显式指定环境时以用户参数为准。
- 不能解析应用：停止并报告需要 `--app-id` 或 `--app-name`，不反复询问。
- 用户已指定应用：使用用户提供的参数执行 `--show-context`，不要改回当前项目上下文。
- 解析成功：记录应用 ID、项目名、显示名、环境和远端库，继续执行同步。

应用存在多个数据库时，脚本会报错并提示候选库；技能不得猜测，停止并报告需要传 `--db`。

### 2. 选择本地 MySQL 配置

明确询问：

> 使用项目 `.ENV` 配置，还是手动提供 MySQL 连接信息？

不要替用户默认选择。用户回答后再进入对应分支。

### 3. 直接执行

本地配置确定后直接执行“备份本地表 + 删除并重建远端同名表 + 全量回填 + 行数校验”，不再请求写入确认。

仅在以下情况停止并报告具体原因：

- 解析到 `prod` 环境。
- 应用、环境、远端库或本地连接无法解析。
- 远端读取失败、备份失败，或同步期间发生不可重试错误。

## 配置来源

### A. 使用项目 `.ENV`

确认仓库根目录存在 `.ENV`，且包含以下配置；脚本会解析 `${...}` 占位符：

```properties
mysql.host=<HOST>
mysql.username=<USER>
mysql.password=******
druid.datasource.url=jdbc:mysql://${mysql.host}:3306/<DB_NAME>?characterEncoding=utf8&useSSL=false&serverTimezone=Asia/Shanghai&allowPublicKeyRetrieval=true
druid.datasource.username=${mysql.username}
druid.datasource.password=${mysql.password}
```

不要在其他文件或输出中复述密码。实际值以当前项目 `.ENV` 为准。

### B. 用户手动提供

收集 `host`、`port`（默认 3306）、`user`、`password`、`database`。使用本技能自带的辅助脚本：

```bash
MYSQL_HOST=<HOST> \
MYSQL_USER=<USER> \
MYSQL_DATABASE=<DB_NAME> \
"${CODEX_HOME:-$HOME/.codex}/skills/sync-rds-mysql/scripts/run-with-credentials.sh" --dry-run
```

- 未设置 `MYSQL_PASSWORD` 时，辅助脚本会交互式读取密码。
- 辅助脚本在临时目录生成 `600` 权限的 env 文件，同步结束后删除。
- 所有同步参数原样透传，例如 `--tables system,user_indicator`、`--app-id`、`--env`。

## 执行同步

在目标项目根目录执行，使用技能自带的同步入口。脚本会优先从当前目录查找 `.ENV`，找不到时再回退到当前 git 仓库根目录：

```bash
SKILL_DIR="${CODEX_HOME:-$HOME/.codex}/skills/sync-rds-mysql"

# 使用项目 .ENV，直接同步（环境默认 dev）
"$SKILL_DIR/scripts/sync-rds-to-local.sh"

# 显式指定环境
"$SKILL_DIR/scripts/sync-rds-to-local.sh" --env <ENV>

# 用户显式指定应用时
"$SKILL_DIR/scripts/sync-rds-to-local.sh" --app-id <APP_ID> --env <ENV> --db <DB_NAME>

# 手动提供本地连接信息
MYSQL_HOST=<HOST> \
MYSQL_USER=<USER> \
MYSQL_DATABASE=<DB_NAME> \
"$SKILL_DIR/scripts/run-with-credentials.sh" --env dev

# 可选：先做只读预检
"$SKILL_DIR/scripts/sync-rds-to-local.sh" --dry-run

# 全量同步
"$SKILL_DIR/scripts/sync-rds-to-local.sh"

# 只同步指定表
"$SKILL_DIR/scripts/sync-rds-to-local.sh" --tables system,user_indicator
```

如果技能安装在项目内（例如 `advance-with-ai/skills/sync-rds-mysql`），把 `SKILL_DIR` 替换为该技能目录。同步脚本不依赖仓库里是否还有一份 `scripts/sync-rds-to-local.py`。

常用参数：

- `--app-id`：应用 ID；不传时从当前项目上下文解析，与 `--app-name` 互斥
- `--app-name`：应用项目名；不传时从当前项目上下文解析
- `--env`：应用环境，可选 `dev/prod/open`，默认 `dev`；检测到 `prod` 会直接停止
- `--db`：远端数据库名；不传且应用只有一个库时自动选择，多库时必须显式指定
- `--show-context`：只解析并展示应用、环境、远端库，不读取表和数据
- `--tables`：逗号分隔，默认全部表
- `--page-size`：默认 300
- `--env-file`：本地数据库配置文件，默认当前项目根目录 `.ENV`
- `--backup-dir`：默认当前项目根目录下 `logs/rds-sync`
- `--no-backup`：跳过备份；仅在用户明确要求时使用
- `--dry-run`：只读远端表结构与数据，不写本地
- `--schema-workers`：并发读取表结构线程数，默认 3

## 脚本内容

脚本执行顺序：

1. 通过 `zancli app context` 解析应用与环境；未传参数时使用当前项目上下文，并校验用户显式指定的值。
2. 通过 `zancli rds db list` 解析远端库；单库自动选择，多库要求用户指定。
3. 通过 `zancli rds table list/schema` 拉取表清单与 DDL。
4. 通过 `zancli rds dml exec` 分页读取全量数据；用 `CAST(... AS CHAR)` 保留毫秒精度，用 `IS NULL` 掩码区分 NULL 与空字符串。
5. 备份本地现有表到 `logs/rds-sync/local-backup-<时间>.sql`。
6. 对远端存在的表执行 `DROP TABLE IF EXISTS` + `CREATE TABLE`，再批量回填数据；本地独有表保持不变。
7. 逐表校验本地行数与远端读取行数一致。

本机 Python/Node 访问局域网可能被 macOS 拦截，脚本会自动降级为 `nc` 本地端口转发，无需手工改代码。

更细的流程、失败处理和手动 env 模板见 [references/script-internals.md](references/script-internals.md)。

## 安全边界

- 只在本地开发库执行写操作，不修改远端数据库。
- 调用技能即视为本次写入授权，本地配置确定后直接执行，不做写入前确认。
- 默认必须备份；不要用 `--no-backup` 规避备份，除非用户明确同意。
- 不打印、不记录密码；手动配置必须通过临时文件传递。
- 远端返回登录失效、风控页面或非可重试错误时立即停止，不要连续重试。
- 不执行 `mvn`、编译或与本任务无关的命令。
