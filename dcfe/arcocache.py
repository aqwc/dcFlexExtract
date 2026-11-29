# dcFlexExtract - resumable ERA5 download and post-processing for FLEXPART input
# Copyright (C) 2026 the dcFlexExtract contributors
# SPDX-License-Identifier: CC-BY-4.0
#
# Builds on flex_extract, (C) 2014-2020 Anne Philipp, Leopold Haimberger and Petra Seibert
# (CC BY 4.0; https://www.flexpart.eu/wiki/FpInputMetEcmwf). See NOTICE.md.

"""Optional local copy of the global ARCO-ERA5 objects (--arco-cache DIR).

ARCO-ERA5 is read as global objects: one Zarr chunk per variable, model level and hour, and one NetCDF file per
single-level variable and day. They do not depend on the area, grid or --gridding of a run, so a copy of them serves
any later run, also of other users who share the directory. The NetCDF files lie under the bucket's own path. The
chunks (hundreds per hour) would be too many files for the quota of a cluster file system, so all chunks of one hour
are kept in one uncompressed zip, co/packs/YYYY/MM/DD/HH.zip, whose member names are the paths in the bucket.

  * Files are written under a unique temporary name and renamed: several runs can fill one cache at the same time.
    A pack is rewritten with its old and new members when the hour is finished (flush). If two runs do that for the
    same hour at the same moment, the members that only the first one added can be lost; they are downloaded again
    when needed. No file locks are used.
  * They are created with the permissions of the user's umask (use umask 002 and a setgid directory for a group).
  * Only final ERA5 is kept. Preliminary ERA5T may be revised, and a copy would go on being used.
  * The cache is never required: if it cannot be written (read-only, disk full) the run warns once and goes on.
  * Nothing is ever removed because of age or size.
"""
from __future__ import annotations

import logging
import os
import shutil
import socket
import threading
import zipfile
from datetime import datetime
from pathlib import Path

LOG = logging.getLogger("dcfe")


def pack_path(T: datetime) -> str:
    return f"co/packs/{T:%Y/%m/%d/%H}.zip"


class _Pack:
    """The zip of one hour while it is in use: the existing file (`old`) and the new members, which are collected
    in a temporary zip (`new`) until flush(). Guarded by ObjectCache._io."""

    def __init__(self):
        self.old: zipfile.ZipFile | None = None
        self.new: zipfile.ZipFile | None = None
        self.tmp: Path | None = None
        self.names: set[str] = set()      # members of `new`
        self.bad: set[str] = set()        # unreadable members of `old`: not copied


class ObjectCache:
    """The cache under `root`. Thread-safe (the Zarr chunks are read by a thread pool). NetCDF files are single
    files (path, add_file, discard); chunks are members of hourly packs (read, write, forget, then flush)."""

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.hits = 0            # objects taken from the cache
        self.added = 0           # objects written to it
        self._lock = threading.Lock()
        self._io = threading.Lock()                  # the open packs
        self._packs: dict[str, _Pack] = {}
        self._writable = True

    def path(self, rel: str) -> Path:
        return self.root / rel

    def used(self) -> None:
        with self._lock:
            self.hits += 1

    # ------------------------------------------------------------------------------------------- hourly packs
    def _pack(self, rel: str) -> _Pack:
        p = self._packs.get(rel)
        if p is None:
            p = self._packs[rel] = _Pack()
            p.old = self._open(self.path(rel))
        return p

    @staticmethod
    def _open(path: Path) -> zipfile.ZipFile | None:
        try:
            return zipfile.ZipFile(path)
        except OSError:                                      # not there (or not readable): download
            return None
        except Exception as e:                               # noqa: BLE001 - BadZipFile and relatives
            LOG.warning("ARCO cache: %s is damaged (%s); its data is downloaded again", path, e)
            return None

    def read(self, rel: str, name: str) -> bytes | None:
        """member `name` of the pack `rel`, or None"""
        with self._io:
            p = self._pack(rel)
            if p.old is None or name in p.bad:
                return None
            try:
                return p.old.read(name) or None              # checks the CRC
            except KeyError:
                return None
            except Exception as e:                           # noqa: BLE001 - BadZipFile, OSError, EOFError, ...
                LOG.warning("ARCO cache: %s in %s is damaged (%s); downloading it again", name, self.path(rel), e)
                p.bad.add(name)
                return None

    def forget(self, rel: str, name: str) -> None:
        """do not keep the existing member `name`"""
        with self._io:
            self._pack(rel).bad.add(name)

    def write(self, rel: str, name: str, data: bytes) -> None:
        """add a member; it is in the cache only after flush()"""
        with self._io:
            if not self._writable:
                return
            p = self._pack(rel)
            if name in p.names:
                return
            try:
                if p.new is None:
                    dest = self.path(rel)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    p.tmp = self._tmp(dest)
                    p.new = zipfile.ZipFile(p.tmp, "w", zipfile.ZIP_STORED)     # the chunks are compressed already
                p.new.writestr(name, data)
                p.names.add(name)
            except OSError as e:
                self._drop_new(p)
                self._unwritable(e)

    def flush(self) -> None:
        """write the packs that have new members, and close all"""
        with self._io:
            packs, self._packs = self._packs, {}
            for rel, p in packs.items():
                if p.old is not None:
                    p.old.close()
                if p.new is None:
                    continue
                if not self._writable:
                    self._drop_new(p)
                    continue
                dest = self.path(rel)
                try:
                    now = self._open(dest)                   # opened again: another run may have added to it
                    if now is not None:
                        with now:
                            for name in sorted(set(now.namelist()) - p.names):
                                try:
                                    data = now.read(name)
                                except Exception:            # noqa: BLE001 - damaged: leave it out
                                    continue
                                if name not in p.bad:
                                    p.new.writestr(name, data)
                    p.new.close()
                    os.replace(p.tmp, dest)
                except OSError as e:
                    self._drop_new(p)
                    self._unwritable(e)
                    continue
                except BaseException:                        # interrupted while copying
                    self._drop_new(p)
                    raise
                with self._lock:
                    self.added += len(p.names)

    @staticmethod
    def _drop_new(p: _Pack) -> None:
        try:
            if p.new is not None:
                p.new.close()
        except (OSError, ValueError):
            pass
        try:
            if p.tmp is not None:
                p.tmp.unlink(missing_ok=True)
        except OSError:
            pass
        p.new, p.tmp, p.names = None, None, set()

    # ------------------------------------------------------------------------------------------- single files
    def add_file(self, rel: str, source: Path) -> None:
        if not self._writable:
            return
        dest = self.path(rel)
        tmp = self._tmp(dest)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copyfile(source, tmp)
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)                  # only still there if something failed
        except OSError as e:
            self._unwritable(e)
            return
        with self._lock:
            self.added += 1

    def discard(self, rel: str) -> None:
        try:
            self.path(rel).unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _tmp(dest: Path) -> Path:
        return dest.with_name(f".{dest.name}.{socket.gethostname()}.{os.getpid()}.{os.urandom(4).hex()}.tmp")

    def _unwritable(self, e: OSError) -> None:
        with self._lock:
            if self._writable:
                self._writable = False
                LOG.warning("ARCO cache %s cannot be written (%s): the run goes on without adding to it", self.root, e)
