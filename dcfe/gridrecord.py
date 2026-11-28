# dcFlexExtract - resumable ERA5 download and post-processing for FLEXPART input
# Copyright (C) 2026 the dcFlexExtract contributors
# SPDX-License-Identifier: CC-BY-4.0
"""Which --gridding were the files of a directory made with?

Neither the names nor the GRIB headers of the hourly files tell, and existing files are skipped, so without a
record a rerun with the other --gridding would silently keep the old data. A one-word text file records it: in
<rawdir>/<domain>/ for the model-level files built from ARCO-ERA5, and in the output directory for the hourly
FLEXPART files built from them. A record is only written while the directory holds no such files yet, so it is
never a guess. Files without a record (made by an earlier version) are accepted with a warning for the default,
exact, and refused for any other value."""
from __future__ import annotations

import logging
import re
from pathlib import Path

from . import era5
from .config import Config

LOG = logging.getLogger("dcfe")
NAME = "arco_gridding.txt"


class GriddingMismatch(Exception):
    pass


def read(directory: Path) -> str | None:
    try:
        word = (Path(directory) / NAME).read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return word if word in era5.GRIDDINGS else None


def write(directory: Path, gridding: str) -> None:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / NAME).write_text(gridding + "\n")


def forget(directory: Path) -> None:
    (Path(directory) / NAME).unlink(missing_ok=True)


def arco_files(domain_dir: Path) -> list[Path]:
    """the model-level files built from ARCO-ERA5 under <rawdir>/<domain>/"""
    return sorted(Path(domain_dir).glob("*/ARCO_ML_*.grb"))


def has_outputs(cfg: Config, outdir: Path) -> bool:
    """does the directory hold hourly FLEXPART files of this grid, of any period?"""
    pattern = re.compile(rf"EA{round(cfg.grid * 100):03d}\d{{8}}")
    return Path(outdir).is_dir() and any(pattern.fullmatch(p.name) for p in Path(outdir).iterdir())


def check(directory: Path, wanted: str, what: str) -> bool:
    """`directory` holds `what`, made earlier. Raises GriddingMismatch if they must not be used for a run with
    --gridding `wanted`; returns True if the record confirms them, False if there is no record."""
    have = read(directory)
    if have == wanted:
        return True
    if have is not None:
        raise GriddingMismatch(
            f"{what} in {directory} were made with --gridding {have}, this run asks for --gridding {wanted}. Existing "
            f"files are skipped, not rebuilt, so the two would be mixed or the old data kept. Use a new --outdir, or "
            f"give --gridding {have}" + (" (with --source mixed or arco)." if have != era5.DEFAULT_GRIDDING else "."))
    if wanted != era5.DEFAULT_GRIDDING:
        raise GriddingMismatch(
            f"{what} in {directory} have no record of their --gridding, so they cannot be used for --gridding "
            f"{wanted}. Use a new --outdir. Only if you know that they were made with --gridding {wanted}, record it: "
            f"echo {wanted} > {Path(directory) / NAME}")
    LOG.warning("%s in %s have no record of their --gridding (made by an earlier version?): assuming %s",
                what, directory, wanted)
    return False
