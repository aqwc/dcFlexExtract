# dcFlexExtract - resumable ERA5 download and post-processing for FLEXPART input
# Copyright (C) 2026 the dcFlexExtract contributors
# SPDX-License-Identifier: CC-BY-4.0
"""--arco-cache, with the fake bucket of test_arco.py and the fake NetCDF files of test_arconc.py."""
import io
import logging
import os
import zipfile
from datetime import date, datetime

import pytest

from dcfe import arco, arconc
from dcfe.__main__ import build_parser
from dcfe.arcocache import ObjectCache, pack_path
from test_arco import FakeBucket, cfg

pytest.importorskip("numcodecs")
T = datetime(2023, 8, 30, 14)


class Recording(FakeBucket):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.urls = []

    def __call__(self, url):
        self.urls.append(url.split("/co/")[1])
        return super().__call__(url)

    def data(self):
        """the data chunks that were downloaded (not metadata, axes)"""
        return [u for u in self.urls if u.split("/")[1] in arco.CACHED_VARS and u.split("/")[-1][0] != "."]


def pack(tmp_path):
    return tmp_path / "cache" / pack_path(T)


def members(path):
    with zipfile.ZipFile(path) as z:
        assert z.testzip() is None and len(set(z.namelist())) == len(z.namelist())
        return {n: z.read(n) for n in z.namelist()}


def all_files(tmp_path):
    return [p for p in (tmp_path / "cache").rglob("*") if p.is_file()]


def build(c, bucket, cache):
    b = arco.HourBuilder(c, arco.Store(get=bucket, cache=cache))
    h = b.build(T)
    return b"".join(arco.messages(c, h, b.A, b.B))


def test_another_area_is_built_from_the_cache_alone_and_is_identical(tmp_path):
    other = dict(area=(11, 20, 9, 24))
    first, second, plain = Recording(), Recording(), Recording()
    cache = ObjectCache(tmp_path / "cache")
    build(cfg(tmp_path), first, cache)
    assert cache.added == len(first.data()) > 0 and cache.hits == 0
    again = ObjectCache(tmp_path / "cache")
    got = build(cfg(tmp_path, **other), second, again)
    assert second.data() == [] and again.hits == cache.added and again.added == 0
    assert got == build(cfg(tmp_path, **other), plain, None)
    assert all_files(tmp_path) == [pack(tmp_path)]                           # one file for the hour, no temporaries
    assert sorted(members(pack(tmp_path))) == sorted(first.data())           # no metadata, no axes


def test_more_levels_download_only_what_is_missing(tmp_path):
    cache = ObjectCache(tmp_path / "cache")
    build(cfg(tmp_path, levels=(8, 10)), Recording(), cache)
    before = members(pack(tmp_path))
    more = Recording()
    build(cfg(tmp_path, levels=(6, 10)), more, cache)
    assert more.data() and {int(u.split("/")[-1].split(".")[1]) for u in more.data()} <= {5, 6}   # level index 5, 6
    after = members(pack(tmp_path))                                          # old and new members in the same file
    assert sorted(after) == sorted([*before, *more.data()]) and all(after[n] == before[n] for n in before)
    assert cache.added == len(after) and all_files(tmp_path) == [pack(tmp_path)]


def test_preliminary_data_is_not_kept(tmp_path):
    cache = ObjectCache(tmp_path / "cache")
    build(cfg(tmp_path), Recording(stop="2023-08-29", stop_t="2023-09-02"), cache)
    assert cache.added == 0 and not (tmp_path / "cache").exists()


@pytest.mark.parametrize("damage", ["short chunk", "bad checksum", "cut off pack"])
def test_damaged_data_is_downloaded_again_and_repaired(tmp_path, caplog, damage):
    good = build(cfg(tmp_path), Recording(), ObjectCache(tmp_path / "cache"))
    original = members(pack(tmp_path))
    name = next(n for n in original if n.startswith(f"{arco.WIND}/t/"))
    if damage == "short chunk":                         # a valid zip holding an incomplete compressed chunk
        with zipfile.ZipFile(pack(tmp_path), "w") as z:
            for n, data in original.items():
                z.writestr(n, data[: len(data) // 2] if n == name else data)
    else:
        raw = bytearray(pack(tmp_path).read_bytes())
        if damage == "bad checksum":
            raw[raw.index(original[name]) + 20] ^= 0xff
        else:
            raw = raw[: len(raw) // 2]
        pack(tmp_path).write_bytes(raw)
    repair = Recording()
    with caplog.at_level(logging.WARNING, "dcfe"):
        assert build(cfg(tmp_path), repair, ObjectCache(tmp_path / "cache")) == good
    assert sorted(repair.data()) == sorted(original if damage == "cut off pack" else [name]) and "damaged" in caplog.text
    assert members(pack(tmp_path)) == original and all_files(tmp_path) == [pack(tmp_path)]


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_an_interrupted_hour_keeps_what_was_downloaded(tmp_path, monkeypatch, error):
    def fail(*a, **k):
        raise error("stop")

    monkeypatch.setattr(arco.spectral, "continuity_flux", fail)     # after all downloads of the blocks
    first = Recording()
    with pytest.raises(error):
        build(cfg(tmp_path), first, ObjectCache(tmp_path / "cache"))
    assert sorted(members(pack(tmp_path))) == sorted(first.data()) and all_files(tmp_path) == [pack(tmp_path)]


def test_two_runs_adding_to_one_hour_keep_each_others_data(tmp_path):
    one, two = ObjectCache(tmp_path / "cache"), ObjectCache(tmp_path / "cache")
    rel = pack_path(T)
    one.write(rel, "a", b"1")
    two.write(rel, "b", b"2")                           # both open while there is no pack yet
    one.flush()
    assert all_files(tmp_path) != [pack(tmp_path)]      # the other run's temporary is still there
    two.flush()
    assert members(pack(tmp_path)) == {"a": b"1", "b": b"2"} and all_files(tmp_path) == [pack(tmp_path)]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_a_cache_that_cannot_be_written_does_not_stop_the_run(tmp_path, caplog):
    d = tmp_path / "cache"
    d.mkdir(); d.chmod(0o555)
    try:
        cache = ObjectCache(d)
        with caplog.at_level(logging.WARNING, "dcfe"):
            assert build(cfg(tmp_path), Recording(), cache)
            cache.add_file("co/raw/x.nc", __file__)
        assert cache.added == 0 and caplog.text.count("cannot be written") == 1
    finally:
        d.chmod(0o755)


def test_files_follow_the_umask(tmp_path):
    old = os.umask(0o002)
    try:
        c = ObjectCache(tmp_path / "cache")
        c.write("co/a/0.zip", "m", b"x")
        c.flush()
        c.add_file("co/b/c.nc", __file__)
    finally:
        os.umask(old)
    for rel in ("co/a/0.zip", "co/b/c.nc"):
        assert c.path(rel).stat().st_mode & 0o777 == 0o664


def test_netcdf_files_are_reused_for_another_area(tmp_path):
    pytest.importorskip("netCDF4")
    from test_arconc import cfg as nccfg, fake_fetch
    calls = []

    def fetch(url, dest):
        calls.append(url)
        fake_fetch(url, dest)

    def run(sub, final, **kw):
        cache = ObjectCache(tmp_path / "cache")
        dl = arconc.NcDownloader(nccfg(tmp_path / sub, end="20230830", **kw), fetch_fn=fetch, log=lambda s: None,
                                 cache=cache, final_until=final)
        while dl.step():
            pass
        return cache

    c = run("a", date(2023, 8, 30))                  # the flux padding day 31 is "preliminary" here
    assert len(calls) == 4 + 9 + 3 * 6 and c.added == 4 + 9 + 2 * 6
    calls.clear()
    c = run("b", date(2023, 8, 30), area=(10, 6, 9, 7))
    assert len(calls) == 6 and all("/08/31/" in u for u in calls) and c.hits == 4 + 9 + 2 * 6
    victim = next((tmp_path / "cache").rglob("surface.nc"))
    victim.write_bytes(b"not a netcdf file")
    calls.clear()
    c = run("c", date(2023, 8, 30))
    assert len(calls) == 6 + 1 and c.added == 1 and victim.stat().st_size > 100


def test_a_download_that_ends_early_is_refused(tmp_path, monkeypatch):
    class Short(io.BytesIO):
        headers = {"Content-Length": "10"}

    monkeypatch.setattr(arconc.urllib.request, "urlopen", lambda *a, **k: Short(b"abc"))
    monkeypatch.setattr(arconc.time, "sleep", lambda s: None)
    with pytest.raises(OSError, match="incomplete"):
        arconc.fetch("http://x/a/b/c/d.nc", tmp_path / "d.nc")
    assert not (tmp_path / "d.nc").exists()


def test_the_option_needs_an_arco_source(tmp_path):
    assert cfg(tmp_path, arco_cache=tmp_path).arco_cache == tmp_path
    with pytest.raises(ValueError, match="--arco-cache"):
        cfg(tmp_path, source="mars", arco_cache=tmp_path)
    a = build_parser().parse_args("download --start 20230830 --end 20230830 --area 61 21 59 25 --arco-cache X".split())
    assert a.arco_cache == "X"


@pytest.mark.parametrize("cmd", ["plan", "process"])
@pytest.mark.parametrize("source", ["mars", "arco"])
def test_the_other_commands_accept_and_ignore_the_option(tmp_path, cmd, source):
    from dcfe.__main__ import _cfg
    a = build_parser().parse_args(f"{cmd} --start 20230830 --end 20230830 --area 61 21 59 25 --source {source} "
                                  f"--arco-cache {tmp_path / 'cache'}".split())
    assert _cfg(a).arco_cache is None and not (tmp_path / "cache").exists()
