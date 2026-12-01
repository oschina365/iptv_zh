#!/usr/bin/env bash
# 每日本地维护脚本：先抓取生成播放列表，再做直播源健康检测。
#
# 用法:
#   bash run_daily.sh                   自动检测本地代理用于抓取，健康检测直连
#   bash run_daily.sh --no-proxy        全程直连
#   bash run_daily.sh --proxy http://127.0.0.1:33210   两步都走代理
#   bash run_daily.sh --no-health       只生成播放列表，不做健康检测
#
# 环境变量:
#   PYTHON=python3                       指定 Python 解释器
#   IPTV_PROXY=http://127.0.0.1:33210    抓取用代理（自动检测失效时使用）
#   HEALTH_ARGS="--timeout 8 --workers 24"   追加给 health_check.py 的参数
#   EXIT_DELAY=3                         结束后等待几秒再退出（0 = 立即退出）
#
# 日志写入 logs/run-YYYYmmdd-HHMMSS.log，自动只保留最近 30 份。
# 执行顺序固定为 update_playlist.py -> health_check.py；前者失败会中止，不跑后者。

set -uo pipefail

EXIT_DELAY="${EXIT_DELAY:-3}"
case "$EXIT_DELAY" in
  ''|*[!0-9]*) EXIT_DELAY=3 ;;
esac

# 防止双击运行结束时窗口一闪而过。
pause_before_exit() {
  [ "$EXIT_DELAY" -gt 0 ] || return 0
  printf '\n窗口将在 %s 秒后自动关闭（EXIT_DELAY=0 可关闭）...\n' "$EXIT_DELAY"
  sleep 10
}

finish() {
  local status="${1:-0}"
  pause_before_exit
  exit "$status"
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || finish 1
cd "$SCRIPT_DIR" || finish 1

LOG_DIR="$SCRIPT_DIR/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/run-$(date +%Y%m%d-%H%M%S)-$$.log"
PYTHON="${PYTHON:-python}"
LOG_KEEP=30

PROXY_MODE="auto"    # auto | none | explicit
PROXY_URL=""
RUN_HEALTH=1

usage() {
  cat <<'EOF'
每日本地维护：update_playlist.py -> health_check.py

用法:
  bash run_daily.sh [选项]

选项:
  --proxy URL     抓取和健康检测都走 HTTP 代理
  --no-proxy      全部直连，不使用代理
  --no-health     只生成播放列表，跳过健康检测
  -h, --help      显示帮助

环境变量:
  PYTHON           Python 解释器（默认 python）
  IPTV_PROXY       自动检测失败时使用的抓取代理
  HEALTH_ARGS      追加给 health_check.py 的参数
  EXIT_DELAY       结束后等待秒数（默认 3，0 = 立即退出）

日志: logs/run-YYYYmmdd-HHMMSS-PID.log（保留最近 30 份）
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-proxy)
      PROXY_MODE="none"
      shift
      ;;
    --proxy)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        echo "错误：--proxy 需要一个 URL，例如 --proxy http://127.0.0.1:33210" >&2
        finish 2
      fi
      PROXY_MODE="explicit"
      PROXY_URL="$2"
      shift 2
      ;;
    --proxy=*)
      PROXY_MODE="explicit"
      PROXY_URL="${1#*=}"
      shift
      ;;
    --no-health)
      RUN_HEALTH=0
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数：$1" >&2
      usage >&2
      finish 2
      ;;
  esac
done

if [ "$PROXY_MODE" = "explicit" ] && [ -z "$PROXY_URL" ]; then
  echo "错误：--proxy 的 URL 不能为空" >&2
  finish 2
fi

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

# 依次尝试常见的本地 HTTP 代理端口。
detect_proxy() {
  local port
  for port in 33210 7890 7891 7897; do
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
      printf 'http://127.0.0.1:%s\n' "$port"
      return 0
    fi
  done
  return 1
}

# 把代理地址展开成同时兼容 urllib 大小写形式的环境变量赋值。
build_proxy_env() {
  PROXY_ENV=()
  local proxy="$1"
  [ -n "$proxy" ] || return 0
  PROXY_ENV=(
    "http_proxy=$proxy"
    "https_proxy=$proxy"
    "HTTP_PROXY=$proxy"
    "HTTPS_PROXY=$proxy"
  )
}

# 执行一个步骤：同时输出到终端和日志，返回该命令的退出码。
run_step() {
  local title="$1"
  shift
  log "== $title =="
  printf '\n===== %s =====\n' "$title" >>"$LOG_FILE"
  "$@" 2>&1 | tee -a "$LOG_FILE"
  local status=${PIPESTATUS[0]}
  if [ "$status" -eq 0 ]; then
    log "完成：$title"
  else
    log "失败：$title（退出码 $status）"
  fi
  return "$status"
}

cleanup_logs() {
  local files
  files=$(ls -1t "$LOG_DIR"/run-*.log 2>/dev/null | tail -n +$((LOG_KEEP + 1)))
  [ -n "$files" ] || return 0
  while IFS= read -r file; do
    rm -f -- "$file"
  done <<<"$files"
}

# ---------------------------------------------------------------------------
# 解析代理
# ---------------------------------------------------------------------------
if [ "$PROXY_MODE" = "auto" ]; then
  if [ -n "${IPTV_PROXY:-}" ]; then
    PROXY_URL="$IPTV_PROXY"
  elif detected=$(detect_proxy); then
    PROXY_URL="$detected"
  fi
fi
if [ "$PROXY_MODE" = "none" ]; then
  PROXY_URL=""
fi

UPDATE_PROXY="$PROXY_URL"
HEALTH_PROXY=""
# 只有显式 --proxy 时健康检测才走代理；自动检测到的代理仅用于抓取，
# 避免代理出口影响各直播源的可达性判断。
if [ "$PROXY_MODE" = "explicit" ]; then
  HEALTH_PROXY="$PROXY_URL"
fi

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "错误：找不到 Python 解释器 '$PYTHON'，可用 PYTHON 环境变量指定。" >&2
  finish 127
fi

log "脚本目录：$SCRIPT_DIR"
log "日志文件：$LOG_FILE"
log "Python：$("$PYTHON" --version 2>&1)"
log "执行顺序：update_playlist.py -> health_check.py"

# ---------------------------------------------------------------------------
# 步骤 1：生成播放列表
# ---------------------------------------------------------------------------
build_proxy_env "$UPDATE_PROXY"
if [ "${#PROXY_ENV[@]}" -gt 0 ]; then
  log "抓取使用代理：$UPDATE_PROXY"
  run_step "生成播放列表（update_playlist.py）" env "${PROXY_ENV[@]}" "$PYTHON" update_playlist.py
else
  log "抓取直连（未使用代理）"
  run_step "生成播放列表（update_playlist.py）" "$PYTHON" update_playlist.py
fi || {
  status=$?
  log "列表生成失败，跳过健康检测。"
  cleanup_logs
  finish "$status"
}

# ---------------------------------------------------------------------------
# 步骤 2：健康检测
# ---------------------------------------------------------------------------
if [ "$RUN_HEALTH" -eq 1 ]; then
  HEALTH_EXTRA=()
  if [ -n "${HEALTH_ARGS:-}" ]; then
    read -r -a HEALTH_EXTRA <<<"$HEALTH_ARGS"
  fi
  HEALTH_CMD=("$PYTHON" "health_check.py")
  if [ "${#HEALTH_EXTRA[@]}" -gt 0 ]; then
    HEALTH_CMD+=("${HEALTH_EXTRA[@]}")
  fi

  build_proxy_env "$HEALTH_PROXY"
  if [ "${#PROXY_ENV[@]}" -gt 0 ]; then
    log "健康检测使用代理：$HEALTH_PROXY"
    run_step "健康检测（health_check.py）" env "${PROXY_ENV[@]}" "${HEALTH_CMD[@]}"
  else
    log "健康检测直连"
    run_step "健康检测（health_check.py）" "${HEALTH_CMD[@]}"
  fi || {
    status=$?
    log "健康检测失败（网络故障时会拒绝写入，保护现有列表）。"
    cleanup_logs
    finish "$status"
  }
else
  log "已按 --no-health 跳过健康检测。"
fi

cleanup_logs
log "全部完成。"
finish 0
