"""The "Remote Notifications via GitHub" switch (V2-036): one boolean in <data_dir>. Standard library only."""
import json
import os

FILE = "remote_notifications.json"


def is_enabled(data_dir):
    """Off when never set; raises OSError or ValueError when the state cannot be read."""
    try:
        with open(os.path.join(data_dir, FILE), encoding="utf-8") as f:
            v = json.load(f)
    except FileNotFoundError:
        return False
    if not isinstance(v, dict) or not isinstance(v.get("enabled"), bool):
        raise ValueError(FILE + " does not hold on or off")
    return v["enabled"]


def set_enabled(data_dir, on):
    p = os.path.join(data_dir, FILE)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"enabled": on}, f)
    os.replace(p + ".tmp", p)
