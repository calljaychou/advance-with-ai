#!/usr/bin/env bash
set -euo pipefail

: "${MYSQL_HOST:?请设置 MYSQL_HOST}"
: "${MYSQL_USER:?请设置 MYSQL_USER}"
: "${MYSQL_DATABASE:?请设置 MYSQL_DATABASE}"

mysql_port="${MYSQL_PORT:-3306}"
mysql_password="${MYSQL_PASSWORD:-}"

if [[ -z "$mysql_password" ]]; then
  read -r -s -p "MySQL password: " mysql_password
  echo
fi

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sync_script="$script_dir/sync-rds-to-local.sh"
if [[ ! -f "$sync_script" ]]; then
  echo "未找到同步脚本：$sync_script" >&2
  echo "请确认技能目录下的 scripts/sync-rds-to-local.sh 存在。" >&2
  exit 1
fi

temp_env="$(mktemp "${TMPDIR:-/tmp}/rds-sync-env.XXXXXX")"
cleanup() {
  rm -f "$temp_env"
}
trap cleanup EXIT INT TERM
chmod 600 "$temp_env"

cat >"$temp_env" <<EOF
mysql.host=${MYSQL_HOST}
mysql.username=${MYSQL_USER}
mysql.password=${mysql_password}
druid.datasource.url=jdbc:mysql://\${mysql.host}:${mysql_port}/${MYSQL_DATABASE}?characterEncoding=utf8&useSSL=false&serverTimezone=Asia/Shanghai&allowPublicKeyRetrieval=true
druid.datasource.username=\${mysql.username}
druid.datasource.password=\${mysql.password}
EOF

bash "$sync_script" --env-file "$temp_env" "$@"
