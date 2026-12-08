# dcFlexExtract - resumable ERA5 download and post-processing for FLEXPART input
# Copyright (C) 2026 the dcFlexExtract contributors
# SPDX-License-Identifier: CC-BY-4.0
#
# Builds on flex_extract, (C) 2014-2020 Anne Philipp, Leopold Haimberger and Petra Seibert
# (CC BY 4.0; https://www.flexpart.eu/wiki/FpInputMetEcmwf). See NOTICE.md.

"""download --skip-missing: holes in ARCO-ERA5 are skipped per day, noted, and a MARS script is written."""
import io
import logging
import os
import shlex
import urllib.error
from datetime import date, datetime
from pathlib import Path

import pytest

from dcfe import arco, arcogaps, arconc, runlog
from dcfe.config import Config

from test_arco import FakeBucket, cfg as ml_cfg
from test_arconc import cfg as nc_cfg, fake_fetch


def holey(bucket, store, hours):
    """the bucket without the CIWC chunks of these hours"""
    def get(url):
        if "/ciwc/" in url and any(f"/ciwc/{store.index(arco.MOIST, T)}." in url for T in hours):
            raise arco.ArcoMissing(url)
        return bucket(url)
    return get


def test_a_missing_chunk_skips_its_day_and_the_run_goes_on(tmp_path):
    c = ml_cfg(tmp_path, end="20230831")
    store = arco.Store(get=None)
    store._get = holey(FakeBucket(stop="2023-09-30", stop_t="2023-09-30"), store, [datetime(2023, 8, 30, 3)])
    calls = []
    d = arco.ArcoDownloader(c, store=store, log=lambda s: None, skip_missing=True, on_skip=lambda: calls.append(1))
    while d.step():
        pass
    assert list(d.skipped) == [date(2023, 8, 30)] and "/ciwc/" in d.skipped[date(2023, 8, 30)] and calls == [1]
    built = sorted(p.name for p in (Path(c.rawdir) / c.domain_tag).rglob("*.grb"))
    assert len(built) == 3 + 24                           # 00-02 UTC of the 30th stay, all of the 31st
    assert d.pending() == []


def test_without_the_option_a_missing_chunk_stops_the_run(tmp_path):
    c = ml_cfg(tmp_path)
    store = arco.Store(get=None)
    store._get = holey(FakeBucket(), store, [datetime(2023, 8, 30, 0)])
    with pytest.raises(arco.ArcoMissing):
        arco.ArcoDownloader(c, store=store, log=lambda s: None).step()


def test_a_missing_netcdf_file_skips_its_task_and_a_padding_day_maps_into_the_period(tmp_path):
    c = nc_cfg(tmp_path)

    def fetch(url, dest):
        if "/2023/08/29/" in url:                          # the flux padding day before the run
            raise arconc.NcMissing(url)
        fake_fetch(url, dest)
    d = arconc.NcDownloader(c, fetch_fn=fetch, log=lambda s: None, skip_missing=True)
    while d.step():
        pass
    assert list(d.skipped) == [("flux", date(2023, 8, 29))] and d.pending() == []
    assert list(arcogaps.missing_days(c, {}, d.skipped)) == [date(2023, 8, 30)]


def test_fetch_does_not_retry_a_missing_file(tmp_path, monkeypatch):
    calls = []

    def urlopen(url, timeout):
        calls.append(url)
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO())
    monkeypatch.setattr(arconc.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(arconc.time, "sleep", lambda s: pytest.fail("no retry for a 404"))
    with pytest.raises(arconc.NcMissing):
        arconc.fetch("https://x/surface.nc", tmp_path / "a.nc")
    assert len(calls) == 1 and not list(tmp_path.iterdir())


def test_note_and_script_list_the_days_in_runs_of_consecutive_days(tmp_path):
    c = Config.make("20260301", "20260630", (60, 20, 59, 21), 0.25, (50, 137), rawdir=tmp_path / "my raw",
                    outdir=tmp_path / "out", source="arco")
    days = arcogaps.missing_days(c, {date(2026, 4, 10): "u1", date(2026, 4, 11): "u2", date(2026, 5, 2): "u3"},
                                 {("static", date(2026, 3, 1)): "u4"})
    assert list(days) == [date(2026, 3, 1), date(2026, 4, 10), date(2026, 4, 11), date(2026, 5, 2)]
    note, script = arcogaps.write(c, days)
    assert "2026-04-10  u1" in note.read_text() and os.access(script, os.X_OK)
    lines = [shlex.split(l) for l in script.read_text().splitlines() if "dcfe.sh" in l and not l.startswith("#")]
    assert [(l[l.index("--start") + 1], l[l.index("--end") + 1]) for l in lines] == \
        [("20260301", "20260301"), ("20260410", "20260411"), ("20260502", "20260502")]
    l = lines[0]
    assert l[1:4] == ["download", "--source", "mars"] and Path(l[0]).name == "dcfe.sh"
    assert l[l.index("--area") + 1:l.index("--area") + 5] == ["60", "20", "59", "21"]
    assert l[l.index("--levels") + 1:l.index("--levels") + 3] == ["50", "137"]
    assert l[l.index("--rawdir") + 1] == str((tmp_path / "my raw").resolve())   # quoted, so the space survives
    assert "--arco-cache" not in l and "--gridding" not in l
    arcogaps.forget(c)
    assert not note.exists() and not script.exists()


def test_red_only_on_a_terminal(monkeypatch):
    rec = logging.LogRecord("dcfe", logging.ERROR, "", 0, "days missing", None, None)
    rec.red = True

    class Tty(io.StringIO):
        def isatty(self):
            return True
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert runlog._Console(Tty()).format(rec) == "\033[1;31mdays missing\033[0m"
    assert runlog._Console(io.StringIO()).format(rec) == "days missing"
    plain = logging.LogRecord("dcfe", logging.INFO, "", 0, "ok", None, None)
    assert runlog._Console(Tty()).format(plain) == "ok"


def test_download_without_the_option_names_the_hole_and_the_option(monkeypatch, caplog):
    from dcfe import __main__ as m

    def boom(a):
        raise arco.ArcoMissing("https://bucket/ciwc/1106897.134.0")
    monkeypatch.setattr(m, "_download", boom)
    with caplog.at_level(logging.ERROR, logger="dcfe"):
        monkeypatch.setattr(runlog.LOG, "propagate", True)
        assert m.cmd_download(None) == 1
    assert "1106897.134.0" in caplog.text and "--skip-missing" in caplog.text
