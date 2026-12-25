"""Robot platform detection: MentorPi-in-Docker (original image) vs native ROS 2.

Two ways to run the int_demo stack:

  DOCKER (original CA1-CA8 MentorPi image)
      ROS graph (bringup + nav2 + our bridge) runs INSIDE the `MentorPi`
      container; the host only runs r_ca_integration.py + webnav.
  NATIVE (Ubuntu 24.04 + ROS 2 Jazzy, e.g. the new CA3 robot)
      No Docker. ROS 2 is installed on the host (/opt/ros/<distro>) with the
      MentorPi workspace at ~/workspace/ros2_ws; the boot bringup (controller +
      LiDAR + slam_toolbox localization + Nav2) is a systemd unit
      (robot-demo.service) built from the ~/workspace/nav2 scripts.

Detection (first hit wins):
  1. webnav/config/local_settings.json  {"native": true|false}
  2. running inside a container (/.dockerenv)          -> DOCKER semantics
  3. `docker` binary present on the host                -> DOCKER
  4. /opt/ros present on the host                       -> NATIVE

local_settings.json (gitignored, per robot) may override any value below; see
webnav/config/local_settings.example.json.
"""
import json
import os
import shlex
import shutil
import subprocess

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))     # .../webnav
LOCAL_SETTINGS_FILE = os.path.join(BASE_DIR, "config", "local_settings.json")
HOME = os.path.expanduser("~")


def load_local_settings():
    try:
        with open(LOCAL_SETTINGS_FILE) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


LOCAL = load_local_settings()


def _detect_native():
    if "native" in LOCAL:
        return bool(LOCAL["native"])
    if os.path.exists("/.dockerenv"):
        return False
    if shutil.which("docker"):
        return False
    return os.path.isdir("/opt/ros")


NATIVE = _detect_native()
DOCKER_NAME = LOCAL.get("docker_name", "MentorPi")

# ---- native ROS 2 environment -------------------------------------------------
def _default_ros_setup():
    cands = []
    for d in sorted(os.listdir("/opt/ros")) if os.path.isdir("/opt/ros") else []:
        p = f"/opt/ros/{d}/setup.bash"
        if os.path.exists(p):
            cands.append(p)
            break
    ws = os.path.join(HOME, "workspace", "ros2_ws", "install", "local_setup.bash")
    cands.append(ws)
    return cands


ROS_SETUP = LOCAL.get("ros_setup") or _default_ros_setup()
ROS_ENV = LOCAL.get("ros_env") or {"MACHINE_TYPE": "MentorPi_Mecanum"}
NAV_DIR = os.path.expanduser(LOCAL.get("nav_dir") or os.path.join(HOME, "workspace", "nav2"))
MAPS_DIR_NATIVE = os.path.expanduser(LOCAL.get("maps_dir") or os.path.join(HOME, "workspace", "maps"))
STACK_SERVICE = LOCAL.get("stack_service", "robot-demo.service")
# LiDAR topic the bridge watches for the motion/freeze detectors
SCAN_TOPIC = LOCAL.get("scan_topic") or ("/ldlidar_node/scan" if NATIVE else "/scan_raw")
CMD_VEL_TOPIC = LOCAL.get("cmd_vel_topic") or "/controller/cmd_vel"
# slam_toolbox localization writes the params it was launched with here (native)
LOCALIZATION_PARAMS = LOCAL.get("localization_params") or "/tmp/mapping/localization_params.yaml"
NAV2_PIDS = "/tmp/nav2/pids"
NAV2_LOG = "/tmp/nav2/navigation.log"


def ros_source_prefix():
    """Shell snippet that sources ROS 2 + the workspace and exports ROS_ENV."""
    parts = []
    for p in ROS_SETUP:
        parts.append(f"[ -f {shlex.quote(p)} ] && source {shlex.quote(p)}")
    for k, v in ROS_ENV.items():
        parts.append(f"export {k}={shlex.quote(str(v))}")
    return "; ".join(parts) + ";"


def ros_bash(cmd):
    """argv that runs `cmd` in bash with the ROS env sourced (native)."""
    return ["/bin/bash", "-c", f"{ros_source_prefix()} {cmd}"]


def stack_unit_exists():
    try:
        out = subprocess.run(["systemctl", "cat", STACK_SERVICE], capture_output=True,
                             text=True, timeout=10)
        return out.returncode == 0
    except Exception:
        return False


def restart_stack(timeout=180):
    """Restart the whole ROS graph (the equivalent of `docker restart MentorPi`).

    docker : docker restart <DOCKER_NAME>
    native : sudo -n systemctl restart <STACK_SERVICE>   (boot bringup unit)
    Returns True when the restart command exited 0."""
    try:
        if NATIVE:
            if not stack_unit_exists():
                print(f"[platform] no {STACK_SERVICE}: cannot restart the ROS stack", flush=True)
                return False
            r = subprocess.run(["sudo", "-n", "systemctl", "restart", STACK_SERVICE],
                               timeout=timeout, check=False)
        else:
            r = subprocess.run(["docker", "restart", DOCKER_NAME], timeout=timeout, check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if NATIVE and r.returncode == 0:
            # the bridge survives a native stack restart but its DDS matches to the
            # relaunched controller/odom publishers can go stale (Fast-DDS SHM):
            # end it, the resilient tmux loop relaunches it against the new graph
            subprocess.run(["pkill", "-f", "python3 webnav/ros/ros_bridge.py"], check=False)
        return r.returncode == 0
    except Exception as e:
        print(f"[platform] restart_stack failed: {e}", flush=True)
        return False


def stack_name():
    return STACK_SERVICE if NATIVE else f"{DOCKER_NAME} container"


def loaded_map():
    """Native: map slam_toolbox localization is currently running on (basename
    of map_file_name in LOCALIZATION_PARAMS), else None."""
    try:
        with open(LOCALIZATION_PARAMS) as f:
            for line in f:
                s = line.strip()
                if s.startswith("map_file_name:"):
                    v = s.split(":", 1)[1].strip().strip("'\"")
                    return os.path.basename(v) or None
    except OSError:
        pass
    return None


def nav2_running():
    """Native: Nav2 launched by start_nav.sh and reported active."""
    if not os.path.exists(NAV2_PIDS):
        return False
    try:
        with open(NAV2_PIDS) as f:
            pids = [int(p) for p in f.read().split() if p.strip().isdigit()]
        alive = any(os.path.exists(f"/proc/{p}") for p in pids)
        if not alive:
            return False
        with open(NAV2_LOG) as f:
            return "Managed nodes are active" in f.read()
    except OSError:
        return False


if __name__ == "__main__":        # `python3 -m config.platform` / shell helper
    import sys
    what = sys.argv[1] if len(sys.argv) > 1 else "native"
    if what == "native":
        print(1 if NATIVE else 0)
    elif what == "prefix":
        print(ros_source_prefix())
    elif what == "service":
        print(STACK_SERVICE)
    elif what == "docker":
        print(DOCKER_NAME)
    elif what == "nav_dir":
        print(NAV_DIR)
    elif what == "maps_dir":
        print(MAPS_DIR_NATIVE if NATIVE else os.path.join(BASE_DIR, "config", "maps"))
    else:
        print(json.dumps({"native": NATIVE, "ros_setup": ROS_SETUP, "nav_dir": NAV_DIR,
                          "maps_dir": MAPS_DIR_NATIVE, "stack_service": STACK_SERVICE,
                          "scan_topic": SCAN_TOPIC, "loaded_map": loaded_map(),
                          "nav2_running": nav2_running()}, indent=2))
