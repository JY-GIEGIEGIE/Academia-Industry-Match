#!/usr/bin/env bash
# 日常三种验证的统一入口：容器内跑 pytest、跑开发库 v1 断言、跑仓库卫生检查。
# 命令本体只存在这里，协作文件与文档只指向本脚本；改参数先改这里。
#
# 用法: scripts/dev/test.sh [pytest|db|hygiene] [选项]
# 无参数等价于 pytest，退出码原样透传。
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/../.." && pwd)

DEFAULT_DB_NAME=s2_mvp_20261125
DOCKER_BIN=${DOCKER_BIN:-docker}

die() {
  printf 'test.sh: %s\n' "$*" >&2
  exit 2
}

usage() {
  cat <<EOF
用法: scripts/dev/test.sh [pytest|db|hygiene] [选项]

  pytest（默认）  在 api 容器里跑 pytest：挂载当前源码到 /app，
                  注入 DATABASE_URL（默认库 $DEFAULT_DB_NAME）。
                  额外参数原样传给 pytest，例如 test.sh pytest -k auth
  db              在 api 容器里跑开发库 v1 断言（--expect-v1）。
                  默认库 $DEFAULT_DB_NAME，用 --db-name 覆盖
  hygiene         直接调 scripts/repo_hygiene_check.py（行尾 + 旧口径，CI 同款）

可选环境变量:
  DEV_DB_NAME        未用 --db-name 时 db 子命令（以及 pytest 的 DATABASE_URL）的默认库名
  POSTGRES_USER      DSN 用户名，默认从 .env 读，再退到 aim
  POSTGRES_PASSWORD  DSN 密码，默认从 .env 读，再退到 change-me-local-dev
  DOCKER_BIN         docker 可执行文件，默认 docker
  PYTHON_BIN         跑 hygiene 的 python，默认 python 或 python3

示例:
  scripts/dev/test.sh                     # 跑全部 pytest
  scripts/dev/test.sh pytest tests/test_dev_scripts.py -q
  scripts/dev/test.sh db --db-name s2_scratch_20261201
  scripts/dev/test.sh hygiene
EOF
}

# hygiene 与 DSN 拼装都要一个宿主机 python；优先 PYTHON_BIN，再 python/python3。
python_bin() {
  local py=${PYTHON_BIN:-}
  if [[ -z $py ]]; then
    if command -v python >/dev/null 2>&1; then
      py=python
    elif command -v python3 >/dev/null 2>&1; then
      py=python3
    else
      die "找不到 python；用 PYTHON_BIN=/path/to/python 指定"
    fi
  fi
  printf '%s\n' "$py"
}

# Git Bash 里容器需要 Windows 路径（pwd -W）；Linux 上 pwd -W 会失败，退回 pwd -P。
host_path() {
  local win
  if win=$(pwd -W 2>/dev/null) && [[ -n $win ]]; then
    printf '%s\n' "$win"
  else
    pwd -P
  fi
}

# 读 .env 的一行，与 docker compose 的插值口径保持一致；缺失时返回空。
dotenv_value() {
  local key=$1 line
  [[ -f $REPO_ROOT/.env ]] || return 0
  line=$(grep -E "^[[:space:]]*${key}[[:space:]]*=" "$REPO_ROOT/.env" | tail -n 1 || true)
  [[ -n $line ]] || return 0
  line=${line#*=}
  line=${line%$'\r'}
  line=${line#\"}; line=${line%\"}
  line=${line#\'}; line=${line%\'}
  printf '%s\n' "$line"
}

default_db_name() {
  local name=${DEV_DB_NAME:-$(dotenv_value DEV_DB_NAME)}
  printf '%s\n' "${name:-$DEFAULT_DB_NAME}"
}

# 容器内的 db 主机名固定为 db；不接受裸 DSN，使用者只需给库名。
# 用户名与密码可能含 @ : / 等 URL 保留字符，交给 urllib 百分号编码，
# 否则 `p@ss` 会被解析成 host 的一部分。
build_dsn() {
  local db_name=$1 user pass
  user=${POSTGRES_USER:-$(dotenv_value POSTGRES_USER)}
  user=${user:-aim}
  pass=${POSTGRES_PASSWORD:-$(dotenv_value POSTGRES_PASSWORD)}
  pass=${pass:-change-me-local-dev}
  "$(python_bin)" - "$user" "$pass" "$db_name" <<'PY'
import sys
from urllib.parse import quote

user, password, db_name = sys.argv[1:4]
print(
    f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}"
    f"@db:5432/{quote(db_name, safe='')}"
)
PY
}

compose_run() {
  (
    cd "$REPO_ROOT"
    # MSYS 会把 /app 之类改写成 Windows 路径，必须关掉转换。
    MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' "$DOCKER_BIN" compose run --rm --no-deps \
      -v "$(host_path):/app" -w /app "$@"
  )
}

cmd_pytest() {
  local db_name dsn
  db_name=$(default_db_name)
  # 先赋值再传参：写在 -e "..." 里时，$(...) 失败会被命令替换吞掉，
  # set -e 管不到，容器会带着空 DSN 起来。
  dsn=$(build_dsn "$db_name")
  compose_run -e "DATABASE_URL=$dsn" api python -m pytest -q "$@"
}

cmd_db() {
  local db_name
  db_name=$(default_db_name)
  while [[ $# -gt 0 ]]; do
    case $1 in
      --db-name)
        [[ $# -ge 2 ]] || die "--db-name 需要一个库名"
        db_name=$2
        shift 2
        ;;
      --db-name=*)
        db_name=${1#*=}
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        # 不回显原始参数：它可能是一整条带密码的 DSN。
        die "db 子命令只接受 --db-name NAME；不接受裸 DSN"
        ;;
    esac
  done
  [[ $db_name =~ ^[A-Za-z0-9_]+$ ]] || die "库名只允许字母、数字与下划线: $db_name"
  # 只传 --dsn：脚本以它为准，同时注入 DATABASE_URL 是死参数。
  local dsn
  dsn=$(build_dsn "$db_name")
  compose_run api python scripts/dev/check_dev_db.py --expect-v1 --dsn "$dsn"
}

cmd_hygiene() {
  ( cd "$REPO_ROOT" && "$(python_bin)" scripts/repo_hygiene_check.py "$@" )
}

main() {
  case ${1-} in
    ''|pytest)
      [[ $# -gt 0 ]] && shift
      cmd_pytest "$@"
      ;;
    db)
      shift
      cmd_db "$@"
      ;;
    hygiene)
      shift
      cmd_hygiene "$@"
      ;;
    -h|--help|help)
      usage
      ;;
    *)
      printf 'test.sh: 未知子命令: %s\n\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
}

main "$@"
