#!/usr/bin/env bash
# 为 WorkMind 的 AI 生成 SQL 创建专用只读 MySQL 账号 workmind_ai（由用户自己运行；可重复运行）。
#
# - 只授予 TABLES 里业务表的 SELECT（与后端 SqlGuard.ALLOWED_TABLES 一致，有单元测试校验）；
#   不授予 user 表（存 bcrypt 密码）、upload_task、wechat_transaction、inventory 等，也没有 FILE/PROCESS/SUPER 等任何其他权限。
# - 新账号的密码只在这里输入两次（不回显），写入 ~/.config/workmind/ai-db.env（权限 600），不会出现在命令行或输出里。
# - 需要 MySQL 管理员（默认 root）的密码，同样不回显；也可以事先 export MYSQL_PWD。
set -euo pipefail

DB="${WORKMIND_DB:-fininsight}"
AI_USER="workmind_ai"
AI_HOST="localhost"
TABLES="work_order"
ENV_FILE="${HOME}/.config/workmind/ai-db.env"
ADMIN_USER="${MYSQL_ADMIN_USER:-root}"

MYSQL_HOME="${MYSQL_HOME:-$HOME/opt/mysql8}"
if [ -x "$MYSQL_HOME/bin/mysql" ]; then
  MYSQL="$MYSQL_HOME/bin/mysql"
  export LD_LIBRARY_PATH="$MYSQL_HOME/lib:${LD_LIBRARY_PATH:-}"
else
  MYSQL="$(command -v mysql)" || { echo "找不到 mysql 客户端" >&2; exit 1; }
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
chmod 700 "$TMP"

# 管理员密码放进临时 defaults 文件（600），不出现在命令行/进程列表里
if [ -z "${MYSQL_PWD:-}" ]; then
  read -r -s -p "MySQL 管理员 ${ADMIN_USER} 的密码: " ADMIN_PW; echo
else
  ADMIN_PW="$MYSQL_PWD"
fi
unset MYSQL_PWD
{
  printf '[client]\nuser=%s\nhost=127.0.0.1\nport=3306\n' "$ADMIN_USER"
  printf 'password="%s"\n' "$(printf '%s' "$ADMIN_PW" | sed 's/\\/\\\\/g; s/"/\\"/g')"
} > "$TMP/admin.cnf"
chmod 600 "$TMP/admin.cnf"
unset ADMIN_PW
sql() { "$MYSQL" --defaults-extra-file="$TMP/admin.cnf" -N -B "$@"; }

sql -e "SELECT 1" >/dev/null || { echo "无法用 ${ADMIN_USER} 连接 MySQL" >&2; exit 1; }

EXISTS="$(sql -e "SELECT COUNT(*) FROM mysql.user WHERE user='${AI_USER}' AND host='${AI_HOST}'")"
SET_PASSWORD=yes
if [ "$EXISTS" != "0" ]; then
  echo "账号 ${AI_USER}@${AI_HOST} 已存在。"
  read -r -p "要重置它的密码吗？[y/N] " ans
  case "$ans" in y|Y|yes|YES) SET_PASSWORD=yes ;; *) SET_PASSWORD=no ;; esac
fi

if [ "$SET_PASSWORD" = yes ]; then
  while :; do
    read -r -s -p "为 ${AI_USER} 设置新密码: " PW1; echo
    read -r -s -p "再输入一次: " PW2; echo
    if [ -z "$PW1" ]; then echo "密码不能为空"; continue; fi
    if [ "$PW1" != "$PW2" ]; then echo "两次输入不一致，请重试"; continue; fi
    break
  done
  unset PW2
  # SQL 字符串转义（\ 和 '），经 stdin 传给 mysql，不进命令行
  PW_SQL="$(printf '%s' "$PW1" | sed "s/\\\\/\\\\\\\\/g; s/'/''/g")"
fi

{
  if [ "$EXISTS" = "0" ]; then
    echo "CREATE USER '${AI_USER}'@'${AI_HOST}' IDENTIFIED BY '${PW_SQL}' WITH MAX_USER_CONNECTIONS 5;"
  elif [ "$SET_PASSWORD" = yes ]; then
    echo "ALTER USER '${AI_USER}'@'${AI_HOST}' IDENTIFIED BY '${PW_SQL}';"
  fi
  echo "ALTER USER '${AI_USER}'@'${AI_HOST}' WITH MAX_USER_CONNECTIONS 5;"
  # 重新授权：先收回全部，再只给业务表的 SELECT
  echo "REVOKE ALL PRIVILEGES, GRANT OPTION FROM '${AI_USER}'@'${AI_HOST}';"
  for t in $TABLES; do
    echo "GRANT SELECT ON \`${DB}\`.\`${t}\` TO '${AI_USER}'@'${AI_HOST}';"
  done
} | sql
unset PW_SQL

echo "当前权限："
sql -e "SHOW GRANTS FOR '${AI_USER}'@'${AI_HOST}'"

if [ "$SET_PASSWORD" = yes ]; then
  mkdir -p "$(dirname "$ENV_FILE")"
  chmod 700 "$(dirname "$ENV_FILE")"
  ( umask 077; printf 'WORKMIND_AI_DB_PASSWORD=%q\n' "$PW1" > "$ENV_FILE" )  # %q：含空格/$ 等也能被 . 安全加载
  chmod 600 "$ENV_FILE"
  unset PW1
  echo "密码已写入 ${ENV_FILE}（权限 600）。"
fi

cat <<EOF

完成。让后端使用这个只读账号：启动后端之前先加载密码，例如在 ~/start-finance.sh 的
"nohup mvn spring-boot:run ..." 那一行之前加一行：

  set -a; . ${ENV_FILE}; set +a

然后重启后端。日志里出现 "[AI-SQL] AI 生成的 SQL 使用专用只读账号 ${AI_USER}" 即生效；
没有这一行（或文件不存在）时后端照常启动，AI 的 SQL 走主数据源 + 只读事务。
EOF
