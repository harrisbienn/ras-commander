"""Authenticate prepared hydraulic projects with direct rain and DSS flows or stages."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tempfile
from datetime import datetime, timedelta
from itertools import combinations
from pathlib import Path, PureWindowsPath
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .RasScenario import RasBoundaryLink, RasScenario, RasScenarioWorkspace
from .RasScenarioWorker import (
    RasScenarioWorker,
    _dss_pathname, _invalid, _nonempty_string, _object, _parse_model_time,
    _require_keys, _sha256, _sha256_string, _verify_file_sha256,
)
from .RasUnsteady import RasUnsteady
from .dss.RasDss import RasDss
from .hdf.HdfResultsProducts import HdfResultsProducts


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _absolute(value: Any) -> Path:
    path = Path(_nonempty_string(value, "local path"))
    _require(path.is_absolute(), f"Expected absolute local path: {path}")
    return path.resolve()


def _relative(value: Any) -> Path:
    path = PureWindowsPath(_nonempty_string(value, "project-relative DSS file"))
    _require(bool(path.parts) and not path.anchor and ".." not in path.parts
             and not any(":" in part for part in path.parts), f"Unsafe project-relative DSS file: {path}")
    return Path(*path.parts)


def check_destinations(payload: Mapping, request_file: Path, result_file: Path) -> None:
    """Check all input/output overlap before any result (including failure) can be written."""
    project = _absolute(payload["prepared_model"]["project"])
    inputs = [project.parent, request_file, _absolute(payload["execution"]["ras_executable"])]
    outputs = [result_file, _absolute(payload["workspace"]), _absolute(payload["products"]["directory"])]
    for left, right in combinations(outputs, 2):
        _require(not left.is_relative_to(right) and not right.is_relative_to(left),
                 f"Prepared-hydraulic outputs overlap: {left}, {right}")
    for target in outputs:
        for source in inputs:
            _require(not target.is_relative_to(source) and not source.is_relative_to(target),
                     f"Prepared-hydraulic input/output paths overlap: {source}, {target}")


def _fields(raw: Any, names: str, label: str) -> dict:
    row = _object(raw, label)
    _require_keys(row, required=set(names.split()), optional=set(), label=label)
    return {key: _sha256_string(value, key) if key.endswith("sha256") else value
            for key, value in row.items()}


def validate_inputs(payload: Mapping) -> dict:
    """Validate result-defining identities and unambiguous native receiving slots."""
    model = _fields(payload["prepared_model"], "project tree_sha256 plan geometry unsteady", "prepared_model")
    project = _absolute(model["project"])
    _require(project.suffix.lower() == ".prj", "prepared_model.project must identify a .prj file")
    for key in ("plan", "geometry", "unsteady"):
        _require(isinstance(model[key], str) and re.fullmatch(r"[0-9]{2}", model[key]),
                 f"prepared_model.{key} must be a two-digit native file number")
    model["project"] = str(project)
    rain = _fields(payload["precipitation"], "dss_file pathname sha256 source_sha256 forcing_end", "precipitation")
    rain["dss_file"] = _relative(rain["dss_file"]).as_posix()
    rain["pathname"] = _dss_pathname(rain["pathname"], "precipitation.pathname")
    forcing_end = _parse_model_time(rain["forcing_end"])
    _require(_parse_model_time(payload["model_window"]["start"]) < forcing_end <=
             _parse_model_time(payload["model_window"]["end"]), "Forcing cutoff outside model window")
    rain["forcing_end"] = forcing_end.isoformat()
    raw = payload["boundaries"]
    if not isinstance(raw, list) or not raw:
        _invalid("boundaries must be a nonempty array")
    boundaries = []
    stages = payload["schema"] == RasScenarioWorker.STAGE_REQUEST_SCHEMA
    locations = set()
    sources = {}
    for value in raw:
        row = _fields(value, "mapping_id boundary_index sa_2d_name expected_bc_type dss_file dss_path sha256 "
                      "upstream_response_id upstream_product_sha256 values_sha256"
                      + (" bc_line interval_minutes" if stages else ""), "boundary")
        _require(type(row["boundary_index"]) is int and row["boundary_index"] >= 0, "Invalid boundary_index")
        for key in ("mapping_id", "sa_2d_name", "expected_bc_type", "upstream_response_id"):
            row[key] = _nonempty_string(row[key], key)
        row["dss_path"] = _dss_pathname(row["dss_path"], "boundary.dss_path")
        row["dss_file"] = _relative(row["dss_file"]).as_posix()
        if stages:
            row["bc_line"] = _nonempty_string(row["bc_line"], "bc_line")
            location = (row["sa_2d_name"].casefold(), row["bc_line"].casefold())
            _require(location not in locations, f"Duplicate stage location: {location}")
            locations.add(location)
            minutes = row["interval_minutes"]
            _require(type(minutes) is int and minutes > 0, "Expected positive integer stage interval_minutes")
            _, parts = RasDss._split_dss_pathname(row["dss_path"])
            _require(row["expected_bc_type"] == "Stage Hydrograph" and
                     parts[2].upper() in {"STAGE", "STAGE-HW-DS"} and
                     parts[4].casefold() in {f"{minutes}minute", f"{minutes // 60}hour" if minutes % 60 == 0 else None},
                     "Expected stage DSS variable and interval")
            # Multiple receiving lines may use one series, but must agree on its origin.
            key = (row["dss_file"].casefold(), *(parts[i].casefold() for i in (0, 1, 2, 4, 5)))
            source = tuple(row[k] for k in ("sha256", "upstream_response_id", "upstream_product_sha256", "values_sha256"))
            _require(sources.setdefault(key, source) == source, "Conflicting shared stage provenance")
        boundaries.append(row)
    for key in ("mapping_id", "boundary_index"):
        _require(len({row[key] for row in boundaries}) == len(boundaries), f"Duplicate {key}")
    return {"prepared_model": model, "precipitation": rain, "boundaries": boundaries}


def _tree_identity(root: Path) -> dict:
    digest = hashlib.sha256()
    count = size = 0
    _require(root.is_dir(), f"Prepared project directory missing: {root}")

    def onerror(error: OSError) -> None:
        raise error

    paths = []
    for directory, dirs, files in os.walk(root, onerror=onerror):
        for name in dirs + files:
            path = Path(directory, name)
            info = path.lstat()
            _require(not path.is_symlink() and not getattr(info, "st_file_attributes", 0)
                     & stat.FILE_ATTRIBUTE_REPARSE_POINT, f"Linked project entry: {path}")
            if not stat.S_ISDIR(info.st_mode):
                _require(stat.S_ISREG(info.st_mode), f"Nonregular prepared input: {path}")
                paths.append((path.relative_to(root).as_posix(), path, info.st_size))
    for relative, path, length in sorted(paths, key=lambda row: row[0].casefold()):
        digest.update(f"{relative}\0{length}\n{_sha256(path)}\n".encode())
        count += 1
        size += length
    return {"tree_sha256": digest.hexdigest(), "file_count": count, "size_bytes": size}


def _one(text: str, name: str) -> str:
    values = re.findall("^" + re.escape(name) + r"=([^\r\n]*)$", text, re.MULTILINE)
    _require(len(values) == 1, f"Expected exactly one native {name} record")
    return values[0].strip()


def _read_series(path: Path, row: dict, start: datetime, end: datetime, minutes: int, *, stage: bool) -> dict:
    selector = row["dss_path"]

    def series_parts(value: str) -> tuple:
        _, parts = RasDss._split_dss_pathname(value)
        return tuple(parts[i].casefold() for i in (0, 1, 2, 4, 5))

    parts = series_parts(selector)
    records = [p for p in RasDss.get_catalog(path)["pathname"] if series_parts(p) == parts]
    units, variable = ("ft", "stage") if stage else ("cfs", "discharge")
    if stage:
        names = [name.casefold() for name in records]
        _require(len(names) == len(set(names)) and selector.casefold() in names,
                 f"Missing or ambiguous native stage record: {selector}")
    else:
        _require(bool(records) and parts[2] == "flow", f"Missing native FLOW series: {selector}")
    series = RasDss.read_timeseries(path, selector)
    expected = pd.date_range(start, end, freq=timedelta(minutes=minutes))
    series = series.loc[(series.index >= start) & (series.index <= end)]
    _require(series.index.equals(expected) and expected[-1] == end, f"Incomplete {variable} time axis: {selector}")
    _require(series.attrs["units"].casefold() == units and series.attrs["type"].upper() == "INST-VAL"
             and series.attrs["interval"] == minutes, f"Incompatible {variable} units/type/interval: {selector}")
    values = series["value"].to_numpy(dtype="<f8")
    actual = hashlib.sha256(values.tobytes()).hexdigest()
    _require(np.isfinite(values).all() and (values > -1e30).all() and actual == row["values_sha256"]
             and not (stage and np.isin(values, [-901, -902, -9999]).any()),
             f"Missing or mismatched signed {variable} ordinates: {selector}")
    return {**row, "native_record_count": len(records), "units": units, "data_type": "INST-VAL",
            "samples": len(values), "interval_minutes": minutes, "first": start.isoformat(), "last": end.isoformat(),
            f"min_{units}": float(values.min()), f"max_{units}": float(values.max())}


def _stage_binding(lines: list[str], row: dict) -> dict:
    """Verify an unmodified DSS stage at one exact area, line and native index."""
    block = RasUnsteady._select_boundary_block(
        lines, **{k: row[k] for k in ("boundary_index", "sa_2d_name", "bc_line", "expected_bc_type")})
    _require(block is not None, "Stage boundary selector did not match")
    settings = {}
    for line in lines[block["start_idx"] + 1:block["end_idx"]]:
        if not line.strip():
            continue
        key, sep, value = line.partition("=")
        _require(sep and key.strip() not in settings, f"Unexpected or duplicate stage setting: {key}")
        settings[key.strip()] = value.strip()
    inline = settings.pop("Interval", None)
    initial = settings.pop("Stage Hydrograph Use Initial Stage", None)
    _require(initial in {None, "-1", "0"}, "Unknown stage initialization")
    _require(settings.pop("Stage Hydrograph", None) == "0" and
             settings.pop("Use DSS", "").casefold() == "true" and
             settings.pop("DSS Path", None) == row["dss_path"] and
             _relative(settings.pop("DSS File", None)) == _relative(row["dss_file"]),
             f"Prepared native stage binding differs: {row['mapping_id']}")
    allowed = {"Stage Hydrograph TW Check": {"0"}, "Use Fixed Start Time": {"0", "false"},
               "Fixed Start Date/Time": {"", ","}, "Is Critical Boundary": {"0", "false"},
               "Critical Boundary Flow": {""}}
    for key, value in settings.items():
        _require(value.casefold() in allowed.get(key, ()), f"Unsupported stage modifier: {key}")
    return {"inline_interval": inline, "use_initial_stage": initial}


def _read_rain(path: Path, rain: dict, start: datetime, end: datetime) -> dict:
    cutoff = datetime.fromisoformat(rain["forcing_end"])
    selector = rain["pathname"]
    _, parts = RasDss._split_dss_pathname(selector)
    records = RasDss._select_grid_family_records(RasDss.get_catalog(path), selector, parts)
    _require(records[0][0] == start and records[-1][1] == end and records[0][2].casefold() == selector.casefold()
             and records[0][1] - start == timedelta(hours=1) and parts[2].casefold() == "precipitation",
             "Hourly direct precipitation family or extent differs")
    signature = mask = None
    dry_count = 0
    for rec in records:
        grid = RasDss.read_grid(path, rec[2])
        signature, mask = RasDss._validate_grid_record_metadata(grid, rec, signature, mask)
        _require(grid["units"].upper() == "MM" and grid["metadata"]["data_type_code"] == 1,
                 f"Expected interval precipitation depths in mm: {rec[2]}")
        valid = np.asarray(grid["data"])[~mask]
        _require(valid.size > 0 and (valid >= 0).all(), f"Invalid precipitation depths: {rec[2]}")
        _require(not rec[0] < cutoff < rec[1], "Storm cutoff falls within a grid interval")
        if rec[0] >= cutoff:
            _require((valid == 0).all(), f"Nonzero precipitation after cutoff: {rec[2]}")
            dry_count += 1
    return {**rain, "first_interval": records[0][2], "last_interval": records[-1][2],
            "observed_intervals": len(records) - dry_count, "explicit_zero_intervals": dry_count,
            "units": "mm", "interval_minutes": 60}


def _inspect(workspace: RasScenarioWorkspace, request: Mapping) -> dict:
    model, window = request["prepared_model"], request["model_window"]
    start, end = (datetime.fromisoformat(window[key]) for key in ("start", "end"))
    minutes = window["output_interval_minutes"]
    project_text = workspace.project_file.read_text(encoding="latin-1")
    plan_text = workspace.plan_file.read_text(encoding="latin-1")
    _require(_one(project_text, "Current Plan") == "p" + model["plan"] and
             _one(plan_text, "Geom File") == "g" + model["geometry"] and
             _one(plan_text, "Flow File") == "u" + model["unsteady"], "Prepared native plan/geometry/flow mismatch")
    _one(plan_text, "Simulation Date")
    _require(RasScenario._parse_simulation_window(plan_text) == (start, end), "Prepared native window mismatch")
    _require(_one(plan_text, "Output Interval").upper() == f"{minutes}MIN", "Prepared native output interval mismatch")
    geometry = workspace.project_file.with_suffix(".g" + model["geometry"] + ".hdf")
    crs = HdfResultsProducts.inspect_export_crs(geometry, crs_policy=request["products"]["crs_policy"])
    _require(crs["export_allowed"], f"Product CRS preflight failed: {crs['reason']}")
    newline = RasScenario.inspect_newlines(workspace.project_folder)
    _require(newline["consistent"], "Inconsistent authored RAS text line endings")
    flow = workspace.unsteady_file
    rows = request["boundaries"]
    links = tuple(RasBoundaryLink(bc_line=row.get("bc_line"), **{k: row[k] for k in ("mapping_id", "boundary_index", "sa_2d_name",
                                                          "expected_bc_type", "dss_path")}) for row in rows)
    crosswalk = RasScenario._geometry_boundary_crosswalk(workspace, links, plan_text)
    _require(all(crosswalk.values()), "Receiving boundary does not crosswalk to active geometry")
    stages = request["schema"] == RasScenarioWorker.STAGE_REQUEST_SCHEMA
    if stages:
        lines = flow.read_text(encoding="latin-1").splitlines()
        pairs = re.findall(r"^BC Line Name=([^\n]+)\nBC Line Storage Area=([^\n]+)",
                           geometry.with_suffix("").read_text(encoding="latin-1"), re.MULTILINE)
        locations = [(area.strip(), line.strip()) for line, area in pairs]
        for row in rows:
            _require(locations.count((row["sa_2d_name"], row["bc_line"])) == 1,
                     f"Stage line must belong to the specified area exactly once: {row['mapping_id']}")
    roster = RasUnsteady.get_dss_boundaries(flow)
    active_indices = [int(row.boundary_index) for row in roster.itertuples() if str(row.use_dss).casefold() == "true"]
    _require(sorted(active_indices) == sorted(row["boundary_index"] for row in rows), "Active DSS boundary roster differs")
    rain = request["precipitation"]
    config = RasUnsteady.get_met_precipitation_config(flow)
    attrs = config["hdf_attributes"]
    _require(config["enabled"] and int(attrs.get("Enabled", 0)) == 1 and
             config["mode"] == attrs.get("Mode") == "Gridded" and config["source"] == attrs.get("Source") == "DSS"
             and _relative(config["dss_filename"]) == _relative(attrs.get("DSS Filename")) == _relative(rain["dss_file"])
             and config["dss_pathname"] == attrs.get("DSS Pathname") == rain["pathname"],
             "Direct precipitation native text/HDF binding differs")
    with tempfile.TemporaryDirectory() as temp:
        # A native DSS open can update housekeeping bytes even on a read.
        def native_copy(row: dict, name: str) -> Path:
            path = Path(temp, name)
            shutil.copyfile(workspace.project_folder / row["dss_file"], path)
            _verify_file_sha256(path, row["sha256"], row["dss_file"], "prepared_input_identity")
            return path
        series = []
        for row in rows:
            if stages:
                binding = _stage_binding(lines, row)
                path = native_copy(row, f"stage-{row['boundary_index']}.dss")
                series.append({**binding, **_read_series(path, row, start, end, row["interval_minutes"], stage=True)})
                continue
            state = RasUnsteady.inspect_boundary_flow(flow, **{k: row[k] for k in ("boundary_index", "sa_2d_name", "expected_bc_type")})
            _require(state["use_dss"] and state["qmult"] == 1 and not state["unsupported_modifiers"] and
                     state["dss_path"] == row["dss_path"] and _relative(state["dss_file"]) == _relative(row["dss_file"]),
                     f"Prepared native flow binding or modifier differs: {row['mapping_id']}")
            path = native_copy(row, f"flow-{row['boundary_index']}.dss")
            series.append(_read_series(path, row, start, end, minutes, stage=False))
        rainfall = _read_rain(native_copy(rain, "rain.dss"), rain, start, end)
    return {"model_window": window, "plan": model["plan"], "geometry": model["geometry"], "unsteady": model["unsteady"],
            "newlines": {"\r\n": "CRLF", "\n": "LF", "\r": "CR"}[newline["convention"]],
            "geometry_crosswalk": crosswalk, "product_crs": crs,
            "boundaries": series, "precipitation": rainfall}


def verify_source_identity(request: Mapping) -> dict:
    model = request["prepared_model"]
    _verify_file_sha256(Path(request["execution"]["ras_executable"]), request["execution"]["executable_sha256"],
                        "RAS executable", "prepared_engine_identity")
    identity = _tree_identity(Path(model["project"]).parent)
    _require(identity["tree_sha256"] == model["tree_sha256"], "Sealed project tree digest mismatch")
    return identity


def prepare(request: Mapping, *, copy_workspace: bool) -> tuple[RasScenarioWorkspace, dict]:
    """Inspect the sealed project or make and authenticate an exclusive execution copy."""
    model = request["prepared_model"]
    project = Path(model["project"])
    source_root = project.parent
    root = Path(request["workspace"]) if copy_workspace else source_root
    for dest in (Path(request["workspace"]), Path(request["products"]["directory"])):
        if dest.exists():
            raise FileExistsError(f"Prepared worker destination already exists: {dest}")
    identity = verify_source_identity(request)
    plan = project.with_suffix(".p" + model["plan"])
    for suffix in (".hdf", ".tmp.hdf"):
        _require(not Path(str(plan) + suffix).exists(), f"Prepared source contains selected result HDF: {plan}{suffix}")
    if copy_workspace:
        shutil.copytree(source_root, root)
        _require(_tree_identity(root) == identity, "Execution copy differs from sealed project tree")
    window = request["model_window"]
    workspace = RasScenarioWorkspace(
        scenario_id=request["scenario"]["scenario_id"], source_project=project, project_folder=root,
        project_file=root / project.name, plan_number=model["plan"], plan_file=root / plan.name,
        unsteady_number=model["unsteady"], unsteady_file=root / project.with_suffix(".u" + model["unsteady"]).name,
        hydrology_source=None, hydrology_file=None, result_hdf=root / (plan.name + ".hdf"),
        boundary_mapping_ids=tuple(row["mapping_id"] for row in request["boundaries"]),
        simulation_start=window["start"], simulation_end=window["end"],
    )
    return workspace, {**identity, **_inspect(workspace, request)}


def check_result_axis(hdf: Path, window: Mapping) -> None:
    """Check actual native completion, mesh datasets and the complete requested time axis."""
    time = HdfResultsProducts.inspect_result(hdf)["time"]
    start, end = (datetime.fromisoformat(window[key]) for key in ("start", "end"))
    seconds = window["output_interval_minutes"] * 60
    _require(time["regular"] and time["interval_seconds"] == seconds and time["start"] == start.isoformat()
             and time["end"] == end.isoformat() and time["count"] == (end - start).total_seconds() / seconds + 1,
             "Completed result HDF time axis differs from the prescribed output clock")
