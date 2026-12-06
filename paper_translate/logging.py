"""Small timestamped logger shared by the CLI and the web job."""

from datetime import datetime
import sys


def log(message="", file=None, flush=True):
    """Write one human-readable, local-time-stamped log line."""
    if file is None:
        file = sys.stdout
    stamp = datetime.now().astimezone().strftime("%H:%M:%S")
    print(f"[{stamp}] {message}", file=file, flush=flush)
