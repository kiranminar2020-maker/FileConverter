"""Finds CMYK output profiles installed on this computer.

Profiles are not part of the repository: most may not be redistributed freely. Anything in service/profiles or uploaded by the user works too.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .color import ProfileError, describe, open_profile

HERE = Path(__file__).resolve().parent.parent
LOCAL = HERE / "profiles"

KNOWN = [
    ("fogra39", "Coated FOGRA39 (ISO Coated v2)", "FOGRA39", "Offset on coated paper, Europe and much of Asia",
     ["ISOcoated_v2_eci.icc", "CoatedFOGRA39.icc"], "https://www.eci.org"),
    ("fogra39-300", "ISO Coated v2 300% (FOGRA39)", "FOGRA39", "Like FOGRA39, with total ink limited to 300%",
     ["ISOcoated_v2_300_eci.icc"], "https://www.eci.org"),
    ("fogra51", "PSO Coated v3 (FOGRA51)", "FOGRA51", "Current European standard for premium coated paper",
     ["PSOcoated_v3.icc"], "https://www.eci.org"),
    ("fogra52", "PSO Uncoated v3 (FOGRA52)", "FOGRA52", "Current European standard for uncoated paper",
     ["PSOuncoated_v3_FOGRA52.icc"], "https://www.eci.org"),
    ("gracol2013", "GRACoL 2013 (CRPC6)", "CGATS21_CRPC6", "Sheetfed offset on coated paper, North America",
     ["GRACoL2013_CRPC6.icc"], "https://www.color.org/registry/"),
    ("gracol2006", "Coated GRACoL 2006", "CGATS TR 006", "Older North American sheetfed standard",
     ["CoatedGRACoL2006.icc", "GRACoL2006_Coated1v2.icc"], "https://www.color.org/registry/"),
    ("swop", "U.S. Web Coated (SWOP) v2", "CGATS TR 001", "Web offset magazines, North America",
     ["USWebCoatedSWOP.icc"], ""),
    ("swop2006", "SWOP 2006 Coated 3", "CGATS TR 003", "Web offset on grade 3 paper, North America",
     ["SWOP2006_Coated3v2.icc"], "https://www.color.org/registry/"),
    ("fogra29", "Uncoated FOGRA29", "FOGRA29", "Offset on uncoated paper",
     ["UncoatedFOGRA29.icc"], ""),
    ("japan2011", "Japan Color 2011 Coated", "JC201103", "Sheetfed offset on coated paper, Japan",
     ["JapanColor2011Coated.icc"], "https://www.color.org/registry/"),
    ("japan2001", "Japan Color 2001 Coated", "JC200103", "Sheetfed offset on coated paper, Japan",
     ["JapanColor2001Coated.icc"], ""),
]


def folders() -> list[Path]:
    env = os.environ
    found = [LOCAL]
    for base in (env.get("CommonProgramFiles(x86)"), env.get("CommonProgramFiles")):
        if base:
            found += [Path(base, "Adobe/Color/Profiles/Recommended"), Path(base, "Adobe/Color/Profiles")]
    if env.get("SystemRoot"):
        found.append(Path(env["SystemRoot"], "System32/spool/drivers/color"))
    found += [Path("/Library/ColorSync/Profiles"), Path("/Library/ColorSync/Profiles/Recommended"),
              Path("/Library/Application Support/Adobe/Color/Profiles/Recommended"),
              Path.home() / "Library/ColorSync/Profiles",
              Path("/usr/share/color/icc"), Path("/usr/share/color/icc/ghostscript")]
    return [f for f in found if f.is_dir()]


def catalogue(uploads: Path | None = None) -> list[dict]:
    """Profiles for the picker. `path` is for internal use and must not leave the service."""
    dirs = folders()
    out, used = [], set()
    for pid, name, condition, note, files, source in KNOWN:
        path = next((d / f for f in files for d in dirs if (d / f).is_file()), None)
        out.append({"id": pid, "name": name, "condition": condition, "note": note,
                    "available": path is not None, "source": source, "path": path})
        if path:
            used.add(path.name)
    extra = [(LOCAL, "Added to the profiles folder")] + ([(uploads, "Uploaded")] if uploads else [])
    for folder, note in extra:
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.ic[cm]")):
            if path.name in used:
                continue
            try:
                name = describe(open_profile(path.read_bytes(), "CMYK"))
            except ProfileError:
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            out.append({"id": f"file-{digest}", "name": name, "condition": "Custom", "note": note,
                        "available": True, "source": "", "path": path})
    return out


def find(profile_id: str, uploads: Path | None = None) -> dict | None:
    return next((p for p in catalogue(uploads) if p["id"] == profile_id and p["available"]), None)
