# int_demo

Per-CA robot stack for the NICT integrated demonstration. Each MentorPi robot runs
**two cooperating parts** (see *Platforms* below: the same code runs on the
original Docker-based MentorPi image and on a native Ubuntu + ROS 2 robot):

1. **Fleet integration** — `r_ca_integration.py`
   Central-server link (Socket.IO), camera **video streaming** (GStreamer → TO),
   UDP traffic generation, Wi-Fi **sensing → server**, and **server-commanded
   Wi-Fi handover**. This is the original demo behaviour.

2. **Per-Pi web / navigation** — `webnav/` *(added, adapted from `tus_robot_hslab`)*
   A local Flask web UI on **`http://<robot-ip>:8081`** for **teleop**, **SLAM
   map selection**, **waypoints / route missions (Nav2)**, USB joystick, camera
   preview, and Wi-Fi BS-list management — for easy external monitoring/control
   of each robot. It drives the MentorPi ROS2 stack through a host↔docker UDP
   bridge and does **not** replace the fleet link; both run together.

## Layout
```
r_ca_integration.py        fleet integration (server link, streaming, sensing, handover)
config.py                  per-robot id (ca_id / to_id) — gitignored, one per robot
automation/auto_start.sh   boot: tmux sessions  int_demo + ros_bridge + robot_web
webnav/
  config/settings.py       webnav config (robot id inherits ca_id; ports, paths)
  config/maps/             SLAM maps (.pgm/.yaml)
  robot/                   host-side: docker_bridge, control (teleop/nav/mission/map),
                           sensing, camera, joystick_usb, netinfo, netconfig
  ros/ros_bridge.py        ROS2-side bridge (inside the MentorPi container, or on the
                           host on a native robot): /odom /imu /battery/TF → host:9000 ;
                           host:9002 → cmd_vel / NavigateToPose   (ros_bridge_docker.py = shim)
  config/platform.py       DOCKER vs NATIVE detection + per-robot local_settings.json
automation/native/         native robot: setup_native.sh (provisioning), nav_restart.sh
                           (reload localization + Nav2 on a map, used by select_map)
  web/server.py + ui       Flask app + REST API + templates/static
```

## Architecture (webnav)
```
 Browser ──HTTP──▶ webnav/web/server.py (Flask, host)
                     ├─ robot/sensing.py       wpa_cli scan → RSSI
                     ├─ robot/control.py       teleop / goto / mission / map select
                     ├─ robot/camera.py        OpenCV → MJPEG preview
                     └─ robot/docker_bridge.py ─UDP:9002─▶ ROS2 (docker or host)
                                               ◀─UDP:9000─ telemetry
 webnav/ros/ros_bridge.py  (inside the MentorPi container / on the native host)
```
Teleop + telemetry work on top of the stock boot bringup. **Navigation (nav2
costmaps) is enabled on demand**: selecting a map from the web UI cleanly restarts
the container and launches `navigation.launch.py` as the sole ROS graph (docker),
or relaunches slam_toolbox localization + Nav2 on that map (native).

## Platforms
| | DOCKER (CA1–CA8 MentorPi image) | NATIVE (Ubuntu 24.04 + ROS 2 Jazzy) |
|---|---|---|
| ROS graph | inside the `MentorPi` container | on the host, `~/workspace/ros2_ws` |
| boot bringup | Hiwonder `start_node` | `robot-demo.service` → `~/workspace/nav2/start_robot.sh` (controller + LiDAR + slam_toolbox localization + Nav2) |
| localization | AMCL (`/amcl_pose`) | slam_toolbox localization (`/pose`, `/initialpose`) |
| maps | `webnav/config/maps/*.yaml/.pgm` | `~/workspace/maps/*.yaml/.pgm` + `.posegraph/.data` |
| scan topic | `/scan_raw` | `/ldlidar_node/scan` |
| stack restart (guards) | `docker restart MentorPi` | `sudo systemctl restart robot-demo.service` |
| repo path | `/home/pi/docker/tmp/int_demo` | any (scripts derive it) |

Detection is automatic (`webnav/config/platform.py`: `/.dockerenv`, `docker`
binary, `/opt/ros`); `webnav/config/local_settings.json` (gitignored) overrides
it and holds per-robot values (`default_map`, `preview_camera`, `wlan_sense_iface`,
`scan_topic`, …) — see `local_settings.example.json`. `config.py` gained optional
`wlan_iface` / `camera_device` / `eth_gw`.

Native robot bring-up:
```bash
git clone -b native-ros2 https://github.com/sigruby00/int_demo ~/int_demo && cd ~/int_demo
bash automation/native/setup_native.sh <ca_id> <to_id> [to_ip] [wlan_iface]   # apt, sudo, chrony, config, boot service
```

## Run
```bash
# boot brings all three up via automation/auto_start.sh (systemd: automation/install_service.sh)
# manual:
python3 ./r_ca_integration.py                     # fleet link + streaming
python3 webnav/web/server.py                       # per-Pi web UI  (http://<ip>:8081)
# where the ROS graph lives (MentorPi container, or the native host), ROS env sourced:
python3 webnav/ros/ros_bridge.py
```

## Notes
- `webnav/config/{robot_id,bs_list,waypoints,route}.json` are **per-robot runtime
  state** (gitignored), edited from the web UI — pulls never clobber them.
- The web camera preview uses `/dev/video0` by default to avoid conflicting with
  the GStreamer stream on `/dev/video2`.
- Host-side deps (on the MentorPi Pi image): flask, opencv-python, pygame, psutil.
