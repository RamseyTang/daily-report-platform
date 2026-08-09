#!/bin/bash
# A股每日资讯投资报告平台 - 一键启动脚本
# 前端: http://localhost:5173（手机端建议通过远程桌面访问 Mac 浏览器）
# 后端: http://localhost:8000
# API Docs: http://localhost:8000/docs

set -u
cd "$(dirname "$0")"

# 优雅终止：先 SIGTERM，等若干秒，仍在再 SIGKILL。仅按 PID 文件停止本脚本启动的进程。
PID_DIR=".run"
mkdir -p "$PID_DIR"
BACKEND_PID_FILE="$PID_DIR/backend.pid"
FRONTEND_PID_FILE="$PID_DIR/frontend.pid"
BACKEND_PID=""
FRONTEND_PID=""
CLEANED_UP=0

graceful_stop() {
    local pid="$1"
    local label="$2"
    local timeout="${3:-8}"
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
        return 0
    fi
    echo "[*] 停止 $label (PID $pid)..."
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 "$timeout"); do
        if ! kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
        sleep 1
    done
    echo "[!] $label 未在 ${timeout}s 内退出，发送 SIGKILL"
    kill -KILL "$pid" 2>/dev/null || true
}

stop_pid_file() {
    local f="$1"
    local label="$2"
    if [ -f "$f" ]; then
        graceful_stop "$(cat "$f" 2>/dev/null)" "$label"
        rm -f "$f"
    fi
}

cleanup() {
    local exit_code="${1:-0}"
    if [ "$CLEANED_UP" -eq 1 ]; then
        exit "$exit_code"
    fi
    CLEANED_UP=1
    echo
    echo "[*] 正在停止本次启动的服务..."
    graceful_stop "$FRONTEND_PID" "frontend"
    graceful_stop "$BACKEND_PID" "backend"
    rm -f "$BACKEND_PID_FILE" "$FRONTEND_PID_FILE"
    echo "[+] 已停止"
    exit "$exit_code"
}

trap 'cleanup 0' INT TERM

# ── 清理上一次自启的进程（仅按 PID 文件，不动其他端口占用者）──
echo "[*] 清理上一次启动的进程（如有）..."
stop_pid_file "$BACKEND_PID_FILE" "backend"
stop_pid_file "$FRONTEND_PID_FILE" "frontend"

# 端口占用预检：仅提示，不强杀。如需手动释放，按提示自行处理。
for port in 8000 5173; do
    holders=$(lsof -ti tcp:"$port" 2>/dev/null || true)
    if [ -n "$holders" ]; then
        echo "[!] 端口 $port 仍被进程占用：$holders"
        echo "    若是上次未清理的本项目进程，请手动 kill；非本项目进程不要随意 kill。"
        echo "    强制释放命令（自行确认安全）：lsof -ti tcp:$port | xargs kill"
        exit 1
    fi
done

# ── 后端准备 ──
echo "[*] 检查后端环境..."
cd backend

mkdir -p data legacy/data legacy/output

if [ ! -x ".venv/bin/python" ]; then
    echo "[*] 创建虚拟环境..."
    python3 -m venv .venv
fi
VENV_PYTHON="$PWD/.venv/bin/python"

# 不 source activate：项目目录移动后，activate 仍可能保留旧的绝对路径。
# 已安装依赖先用本地索引检查，避免每次启动都依赖网络。
if "$VENV_PYTHON" -m pip install --dry-run --no-index -q -r requirements.txt; then
    echo "[+] 后端依赖已满足"
elif ! "$VENV_PYTHON" -m pip install -q -r requirements.txt; then
    echo "[!] 后端依赖安装失败，启动终止。"
    cleanup 1
fi

# ── 启动后端 ──
# 默认仅本机访问；需要传统局域网访问时必须显式传 BIND_HOST=0.0.0.0。
BIND_HOST="${BIND_HOST:-127.0.0.1}"
export TRIGGER_MONITOR_ENABLED="${TRIGGER_MONITOR_ENABLED:-1}"
export TRIGGER_MONITOR_INTERVAL_SEC="${TRIGGER_MONITOR_INTERVAL_SEC:-60}"
export DAILY_KLINE_SYNC_ENABLED="${DAILY_KLINE_SYNC_ENABLED:-1}"
export DAILY_KLINE_SYNC_AFTER="${DAILY_KLINE_SYNC_AFTER:-15:30}"
export DAILY_KLINE_FACTOR_WARMUP_ENABLED="${DAILY_KLINE_FACTOR_WARMUP_ENABLED:-1}"
export FACTOR_REMOTE_BUDGET_SECONDS="${FACTOR_REMOTE_BUDGET_SECONDS:-90}"
BACKEND_READY_TIMEOUT_SEC="${BACKEND_READY_TIMEOUT_SEC:-1800}"
if [ "$BIND_HOST" = "0.0.0.0" ]; then
    echo "[!] BIND_HOST=0.0.0.0：服务暴露在局域网，请确保 ADMIN_TOKEN 已设置"
fi
echo "[*] 盘中待触发监控: TRIGGER_MONITOR_ENABLED=$TRIGGER_MONITOR_ENABLED interval=${TRIGGER_MONITOR_INTERVAL_SEC}s"
echo "[*] 收盘日K增量同步: DAILY_KLINE_SYNC_ENABLED=$DAILY_KLINE_SYNC_ENABLED after=$DAILY_KLINE_SYNC_AFTER"
echo "[*] 收盘因子预热: enabled=$DAILY_KLINE_FACTOR_WARMUP_ENABLED budget=${FACTOR_REMOTE_BUDGET_SECONDS}s"
echo "[*] 启动后端 (绑定 $BIND_HOST:8000)..."
# 不使用 --reload：其重载父子进程会让 PID 文件无法代表实际服务，故障时也难以可靠清理。
"$VENV_PYTHON" -m uvicorn app.main:app --host "$BIND_HOST" --port 8000 &
BACKEND_PID=$!
echo "$BACKEND_PID" > "../$BACKEND_PID_FILE"
cd ..

LAN_IP="${LAN_IP:-}"
if [ -z "$LAN_IP" ]; then
    LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || true)"
fi
if [ -z "$LAN_IP" ]; then
    LAN_IP="$(ipconfig getifaddr en1 2>/dev/null || true)"
fi
if [ -z "$LAN_IP" ] && command -v hostname >/dev/null 2>&1; then
    LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
fi
LAN_IP="${LAN_IP:-127.0.0.1}"

# 等待后端就绪
echo "[*] 等待后端就绪..."
ready=0
for i in $(seq 1 "$BACKEND_READY_TIMEOUT_SEC"); do
    if curl -s http://127.0.0.1:8000/api/health > /dev/null 2>&1; then
        echo "[+] 后端已就绪"
        ready=1
        break
    fi
    if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
        echo "[!] 后端进程在就绪前退出，未启动前端。"
        cleanup 1
    fi
    if [ $((i % 30)) -eq 0 ]; then
        echo "[*] 后端仍在初始化（可能正在迁移数据库），已等待 ${i}s..."
    fi
    sleep 1
done
if [ "$ready" -ne 1 ]; then
    echo "[!] 后端启动超时，未启动前端。"
    cleanup 1
fi

# ── 启动前端 ──
echo "[*] 启动前端 (绑定 $BIND_HOST:5173)..."
cd frontend
if [ ! -d "node_modules" ]; then
    echo "[*] 安装前端依赖..."
    npm install
fi
# vite --host 后跟一个值会绑到该接口；不带值（之前的 --host）等同于 0.0.0.0
./node_modules/.bin/vite --port 5173 --host "$BIND_HOST" &
FRONTEND_PID=$!
echo "$FRONTEND_PID" > "../$FRONTEND_PID_FILE"
cd ..

if [ "$BIND_HOST" = "127.0.0.1" ] || [ "$BIND_HOST" = "localhost" ]; then
    ACCESS_LINE="  访问范围: 仅本机（手机端请通过远程桌面访问 Mac 浏览器）"
else
    ACCESS_LINE="  手机/局域网: http://$LAN_IP:5173"
fi

cat <<EOF

=========================================
  A股每日资讯投资报告平台已启动
  前端: http://localhost:5173
  后端: http://localhost:8000
  文档: http://localhost:8000/docs
$ACCESS_LINE
  按 Ctrl+C 停止所有服务
=========================================

EOF

# 后端是前端 API 的唯一依赖；一旦其退出，立即回收前端而不是留下可访问的空壳。
while kill -0 "$BACKEND_PID" 2>/dev/null && kill -0 "$FRONTEND_PID" 2>/dev/null; do
    sleep 1
done

if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
    echo "[!] 后端已退出，正在停止前端。"
else
    echo "[!] 前端已退出，正在停止后端。"
fi
cleanup 1
