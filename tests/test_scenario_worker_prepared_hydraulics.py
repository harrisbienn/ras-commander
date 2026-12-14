"""Solver-free coverage for the prepared hydraulic worker and its native readback gates."""

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ras_commander import HdfResultsProducts, RasScenario, RasScenarioWorker
from ras_commander import _prepared_hydraulics as hydraulic
from ras_commander.RasScenarioWorker import main
from test_rasdss_grid_zero_tail import RECORDS, _fake_grid
from test_scenario_worker import _install_success_fakes


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = tmp_path / "prepared"
    root.mkdir()
    project = root / "Fixture.prj"
    project.write_text("Current Plan=p06\n")
    project.with_suffix(".p06").write_text(
        "Plan Title=Prepared\nGeom File=g03\nFlow File=u03\n"
        "Simulation Date=01JAN2020,00:00,01JAN2020,02:00\nOutput Interval=15MIN\n")
    project.with_suffix(".g03").write_text("Storage Area=Store\n")
    engine = tmp_path / "engine"
    engine.write_bytes(b"identity only")
    boundaries, blocks, series = [], [], {}
    for i, name in enumerate(["North", "South"]):
        selector = f"/MODEL/{name}/FLOW/01Jan2020/15Minute/SCENARIO/"
        values = np.arange(-4, 5, dtype="<f8") * (1 + i)
        native_file = f"{name}.dss"
        (root / native_file).write_bytes(name.encode())
        boundaries.append(dict(mapping_id=name, boundary_index=i, sa_2d_name="Store",
                               expected_bc_type="Lateral Inflow Hydrograph", dss_file=native_file,
                               dss_path=selector, sha256=sha(name.encode()), upstream_response_id=name,
                               upstream_product_sha256=sha((name + "product").encode()),
                               values_sha256=sha(values.tobytes())))
        blocks.extend(["Boundary Location=,,,,,Store,,,", "Interval=1HOUR", "Lateral Inflow Hydrograph= 0",
                       f"DSS File={native_file}", f"DSS Path={selector}", "Use DSS=True"])
        frame = pd.DataFrame({"value": values}, index=pd.date_range("2020-01-01", periods=9, freq="15min"))
        frame.attrs.update(units="cfs", type="INST-VAL", interval=15)
        series[selector] = frame
    project.with_suffix(".u03").write_text("\n".join(blocks) + "\n")
    (root / "rain.dss").write_bytes(b"rain")
    import h5py
    with h5py.File(str(project.with_suffix(".u03")) + ".hdf", "w") as hdf:
        group = hdf.create_group("Event Conditions/Meteorology/Precipitation")
        group.attrs.update({"Mode": "Gridded", "Source": "DSS", "Enabled": 1,
                            "DSS Filename": "rain.dss", "DSS Pathname": RECORDS[0]})
    with project.with_suffix(".u03").open("a") as f:
        f.write("Precipitation Mode=Enable\n")
        for key, val in [("Mode", "Gridded"), ("Gridded Source", "DSS"),
                         ("Gridded DSS Filename", "rain.dss"), ("Gridded DSS Pathname", RECORDS[0])]:
            f.write(f"Met BC=Precipitation|{key}={val}\n")
    rain = dict(dss_file="rain.dss", pathname=RECORDS[0], sha256=sha(b"rain"),
                source_sha256=sha(b"storm"), forcing_end="2020-01-01T01:00:00")
    request = dict(schema=RasScenarioWorker.HYDRAULIC_REQUEST_SCHEMA, scenario=dict(
        scenario_id="fixture", specification_sha256="a" * 64), prepared_model=dict(
        project=str(project), tree_sha256=hydraulic._tree_identity(root)["tree_sha256"],
        plan="06", geometry="03", unsteady="03"), boundaries=boundaries, precipitation=rain,
        model_window=dict(start="2020-01-01T00:00:00", end="2020-01-01T02:00:00",
                          time_zone="Etc/GMT", output_interval_minutes=15), workspace=str(tmp_path / "compute"),
        products=dict(directory=str(tmp_path / "exports"), crs_policy="strict"), execution=dict(
            ras_executable=str(engine), executable_sha256=sha(engine.read_bytes()), timeout_seconds=440, cores=None))
    grids = {path: _fake_grid([[i]], *path.strip("/").split("/")[3:5]) for i, path in zip((2, 0), RECORDS)}
    monkeypatch.setattr(hydraulic.RasDss, "get_catalog", lambda path: pd.DataFrame({
        "pathname": RECORDS if path.name == "rain.dss" else [boundaries[int(path.stem.split("-")[1])]["dss_path"]]}))
    monkeypatch.setattr(hydraulic.RasDss, "read_grid", lambda path, name: grids[name])
    monkeypatch.setattr(hydraulic.RasDss, "read_timeseries", lambda path, name: series[name])
    monkeypatch.setattr(HdfResultsProducts, "inspect_export_crs",
                        lambda *_a, **_k: {"export_allowed": True, "reason": "fixture"})
    monkeypatch.setattr(RasScenario, "_geometry_boundary_crosswalk",
                        lambda w, links, t: {link.mapping_id: link.sa_2d_name == "Store" for link in links})
    return request, series, grids


def invoke(tmp_path, request, *, preflight=True, filename="result.json"):
    req = tmp_path / "request.json"
    result = tmp_path / filename
    req.write_text(json.dumps(request))
    args = ["--request", str(req), "--result", str(result)]
    if preflight:
        args.append("--preflight")
    code = main(args)
    return code, json.loads(result.read_bytes()) if result.exists() else None


def test_preflight_and_execution_copy(case, tmp_path, monkeypatch):
    request, _, _ = case
    source = Path(request["prepared_model"]["project"]).parent
    def stop_at_engine(workspace, *, ras_exe_path, timeout, num_cores):
        assert workspace.project_folder == Path(request["workspace"])
        assert workspace.hydrology_file is None
        assert timeout == 440 and num_cores is None
        assert Path(ras_exe_path).is_file()
        workspace.project_file.write_text("Changed only the execution copy")
        raise TimeoutError("bounded test stopped at the engine")
    monkeypatch.setattr(RasScenario, "execute", stop_at_engine)
    code, receipt = invoke(tmp_path, request)
    assert (code, receipt["status"], receipt["solver_executed"]) == (0, "passed", False)
    assert not Path(request["workspace"]).exists()
    assert [b["min_cfs"] for b in receipt["evidence"]["boundaries"]] == [-4, -8]
    assert receipt["evidence"]["precipitation"]["explicit_zero_intervals"] == 1
    code, failure = invoke(tmp_path, request, preflight=False, filename="compute.json")
    assert code != 0 and failure["error"]["classification"] == "timeout"
    assert failure["preparation"]["status"] == "passed"
    assert failure["error"]["retryable"] is False
    assert hydraulic._tree_identity(source)["tree_sha256"] == request["prepared_model"]["tree_sha256"]


@pytest.mark.parametrize("problem", [
    "swap", "truncated", "gap", "nonzero-tail", "wrong-flow-units", "wrong-rain-units", "wrong-mesh",
    "stale-tree", "stale-engine", "escape", "duplicate", "unexpected-result", "output-overlap",
])
def test_preflight_rejects_unusable_inputs(case, tmp_path, problem):
    request, series, grids = case
    root = Path(request["prepared_model"]["project"]).parent
    row = request["boundaries"][0]
    if problem == "swap":
        row["values_sha256"] = request["boundaries"][1]["values_sha256"]
    elif problem == "truncated":
        series[row["dss_path"]] = series[row["dss_path"]].iloc[:-1]
    elif problem == "gap":
        request["model_window"]["end"] = "2020-01-01T03:00:00"
    elif problem == "nonzero-tail":
        grids[RECORDS[1]]["data"][0, 0] = 1
    elif problem == "wrong-flow-units":
        series[row["dss_path"]].attrs["units"] = "cms"
    elif problem == "wrong-rain-units":
        grids[RECORDS[0]]["units"] = "in"
    elif problem == "wrong-mesh":
        row["sa_2d_name"] = "Absent"
    elif problem == "stale-tree":
        request["prepared_model"]["tree_sha256"] = "0" * 64
    elif problem == "stale-engine":
        request["execution"]["executable_sha256"] = "0" * 64
    elif problem == "escape":
        row["dss_file"] = "../elsewhere.dss"
    elif problem == "duplicate":
        row["boundary_index"] = 1
    elif problem == "unexpected-result":
        (root / "Fixture.p06.hdf").touch()
        request["prepared_model"]["tree_sha256"] = hydraulic._tree_identity(root)["tree_sha256"]
    elif problem == "output-overlap":
        request["workspace"] = str(root / "compute")
    code, receipt = invoke(tmp_path, request)
    assert code != 0
    if receipt:
        assert not receipt["solver_executed"] and receipt["status"] == "failed"
    assert not Path(request["workspace"]).exists()


def test_reject_result_gaps(case, monkeypatch):
    window = case[0]["model_window"]
    clock = dict(start=window["start"], end=window["end"], count=9, regular=True, interval_seconds=900)
    monkeypatch.setattr(HdfResultsProducts, "inspect_result", lambda _: {"time": clock})
    hydraulic.check_result_axis(Path("fixture.hdf"), window)
    clock["count"] = 8
    with pytest.raises(ValueError, match="time axis"):
        hydraulic.check_result_axis(Path("fixture.hdf"), window)


def test_completed_execution_exports_and_reuses_evidence(case, tmp_path, monkeypatch):
    request = case[0]
    window = request["model_window"]
    calls = _install_success_fakes(monkeypatch, request)
    monkeypatch.setattr(HdfResultsProducts, "inspect_result", lambda _: {
        "time": {"start": window["start"], "end": window["end"], "regular": True,
                 "interval_seconds": 900, "count": 9}})
    code, receipt = invoke(tmp_path, request, preflight=False)
    assert code == 0 and receipt["status"] == "succeeded"
    assert receipt["result_hdf"]["sha256"] and receipt["products"]["manifest"]["sha256"]
    assert invoke(tmp_path, request, preflight=False) == (code, receipt)
    assert calls["execute"] == calls["export"] == 1


def test_packaged_schema_matches_request(case):
    jsonschema = pytest.importorskip("jsonschema")
    schema_path = Path(hydraulic.__file__).parent / "contracts" / "scenario-worker-request-v1.4.schema.json"
    schema = json.loads(schema_path.read_bytes())
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate(case[0], schema)


@pytest.fixture
def stage_case(case):
    request, series, _ = case
    request["schema"] = RasScenarioWorker.STAGE_REQUEST_SCHEMA
    request["model_window"]["output_interval_minutes"] = 30
    project = Path(request["prepared_model"]["project"])
    plan = project.with_suffix(".p06")
    plan.write_text(plan.read_text().replace("15MIN", "30MIN"))
    flow = project.with_suffix(".u03")
    trailer = flow.read_text().split("Precipitation Mode=")[-1]
    first, second = request["boundaries"]
    frame = series[first["dss_path"]]
    frame.attrs.update(units="ft")
    first.update(expected_bc_type="Stage Hydrograph", interval_minutes=15,
                 dss_path=first["dss_path"].replace("/FLOW/", "/STAGE-HW-DS/"))
    series[first["dss_path"]] = frame
    second.update({k: v for k, v in first.items() if k not in {"mapping_id", "boundary_index"}})
    blocks, geometry = [], ["Storage Area=Store"]
    for row in (first, second):
        name = row["bc_line"] = row["mapping_id"]
        geometry.extend([f"BC Line Name={name}", "BC Line Storage Area=Store"])
        blocks.extend([f"Boundary Location=,,,,,Store,,{name},", "Interval=1HOUR", "Stage Hydrograph= 0",
                       "Stage Hydrograph Use Initial Stage=-1", f"DSS File={row['dss_file']}",
                       f"DSS Path={row['dss_path']}", "Use DSS=True", "Use Fixed Start Time=False"])
    project.with_suffix(".g03").write_text("\n".join(geometry) + "\n")
    flow.write_text("\n".join(blocks) + "\nPrecipitation Mode=" + trailer)
    request["prepared_model"]["tree_sha256"] = hydraulic._tree_identity(project.parent)["tree_sha256"]
    return request, frame, project


def test_stage_fanout_and_independent_clocks(stage_case, tmp_path):
    request, _, _ = stage_case
    code, receipt = invoke(tmp_path, request)
    assert code == 0, receipt
    assert receipt["solver_executed"] is False
    rows = receipt["evidence"]["boundaries"]
    assert [b["bc_line"] for b in rows] == ["North", "South"]
    assert all(b["samples"] == 9 and b["interval_minutes"] == 15 and b["min_ft"] == -4 for b in rows)
    assert receipt["evidence"]["model_window"]["output_interval_minutes"] == 30


def test_stage_schema(stage_case):
    jsonschema = pytest.importorskip("jsonschema")
    path = Path(hydraulic.__file__).parent / "contracts" / "scenario-worker-request-v1.5.schema.json"
    jsonschema.validate(stage_case[0], json.loads(path.read_bytes()))


@pytest.mark.parametrize("problem", ["flow", "clock", "units", "type", "interval", "sentinel", "gap",
                                    "duplicate", "swap", "producer", "area", "fixed", "legacy", "modified"])
def test_stage_preflight_refuses_incompatible_inputs(stage_case, tmp_path, problem):
    request, frame, project = stage_case
    first, second = request["boundaries"]
    if problem == "flow":
        first["dss_path"] = first["dss_path"].replace("STAGE-HW-DS", "FLOW")
    elif problem == "clock":
        first["interval_minutes"] = 30
    elif problem in ("units", "type", "interval"):
        frame.attrs[problem] = {"units": "cfs", "type": "PER-AVER", "interval": 30}[problem]
    elif problem in ("sentinel", "modified"):
        frame.iloc[1, 0] = -901 if problem == "sentinel" else 11
        if problem == "sentinel":
            first["values_sha256"] = second["values_sha256"] = sha(frame["value"].to_numpy(dtype="<f8").tobytes())
    elif problem == "gap":
        frame.drop(index=frame.index[1], inplace=True)
    elif problem == "duplicate":
        second["bc_line"] = first["bc_line"]
    elif problem == "swap":
        first["bc_line"], second["bc_line"] = second["bc_line"], first["bc_line"]
    elif problem == "producer":
        second["upstream_response_id"] = "other"
    elif problem == "legacy":
        request["schema"] = RasScenarioWorker.HYDRAULIC_REQUEST_SCHEMA
    else:
        path = project.with_suffix(".g03" if problem == "area" else ".u03")
        before, after = ("Line Storage Area=Store", "Line Storage Area=Other") if problem == "area" else ("False", "True")
        path.write_text(path.read_text().replace(before, after, 1))
        request["prepared_model"]["tree_sha256"] = hydraulic._tree_identity(project.parent)["tree_sha256"]
    code, receipt = invoke(tmp_path, request)
    assert code != 0 and receipt["status"] == "failed"
    assert not Path(request["workspace"]).exists()
