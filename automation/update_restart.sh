#!/bin/bash
# Remote "update code + restart the whole stack", triggered from the central
# dashboard (socket.io "update_restart"). r_ca_integration launches this
# DETACHED (setsid) so it survives the very sessions it is about to kill.
#
#   1) pull latest main   2) stop all three tmux sessions   3) relaunch
#
# No sudo: auto_start.sh recreates the sessions (and pulls again), so this works
# on every robot whether or not the boot service is installed.
set -u
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"     # repo root (any checkout path)
cd "$REPO" || exit 1

echo "[update_restart] $(date) pulling latest..."
# follow the branch this checkout tracks (main on the fleet, native-ros2 on the
# Ubuntu robots); fall back to origin/main when no upstream is set
UPSTREAM=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || echo origin/main)
git fetch --all && git reset --hard "$UPSTREAM"

echo "[update_restart] stopping stack..."
tmux kill-session -t int_demo   2>/dev/null
tmux kill-session -t robot_web  2>/dev/null
tmux kill-session -t ros_bridge 2>/dev/null
tmux kill-session -t clock_guard 2>/dev/null
tmux kill-session -t board_guard 2>/dev/null
# docker: the bridge runs INSIDE the container: killing the tmux session only kills
# the docker-exec client, the old bridge keeps the UDP port and the new one cannot bind
if command -v docker >/dev/null 2>&1; then
  docker exec MentorPi pkill -f "python3 webnav/ros/ros_bridge" 2>/dev/null
fi
# native: the bridge is a plain host process
pkill -f "python3 webnav/ros/ros_bridge" 2>/dev/null
sleep 2

echo "[update_restart] relaunching..."
exec /bin/bash "$REPO/automation/auto_start.sh"
