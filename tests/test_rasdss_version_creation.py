"""HEC-DSS major-version creation coverage."""

import numpy as np
from datetime import datetime, timedelta
import hashlib
import subprocess
import sys
import pandas as pd
import pytest

from ras_commander import RasDss


def _configure_dss_or_skip():
    try:
        RasDss._configure_jvm()
    except Exception as exc:
        pytest.skip(f"HEC-DSS Java bridge unavailable: {exc}")
    return RasDss


def test_catalog_preserves_each_physical_block_under_documented_time_series_aliases():
    source = {}
    for day in range(29):
        date = (datetime(2016, 3, 8) + timedelta(days=day)).strftime("%d%b%Y")
        for parameter in ("FLOW", "FLOW-INFLOW", "ELEV"):
            source[f"//RES/{parameter}/{date}/5Minute/Run:Hybrid/"] = 105
    for month in ("01Mar2016", "01Apr2016"):
        source[f"//RES/PRECIP-INC/{month}/1Hour/Run:Hybrid/"] = 100
    target = {path.upper().replace("/5MINUTE/", "/5MIN/"): code for path, code in source.items()}
    origin = RasDss._conversion_catalog_keys(source, source.__getitem__)
    assert len(origin) == 89
    assert origin == RasDss._conversion_catalog_keys(target, target.__getitem__)

    first, *others = target
    for changed in (others, [*target, first.replace("/RES/", "/OTHER/")],
                    [*others, first.replace("08MAR2016", "08MAR2015")]):
        assert origin != RasDss._conversion_catalog_keys(changed, lambda path: 105)


@pytest.mark.parametrize("code", [110, 200, 430])
def test_minute_alias_is_limited_to_regular_time_series(code):
    path = "/a/b/c/d/5Minute/f/"
    short = "/A/B/C/D/5MIN/F/"
    index = RasDss._conversion_catalog_keys
    assert index([path], lambda p: code) != index([short], lambda p: code)
    assert index([path], lambda p: 105) != index([short], lambda p: code)
    assert index([path], lambda p: code) == index([path.upper()], lambda p: code)
    assert index([path], lambda p: 105) != index([path.replace("5Minute", "5Minutes")], lambda p: 105)


@pytest.mark.parametrize("second", ["5MIN", "5MINUTE", "5Minute"])
def test_conversion_rejects_colliding_physical_paths(second):
    paths = ["/A/B/C/D/5Minute/F/", f"/A/B/C/D/{second}/F/"]
    with pytest.raises(RuntimeError, match="Duplicate physical"):
        RasDss._conversion_catalog_keys(paths, lambda p: 100)


def test_conversion_keeps_other_e_parts_literal_and_requires_a_known_type_for_minute_tokens():
    grid = "/SHG/B/PRECIP/08Mar2016:1800/08Mar2016:1900/F/"
    # Native type lookup is unnecessary for literal grid timestamps.
    assert list(RasDss._conversion_catalog_keys([grid], {}.__getitem__)) == [grid.upper()]
    with pytest.raises(RuntimeError, match="determine DSS record type"):
        RasDss._conversion_catalog_keys(["/A/B/C/D/5MIN/F/"], lambda p: 0)
    assert len(RasDss._conversion_catalog_keys(
        ["/A/straße/FLOW/D/5Min/F/", "/a/STRASSE/FLOW/d/5Minute/f/"], lambda p: 100
    )) == 2


def test_native_minute_series_conversion_preserves_blocks_and_values(tmp_path):
    dss = _configure_dss_or_skip()
    source, output = tmp_path / "regular7.dss", tmp_path / "regular6.dss"
    pathname = "//Reservoir/FLOW//5Minute/Run:Example/"
    times = pd.date_range("2016-03-08 23:45", periods=10, freq="5min")
    values = np.arange(len(times), dtype=float) + 1.25
    dss.write_timeseries(source, pathname, times, values, units="CFS", data_type="INST-VAL", dss_version=7)
    result = dss.convert_file_version(source, output, 6)
    assert (result["source_version"], result["output_version"]) == (7, 6)
    assert result["record_count"] == len(dss.get_catalog(source)) == len(dss.get_catalog(output))
    first_output_block = dss.get_catalog(output)["pathname"].iloc[0].split("/")
    first_output_block[4] = ""
    reread = dss.read_timeseries(output, "/".join(first_output_block))
    assert reread.index.equals(times.rename("datetime"))
    np.testing.assert_array_equal(reread["value"].to_numpy(), values)


def test_write_timeseries_can_create_version_6_file(tmp_path):
    dss = _configure_dss_or_skip()
    output = tmp_path / "boundary-v6.dss"
    pathname = "/BASIN/UPSTREAM/FLOW//5MIN/QUALIFICATION/"
    times = pd.date_range("2019-09-18 13:00", periods=5, freq="5min")
    values = np.array([100.0, 110.0, 125.0, 120.0, 115.0])

    dss.write_timeseries(
        output,
        pathname,
        times,
        values,
        units="CFS",
        data_type="INST-VAL",
        dss_version=6,
    )

    assert dss.get_file_version(output) == 6
    reread = dss.read_timeseries(output, pathname)
    assert reread.index.equals(times.rename("datetime"))
    np.testing.assert_array_equal(reread["value"].to_numpy(), values)


@pytest.mark.parametrize("version", [0, 5, 8])
def test_write_timeseries_rejects_unsupported_version(tmp_path, version):
    dss = _configure_dss_or_skip()

    with pytest.raises(ValueError, match="dss_version"):
        dss.write_timeseries(
            tmp_path / "invalid.dss",
            "/BASIN/UPSTREAM/FLOW//5MIN/QUALIFICATION/",
            pd.date_range("2019-09-18", periods=2, freq="5min"),
            [1.0, 2.0],
            dss_version=version,
        )


def test_native_grid_conversion_preserves_year_3000_values_and_mask(tmp_path):
    dss = _configure_dss_or_skip()
    source = tmp_path / "grid7.dss"
    output = tmp_path / "grid6.dss"
    values = np.array([[[0, 1.25], [np.nan, 35.5]]], dtype=np.float32)
    script = """
from datetime import datetime
import sys
import numpy as np
from ras_commander import RasDss
RasDss.write_grid_timeseries(
    sys.argv[1], "/SHG/TEST/PRECIP///SYNTHETIC/",
    np.array([[[0, 1.25], [np.nan, 35.5]]], dtype=np.float32),
    [datetime(3000, 1, 2), datetime(3000, 1, 2, 1)],
    {"crs": "SHG", "cellsize": 1000, "origin": (1000, 2000),
     "units": "MM", "data_type": "PER-CUM"},
)
"""
    subprocess.run([sys.executable, "-I", "-c", script, str(source)], check=True)
    paths = ["/SHG/TEST/PRECIP/02JAN3000:0000/02JAN3000:0100/SYNTHETIC/"]
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    result = dss.convert_file_version(source, output, 6)
    assert result["record_count"] == 1 and result["output_version"] == 6
    observed = dss.read_grid(output, paths[0])
    np.testing.assert_array_equal(observed["data"], values[0])
    assert observed["start_time"].to_pydatetime() == datetime(3000, 1, 2)
    assert observed["end_time"].to_pydatetime() == datetime(3000, 1, 2, 1)
    assert observed["units"] == "MM" and observed["data_type"] == "PER-CUM"
    assert observed["cell_size"] == 1000
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    with pytest.raises(FileExistsError):
        dss.convert_file_version(source, output, 6)
    with pytest.raises(ValueError, match="must differ"):
        dss.convert_file_version(source, source, 6)
    # Exercise the reverse conversion and same-version immutable copy too.
    roundtrip = tmp_path / "roundtrip7.dss"
    dss.convert_file_version(output, roundtrip, 7)
    np.testing.assert_array_equal(dss.read_grid(roundtrip, paths[0])["data"], values[0])
    same = tmp_path / "copy6.dss"
    dss.convert_file_version(output, same, 6)
    assert same.read_bytes() == output.read_bytes()
