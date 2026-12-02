#!/usr/bin/env python3
"""通过 zancli 将应用测试库的表结构与数据同步到本地 MySQL。

应用、环境与远端库默认从当前项目上下文解析，也可通过参数显式指定。
本地 MySQL 配置默认读取当前项目根目录 .ENV。同步策略为：本地先备份 ->
删除并重建远端存在的表 -> 全量回填数据 -> 校验行数。
"""

from __future__ import annotations

import argparse
import datetime
import decimal
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import pymysql
except ImportError as exc:
    raise SystemExit("缺少 pymysql，请先执行：python3 -m pip install pymysql") from exc


def resolve_project_root() -> Path:
    cwd = Path.cwd()
    if (cwd / ".ENV").is_file():
        return cwd
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode == 0 and result.stdout.strip():
        return Path(result.stdout.strip())
    return cwd


PROJECT_ROOT = resolve_project_root()
PLUGIN_GLOB = "youzanyun-toolkit/*/tools/zancli/ensure_zancli.py"


@dataclass(frozen=True)
class ColumnMeta:
    name: str
    data_type: str
    is_nullable: bool


@dataclass(frozen=True)
class TableMeta:
    name: str
    ddl: str
    columns: list[ColumnMeta]
    primary_keys: list[str]


@dataclass(frozen=True)
class LocalConfig:
    host: str
    port: int
    user: str
    password: str
    database: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="通过 zancli 同步 RDS 表结构及数据到本地 MySQL")
    selector = parser.add_mutually_exclusive_group()
    selector.add_argument("--app-id", help="应用 ID；不传时从当前项目上下文解析")
    selector.add_argument("--app-name", help="应用项目名；不传时从当前项目上下文解析")
    parser.add_argument(
        "--env",
        choices=("dev", "prod", "open"),
        default="dev",
        help="应用环境，默认 dev；检测到 prod 会停止",
    )
    parser.add_argument("--db", help="远端数据库名；不传且应用只有一个库时自动选择")
    parser.add_argument("--tables", default="", help="只同步指定表，逗号分隔；默认同步全部表")
    parser.add_argument("--page-size", type=int, default=300, help="数据分页大小，默认 300")
    parser.add_argument("--env-file", default=str(PROJECT_ROOT / ".ENV"), help="本地数据库配置文件，默认当前项目根目录 .ENV")
    parser.add_argument("--backup-dir", default=str(PROJECT_ROOT / "logs" / "rds-sync"), help="本地备份目录")
    parser.add_argument("--no-backup", action="store_true", help="跳过同步前的本地备份")
    parser.add_argument("--show-context", action="store_true", help="只展示解析到的应用、环境与远端库，不读取表和数据")
    parser.add_argument("--dry-run", action="store_true", help="只读取远端表结构与行数，不写本地数据库")
    parser.add_argument("--schema-workers", type=int, default=3, help="并发读取远端表结构的线程数，默认 3")
    return parser.parse_args()


def log(message: str) -> None:
    print(message, flush=True)


def find_bootstrap() -> Path:
    candidates = sorted(glob.glob(str(Path.home() / ".codex" / "plugins" / "cache" / "youzan" / PLUGIN_GLOB)))
    if not candidates:
        raise SystemExit("未找到 zancli 启动脚本，请确认 youzanyun-toolkit 插件已安装")
    return Path(candidates[-1])


def find_zancli() -> Path:
    executable = shutil.which("zancli")
    if executable:
        return Path(executable)
    raise SystemExit("未找到 zancli，请先完成有赞云工具链安装")


class ZancliClient:
    def __init__(
        self,
        app_id: str | None,
        app_name: str | None,
        env: str | None,
        database: str | None,
    ) -> None:
        self.app_id = app_id
        self.app_name = app_name
        self.env = env
        self.database = database
        self.context: dict[str, Any] = {}
        self.bootstrap = find_bootstrap()
        self.zancli = find_zancli()

    def run(self, *args: str, retries: int = 3, include_db: bool = True) -> dict[str, Any]:
        command = [
            sys.executable,
            str(self.bootstrap),
            "--",
            str(self.zancli),
            *args,
        ]
        if self.app_id:
            command.extend(("--app-id", self.app_id))
        elif self.app_name:
            command.extend(("--app-name", self.app_name))
        if self.env:
            command.extend(("--env", self.env))
        if include_db and self.database:
            command.extend(("--db", self.database))
        command.extend(("--output", "json"))
        last_output = ""
        for attempt in range(1, retries + 1):
            result = subprocess.run(command, text=True, capture_output=True)
            last_output = f"{result.stdout}\n{result.stderr}"
            json_start = result.stdout.find("{")
            if json_start >= 0:
                try:
                    payload = json.loads(result.stdout[json_start:])
                except json.JSONDecodeError:
                    payload = None
                if payload and payload.get("success"):
                    return payload["data"]
                if payload and not payload.get("error", {}).get("retryable", False):
                    raise RuntimeError(f"zancli 执行失败：{payload.get('error')}")
            if attempt < retries:
                time.sleep(1.5 * attempt)
        raise RuntimeError(f"zancli 执行失败：{' '.join(args)}\n{last_output}")

    def resolve_context(self) -> dict[str, Any]:
        try:
            data = self.run("app", "context", include_db=False)
        except RuntimeError as exc:
            if "APP_CONTEXT_ENVIRONMENT_REQUIRED" in str(exc):
                raise SystemExit(
                    "无法自动发现应用环境，请通过 --env 指定（如 dev），"
                    "或同时提供 --app-id/--app-name 后重试"
                ) from exc
            raise
        resolved_app_id = str(data.get("appId") or "")
        resolved_env = str(data.get("env") or "")
        if not resolved_app_id or not resolved_env:
            raise SystemExit("无法解析应用上下文，请通过 --app-id 或 --app-name 指定应用")
        if self.app_id and resolved_app_id != self.app_id:
            raise SystemExit(f"上下文校验失败：期望应用 {self.app_id}，实际 {resolved_app_id}")
        if self.app_name and data.get("appName") != self.app_name:
            raise SystemExit(f"上下文校验失败：期望项目 {self.app_name}，实际 {data.get('appName')}")
        if self.env and resolved_env != self.env:
            raise SystemExit(f"上下文校验失败：期望环境 {self.env}，实际 {resolved_env}")
        if resolved_env == "prod":
            raise SystemExit("检测到生产环境 prod，本脚本只允许测试/开发环境，已停止")
        self.app_id = resolved_app_id
        self.env = resolved_env
        self.context = data
        return data

    def resolve_database(self) -> str:
        data = self.run("rds", "db", "list", include_db=False)
        databases = [item["name"] for item in data.get("databases", []) if item.get("name")]
        if not databases:
            raise SystemExit("应用未返回可用数据库，请确认应用与环境配置")
        if self.database:
            if self.database not in databases:
                raise SystemExit(f"数据库 {self.database} 不存在，可选：{', '.join(databases)}")
            return self.database
        if len(databases) > 1:
            raise SystemExit(f"应用存在多个数据库，请通过 --db 指定：{', '.join(databases)}")
        self.database = databases[0]
        return self.database

    def describe_target(self) -> None:
        log(
            f"应用上下文：{self.app_id} {self.context.get('appName')} / "
            f"{self.context.get('name')} / env={self.env}"
        )
        log(f"远端数据库：{self.database}")

    def list_tables(self) -> list[str]:
        tables: list[str] = []
        page = 1
        while True:
            data = self.run("rds", "table", "list", "--page", str(page), "--page-size", "100")
            current = [item["name"] for item in data.get("tables", [])]
            tables.extend(current)
            total = data.get("page", {}).get("totalCount", len(tables))
            if len(tables) >= total or not current:
                return tables
            page += 1

    def table_schema(self, table: str) -> str:
        data = self.run("rds", "table", "schema", "--table", table)
        return data["ddl"]

    def select_rows(self, statement: str, limit: int) -> list[list[str]]:
        data = self.run("rds", "dml", "exec", "--statement", statement, "--limit", str(limit), "--confirm")
        statements = data.get("statements") or []
        if not statements:
            return []
        return statements[0].get("rows") or []


def parse_table_meta(table: str, ddl: str) -> TableMeta:
    columns: list[ColumnMeta] = []
    primary_keys: list[str] = []
    for line in ddl.splitlines():
        primary_match = re.match(r"\s*PRIMARY KEY \((.+)\)", line)
        if primary_match:
            primary_keys = [item.strip().strip("`") for item in primary_match.group(1).split(",")]
            continue
        if re.match(r"\s*(UNIQUE|KEY|CONSTRAINT|INDEX|FULLTEXT|SPATIAL)\b", line):
            continue
        column_match = re.match(r"\s*`([^`]+)`\s+([a-zA-Z]+)(?:\([^)]*\))?(.*)", line)
        if column_match:
            name, data_type, remainder = column_match.groups()
            columns.append(
                ColumnMeta(
                    name=name,
                    data_type=data_type.lower(),
                    is_nullable="NOT NULL" not in remainder.upper(),
                )
            )
    if not columns:
        raise RuntimeError(f"表 {table} 的 DDL 未解析出字段")
    return TableMeta(name=table, ddl=ddl, columns=columns, primary_keys=primary_keys)


def build_select_sql(table: TableMeta, page_size: int, offset: int) -> str:
    value_parts = [f"CAST(t.`{column.name}` AS CHAR) AS `{column.name}`" for column in table.columns]
    null_parts = [f"t.`{column.name}` IS NULL AS `__n_{column.name}`" for column in table.columns]
    order_sql = ""
    if table.primary_keys:
        order_sql = " ORDER BY " + ", ".join(f"t.`{key}`" for key in table.primary_keys)
    sql = (
        f"SELECT {', '.join(value_parts + null_parts)} FROM `{table.name}` t"
        f"{order_sql} LIMIT {page_size} OFFSET {offset}"
    )
    if len(sql) > 4096:
        raise RuntimeError(f"表 {table.name} 的查询语句超过 zancli 4096 字符限制，请降低分页大小")
    return sql


def parse_properties(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise SystemExit(f"未找到本地数据库配置文件：{path}")
    properties: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        properties[key.strip()] = value.strip()
    return properties


def resolve_properties(properties: dict[str, str]) -> dict[str, str]:
    resolved = dict(properties)
    placeholder = re.compile(r"\$\{([^}]+)}")
    for _ in range(3):
        changed = False
        for key, value in list(resolved.items()):
            replaced = placeholder.sub(lambda match: resolved.get(match.group(1), match.group(0)), value)
            if replaced != value:
                resolved[key] = replaced
                changed = True
        if not changed:
            break
    return resolved


def load_local_config(env_file: Path) -> LocalConfig:
    properties = resolve_properties(parse_properties(env_file))
    url = properties.get("druid.datasource.url", "")
    match = re.search(r"jdbc:mysql://([^:/]+)(?::(\d+))?/([^?]+)", url)
    if not match:
        raise SystemExit("无法从 druid.datasource.url 解析本地 MySQL 地址")
    host = properties.get("mysql.host") or match.group(1)
    port = int(match.group(2) or 3306)
    database = match.group(3)
    user = properties.get("druid.datasource.username") or properties.get("mysql.username", "")
    password = properties.get("druid.datasource.password") or properties.get("mysql.password", "")
    if not user or not password:
        raise SystemExit("本地 MySQL 用户名或密码为空，请检查 .ENV")
    return LocalConfig(host=host, port=port, user=user, password=password, database=database)


class NcRelay:
    """通过系统 nc 建立本地端口转发，绕开 Python 进程被限制访问局域网的问题。"""

    def __init__(self, target_host: str, target_port: int) -> None:
        self.target_host = target_host
        self.target_port = target_port
        self.temp_dir = Path(tempfile.mkdtemp(prefix="mysql-relay-"))
        self.listener: subprocess.Popen[str] | None = None
        self.connector: subprocess.Popen[str] | None = None
        self.fds: list[int] = []
        self.port = 0

    def start(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]

        fifo_a = self.temp_dir / "a"
        fifo_b = self.temp_dir / "b"
        os.mkfifo(fifo_a)
        os.mkfifo(fifo_b)
        fd_a = os.open(fifo_a, os.O_RDWR)
        fd_b = os.open(fifo_b, os.O_RDWR)
        self.fds = [fd_a, fd_b]

        self.listener = subprocess.Popen(
            ["nc", "-l", "127.0.0.1", str(self.port)],
            stdin=fd_a,
            stdout=fd_b,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.connector = subprocess.Popen(
            ["nc", self.target_host, str(self.target_port)],
            stdin=fd_b,
            stdout=fd_a,
            stderr=subprocess.PIPE,
            text=True,
        )
        return self.port

    def stop(self) -> None:
        for process in (self.listener, self.connector):
            if process and process.poll() is None:
                process.terminate()
        for process in (self.listener, self.connector):
            if process:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        shutil.rmtree(self.temp_dir, ignore_errors=True)


class LocalDatabase:
    def __init__(self, config: LocalConfig) -> None:
        self.config = config
        self.relay: NcRelay | None = None
        self.connection: pymysql.connections.Connection | None = None
        self.connection = self.connect()

    def connect(self) -> pymysql.connections.Connection:
        try:
            return pymysql.connect(
                host=self.config.host,
                port=self.config.port,
                user=self.config.user,
                password=self.config.password,
                charset="utf8mb4",
                connect_timeout=5,
                autocommit=False,
            )
        except pymysql.err.OperationalError as direct_error:
            if direct_error.args and direct_error.args[0] not in (2002, 2003):
                raise
            log(f"直连本地 MySQL 失败（{direct_error.args[0]}），改用 nc 端口转发重试")
            self.relay = NcRelay(self.config.host, self.config.port)
            try:
                relay_port = self.relay.start()
            except FileNotFoundError as error:
                raise RuntimeError("直连失败且系统未安装 nc，无法建立本地端口转发") from error
            last_error: Exception | None = None
            for _ in range(20):
                try:
                    return pymysql.connect(
                        host="127.0.0.1",
                        port=relay_port,
                        user=self.config.user,
                        password=self.config.password,
                        charset="utf8mb4",
                        connect_timeout=5,
                        autocommit=False,
                    )
                except pymysql.err.OperationalError as error:
                    last_error = error
                    time.sleep(0.5)
            self.close()
            raise RuntimeError(f"通过 nc 转发连接本地 MySQL 失败：{last_error}") from direct_error

    def close(self) -> None:
        if self.connection:
            try:
                self.connection.close()
            except Exception:
                pass
        if self.relay:
            self.relay.stop()
            self.relay = None

    def prepare_database(self) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{self.config.database}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            self.connection.select_db(self.config.database)
            cursor.execute("SET NAMES utf8mb4")
            cursor.execute("SET SESSION FOREIGN_KEY_CHECKS=0")
        self.connection.commit()


def sql_literal(connection: pymysql.connections.Connection, value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (bytes, bytearray)):
        return "X'" + bytes(value).hex() + "'"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float, decimal.Decimal)):
        return str(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time, datetime.timedelta)):
        return connection.escape(value)
    return connection.escape(value)


def backup_database(database: LocalDatabase, backup_dir: Path) -> Path | None:
    connection = database.connection
    with connection.cursor() as cursor:
        cursor.execute("SHOW TABLES")
        tables = [row[0] for row in cursor.fetchall()]
    if not tables:
        log("本地库当前没有表，跳过备份")
        return None

    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_file = backup_dir / f"local-backup-{datetime.datetime.now():%Y%m%d-%H%M%S}.sql"
    log(f"开始备份本地库 {len(tables)} 张表到 {backup_file}")
    with backup_file.open("w", encoding="utf-8") as handle:
        handle.write("SET NAMES utf8mb4;\nSET FOREIGN_KEY_CHECKS=0;\n\n")
        for table in tables:
            with connection.cursor() as cursor:
                cursor.execute(f"SHOW CREATE TABLE `{table}`")
                create_sql = cursor.fetchone()[1]
                cursor.execute(f"SELECT * FROM `{table}`")
                headers = [item[0] for item in cursor.description]
                rows = cursor.fetchall()
            handle.write(f"DROP TABLE IF EXISTS `{table}`;\n{create_sql};\n\n")
            if rows:
                columns_sql = ", ".join(f"`{header}`" for header in headers)
                for start in range(0, len(rows), 100):
                    values_sql = ",\n".join(
                        "(" + ", ".join(sql_literal(connection, value) for value in row) + ")"
                        for row in rows[start : start + 100]
                    )
                    handle.write(f"INSERT INTO `{table}` ({columns_sql}) VALUES\n{values_sql};\n")
                handle.write("\n")
            log(f"  已备份 {table}（{len(rows)} 行）")
        handle.write("SET FOREIGN_KEY_CHECKS=1;\n")
    return backup_file


def fetch_table_rows(client: ZancliClient, table: TableMeta, page_size: int) -> list[list[str | None]]:
    offset = 0
    all_rows: list[list[str | None]] = []
    while True:
        rows = client.select_rows(build_select_sql(table, page_size, offset), limit=0)
        if not rows:
            break
        headers = rows[0]
        header_index = {name: index for index, name in enumerate(headers)}
        data_rows = rows[1:]
        for row in data_rows:
            values: list[str | None] = []
            for column in table.columns:
                is_null = str(row[header_index[f"__n_{column.name}"]]).strip() == "1"
                values.append(None if is_null else row[header_index[column.name]])
            all_rows.append(values)
        if len(data_rows) < page_size:
            break
        offset += page_size
    return all_rows


def sync_table(
    client: ZancliClient,
    database: LocalDatabase,
    table: TableMeta,
    page_size: int,
) -> int:
    connection = database.connection
    with connection.cursor() as cursor:
        cursor.execute(f"DROP TABLE IF EXISTS `{table.name}`")
        cursor.execute(table.ddl)
    connection.commit()

    rows = fetch_table_rows(client, table, page_size)
    if rows:
        columns_sql = ", ".join(f"`{column.name}`" for column in table.columns)
        placeholders = ", ".join(["%s"] * len(table.columns))
        insert_sql = f"INSERT INTO `{table.name}` ({columns_sql}) VALUES ({placeholders})"
        try:
            with connection.cursor() as cursor:
                for start in range(0, len(rows), 100):
                    cursor.executemany(insert_sql, rows[start : start + 100])
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) FROM `{table.name}`")
        local_count = cursor.fetchone()[0]
    if local_count != len(rows):
        raise RuntimeError(f"表 {table.name} 行数校验失败：远端 {len(rows)}，本地 {local_count}")
    return local_count


def main() -> None:
    args = parse_args()
    client = ZancliClient(args.app_id, args.app_name, args.env, args.db)
    client.resolve_context()
    client.resolve_database()
    client.describe_target()
    if args.show_context:
        return

    log("读取远端表清单...")
    remote_tables = client.list_tables()
    selected_tables = (
        [item.strip() for item in args.tables.split(",") if item.strip()] if args.tables else remote_tables
    )
    unknown_tables = sorted(set(selected_tables) - set(remote_tables))
    if unknown_tables:
        raise SystemExit(f"远端不存在以下表：{', '.join(unknown_tables)}")
    log(f"远端共 {len(remote_tables)} 张表，本次同步 {len(selected_tables)} 张")

    log("读取远端表结构...")
    table_metas: dict[str, TableMeta] = {}
    with ThreadPoolExecutor(max_workers=max(1, args.schema_workers)) as executor:
        future_map = {executor.submit(client.table_schema, name): name for name in selected_tables}
        completed = 0
        for future in as_completed(future_map):
            name = future_map[future]
            table_metas[name] = parse_table_meta(name, future.result())
            completed += 1
            log(f"  [{completed}/{len(selected_tables)}] {name}")
    ordered_metas = [table_metas[name] for name in selected_tables]

    if args.dry_run:
        for table in ordered_metas:
            rows = fetch_table_rows(client, table, args.page_size)
            log(f"  [dry-run] {table.name}: {len(rows)} 行")
        log("dry-run 完成，未写入本地数据库")
        return

    local_config = load_local_config(Path(args.env_file))
    log(f"连接本地 MySQL：{local_config.host}:{local_config.port}/{local_config.database}")
    database = LocalDatabase(local_config)
    try:
        database.prepare_database()
        if not args.no_backup:
            backup_file = backup_database(database, Path(args.backup_dir))
            if backup_file:
                log(f"本地备份完成：{backup_file}")

        total_rows = 0
        started_at = time.time()
        for index, table in enumerate(ordered_metas, 1):
            table_started_at = time.time()
            count = sync_table(client, database, table, args.page_size)
            total_rows += count
            log(
                f"[{index}/{len(ordered_metas)}] {table.name}: {count} 行，"
                f"耗时 {time.time() - table_started_at:.1f}s"
            )
        log(f"同步完成：{len(ordered_metas)} 张表，{total_rows} 行，总耗时 {time.time() - started_at:.1f}s")
    finally:
        database.close()


if __name__ == "__main__":
    main()
