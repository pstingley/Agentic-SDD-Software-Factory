"""Adds the Visualizer's Claude Code hooks to the user settings, keeping anything already there."""
import json
import subprocess
import sys
from pathlib import Path

p = Path.home() / ".claude" / "settings.json"
settings = json.loads(p.read_text()) if p.exists() else {}
snippet = json.loads(subprocess.check_output([sys.executable, "-m", "bmad_visualizer", "snippet"]))
for event, groups in snippet["hooks"].items():
    for g in groups:
        # No browser in the container: drop the "launch" hook, the student runs bmad-dashboard instead.
        g["hooks"] = [h for h in g["hooks"] if not h["command"].rstrip().endswith("launch")]
    settings.setdefault("hooks", {}).setdefault(event, []).extend(groups)
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps(settings, indent=2))
