"""Pause or resume a single platform's workers without restarting the application."""

import argparse
import os
from pathlib import Path
from catalog import DATA


def flag(directory, platform):
    if platform not in ("telegram", "vk"):
        raise ValueError("Unknown platform")
    return directory / f".pause-{platform}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=("telegram", "vk"))
    parser.add_argument("operation", choices=("pause", "resume", "status"))
    args = parser.parse_args()
    path = flag(Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or DATA), args.platform)
    if args.operation == "pause":
        path.touch()
    elif args.operation == "resume":
        path.unlink(missing_ok=True)
    print(f"{args.platform}: " + ("на паузе" if path.exists() else "пауза снята"))
