# 脚本内部说明

## 文件位置

- 同步入口：`scripts/sync-rds-to-local.sh`（技能自带）
- 主脚本：`scripts/sync-rds-to-local.py`（技能自带）
- 手动配置辅助脚本：`scripts/run-with-credentials.sh`（技能自带）
- 本地备份：当前项目根目录下 `logs/rds-sync/local-backup-<时间>.sql`

技能自带完整同步脚本，不要求目标仓库存在 `scripts/sync-rds-to-local.py`。入口脚本只按自身目录定位 Python 文件，不切换当前工作目录；因此 `.ENV` 和备份目录默认跟随执行时的项目根目录。

主脚本的 `resolve_project_root()` 先检查当前目录是否有 `.ENV`，没有则使用 `git rev-parse --show-toplevel`；两者都不可用时使用当前目录。

## 手动配置模板

`scripts/run-with-credentials.sh` 会生成类似下面的临时文件，并通过 `--env-file` 传给主脚本：

```properties
mysql.host=<HOST>
mysql.username=<USER>
mysql.password=******
druid.datasource.url=jdbc:mysql://${mysql.host}:3306/<DB_NAME>?characterEncoding=utf8&useSSL=false&serverTimezone=Asia/Shanghai&allowPublicKeyRetrieval=true
druid.datasource.username=${mysql.username}
druid.datasource.password=${mysql.password}
```

主脚本的 `resolve_properties()` 支持最多三轮 `${...}` 占位符展开。

## 主流程

1. **上下文解析**
   - 脚本不内置任何默认应用。
   - 未传 `--app-id` / `--app-name` 时，调用 `zancli app context` 从当前项目目录解析。
   - 当前 zancli 无法自动发现环境；若未传 `--env`，会提示 `APP_CONTEXT_ENVIRONMENT_REQUIRED`，此时必须向用户询问环境后重试。
   - 用户显式指定应用时，传递对应参数，并校验返回值与指定值一致。
   - 检测到 `prod` 环境时直接停止。
   - `--show-context` 只展示解析结果，不读取表和数据。

2. **数据库解析**
   - 调用 `zancli rds db list`。
   - 应用只有一个库时自动选择。
   - 应用有多个库时要求用户通过 `--db` 指定。
   - 用户指定的 `--db` 必须存在于候选库中。

3. **读取表清单**
   - 调用 `zancli rds table list`，按 100 条分页读取全部表。
   - `--tables` 指定的表必须存在于远端清单中。

4. **读取表结构**
   - 调用 `zancli rds table schema` 获取 `CREATE TABLE` DDL。
   - 默认 3 个线程并发读取。
   - 从 DDL 解析字段名、类型、是否可空和主键，用于生成查询与插入语句。

5. **读取数据**
   - 查询格式：

     ```sql
     SELECT CAST(t.`col` AS CHAR) AS `col`,
            t.`col` IS NULL AS `__n_col`
     FROM `table` t
     ORDER BY t.`pk`
     LIMIT 300 OFFSET 0
     ```

   - `CAST AS CHAR` 避免 zancli 将 `datetime(3)` 截断到秒。
   - `IS NULL` 掩码避免把 NULL 误写成空字符串。
   - 每页通过 `zancli rds dml exec --limit 0 --confirm` 执行。
   - SQL 超过 zancli 4096 字符限制时脚本会直接报错；可尝试减小 `--page-size`，但当前 50 张表均未触发。

6. **本地备份**
   - 使用 `SHOW TABLES`、`SHOW CREATE TABLE`、`SELECT *` 生成 SQL 文本备份。
   - 备份包含本地全部表，包括远端不存在的表。
   - 使用 `logs/` 目录，已被仓库 `.gitignore` 忽略。
   - `--no-backup` 会跳过此步骤。

7. **重建与回填**
   - `SET SESSION FOREIGN_KEY_CHECKS=0`。
   - 对远端表执行 `DROP TABLE IF EXISTS`，再执行远端 DDL。
   - 按 100 行一批执行 `executemany`，每张表提交一次事务。
   - 远端不存在的本地表不会被删除。

8. **行数校验**
   - 每张表插入后执行 `SELECT COUNT(*)`，必须等于远端读取行数，否则脚本报错退出。

## 本地连接

- 主脚本先从 `.ENV` 的 `druid.datasource.url` 解析 host/port/database，从 `druid.datasource.username/password` 解析账号。
- 先尝试 Python 直连。
- 若返回 `2002/2003`（无法连接），自动启动 `nc` 双向端口转发：`nc -l 127.0.0.1 <port>` + `nc <host> <port>`。
- 其他错误（如密码错误 `1045`）不会降级，直接报错。
- 连接成功后执行 `CREATE DATABASE IF NOT EXISTS`，并切换到目标库。

## 失败处理

- `zancli login` 失效：先重新完成登录，再重跑；不要绕过上下文校验。
- 返回 `RDS_EXECUTION_FAILED` 且内容为安全中心 HTML：停止并向用户说明，不要连续重试。
- `RDS_DATABASE_AMBIGUOUS`：要求用户明确 `--db` 或 `--instance`。
- 行数不一致：检查远端是否在同步期间写入、插入是否被截断，修复后重跑。
- 本地权限不足：停止并报告具体错误，不要猜测账号或改配置。

## 约束

- 不操作远端数据库。
- 不用于生产环境。
- 不执行 `mvn` 或编译。
- 不在日志、命令回显或最终答复中输出密码。
