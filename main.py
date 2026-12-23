"""Sandbox entrypoint for the make.fun Predicted Stocks Week 01 entry.

The grader runs this file inside a sandbox with no network access. Its only
job is to copy PREDICTED.json from the bot directory to the output
directory so the submitted entry can be matched to the live paper-trading
account. It reads no secrets and makes no network calls.
"""

import json
import os
import shutil
import sys

PLACEHOLDER = {"handle": "pending", "order": {}, "receipt": {}}


def source_candidates():
    candidates = []
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR")
    if bot_dir:
        candidates.append(os.path.join(bot_dir, "PREDICTED.json"))
    candidates.append("/bot/PREDICTED.json")
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(script_dir, "PREDICTED.json"))
    candidates.append(os.path.join(os.getcwd(), "PREDICTED.json"))
    return candidates


def destination_path():
    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR")
    if output_dir:
        return os.path.join(output_dir, "PREDICTED.json")
    return "/output/PREDICTED.json"


def main():
    dest = destination_path()
    dest_dir = os.path.dirname(dest)
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except OSError:
        # Sandbox without a writable /output: fall back to a local folder.
        dest_dir = os.path.join(os.getcwd(), "output")
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, "PREDICTED.json")

    for src in source_candidates():
        if os.path.isfile(src) and os.path.abspath(src) != os.path.abspath(dest):
            shutil.copyfile(src, dest)
            print(f"copied {src} -> {dest}")
            return 0

    # No source found: still emit a valid placeholder so the output
    # contract holds instead of failing the whole run.
    with open(dest, "w", encoding="utf-8") as fh:
        json.dump(PLACEHOLDER, fh)
        fh.write("\n")
    print(f"no PREDICTED.json source found; wrote placeholder to {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
