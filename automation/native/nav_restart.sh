#!/bin/bash
# NATIVE ROS 2 robot: (re)load localization + Nav2 on a given map, keeping the
# controller + LiDAR running. Equivalent of the docker-mode "restart container +
# navigation.launch.py map:=X" done by webnav select_map.
#
#   nav_restart.sh MAP [x y yaw_rad]      pose defaults to 0 0 0; the operator /
#                                          server sets the real pose via set_pose
#
# Built on the robot's own ~/workspace/nav2 scripts (NAV_DIR), which carry its
# tuning: start_localization.sh (slam_toolbox localization on MAPS_DIR/MAP),
# start_nav.sh / stop_nav.sh (Nav2 + scan filter + speed zones).
# (no `set -u`: the ROS setup.bash files reference unset variables)
set +u
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MAP=${1:?usage: nav_restart.sh MAP [x y yaw]}; X=${2:-0}; Y=${3:-0}; T=${4:-0}
NAV_DIR=$(python3 "$REPO/webnav/config/platform.py" nav_dir 2>/dev/null); NAV_DIR=${NAV_DIR:-$HOME/workspace/nav2}
MAPS_DIR=$(python3 "$REPO/webnav/config/platform.py" maps_dir 2>/dev/null); MAPS_DIR=${MAPS_DIR:-$HOME/workspace/maps}
L=/tmp/mapping; mkdir -p $L /tmp/nav2
log() { echo "[nav_restart] $(date +%T) $*"; }

[ -f "$MAPS_DIR/$MAP.posegraph" ] || { log "no $MAPS_DIR/$MAP.posegraph (slam_toolbox localization needs .posegraph/.data)"; exit 1; }
eval "$(python3 "$REPO/webnav/config/platform.py" prefix)"

# 1) Nav2 down first (sends zero velocity), then the current localization
log "stopping Nav2"; bash "$NAV_DIR/stop_nav.sh" >/dev/null 2>&1
for p in $(cat $L/loc.pid 2>/dev/null); do
  ps -o cmd= -p $p 2>/dev/null | grep -q slam_toolbox && { kill -INT -- -$p 2>/dev/null; sleep 3; kill -KILL -- -$p 2>/dev/null; }
  sed -i "/^$p$/d" $L/pids 2>/dev/null
done
rm -f $L/loc.pid

# 2) localization on the new map at the given start pose
log "localization on $MAP at ($X, $Y, $T)"
bash "$NAV_DIR/start_localization.sh" "$MAP" "$X" "$Y" "$T" || { log "localization failed"; exit 1; }

# 3) Nav2 (retry like start_robot.sh: a lost lifecycle reply can hang the bringup)
for try in 1 2 3; do
  bash "$NAV_DIR/start_nav.sh" >/dev/null 2>&1
  for i in $(seq 1 45); do
    grep -q "Managed nodes are active" /tmp/nav2/navigation.log 2>/dev/null && { log "ready (map $MAP, Nav2 try $try)"; exit 0; }
    sleep 2
  done
  log "Nav2 not active after 90 s (try $try): restarting Nav2"; bash "$NAV_DIR/stop_nav.sh" >/dev/null 2>&1; sleep 3
done
log "Nav2 did not start; see /tmp/nav2/navigation.log"; exit 1
