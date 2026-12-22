"""Runs one job in its own process, so a hostile or huge PDF can be timed out and killed.

usage: python -m cmyk.worker inspect|convert JOB_DIR
"""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

from .pipeline import UserError, convert, inspect


def write(path: Path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), "utf-8")
    for _ in range(50):          # Windows refuses to replace a file while it is being read
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            import time
            time.sleep(0.02)


def main():
    task, job = sys.argv[1], Path(sys.argv[2])

    def stage(name, done=None, total=None):
        write(job / "stage.json", {"stage": name, "done": done, "total": total})

    try:
        if task == "inspect":
            result = inspect(job / "input.pdf", stage)
        else:
            req = json.loads((job / "request.json").read_text("utf-8"))
            source = Path(req["source_rgb"]).read_bytes() if req["source_rgb"] else None
            result = convert(job / "input.pdf", job / "output.pdf", req["options"], req["profile"], source, stage)
        write(job / f"{task}.json", {"ok": True, "result": result})
    except UserError as exc:
        write(job / f"{task}.json", {"ok": False, "error": str(exc)})
    except Exception:
        traceback.print_exc()
        write(job / f"{task}.json", {"ok": False, "error": "This PDF contains something the converter could not process."})


if __name__ == "__main__":
    main()
