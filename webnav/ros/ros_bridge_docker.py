"""Compatibility shim: the bridge moved to webnav/ros/ros_bridge.py (it is no
longer docker-specific). Older auto_start.sh / tmux loops still launch this
file; keep them working."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ros_bridge import main  # noqa: E402

if __name__ == "__main__":
    main()
