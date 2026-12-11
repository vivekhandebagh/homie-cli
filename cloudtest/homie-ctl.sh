#!/usr/bin/env bash
# Runs on each rented GPU machine. Usage: homie-ctl.sh setup|start|stop|crash|status
# Settings come from ~/homie-ctl.env (NAME, SECRET, PORT).
set -uo pipefail
source "$HOME/homie-ctl.env"
export PATH="$HOME/.local/bin:$PATH"
VENV="$HOME/homie-venv"
LOG="$HOME/homie-serve.log"

dock() { if docker info >/dev/null 2>&1; then "$@"; else sudo "$@"; fi; }

case "${1:-}" in
setup)
    set -e
    command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
    export PATH="$HOME/.local/bin:$PATH"
    uv venv -q --python 3.11 "$VENV"
    uv pip install -q --python "$VENV/bin/python" "$HOME/homie-src"
    # The worker needs Docker without sudo
    if ! docker info >/dev/null 2>&1; then sudo usermod -aG docker "$USER"; fi
    # GPUs inside containers (Lambda Stack normally has the NVIDIA Container Toolkit)
    if ! sg docker -c "docker run --rm --gpus all python:3.11-slim nvidia-smi -L" >/dev/null 2>&1; then
        echo "configuring NVIDIA container toolkit"
        sudo apt-get install -y -q nvidia-container-toolkit >/dev/null
        sudo nvidia-ctk runtime configure --runtime=docker >/dev/null
        sudo systemctl restart docker
        sg docker -c "docker run --rm --gpus all python:3.11-slim nvidia-smi -L"
    fi
    CORES=$(nproc); MEM_GB=$(awk '/MemTotal/ {printf "%d", $2/1024/1024*0.8}' /proc/meminfo)
    mkdir -p "$HOME/.homie"
    cat > "$HOME/.homie/config.yaml" <<YAML
name: $NAME
group_secret: $SECRET
worker_port: $PORT
discovery_port: 5555
container_cpu_limit: $((CORES > 2 ? CORES - 2 : CORES))
container_memory_limit: ${MEM_GB}g
container_timeout: 0
container_pids_limit: 4096
max_concurrent_jobs: 1
cache_max_gb: 100
checkpoint_poll_seconds: 5
preempt_grace_seconds: 30
result_retention: 7200
YAML
    echo "setup done: $(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader | head -1)"
    ;;
start)
    if pgrep -f "homie.cli serve|bin/homie serve" >/dev/null; then echo "already running"; exit 0; fi
    sg docker -c "setsid nohup $VENV/bin/homie serve --no-discovery >> $LOG 2>&1 < /dev/null &"
    for _ in $(seq 60); do
        if (exec 3<>/dev/tcp/127.0.0.1/$PORT) 2>/dev/null; then echo started; exit 0; fi
        sleep 1
    done
    echo "worker didn't start"; tail -20 "$LOG"; exit 1
    ;;
stop)   # graceful, like the owner pressing Ctrl+C
    pkill -TERM -f "bin/homie serve" || true
    for _ in $(seq 300); do pgrep -f "bin/homie serve" >/dev/null || { echo stopped; exit 0; }; sleep 1; done
    echo "still running after 300s"; exit 1
    ;;
crash)  # power cut: the worker and its containers vanish without warning
    pkill -KILL -f "bin/homie serve" || true
    ids=$(dock docker ps -aq --filter "label=homie.worker=$NAME")
    [ -n "$ids" ] && dock docker rm -f $ids >/dev/null
    echo crashed
    ;;
status)
    pgrep -f "bin/homie serve" >/dev/null && echo running || echo stopped
    nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total --format=csv,noheader
    ;;
*) echo "usage: $0 setup|start|stop|crash|status"; exit 2 ;;
esac
