#!/bin/bash
# int_demo boot startup (fleet integration + per-Pi web/nav).
#
# Starts, each in its own resilient tmux session:
#   int_demo    : r_ca_integration.py  (central-server link, streaming, sensing, handover)
#   ros_bridge  : webnav/ros/ros_bridge.py  (ROS2<->host UDP)
#                 docker : inside the MentorPi container      native : on the host (ROS env sourced)
#   robot_web   : webnav/web/server.py  (per-Pi web UI: teleop / nav / maps / waypoints)
#   clock_guard / board_guard : host-side watchdogs (automation/*.py)
#
# Platform (webnav/config/platform.py): DOCKER = original MentorPi image, ROS graph
# in the `MentorPi` container; NATIVE = Ubuntu + ROS 2 on the host, boot bringup =
# systemd robot-demo.service (~/workspace/nav2/start_robot.sh).
# The ROS stack is NOT restarted here: teleop + telemetry work on top of the boot
# bringup. Navigation is (re)loaded when a map is selected from the web UI.
set -u

REPO_HOST="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # repo root (any checkout path)
REPO_DOCKER="/home/ubuntu/shared/int_demo"        # same repo seen inside the container (docker mode)
ROS_WS="/home/ubuntu/ros2_ws"                     # inside the container (docker mode)
LOG_DIR="$HOME/int_demo_logs"; mkdir -p "$LOG_DIR"

cd "$REPO_HOST" || exit 1

plat() { python3 "$REPO_HOST/webnav/config/platform.py" "$1" 2>/dev/null; }
NATIVE=$(plat native); NATIVE=${NATIVE:-0}
DOCKER_NAME=$(plat docker); DOCKER_NAME=${DOCKER_NAME:-MentorPi}
STACK_SERVICE=$(plat service); STACK_SERVICE=${STACK_SERVICE:-robot-demo.service}
if [ "$NATIVE" = 1 ]; then echo "[INFO] platform: NATIVE ROS 2 (stack = $STACK_SERVICE)"; else echo "[INFO] platform: DOCKER ($DOCKER_NAME)"; fi

restart_stack() {
  if [ "$NATIVE" = 1 ]; then
    sudo -n systemctl restart "$STACK_SERVICE" >/dev/null 2>&1
  else
    docker restart "$DOCKER_NAME" >/dev/null 2>&1 || sudo -n docker restart "$DOCKER_NAME" >/dev/null 2>&1
  fi
}

# ---- clock: get the one-time chrony step (to the TO's clock) done BEFORE ROS is
# used. A step while nav2 runs breaks AMCL/costmap (scans older than the TF cache).
echo "[INFO] Waiting for chrony to sync to the TO (up to 3 min)..."
BASE0=$(python3 -c "import time; print(time.time()-time.monotonic())")
chronyc waitsync 36 1 0 5 >/dev/null 2>&1 && echo "[INFO] chrony synced" || echo "[WARN] chrony not synced yet (TO unreachable?) - continuing"
sudo -n chronyc makestep >/dev/null 2>&1; sleep 1
BASE1=$(python3 -c "import time; print(time.time()-time.monotonic())")
STEP=$(python3 -c "print(round($BASE1-$BASE0, 2))")
echo "[INFO] clock step applied at boot: ${STEP}s (chrony offset now $(chronyc tracking 2>/dev/null | awk -F': ' '/Last offset/ {print $2}'))"
if python3 -c "import sys; sys.exit(0 if abs($STEP) > 1.0 else 1)"; then
  echo "[INFO] clock stepped by ${STEP}s -> restarting the ROS stack so bringup/lidar use the corrected clock"
  restart_stack
  sleep 20
fi
if [ -f /boot/firmware/config.txt ] && ! grep -q "^usb_max_current_enable=1" /boot/firmware/config.txt; then
  echo "[INFO] enabling usb_max_current_enable=1 (Pi 5 USB budget 0.6 A -> 1.6 A; takes effect after the next reboot)"
  echo "usb_max_current_enable=1" | sudo -n tee -a /boot/firmware/config.txt >/dev/null
fi

# --- keep robots on the latest code of the branch this checkout tracks --------
# (main on the fleet, native-ros2 on the Ubuntu robots); origin/main if no upstream
UPSTREAM=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || echo origin/main)
echo "[INFO] Pulling latest code from $UPSTREAM..."
git fetch --all && git reset --hard "$UPSTREAM"
sleep 3

# --- 1) fleet integration (central server, streaming, sensing, handover) -
if ! tmux has-session -t int_demo 2>/dev/null; then
  echo "[INFO] tmux 'int_demo': r_ca_integration.py"
  tmux new-session -d -s int_demo -n shell
  tmux pipe-pane -t int_demo:1 -o "cat >> $LOG_DIR/int_demo.log"
  tmux send-keys -t int_demo:1 \
    "cd $REPO_HOST && while true; do python3 ./r_ca_integration.py; echo '[WARN] r_ca_integration ended, restart in 3s'; sleep 3; done" C-m
fi

if [ "$NATIVE" != 1 ]; then
  # --- 1b) lidar near-range filter (idempotent, patches the LD19 launch) ------
  # Guarantees every robot drops its own body/antenna/cable returns (< 0.30 m)
  # on every boot, even after a container/workspace refresh. Takes effect on the
  # next bringup/nav launch (auto-load nav below restarts the container anyway).
  echo "[INFO] Ensuring lidar scan filter is installed..."
  bash "$REPO_HOST/automation/install_scan_filter.sh" 2>&1 | sed 's/^/[scan_filter] /' || true
  # --- 1c) base driver cmd_vel timeout / keep-alive (idempotent) --------------
  echo "[INFO] Ensuring nav2 speed limits (+15 %) are installed..."
  bash "$REPO_HOST/automation/install_nav_speed.sh" 1.15 2>&1 | sed 's/^/[nav_speed] /' || true
  echo "[INFO] Ensuring base cmd_vel timeout is installed..."
  bash "$REPO_HOST/automation/install_base_timeout.sh" 2>&1 | sed 's/^/[base_timeout] /' || true

  # --- 2) sync SLAM maps into the ROS2 workspace (for on-demand nav) --------
  docker exec -u ubuntu "$DOCKER_NAME" /bin/bash -lc \
    "mkdir -p $ROS_WS/src/slam/maps && cp -rf $REPO_DOCKER/webnav/config/maps/* $ROS_WS/src/slam/maps/ 2>/dev/null || true" \
    >/dev/null 2>&1 || true
else
  # native: the robot's own workspace carries lidar filter / nav tuning / maps
  echo "[INFO] native: maps from $(plat maps_dir); loaded map: $(python3 "$REPO_HOST/webnav/config/platform.py" json 2>/dev/null | python3 -c 'import sys,json; print(json.load(sys.stdin).get("loaded_map"))' 2>/dev/null)"
fi

# --- 3) ROS2<->host bridge (resilient) --------------------------------------
if ! tmux has-session -t ros_bridge 2>/dev/null; then
  echo "[INFO] tmux 'ros_bridge': webnav/ros/ros_bridge.py"
  tmux new-session -d -s ros_bridge -n shell
  tmux pipe-pane -t ros_bridge:1 -o "cat >> $LOG_DIR/ros_bridge.log"
  if [ "$NATIVE" = 1 ]; then
    ROS_PREFIX=$(plat prefix)
    tmux send-keys -t ros_bridge:1 \
      "cd $REPO_HOST && while true; do /bin/bash -c '$ROS_PREFIX python3 webnav/ros/ros_bridge.py'; echo '[WARN] ros_bridge ended, retry in 3s'; sleep 3; done" C-m
  else
    tmux send-keys -t ros_bridge:1 \
      "while true; do docker exec -u ubuntu -w $REPO_DOCKER $DOCKER_NAME /bin/zsh -c 'source $ROS_WS/.zshrc; python3 webnav/ros/ros_bridge.py'; echo '[WARN] ros_bridge ended, retry in 3s'; sleep 3; done" C-m
  fi
fi

# --- 4) guards + per-Pi web server (resilient) ------------------------------
if ! tmux has-session -t clock_guard 2>/dev/null; then
  echo "[INFO] tmux 'clock_guard': automation/clock_guard.py"
  tmux new-session -d -s clock_guard -n shell
  tmux pipe-pane -t clock_guard:1 -o "cat >> $LOG_DIR/clock_guard.log"
  tmux send-keys -t clock_guard:1 \
    "cd $REPO_HOST && while true; do python3 automation/clock_guard.py; echo '[WARN] clock_guard ended, restart in 3s'; sleep 3; done" C-m
fi
if ! tmux has-session -t board_guard 2>/dev/null; then
  echo "[INFO] tmux 'board_guard': automation/board_guard.py"
  tmux new-session -d -s board_guard -n shell
  tmux pipe-pane -t board_guard:1 -o "cat >> $LOG_DIR/board_guard.log"
  tmux send-keys -t board_guard:1 \
    "cd $REPO_HOST && while true; do python3 automation/board_guard.py; echo '[WARN] board_guard ended, restart in 3s'; sleep 3; done" C-m
fi
if ! tmux has-session -t robot_web 2>/dev/null; then
  echo "[INFO] tmux 'robot_web': webnav/web/server.py"
  tmux new-session -d -s robot_web -n shell
  tmux pipe-pane -t robot_web:1 -o "cat >> $LOG_DIR/robot_web.log"
  tmux send-keys -t robot_web:1 \
    "cd $REPO_HOST && while true; do python3 webnav/web/server.py; echo '[WARN] web crashed, restart in 3s'; sleep 3; done" C-m
fi

# --- 5) auto-load navigation with the default map --------------------------
# Bring up nav2 automatically (once webnav is serving) so remote set_pose / goal /
# mission work without a manual "Load nav".
#   docker : select_map does a clean container restart + launches navigation.
#   native : the boot bringup already localizes on its default map; select_map is
#            a no-op when that map is the one requested (just adopts it).
setsid bash -c '
  for i in $(seq 1 40); do
    dm=$(curl -s http://127.0.0.1:8081/api/maps 2>/dev/null \
         | python3 -c "import sys,json;print(json.load(sys.stdin).get(\"default\") or \"\")" 2>/dev/null)
    if [ -n "$dm" ]; then
      curl -s -X POST -H "Content-Type: application/json" \
           -d "{\"name\":\"$dm\"}" http://127.0.0.1:8081/api/map >/dev/null 2>&1
      break
    fi
    sleep 2
  done
' >/tmp/auto_load_nav.log 2>&1 < /dev/null &

echo "[INFO] Done. Web UI on http://<robot-ip>:8081"
