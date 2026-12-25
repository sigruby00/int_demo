"""Robot control: teleop driving, waypoint navigation, and SLAM-map selection.

All robot motion goes through the UDP bridge to the ROS2 stack. Map switching:
  docker : restart the MentorPi container and launch navigation.launch.py with
           the chosen map as the sole ROS graph.
  native : keep controller + LiDAR running; relaunch slam_toolbox localization
           on the chosen map and Nav2 (automation/native/nav_restart.sh, built
           on the robot's own ~/workspace/nav2 scripts).
"""
import os
import subprocess
import threading
import time

from config import settings, platform

REPO_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NAV_RESTART_SH = os.path.join(REPO_DIR, "automation", "native", "nav_restart.sh")

ARRIVE_RADIUS = 0.5         # m: within this of a waypoint counts as "arrived" (nav2 tol. 0.25)
WAYPOINT_TIMEOUT = 90.0     # s: give up on a waypoint after this long
MISSION_RETRIES = 1         # re-send a goal nav2 aborted/stalled once before moving on (each retry = one more recovery spin)


class Control:
    def __init__(self, bridge):
        self.bridge = bridge
        self.recorder = None            # set by web server; captures teleop for record/replay
        self._current_map = None
        self._map_busy = False          # native: nav_restart.sh in progress
        self._last_drive = 0.0
        # mission (ordered waypoint route) state
        self._mission = {"running": False, "route": [], "index": -1,
                         "target": None, "loop": False, "lap": 0, "message": "idle"}
        self._mission_stop = threading.Event()

    # ---- teleop ----------------------------------------------------------
    def drive(self, linear, angular):
        """Direct velocity command (from virtual/USB joystick, keyboard, or replay)."""
        self._last_drive = time.time()
        if self.recorder is not None:
            self.recorder.on_command(linear, angular)
        return self.bridge.send({
            "navigation_mode": "teleop",
            "action": "drive",
            "linear": float(linear),
            "angular": float(angular),
        })

    def stop(self):
        """Full stop: zero the base AND cancel any nav2 goal (the bridge cancels
        on teleop stop too; the explicit cancel covers a bridge that restarted)."""
        if self.recorder is not None:
            self.recorder.on_command(0.0, 0.0)
        self.bridge.send({"navigation_mode": "goal", "action": "cancel"})
        return self.bridge.send({
            "navigation_mode": "teleop", "action": "stop",
            "linear": 0.0, "angular": 0.0,
        })

    def cancel_goal(self):
        return self.bridge.send({"navigation_mode": "goal", "action": "cancel"})

    # ---- manual localization --------------------------------------------
    def set_initial_pose(self, x, y, yaw=0.0):
        """Manually set the robot's current pose (AMCL /initialpose)."""
        return self.bridge.send({
            "navigation_mode": "set_pose",
            "x": float(x), "y": float(y), "yaw": float(yaw),
        })

    # ---- waypoint navigation --------------------------------------------
    def goto_xy(self, x, y, yaw=0.0):
        """Send a Nav2 goal to an (x, y[, yaw]) map coordinate."""
        return self.bridge.send({
            "navigation_mode": "goal",
            "action": "goto",
            "x": float(x),
            "y": float(y),
            "yaw": float(yaw),
        })

    def goto_waypoint(self, name):
        wps = settings.load_waypoints()
        wp = wps.get(name)
        if not wp:
            return False
        return self.goto_xy(wp["x"], wp["y"])

    # ---- waypoint route mission -----------------------------------------
    def mission_status(self):
        return dict(self._mission)

    def start_mission(self, names, loop=False):
        """Navigate through the given saved-waypoint names, in order.

        loop=True repeats the route continuously until stop_mission()."""
        if self._mission["running"]:
            return False, "mission already running"
        wps = settings.load_waypoints()
        route = [n for n in names if n in wps]
        if not route:
            return False, "no valid waypoints in route"
        self._mission_stop.clear()
        self._mission.update({"running": True, "route": route, "index": -1,
                              "target": None, "loop": bool(loop), "lap": 0,
                              "message": "starting"})
        threading.Thread(target=self._mission_loop, args=(route, bool(loop)),
                         daemon=True).start()
        return True, route

    def stop_mission(self):
        self._mission_stop.set()
        self.stop()
        self._mission.update({"running": False, "message": "stopped"})
        return True

    def _mission_loop(self, route, loop=False):
        lap = 0
        try:
            while not self._mission_stop.is_set():
                lap += 1
                self._mission["lap"] = lap
                wps = settings.load_waypoints()          # reload each lap
                for i, name in enumerate(route):
                    if self._mission_stop.is_set():
                        break
                    wp = wps.get(name)
                    if not wp:
                        continue
                    tag = f" (lap {lap})" if loop else ""
                    self._mission.update({"index": i, "target": name,
                                          "message": f"going to {name} ({i+1}/{len(route)}){tag}"})
                    outcome, attempt = "failed", 0
                    while True:
                        try:
                            outcome = self._goto_and_wait(wp["x"], wp["y"])
                        except Exception as e:            # never let one hop kill the loop
                            self._mission.update({"message": f"error at {name}: {e}"})
                            outcome = "failed"
                        if outcome == "localization_lost":
                            self._mission.update({"message": f"localization lost at {name}: route stopped - Set pose and restart"})
                            self._mission_stop.set()
                            break
                        # nav2 gave up (abort / rejected / stalled): re-send instead of idling
                        if outcome == "failed" and attempt < MISSION_RETRIES and not self._mission_stop.is_set():
                            attempt += 1
                            self._mission.update({"message": f"{name}: nav2 gave up, retry {attempt}/{MISSION_RETRIES}"})
                            time.sleep(1.0)
                            continue
                        break
                    if outcome != "arrived":
                        self.cancel_goal()            # never leave a stale goal running
                        if self._mission_stop.is_set():
                            if outcome == "localization_lost":
                                self._mission["final_message"] = self._mission.get("message")
                            break
                        self._mission.update({"message": f"{outcome} at {name}, continuing"})
                        continue
                    self._mission.update({"message": f"reached {name}"})
                    time.sleep(1.0)     # brief dwell at each waypoint
                if not loop:
                    break
        except Exception as e:
            self._mission.update({"message": f"mission error: {e}"})
        finally:
            done = not self._mission_stop.is_set()
            # the last waypoint counts as reached at ARRIVE_RADIUS, but nav2 keeps
            # chasing its own tighter tolerance and DWB orbits the goal for ever:
            # always cancel the nav2 goal when the route ends
            try:
                self.cancel_goal()
            except Exception:
                pass
            self._mission.update({"running": False, "target": None,
                                  "message": self._mission.pop("final_message", None) or ("route complete" if done else "stopped")})

    def _goto_and_wait(self, gx, gy):
        """Send the goal and wait for it. Returns 'arrived' | 'failed' | 'timeout' | 'stopped'.
        Arrival = pose within ARRIVE_RADIUS OR nav2 reporting success for this
        goal; 'failed' = nav2 aborted/rejected the goal or the stall watchdog gave
        up on it (the bridge reports goal results in its telemetry)."""
        pre = ((self.bridge.get_state() or {}).get("goal") or {}).get("seq", 0)
        self.goto_xy(gx, gy)
        t0 = time.time(); myseq = None
        while time.time() - t0 < WAYPOINT_TIMEOUT:
            if self._mission_stop.is_set():
                return "stopped"
            st = self.bridge.get_state() or {}
            x, y = st.get("x"), st.get("y")
            if x is not None and y is not None and \
               ((x - gx) ** 2 + (y - gy) ** 2) ** 0.5 <= ARRIVE_RADIUS:
                return "arrived"
            g = st.get("goal") or {}
            if myseq is None and g.get("seq", 0) > pre:
                myseq = g["seq"]                      # the bridge picked up our goal
            if myseq is not None and g.get("seq") == myseq and not g.get("active"):
                r = g.get("result")
                if r == "succeeded":
                    return "arrived"
                if r == "localization_lost":
                    return "localization_lost"
                if r in ("aborted", "rejected", "send_failed", "stalled", "canceled") or (r or "").startswith("status"):
                    return "failed"
            time.sleep(0.4)
        return "timeout"

    # ---- SLAM map selection ---------------------------------------------
    def list_maps(self):
        """Available maps (by .yaml stem) in the maps dir."""
        import glob
        names = []
        for y in glob.glob(os.path.join(settings.MAPS_DIR, "*.yaml")):
            stem = os.path.splitext(os.path.basename(y))[0]
            # a map = yaml + occupancy image (skips waypoints.yaml, params, ...)
            if os.path.exists(os.path.join(settings.MAPS_DIR, stem + ".pgm")) or \
               os.path.exists(os.path.join(settings.MAPS_DIR, stem + ".png")):
                names.append(stem)
        return sorted(names)

    def select_map(self, map_name):
        """Launch the navigation stack for `map_name` as the SOLE ROS graph.

        The MentorPi boot bringup and navigation.launch.py each start the lidar
        and base nodes. Running them together duplicates nodes, starves the lidar
        serial port and exhausts DDS shared-memory ports, which prevents the nav2
        costmaps from activating -> no obstacles -> the robot drives through
        walls. To guarantee a single clean graph we restart the container (which
        clears every prior node) and then launch navigation once as sole owner.
        """
        if map_name not in self.list_maps():
            return False, f"unknown map: {map_name}"
        if platform.NATIVE:
            return self._select_map_native(map_name)

        def _worker():
            # 1) clean slate: restart the container (kills all prior ROS nodes)
            subprocess.run(["docker", "restart", settings.DOCKER_NAME],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=60)
            time.sleep(12)                       # let the container come back up
            # 2) launch navigation as the only ROS app (base + nav2, one lidar)
            launch = (f"source {settings.ROS_WS}/.zshrc >/dev/null 2>&1; "
                      f"export need_compile=${{need_compile:-False}}; "
                      f"nohup ros2 launch navigation navigation.launch.py "
                      f"map:={map_name} > /tmp/nav_{map_name}.log 2>&1 &")
            subprocess.Popen(["docker", "exec", "-u", "ubuntu", settings.DOCKER_NAME,
                              "/bin/zsh", "-c", launch],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        self._current_map = map_name
        threading.Thread(target=_worker, daemon=True).start()
        return True, map_name

    def _select_map_native(self, map_name):
        """Native ROS 2: if slam_toolbox already localizes on `map_name` and Nav2
        is active (boot bringup), just adopt it; otherwise relaunch localization
        + Nav2 on that map (controller/LiDAR keep running). Pose is set later via
        /initialpose (set_initial_pose), so localization starts at the origin."""
        if self._map_busy:
            return False, "map switch already in progress"
        if platform.loaded_map() == map_name and platform.nav2_running():
            self._current_map = map_name
            return True, map_name
        if not os.path.exists(NAV_RESTART_SH):
            return False, f"missing {NAV_RESTART_SH}"

        def _worker():
            self._map_busy = True
            try:
                log = open("/tmp/nav_restart.log", "ab")
                subprocess.run(["/bin/bash", NAV_RESTART_SH, map_name], stdout=log, stderr=log,
                               timeout=400, check=False)
            except Exception as e:
                print(f"[control] nav_restart failed: {e}", flush=True)
            finally:
                self._map_busy = False

        self._current_map = map_name
        threading.Thread(target=_worker, daemon=True).start()
        return True, map_name

    def current_map(self):
        if self._current_map is None and platform.NATIVE:
            self._current_map = platform.loaded_map()       # boot bringup's map
        return self._current_map

    def map_busy(self):
        return self._map_busy

    def default_map(self):
        """Preferred map preselected in the web nav dropdown. Uses
        settings.DEFAULT_MAP when it exists, else the first available map."""
        maps = self.list_maps()
        if settings.DEFAULT_MAP in maps:
            return settings.DEFAULT_MAP
        return maps[0] if maps else None
