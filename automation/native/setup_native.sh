#!/bin/bash
# One-shot provisioning of a NATIVE robot (Ubuntu 24.04 + ROS 2 Jazzy on the host,
# no Docker) for the int_demo stack. Idempotent; run as the robot user (pi):
#
#   bash automation/native/setup_native.sh <ca_id> <to_id> [to_ip] [wlan_iface]
#   e.g. bash automation/native/setup_native.sh 3 4 10.100.30.23 wlp1s0
#
# What it does
#   1. apt: tmux chrony python3-socketio python3-websocket python3-flask
#           python3-pygame iptables iw wpasupplicant v4l-utils gstreamer (h264parse/rtph264pay)
#   2. passwordless sudo for the robot user (r_ca_integration uses sudo -n for
#      ip route / iptables / nmcli / iw, like the fleet image)
#   3. chrony -> the robot's TO (OWD measurement needs robot/TO clocks in sync)
#   4. config.py (ca_id/to_id/wlan_iface) + webnav/config/local_settings.json
#   5. int_demo systemd unit (automation/install_service.sh) -> tmux sessions at boot
set -u
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CA_ID=${1:?usage: setup_native.sh <ca_id> <to_id> [to_ip] [wlan_iface]}
TO_ID=${2:?usage: setup_native.sh <ca_id> <to_id> [to_ip] [wlan_iface]}
TO_IP=${3:-}
WLAN=${4:-wlan0}
ME=$(id -un)
export DEBIAN_FRONTEND=noninteractive

echo "== 1. packages"
sudo apt-get -q update
sudo apt-get -q -y install tmux chrony python3-socketio python3-websocket python3-flask \
     python3-pygame python3-psutil python3-serial python3-opencv python3-yaml iptables iw wpasupplicant v4l-utils \
     gstreamer1.0-tools gstreamer1.0-plugins-good gstreamer1.0-plugins-bad

echo "== 2. passwordless sudo for $ME"
echo "$ME ALL=(ALL) NOPASSWD: ALL" | sudo tee /etc/sudoers.d/010_${ME}-nopasswd >/dev/null
sudo chmod 440 /etc/sudoers.d/010_${ME}-nopasswd && sudo visudo -c >/dev/null

echo "== 3. chrony -> TO"
if [ -z "$TO_IP" ]; then
  TO_IP=$(python3 - "$TO_ID" <<'PY'
import sys
to_id = int(sys.argv[1])
print({2:"10.100.30.21",3:"10.100.30.22",4:"10.100.30.23",5:"10.100.30.24",
       6:"10.100.30.25",7:"10.100.30.26",8:"10.100.30.27",9:"10.100.30.28"}.get(to_id, ""))
PY
)
fi
if [ -n "$TO_IP" ]; then
  sudo mkdir -p /etc/chrony/sources.d
  printf 'server %s iburst minpoll 4 maxpoll 6 maxdelay 0.06 maxdelaydevratio 2\n' "$TO_IP" | sudo tee /etc/chrony/sources.d/to.sources >/dev/null
  # the TO must be the ONLY source: OWD = TO recv time - robot send time, so the
  # robot has to follow the TO's clock even when that clock is off true time
  # (Ubuntu's default pool servers would out-vote it and mark it a falseticker)
  sudo sed -i -E 's/^(pool|server) /#&/' /etc/chrony/chrony.conf
  sudo sed -i -E 's#^(sourcedir /run/chrony-dhcp)#\#\1#' /etc/chrony/chrony.conf
  sudo systemctl enable chrony >/dev/null 2>&1; sudo systemctl restart chrony; sleep 4; sudo chronyc makestep >/dev/null 2>&1
  echo "chrony source: $TO_IP (only)"
else
  echo "no TO ip for to_id=$TO_ID: skipped chrony"
fi

echo "== 3b. ROS stack waits for the clock step at boot"
# a chrony step while slam_toolbox/nav2 run makes them drop every scan (TF cache
# in the future) -> order the robot's bringup unit after chrony-wait
STACK=$(python3 "$REPO/webnav/config/platform.py" service 2>/dev/null); STACK=${STACK:-robot-demo.service}
if systemctl cat "$STACK" >/dev/null 2>&1; then
  sudo mkdir -p "/etc/systemd/system/$STACK.d"
  printf '[Unit]\n# int_demo: step the clock to the TO (chrony) BEFORE the ROS stack starts\nAfter=chrony-wait.service time-sync.target\nWants=chrony-wait.service\n' \
    | sudo tee "/etc/systemd/system/$STACK.d/10-clock.conf" >/dev/null
  sudo systemctl enable chrony-wait.service >/dev/null 2>&1; sudo systemctl daemon-reload
  echo "$STACK ordered after chrony-wait"
else
  echo "no $STACK unit: skipped"
fi

echo "== 4. per-robot config"
if [ ! -f "$REPO/config.py" ]; then
  printf 'ca_id = %s\nto_id = %s\nwlan_iface = "%s"   # robot-own Wi-Fi (WiFi2) interface\neth_gw = ""           # "" = use eth0 default gateway (CA terminal LAN)\n' "$CA_ID" "$TO_ID" "$WLAN" > "$REPO/config.py"
  echo "wrote config.py"; else echo "config.py exists, kept"; fi
LS="$REPO/webnav/config/local_settings.json"
if [ ! -f "$LS" ]; then
  python3 - "$LS" "$WLAN" <<'PY'
import json, sys, os
ls, wlan = sys.argv[1], sys.argv[2]
cfg = {"native": True, "preview_camera": None, "wlan_sense_iface": wlan}
lp = "/tmp/mapping/localization_params.yaml"
if os.path.exists(lp):
    for line in open(lp):
        if line.strip().startswith("map_file_name:"):
            cfg["default_map"] = os.path.basename(line.split(":", 1)[1].strip().strip("'\""))
json.dump(cfg, open(ls, "w"), indent=2)
print("wrote", ls, cfg)
PY
else echo "local_settings.json exists, kept"; fi

echo "== 5. boot service"
bash "$REPO/automation/install_service.sh"
echo "== done. tmux ls:"; tmux ls 2>/dev/null
