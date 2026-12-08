# dcFlexExtract - resumable ERA5 download and post-processing for FLEXPART input
# Copyright (C) 2026 the dcFlexExtract contributors
# SPDX-License-Identifier: CC-BY-4.0
#
# Builds on flex_extract, (C) 2014-2020 Anne Philipp, Leopold Haimberger and Petra Seibert
# (CC BY 4.0; https://www.flexpart.eu/wiki/FpInputMetEcmwf). See NOTICE.md.

"""Days that ARCO-ERA5 lacks (`download --skip-missing`): a note and a script that gets them from MARS.

ARCO-ERA5 has holes: objects that answer HTTP 404 although the days around them exist (e.g. CIWC 2026-04-10
17-23 UTC). With --skip-missing the download leaves such a day out and goes on; this module writes

    <outdir>/arco_missing.txt          the days and the first missing object of each
    <outdir>/get_missing_from_mars.sh  'dcfe.sh download --source mars' for those days, into the same raw directory

`process` with the run's own options then finds the MARS files by content. The unit is a day, as MARS delivers days.
"""
from __future__ import annotations

import os
import shlex
from datetime import date, datetime, timedelta
from pathlib import Path

from .config import Config
from .runlog import LOG

NOTE, SCRIPT = "arco_missing.txt", "get_missing_from_mars.sh"
DCFE_SH = Path(__file__).resolve().parent.parent / "dcfe.sh"


def missing_days(cfg: Config, ml_skipped: dict, nc_skipped: dict) -> dict[date, list[str]]:
    """day of the period -> missing objects. A flux padding day (start-1, end+1) maps to the neighbouring day of the
    period: the MARS download of that day includes the padding fluxes. The static fields map to the first day."""
    out: dict[date, list[str]] = {}
    for day, url in ml_skipped.items():
        out.setdefault(day, []).append(url)
    for (_kind, day), url in nc_skipped.items():
        out.setdefault(min(max(day, cfg.start), cfg.end), []).append(url)
    return dict(sorted(out.items()))


def blocks(days) -> list[tuple[date, date]]:
    """runs of consecutive days"""
    out: list[list[date]] = []
    for d in sorted(days):
        if out and d - out[-1][1] == timedelta(days=1):
            out[-1][1] = d
        else:
            out.append([d, d])
    return [(a, b) for a, b in out]


def mars_command(cfg: Config, first: date, last: date) -> str:
    args = [str(DCFE_SH), "download", "--source", "mars", "--start", f"{first:%Y%m%d}", "--end", f"{last:%Y%m%d}",
            "--area", *(f"{v:g}" for v in (cfg.north, cfg.west, cfg.south, cfg.east)), "--grid", f"{cfg.grid:g}",
            "--levels", str(cfg.level_first), str(cfg.level_last), "--pressure", cfg.pressure,
            "--outdir", str(Path(cfg.outdir).resolve())]
    if Path(cfg.rawdir).resolve() != (Path(cfg.outdir) / "raw").resolve():
        args += ["--rawdir", str(Path(cfg.rawdir).resolve())]
    return shlex.join(args)


def write(cfg: Config, days: dict[date, list[str]]) -> tuple[Path, Path]:
    """(re)write the note and the script for `days`; atomic, so an interrupted run leaves a correct pair"""
    out = Path(cfg.outdir)
    out.mkdir(parents=True, exist_ok=True)
    now = f"{datetime.now():%Y-%m-%d %H:%M}"
    note = [f"# {now}: days that ARCO-ERA5 lacks for this run; dcfe download --skip-missing left them out.",
            f"# {SCRIPT} gets them from CDS/MARS. day, first missing object(s):"]
    note += [f"{d:%Y-%m-%d}  {' '.join(urls)}" for d, urls in days.items()]
    script = ["#!/bin/bash",
              f"# Written by dcfe download --skip-missing on {now}. ARCO-ERA5 lacks data for these days (see {NOTE}).",
              "# This gets them from CDS/MARS (needs a CDS account, ~/.cdsapirc) into the same raw directory. Each line",
              "# runs until its data is downloaded (MARS queue: hours or days). Model levels from MARS are gridded the",
              "# MARS way (like --gridding mars), so these days differ slightly from ARCO days made with --gridding exact.",
              "# Afterwards run 'dcfe.sh process' with the same options as before: it finds the MARS files by content.",
              "set -e"]
    script += [mars_command(cfg, a, b) for a, b in blocks(days)]
    for path, lines, mode in ((out / NOTE, note, 0o644), (out / SCRIPT, script, 0o755)):
        tmp = path.with_name(path.name + ".part")
        tmp.write_text("\n".join(lines) + "\n")
        os.chmod(tmp, mode & ~_umask())
        os.replace(tmp, path)
    return out / NOTE, out / SCRIPT


def _umask() -> int:
    m = os.umask(0)
    os.umask(m)
    return m


def forget(cfg: Config) -> None:
    """a complete run: the note and the script of an earlier run no longer apply"""
    for name in (NOTE, SCRIPT):
        p = Path(cfg.outdir) / name
        if p.exists():
            p.unlink()
            LOG.info("nothing is missing any more: removed %s", p)


def report(days: dict[date, list[str]], note: Path, script: Path) -> None:
    """the last lines of the run; red on a terminal (see runlog)"""
    red = {"red": True}
    LOG.error("ARCO-ERA5 lacks data for %d day(s), left out of this run: %s", len(days),
              ", ".join(f"{d:%Y-%m-%d}" for d in days), extra=red)
    LOG.error("  what is missing: %s", note, extra=red)
    LOG.error("  get these days from MARS: bash %s   (then run process as before)", script, extra=red)
