# dcFlexExtract - resumable ERA5 download and post-processing for FLEXPART input
# Copyright (C) 2026 the dcFlexExtract contributors
# SPDX-License-Identifier: CC-BY-4.0
"""download and process stop when existing files were made with another --gridding"""
import logging
from datetime import datetime

import pytest

from dcfe import arco, gridrecord
from dcfe.__main__ import _arco_sources, main
from dcfe.config import Config

AREA = (60, 20, 59, 21)


def cfg(tmp_path, gridding="exact", **kw):
    return Config.make("20220101", "20220101", AREA, 0.25, outdir=tmp_path / "out", rawdir=tmp_path / "out" / "raw",
                       source="mixed", gridding=gridding, **kw)


def test_check(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, "dcfe"):
        assert gridrecord.check(tmp_path, "exact", "files") is False
    assert "no record" in caplog.text
    with pytest.raises(gridrecord.GriddingMismatch, match="no record"):
        gridrecord.check(tmp_path, "mars", "files")
    gridrecord.write(tmp_path, "mars")
    assert gridrecord.check(tmp_path, "mars", "files") is True
    with pytest.raises(gridrecord.GriddingMismatch, match="made with --gridding mars"):
        gridrecord.check(tmp_path, "exact", "files")
    (tmp_path / gridrecord.NAME).write_text("garbage\n")
    assert gridrecord.read(tmp_path) is None


def test_has_outputs_knows_hourly_names_only(tmp_path):
    c = cfg(tmp_path)
    for name in ("EA025.txt", "EA05022010100", "AVAILABLE", "EA02522010100.part"):
        (tmp_path / name).write_text("")
    assert not gridrecord.has_outputs(c, tmp_path) and not gridrecord.has_outputs(c, tmp_path / "nowhere")
    (tmp_path / "EA02519070100").write_text("")
    assert gridrecord.has_outputs(c, tmp_path)


class FakeBuilder:
    A = B = None

    def build(self, T):
        return T


def build_one(monkeypatch, c):
    monkeypatch.setattr(arco, "messages", lambda *a: [b"GRIB"])
    store = type("S", (), {"cache": None})()
    dl = arco.ArcoDownloader(c, store=store, log=lambda *_: None)
    dl._builder = FakeBuilder()
    assert dl.step()


@pytest.mark.parametrize("gridding", ["exact", "mars"])
def test_download_records_the_first_file_of_a_domain(tmp_path, monkeypatch, gridding):
    c = cfg(tmp_path, gridding)
    domain = c.rawdir / c.domain_tag
    gridrecord.write(domain, "mars" if gridding == "exact" else "exact")      # stale: no model-level files left
    build_one(monkeypatch, c)
    build_one(monkeypatch, c)
    assert gridrecord.read(domain) == gridding and len(gridrecord.arco_files(domain)) == 2


def test_download_does_not_guess_a_record_for_older_files(tmp_path, monkeypatch):
    c = cfg(tmp_path)
    old = arco.hour_path(c, datetime(2022, 1, 1, 23))
    old.parent.mkdir(parents=True)
    old.write_bytes(b"GRIB")
    build_one(monkeypatch, c)
    assert gridrecord.read(c.rawdir / c.domain_tag) is None


@pytest.mark.parametrize("where,recorded,wanted", [("raw", "exact", "mars"), ("raw", "mars", "exact"),
                                                   ("raw", None, "mars"), ("out", "exact", "mars"),
                                                   ("out", "mars", "exact")])
def test_download_stops_before_any_network_access(tmp_path, monkeypatch, recorded, wanted, where):
    c = cfg(tmp_path, wanted)
    monkeypatch.setattr(arco, "Store", lambda **kw: pytest.fail("network access"))
    if where == "raw":
        old = arco.hour_path(c, datetime(2022, 1, 1))
        old.parent.mkdir(parents=True)
        old.write_bytes(b"GRIB")
        d = c.rawdir / c.domain_tag
    else:
        d = c.outdir
        d.mkdir(parents=True)
        (d / "EA02522010100").write_bytes(b"GRIB")
    if recorded:
        gridrecord.write(d, recorded)
    with pytest.raises(SystemExit, match="--gridding"):
        _arco_sources(c)


# ------------------------------------------------------------------------------------------------ process
def setup_run(tmp_path, raw_record=None, out_record=None, old_output=False):
    """an outdir with one ARCO-named raw file on the domain grid; returns (outdir, domain dir)"""
    from test_area_check import message
    c = cfg(tmp_path)
    f = arco.hour_path(c, datetime(2022, 1, 1))
    f.parent.mkdir(parents=True)
    f.write_bytes(message(AREA))
    if raw_record:
        gridrecord.write(c.rawdir / c.domain_tag, raw_record)
    if old_output:
        (c.outdir / "EA02522010100").write_bytes(message(AREA))
    if out_record:
        gridrecord.write(c.outdir, out_record)
    return c.outdir, c.rawdir / c.domain_tag


def run_process(monkeypatch, outdir, *more, build=True):
    """process with the building of the files faked; returns the exit status"""
    from dcfe import process
    from dcfe.config import Config as C

    def fake(ix, c, T, exe, out, *a):
        f = out / process.out_name(c, T)
        if not f.exists():
            from test_area_check import message
            f.write_bytes(message(AREA))
        return f
    monkeypatch.setattr(process, "build_hour", fake)
    monkeypatch.setattr(process, "missing", lambda *a: [])
    with pytest.raises(SystemExit) as e:
        main(["process", "--start", "20220101", "--end", "20220101", "--area", *map(str, AREA), "--source", "mixed",
              "--outdir", str(outdir), *more])
    return e.value.code


@pytest.mark.parametrize("gridding", ["exact", "mars"])
def test_process_records_new_output(tmp_path, monkeypatch, gridding):
    out, _ = setup_run(tmp_path, raw_record=gridding)
    gridrecord.write(out, "mars" if gridding == "exact" else "exact")        # stale: there is no hourly file
    assert run_process(monkeypatch, out, "--gridding", gridding) == 0
    assert gridrecord.read(out) == gridding
    assert run_process(monkeypatch, out, "--gridding", gridding) == 0       # and running again is fine


@pytest.mark.parametrize("kw,wanted", [
    (dict(raw_record="exact"), "mars"),
    (dict(raw_record="mars"), "exact"),
    (dict(), "mars"),
    (dict(raw_record="mars", out_record="exact", old_output=True), "mars"),
    (dict(raw_record="mars", old_output=True), "mars"),
])
def test_process_stops_and_writes_nothing(tmp_path, monkeypatch, kw, wanted):
    out, _ = setup_run(tmp_path, **kw)
    before = sorted(p.name for p in out.rglob("*") if "logs" not in p.parts)
    for more in ((), ("--check",), ("--remove-raw",)):
        assert run_process(monkeypatch, out, "--gridding", wanted, *more) == 2
    assert sorted(p.name for p in out.rglob("*") if "logs" not in p.parts) == before


def test_process_accepts_older_files_with_exact_and_records_nothing(tmp_path, monkeypatch, capsys):
    out, _ = setup_run(tmp_path)
    assert run_process(monkeypatch, out) == 0
    assert "no record" in "".join(capsys.readouterr()) and gridrecord.read(out) is None


def test_check_writes_no_record(tmp_path, monkeypatch):
    out, _ = setup_run(tmp_path, raw_record="exact")
    assert run_process(monkeypatch, out, "--check") == 0
    assert gridrecord.read(out) is None


def test_remove_raw_removes_the_record_with_the_files(tmp_path, monkeypatch):
    out, domain = setup_run(tmp_path, raw_record="exact")
    assert run_process(monkeypatch, out, "--remove-raw") == 0
    assert not domain.exists() and gridrecord.read(out) == "exact"
