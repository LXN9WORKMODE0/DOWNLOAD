"""Download and verify regional IFS forecasts. Run with --help for entry points."""
import argparse
import calendar
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import shutil
import re
import sys
from threading import Event, Lock, Thread
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import eccodes as ec
from ecmwfapi import ECMWFService
from ecmwfapi import api as ecmwf_api
from ecmwfapi.api import ANONYMOUS_APIKEY_VALUES, get_apikey_values

from reuse_fields import annual_filename, plan_reuse, references_present


HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "plan.json").read_text(encoding="utf-8-sig"))
CUTOVER = datetime.fromisoformat(CONFIG["first_upgraded_run_utc"])
GROUPS = CONFIG["groups"]
PARTS = {"surface": ("oper", "sfc"), "pressure": ("oper", "pl"), "wave": ("wave", "sfc")}


def package(group, part):
    selected = GROUPS[group]
    names = selected.get(part, [])
    if not names:
        return None
    levels = selected["levels"] if part == "pressure" else []
    return {**{k:v for k,v in CONFIG.items() if k not in ("groups","param_ids","accumulated")},
            "group":group, "area_nwse":selected.get("area_nwse",CONFIG["area_nwse"]),
            "part":part, "stream":PARTS[part][0], "levtype":PARTS[part][1],
            "levels":levels, "parameters":{p:CONFIG["param_ids"][p] for p in names},
            "accumulated_ids":[CONFIG["param_ids"][p] for p in names if p in CONFIG["accumulated"]]}


def horizon(cycle):
    return CONFIG["horizon_before_after_hours"][int(cycle >= CUTOVER)]


def steps(cycle):
    early = CONFIG["early_through_hours"]
    stride = CONFIG["later_step_hours"]
    return list(range(0, early+1, CONFIG["early_step_hours"])) + list(range(early+stride, horizon(cycle)+1, stride))

class IncompleteArchiveError(RuntimeError):
    """All possible batches were processed, but archive coverage prevents annual verification."""


SIZES = (1, 2, 4, 8)
MAX_ORDER_BYTES = 50_000_000_000
MAX_ORDER_FIELDS = 600_000
GRIB1_ENDPOINT_TABLES = {8: 128, 9: 128, 144: 128, 169: 128, 175: 128, 182: 128, 228: 128, 228021: 228}
HYDROLOGY_SUPPLEMENTAL = frozenset(("sf", "e", "sro", "ssro", "sd", "swvl1", "swvl2", "swvl3", "swvl4"))


def save(path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf8")
    tmp.replace(path)


@contextmanager
def writer_lock(path):
    # OS releases the lock on exit, including crashes.
    with path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def writer(root, plan):
    root.mkdir(parents=True, exist_ok=True)
    with writer_lock(root / ".writer"):
        spec = root / "plan.json"
        if spec.exists() and json.loads(spec.read_text(encoding="utf8")) != plan:
            raise ValueError("Configuration differs from stored plan; use a separate --root.")
        if not spec.exists():
            save(spec, plan)
        yield


def direct_opener(*handlers):
    return build_opener(ProxyHandler({}), *handlers)


_mars_transport_lock = Lock()
_mars_transport_users = 0


@contextmanager
def mars_transport():
    # Overlapping catalogue and retrieval calls must keep both SDK HTTP entry points direct.
    global _mars_transport_users, _mars_original_transport
    with _mars_transport_lock:
        if not _mars_transport_users:
            _mars_original_transport = ecmwf_api.build_opener, ecmwf_api.urlopen
            ecmwf_api.build_opener = direct_opener
            ecmwf_api.urlopen = direct_opener().open
        _mars_transport_users += 1
    try:
        yield
    finally:
        with _mars_transport_lock:
            _mars_transport_users -= 1
            if not _mars_transport_users:
                ecmwf_api.build_opener, ecmwf_api.urlopen = _mars_original_transport


def execute_mars(selection, target, log):
    with mars_transport():
        return ECMWFService("mars", log=log).execute(selection, str(target))


def mars_connection():
    key, url, email = get_apikey_values()
    return ecmwf_api.Connection(url.rstrip("/"), key=key, email=email)


def submit_order(root, batch, plan, cost):
    receipt = root / f"{tag(batch)}.pending.json"
    if receipt.exists():
        raise ValueError(f"An ECMWF order is already recorded in {receipt}")
    return send_order(receipt, request(batch, plan), cost)


def send_order(receipt, selection, cost, *, previous=None):
    with mars_transport():
        connection = mars_connection()
        connection.submit(connection.url + "/services/mars/requests", selection)
    if not connection.location:
        raise RuntimeError("MARS did not return an order location")
    submitted = datetime.now(timezone.utc).isoformat()
    order = {"location": connection.location, "request_id": connection.last["name"],
             "submitted_utc": submitted, "cost": cost,
             "status_events": [{"status": connection.status or "submitted", "utc": submitted}]}
    if previous:
        order["replaced_request_id"] = previous["request_id"]
    save(receipt, order)
    return receipt


class ServerAbortedOrder(RuntimeError):
    """MARS confirmed that the order ended because the server closed the connection."""


def replace_aborted_order(receipt, target, batch, plan):
    previous = json.loads(receipt.read_text(encoding="utf-8"))
    if (previous["status_events"][-1]["status"] != "aborted"
            or previous.get("replaced_request_id") or previous.get("replacement_started_utc")
            or (target.exists() and target.stat().st_size)):
        raise RuntimeError(f"Cannot safely replace MARS order: {receipt}")
    selection = request(batch, plan)
    # Persist the attempt before POST so an ambiguous response cannot trigger another submission.
    previous["replacement_started_utc"] = datetime.now(timezone.utc).isoformat()
    save(receipt, previous)
    save(receipt.with_suffix(".aborted.json"), previous)
    print(f"MARS aborted {tag(batch)} after a server disconnect. Resubmitting once.", flush=True)
    return send_order(receipt, selection, previous["cost"], previous=previous)


def observe_order(receipt, pending, status):
    events = pending.setdefault("status_events", [])
    if status and (not events or events[-1]["status"] != status):
        events.append({"status": status, "utc": datetime.now(timezone.utc).isoformat()})
        try:
            save(receipt, pending)
        except PermissionError:
            events.pop()  # A dashboard read can briefly prevent replacement on Windows.


def watch_order(receipt, stopped):
    try:
        pending = json.loads(receipt.read_text(encoding="utf-8"))
        connection = mars_connection()
        origin, location = urlsplit(connection.url), urlsplit(pending["location"])
        if (location.scheme, location.netloc) != (origin.scheme, origin.netloc):
            return
        headers = {"From": connection.email, "X-ECMWF-KEY": connection.key}
        opener = direct_opener(ecmwf_api.Ignore303)
        while not stopped.is_set() and receipt.exists():
            try:
                response = opener.open(Request(pending["location"], headers=headers), timeout=10)
            except HTTPError as error:
                if error.code != 400:
                    raise
                response = error
            with response:
                result = json.load(response)
                status = result.get("status")
                if response.status == 400 and status not in ("aborted", "failed", "cancelled"):
                    raise ValueError("Unexpected MARS order error")
            if stopped.is_set():
                return
            observe_order(receipt, pending, status)
            if status in ("complete", "aborted", "failed", "cancelled"):
                return
            stopped.wait(20)
    except (OSError, ValueError, KeyError, ecmwf_api.APIException) as error:
        print(f"Order status monitoring stopped: {type(error).__name__}", flush=True)


def write_transfer_progress(path, batch, downloaded, total, started, window_started, window_bytes):
    now = time.monotonic()
    if now - window_started < 1 and downloaded < total:
        return window_started, window_bytes
    rate = (downloaded - window_bytes) / max(now - window_started, 0.001)
    elapsed = now - started
    try:
        save(path, {"batch": batch, "downloaded_bytes": downloaded, "total_bytes": total,
                    "speed_bytes_s": round(rate, 1), "elapsed_s": round(elapsed, 1),
                    "sampled_utc": datetime.now(timezone.utc).isoformat()})
    except PermissionError:
        return window_started, window_bytes  # Windows may briefly hold the dashboard's read handle.
    return now, downloaded


def transfer_result(url, size, target, log, progress=None):
    started = time.monotonic()
    initial_size = target.stat().st_size if target.exists() else 0
    existing = initial_size
    window_started, window_bytes = started, initial_size
    for attempt in range(10):
        if existing > size:
            raise ValueError(f"Partial file is larger than the MARS result: {target}")
        if existing == size:
            break
        headers = {"Range": f"bytes={existing}-"} if existing else {}
        try:
            with direct_opener().open(Request(url, headers=headers), timeout=90) as response:
                if existing and (response.status != 206 or response.headers.get("Content-Range") !=
                                 f"bytes {existing}-{size - 1}/{size}"):
                    raise ValueError(f"MARS returned an unexpected byte range for {target}")
                log(f"Transferring {size - existing} bytes into {target}")
                with target.open("ab") as output:
                    while chunk := response.read(1024 * 1024):
                        output.write(chunk)
                        if progress:
                            window_started, window_bytes = progress(
                                output.tell(), size, started, window_started, window_bytes)
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
            if attempt == 9 or (isinstance(error, HTTPError) and error.code < 500 and error.code != 429):
                raise
        existing = target.stat().st_size if target.exists() else 0
        if existing != size and attempt < 9:
            time.sleep(60)
    if existing != size:
        raise OSError(f"Incomplete MARS result: {target}")
    if initial_size < size:
        rate = (size - initial_size) / max(time.monotonic() - started, 0.001)
        log(f"Transfer rate {rate:.0f} bytes/s")


def download_pending(receipt, target, log, progress=None):
    pending = json.loads(receipt.read_text(encoding="utf-8"))
    with mars_transport():
        connection = mars_connection()
        connection.location = pending["location"]
        origin = urlsplit(connection.url)
        location = urlsplit(connection.location)
        if (location.scheme, location.netloc) != (origin.scheme, origin.netloc):
            raise ValueError(f"MARS order location is outside the configured API: {receipt}")
        log(f"Request id: {pending['request_id']}")
        status = None
        try:
            connection.GET(connection.location)
            while True:
                if connection.status != status:
                    status = connection.status
                    observe_order(receipt, pending, status)
                    log(f"Request is {status}")
                if connection.ready():
                    break
                if status in ("aborted", "failed", "cancelled"):
                    raise RuntimeError(f"MARS order {pending['request_id']} ended with status {status}")
                connection.wait()
        except ecmwf_api.APIException as error:
            result = connection.last or {}
            if (result.get("name") == pending["request_id"] and result.get("status") == "aborted"
                    and result.get("error") == "Connection closed by server."):
                observe_order(receipt, pending, "aborted")
                raise ServerAbortedOrder(f"MARS aborted {receipt.name}") from error
            raise
        result = connection.result()
    transfer_result(urljoin(connection.url + "/", result["href"]), result["size"], target, log, progress)
    return connection


def retire_order(receipt, connection=None):
    if connection is None:
        connection = mars_connection()
        connection.location = json.loads(receipt.read_text(encoding="utf-8"))["location"]
    with mars_transport():
        connection.cleanup()
    receipt.unlink(missing_ok=True)


def check_access(root):
    from urllib.parse import urlsplit
    # The project's .env is an ECMWF Web API JSON key file.
    project_key = HERE / ".env"
    if project_key.is_file():
        os.environ.setdefault("ECMWF_API_RC_FILE", str(project_key))
    endpoint = "https://api.ecmwf.int/v1"
    configured = False
    credential_state = "absent"
    try:
        key, url, email = get_apikey_values()
        configured = (key, url, email) != ANONYMOUS_APIKEY_VALUES and bool(key and email)
        credential_state = "configured" if configured else "absent"
        if configured:
            endpoint = url.rstrip("/")
    except Exception as exc:
        credential_state = type(exc).__name__
    start = time.monotonic()
    reachable = False
    winerror = None
    try:
        with direct_opener().open(endpoint + "/", timeout=10) as response:
            status = response.status
            reachable = True
    except HTTPError as exc:
        status = exc.code
        reachable = 400 <= exc.code < 500 and exc.code not in (407,429)
    except (URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        winerror = getattr(reason, "winerror", None)
        status = str(reason)
    probe_seconds = round(time.monotonic() - start, 3)
    decoder = "ok"
    try:
        handle = ec.codes_grib_new_from_samples("regular_ll_sfc_grib2")
        ec.codes_release(handle)
    except Exception as exc:
        decoder = type(exc).__name__
    remote = urlsplit(endpoint)
    network_disabled = os.getenv("CODEX_SANDBOX_NETWORK_DISABLED") == "1"
    report = dict(utc=datetime.now(timezone.utc).isoformat(), host=remote.hostname,
                  credential_state=credential_state, reachable=reachable,
                  winerror=winerror, network_mode="direct", proxy_host=None,
                  sandbox_network_disabled=network_disabled,
                  probe_result=status, probe_seconds=probe_seconds, eccodes_sample=decoder)
    save(root / "connection.json", report)
    print(json.dumps(report, ensure_ascii=True), flush=True)
    if not reachable and network_disabled and winerror == 10013:
        raise RuntimeError("This session disables network sockets (WinError 10013). No MARS job submitted.")
    if not configured or not reachable:
        raise RuntimeError("Preflight blocked. See connection.json. No MARS job submitted.")
    if decoder != "ok":
        raise RuntimeError("ecCodes sample could not be opened; check the ecCodes installation and temporary directory.")


def cycles(year):
    return [datetime(year, 1, 1, h) + timedelta(days=d)
            for d in range(365 + calendar.isleap(year)) for h in CONFIG["cycles_utc"]]


def request(batch, plan):
    if horizon(batch[0]) != horizon(batch[-1]):
        raise ValueError("Split at the IFS upgrade before requesting.")
    dates = sorted({d.strftime("%Y%m%d") for d in batch})
    hours = sorted({d.strftime("%H") for d in batch})
    if len(dates) * len(hours) != len(batch):
        raise ValueError("MARS date/time Cartesian product would include extra cycles.")
    parameters = plan["parameters"].copy()
    if plan["levtype"] == "pl" and parameters.get("gh") == 156:
        # MARS stores geopotential (129) for these operational pressure levels.
        parameters["gh"] = 129
    return dict(**{"class": "od"}, stream=plan["stream"], type="fc", expver="1", levtype=plan["levtype"],
                **({"levelist": "/".join(map(str,plan["levels"]))} if plan["levels"] else {}),
                date="/".join(dates), time="/".join(hours),
                step="/".join(map(str, steps(batch[0]))), param="/".join(map(str, parameters.values())),
                area="/".join(map(str, plan["area_nwse"])), grid="/".join([str(plan["grid_degrees"])]*2),
                expect="any")  # Independently check every requested field below.


def convert_geopotential(source, output):
    """Convert IFS pressure-level z to geopotential metres, copying the other messages verbatim."""
    offset = 0
    with source.open("rb") as src, output.open("wb") as dst:
        while (gid := ec.codes_grib_new_from_file(src)) is not None:
            try:
                offset += ec.codes_get_message_size(gid)
                if offset != src.tell():
                    raise ValueError(f"Unexpected GRIB framing in {source}")
                if ec.codes_get(gid, "paramId") == 129:
                    if (ec.codes_get(gid, "typeOfLevel") != "isobaricInhPa"
                            or ec.codes_get(gid, "units") != "m**2 s**-2"):
                        raise ValueError(f"Unexpected geopotential metadata in {source}")
                    values = ec.codes_get_values(gid)
                    if ec.codes_get(gid, "bitmapPresent"):
                        valid = ec.codes_get_array(gid, "bitmap").astype(bool)
                        values[valid] /= 9.80665
                    else:
                        values /= 9.80665
                    ec.codes_set(gid, "paramId", 156)
                    ec.codes_set_values(gid, values)
                dst.write(ec.codes_get_message(gid))
            finally:
                ec.codes_release(gid)
        if offset != source.stat().st_size:
            raise ValueError(f"Incomplete GRIB in {source}")


def validate(path, batch, plan):
    dates = {(int(d.strftime("%Y%m%d")), d.hour * 100): d for d in batch}
    # A bit per field keeps the annual coverage check small even for pressure-level archives.
    indexes = {}
    required = {}
    for limit in {horizon(d) for d in batch}:
        sample = next(d for d in batch if horizon(d) == limit)
        fields = [(s,p,level) for s in steps(sample) for p in plan["parameters"].values()
                  for level in (plan["levels"] or [None])]
        indexes[limit] = {field: 1 << i for i,field in enumerate(fields)}
        required[limit] = sum(bit for (s,p,_),bit in indexes[limit].items() if s or p not in plan["accumulated_ids"])
    masks = dict.fromkeys(dates,0)
    valid_times = {(cycle,lead): (int(v.strftime("%Y%m%d")),v.hour*100)
                   for cycle in batch for lead in steps(cycle) for v in [cycle+timedelta(hours=lead)]}
    north, west, south, east = plan["area_nwse"]
    delta = plan["grid_degrees"]
    grid = (round((east-west)/delta)+1, round((north-south)/delta)+1,
            north, west, south, east, delta, delta)
    count = 0
    with path.open("rb") as src:
        offset = 0
        while (gid := ec.codes_grib_new_from_file(src)) is not None:
            try:
                def get(key):
                    return ec.codes_get(gid, key)
                day, hour, lead, param = map(get, ("dataDate","dataTime","endStep","paramId"))
                ident = day, hour, lead, param
                actual_grid = tuple(map(get, ("Ni","Nj","latitudeOfFirstGridPointInDegrees",
                    "longitudeOfFirstGridPointInDegrees","latitudeOfLastGridPointInDegrees",
                    "longitudeOfLastGridPointInDegrees","iDirectionIncrementInDegrees","jDirectionIncrementInDegrees")))
                message_size = ec.codes_get_message_size(gid)
                # Windows long is 32-bit. Derive the offset from the stream position so large files
                # remain verifiable after ecCodes' C offset accessor reaches its 2 GiB limit.
                actual_offset = src.tell() - message_size
                if (actual_offset != offset or actual_grid != grid
                        or get("gridType") != "regular_ll" or get("centre") != "ecmf"
                        or get("dataType") != "fc" or str(get("stepUnits")) not in ("1", "h")
                        or get("numberOfPoints") != grid[0]*grid[1]):
                    raise ValueError(f"Unexpected grid, product, units or framing at {ident}")
                cycle = dates.get((day,hour))
                if cycle is None:
                    raise ValueError(f"Unexpected initialization {ident}")
                level = get("level") if plan["levels"] else None
                bit = indexes[horizon(cycle)].get((lead,param,level),0)
                is_accum = param in plan["accumulated_ids"]
                if not bit or masks[day,hour] & bit:
                    raise ValueError(f"Unexpected or duplicate field {ident}, level={level}")
                if plan["levels"] and get("typeOfLevel") != "isobaricInhPa":
                    raise ValueError(f"Unexpected level type at {ident}")
                if valid_times.get((cycle,lead)) != (get("validityDate"),get("validityTime")):
                    raise ValueError(f"Incorrect valid time at {ident}")
                kind = get("stepType")
                # Some ECMWF GRIB1 cumulative fields carry only the forecast endpoint.
                endpoint_only = (is_accum and kind == "instant" and param in GRIB1_ENDPOINT_TABLES
                                 and plan["stream"] == "oper" and get("edition") == 1
                                 and get("table2Version") == GRIB1_ENDPOINT_TABLES[param] and get("startStep") == lead
                                 and get("timeRangeIndicator") in ((0,1,10) if lead == 0 else (0,10)))
                if kind != ("accum" if is_accum else "instant") and not endpoint_only:
                    raise ValueError(f"Unexpected stepType={kind} at {ident}")
                if kind == "accum" and not 0 <= get("startStep") <= lead:
                    raise ValueError(f"Invalid accumulation window {ident}")
                masks[day,hour] |= bit
                count += 1
                offset += message_size
            finally:
                ec.codes_release(gid)
        if offset != path.stat().st_size:
            raise ValueError(f"Unreadable or unexpected bytes at {offset}")
    for key,cycle in dates.items():
        missing = required[horizon(cycle)] & ~masks[key]
        if missing:
            first = next(f for f,b in indexes[horizon(cycle)].items() if missing & b)
            raise ValueError(f"{key}: {missing.bit_count()} missing fields; first (step,param,level): {first}")
    return count


def tag(batch):
    return batch[0].strftime("%Y%m%d%H") + "_" + batch[-1].strftime("%Y%m%d%H")


def archive_cost(root, batch, plan, log=None):
    # LIST only takes archive selection keys; area/grid are retrieval post-processing.
    selection = {k:v for k,v in request(batch,plan).items() if k not in ("grid","area","expect")}
    mars = "list, output=cost, " + ", ".join(f"{k}={v}" for k,v in selection.items())
    directory = root / str(batch[0].year) / "cost"
    directory.mkdir(parents=True,exist_ok=True)
    path = directory / (tag(batch) + ".txt")
    tmp = path.with_suffix(".part")
    start = time.monotonic()
    # Keep the LIST receipt until its result has been downloaded and parsed.
    receipt = path.with_suffix(".list.json")
    if receipt.exists():
        saved = json.loads(receipt.read_text(encoding="utf8"))
        if saved["cost"]["selection"] != selection:
            raise ValueError(f"Saved MARS catalogue query differs from the current plan: {receipt}")
        print(f"Resuming catalogue result for {tag(batch)}", flush=True)
    else:
        if tmp.exists() and tmp.stat().st_size:
            tmp.replace(path.with_suffix(".previous.part"))
        send_order(receipt, mars, {"selection": selection})
    connection = download_pending(receipt, tmp, log or (lambda msg: None))
    raw = tmp.read_text(encoding="utf8")
    keys = re.findall(r"(?m)^\s*(\w+)\s*=\s*(\d+)\s*;",raw)
    values = {k:int(v) for k,v in keys}
    if len(values) != len(keys) or not {"number_of_tapes","number_of_fields"} <= values.keys():
        raise ValueError(f"Missing or ambiguous MARS cost; inspect {tmp}")
    per_cycle = len(steps(batch[0]))*len(plan["parameters"])
    nlevels = len(plan["levels"]) or 1
    maximum = per_cycle * nlevels * len(batch)
    minimum = maximum - len(plan["accumulated_ids"])*nlevels*len(batch)
    values["minimum_fields"] = minimum
    values["field_count_ok"] = minimum <= values["number_of_fields"] <= maximum
    values["list_s"] = round(time.monotonic()-start,3)
    values["batch"] = tag(batch)
    tmp.replace(path)
    retire_order(receipt, connection)
    with (root/"costs.jsonl").open("a",encoding="utf8") as log:
        log.write(json.dumps(values)+"\n")
    return values


def select_batch(root, candidates, plan):
    """Compare nested selections to the exact first run, using fresh catalogue costs."""
    sizes = [n for n in reversed(SIZES) if n <= len(candidates)]
    costs = {}
    def probe(n):
        if n not in costs:
            costs[n] = archive_cost(root,candidates[:n],plan)
        return costs[n]
    width = sizes[0]
    largest = probe(width)
    if largest["field_count_ok"] and largest["number_of_tapes"] == 0:
        # Every field of this selection, including its first run, is online.
        baseline = 0
    else:
        base = probe(1)
        baseline = base["number_of_tapes"]
        if not base["field_count_ok"] or baseline > 1:
            raise ValueError(f"Single run exceeds one tape or lacks fields: {base}")
        for width in sizes:
            candidate = probe(width)
            if candidate["field_count_ok"] and candidate["number_of_tapes"] <= baseline:
                break
    accepted = costs[width]
    return candidates[:width], dict(tapes=accepted["number_of_tapes"],baseline_tapes=baseline,
            baseline_queried=1 in costs,tape_files=accepted.get("number_of_tape_files"),
            listed_fields=accepted["number_of_fields"],list_calls=len(costs),
            list_s=round(sum(v["list_s"] for v in costs.values()),3))


def estimate_grib_bytes_per_field(root, plan, *, supplemental):
    samples = [
        (row["bytes"] + row["fields"] - 1) // row["fields"]
        for row in read_timings(root)
        if row.get("ok") and row.get("bytes", 0) > 0 and row.get("fields", 0) > 0
        and row.get("archive_cost", {}).get("parameters", None if supplemental else plan["parameters"])
        == plan["parameters"]
    ]
    if samples:
        # Add 10% headroom to the largest observed mean for this product and selection.
        return (max(samples) * 11 + 9) // 10
    north, west, south, east = plan["area_nwse"]
    delta = plan["grid_degrees"]
    points = (round((east-west)/delta)+1) * (round((north-south)/delta)+1)
    # Allow for 32-bit grid values, a bitmap and message metadata before samples exist.
    return 4 * points + (points + 7) // 8 + 4096


def fit_month_order(candidates, plan, bytes_per_field):
    fields_per_cycle = len(steps(candidates[0])) * len(plan["parameters"]) * (len(plan["levels"]) or 1)
    capacity = min(MAX_ORDER_FIELDS, MAX_ORDER_BYTES // bytes_per_field) // fields_per_cycle
    if capacity < 1:
        raise ValueError(f"A single forecast cycle exceeds the request limit at {candidates[0]:%Y%m%d%H}.")
    width = min(len(candidates), capacity)
    if candidates[0].hour == 0 and width > 1:
        width -= width % 2
    return candidates[:width], width * fields_per_cycle * bytes_per_field


def select_month_order(root, batch, plan):
    """Check the monthly selection and defer insufficient coverage without submitting it."""
    name = tag(batch)
    cost_log = root / "costs.jsonl"
    cached = None
    # Only the fixed hydrodynamics selection can reuse older catalogue rows.
    if plan["group"] == "hydrodynamics" and cost_log.is_file():
        for line in cost_log.read_text(encoding="utf8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row["batch"] == name:
                cached = row
    reused = cached is not None and cached["field_count_ok"]
    cost = cached if reused else archive_cost(root, batch, plan)
    calls = 0 if reused else 1
    list_seconds = 0.0 if reused else cost["list_s"]
    if not cost["field_count_ok"] and cost["number_of_fields"] < cost["minimum_fields"]:
        print(f"Rechecking short catalogue result for {name}", flush=True)
        cost = archive_cost(root, batch, plan)
        calls += 1
        list_seconds = round(list_seconds + cost["list_s"], 3)
    if not cost["field_count_ok"]:
        listed = cost["number_of_fields"]
        if listed < cost["minimum_fields"]:
            return batch, {"listed_fields": listed, "minimum_fields": cost["minimum_fields"],
                           "list_s": list_seconds, "list_calls": calls, "coverage_shortfall": cost["minimum_fields"] - listed}
        raise ValueError(f"Unexpected MARS field count for monthly order {name}: {listed}")
    print(f"Monthly order {name}: {cost['number_of_fields']} fields, {cost['number_of_tapes']} tapes"
          f" ({'saved' if reused else 'fresh'} catalogue result)", flush=True)
    return batch, dict(tapes=cost["number_of_tapes"], baseline_tapes=None, baseline_queried=False,
                       tape_files=cost.get("number_of_tape_files"), listed_fields=cost["number_of_fields"],
                       list_calls=calls, list_s=list_seconds,
                       reused_catalogue=reused)


def fetch(root, batch, plan, cost, trial=None, notify=None, *, pending=None, on_transfer=None, chunk_dir="chunks"):
    folder = root / str(batch[0].year) / ("tape_pilot_chunks" if trial else chunk_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (tag(batch) + ".grib")
    if target.exists():
        validate(target, batch, plan)
        if pending is not None:
            retire_order(pending)
        return target
    tmp = target.with_suffix(".part")
    start = time.monotonic()
    events = {}
    progress_path = root / str(batch[0].year) / "active-transfer.json"
    row = dict(trial=trial, archive_cost=cost, batch=tag(batch), cycles=len(batch), utc=datetime.now(timezone.utc).isoformat())
    if pending is not None:
        row["transfer_start_bytes"] = tmp.stat().st_size if tmp.exists() else 0
        print(f"Picking up {row['batch']}", flush=True)
        submitted_utc = json.loads(pending.read_text(encoding="utf-8")).get("submitted_utc")
        if submitted_utc:
            row["order_submitted_utc"] = submitted_utc
            row["submission_lead_s"] = round((datetime.fromisoformat(row["utc"]) -
                                              datetime.fromisoformat(submitted_utc)).total_seconds(), 3)

    def log(msg):
        if notify is not None:
            notify(msg)
        if msg == "Request submitted" or msg.startswith("Request is "):
            events.setdefault(msg, time.monotonic())
            print(msg, flush=True)
        elif msg.startswith(("Transfering ", "Transferring ")):
            events.setdefault("transfer_utc", datetime.now(timezone.utc).isoformat())
            if notify is None:
                print(msg, flush=True)
            if "transfer" not in events and on_transfer is not None:
                on_transfer()
            events.setdefault("transfer", time.monotonic())
        elif msg.startswith("Transfer rate "):
            events["last_transfer_end"] = time.monotonic()
        elif msg.startswith("Request id: "):
            row["request_id"] = msg.split(": ", 1)[1]
    try:
        if pending is None:
            execute_mars(request(batch, plan), tmp, log)
        else:
            def progress(downloaded, total, started, window_started, window_bytes):
                return write_transfer_progress(progress_path, row["batch"], downloaded, total,
                                               started, window_started, window_bytes)
            try:
                connection = download_pending(pending, tmp, log, progress)
            except ServerAbortedOrder:
                replace_aborted_order(pending, tmp, batch, plan)
                replacement = json.loads(pending.read_text(encoding="utf-8"))
                row["order_submitted_utc"] = replacement["submitted_utc"]
                row["submission_lead_s"] = 0
                events.clear()
                log("Request submitted")
                connection = download_pending(pending, tmp, log, progress)
        done = time.monotonic()
        row["bytes"] = tmp.stat().st_size
        transfer = events.get("transfer")
        submitted = events.get("Request submitted")
        active = events.get("Request is active")
        completed = events.get("Request is complete")
        if submitted and completed:
            row["to_ready_s"] = round(completed-submitted,3)
        if pending is not None and completed:
            row["pickup_to_ready_s"] = round(completed-start, 3)
            receipt_data = json.loads(pending.read_text(encoding="utf-8"))
            transitions = receipt_data.get("status_events", [])
            if "replaced_request_id" in receipt_data:
                row["replaced_request_id"] = receipt_data["replaced_request_id"]
            submitted_at = receipt_data.get("submitted_utc")
            active_at = next((item["utc"] for item in transitions if item["status"] == "active"), None)
            complete_at = next((item["utc"] for item in transitions if item["status"] == "complete"), None)
            if submitted_at and active_at:
                row["queue_s"] = round((datetime.fromisoformat(active_at) -
                                         datetime.fromisoformat(submitted_at)).total_seconds(), 3)
            if active_at and complete_at:
                row["service_s"] = round((datetime.fromisoformat(complete_at) -
                                          datetime.fromisoformat(active_at)).total_seconds(), 3)
            if complete_at and events.get("transfer_utc"):
                row["ready_to_pickup_s"] = round((datetime.fromisoformat(events["transfer_utc"]) -
                                                   datetime.fromisoformat(complete_at)).total_seconds(), 3)
        if submitted and transfer:
            row["archive_wait_and_service_s"] = round(transfer-submitted, 3)
        if submitted and active:
            row["webapi_wait_to_active_s"] = round(active-submitted, 3)
        if active and transfer:
            row["active_to_transfer_s"] = round(transfer-active, 3)
        if transfer and "last_transfer_end" in events:
            row["transfer_s"] = round(events["last_transfer_end"]-transfer, 3)
        row["retrieve_s"] = round(done-start, 3)
        row["phase"] = "validation"
        if pending is not None:
            print("Validation started", flush=True)
        if notify is not None:
            notify("Validation started")
        if plan["levtype"] == "pl" and plan["parameters"].get("gh") == 156:
            converted = tmp.with_suffix(".converted")
            try:
                convert_geopotential(tmp, converted)
                row["fields"] = validate(converted, batch, plan)
                converted.replace(target)
            finally:
                converted.unlink(missing_ok=True)
            tmp.unlink()
        else:
            row["fields"] = validate(tmp, batch, plan)
            tmp.replace(target)
        row["validation_s"] = round(time.monotonic()-done, 3)
        row["phase"] = "verified"
        row["ok"] = True
    except Exception as exc:
        row.update(ok=False, error_type=type(exc).__name__)
        raise
    finally:
        row["wall_s"] = round(time.monotonic()-start, 3)
        with (root / "timings.jsonl").open("a", encoding="utf8") as f:
            f.write(json.dumps(row) + "\n")
        print(json.dumps(row), flush=True)
    if pending is not None:
        progress_path.unlink(missing_ok=True)
        retire_order(pending, connection)
    return target


def benchmark(root, year, plan):
    # Use distinct useful data for the control and expanded orders; alternate order across regimes.
    for month, modes in [(2, ("single","expanded")), (12, ("expanded","single"))]:
        for mode in modes:
            trial = ["tape_cost",year,month,mode]
            rows = read_timings(root)
            previous = next((r for r in reversed(rows) if r["trial"]==trial),None)
            if previous:
                dates = [datetime.strptime(v,"%Y%m%d%H") for v in previous["batch"].split("_")]
                batch = [d for d in cycles(year) if dates[0]<=d<=dates[1]]
                cached = root/str(year)/"tape_pilot_chunks"/(previous["batch"]+".grib")
                partial = cached.with_suffix(".part")
                if previous["ok"] and cached.exists():
                    validate(cached,batch,plan)
                    continue
                if not previous["ok"] and (previous.get("phase") == "validation" or previous.get("error_type") == "ValueError") and (cached.exists() or partial.exists()):
                    saved = cached if cached.exists() else partial
                    start = time.monotonic()
                    fields = validate(saved,batch,plan)
                    if saved == partial:
                        partial.rename(cached)
                    record_recovery(root,previous,cached,fields,time.monotonic()-start,"ecCodes")
                    continue
            day = 1 if mode=="single" else 3
            begin = datetime(year,month,day)
            candidates = [begin + timedelta(hours=12*k) for k in range(1 if mode=="single" else max(SIZES))]
            batch,cost = select_batch(root,candidates,plan)
            fetch(root,batch,plan,cost,trial=trial)
    return summarize(root,year)


def read_timings(root):
    path = root/"timings.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()] if path.exists() else []


def record_recovery(root, previous, path, fields, validation_s, decoder):
    row = {k:v for k,v in previous.items() if k != "error_type"}
    row.update(ok=True,phase="verified",recovered=True,fields=fields,bytes=path.stat().st_size,
               recovery_decoder=decoder,revalidation_s=round(validation_s,3),
               wall_s=round(previous["wall_s"]+validation_s,3))
    with (root/"timings.jsonl").open("a",encoding="utf8") as out:
        out.write(json.dumps(row)+"\n")


def summarize(root, year):
    rows = [r for r in read_timings(root) if r["ok"] and r["trial"] and r["trial"][:2]==["tape_cost",year]]
    observations = []
    for r in rows:
        cost = r["archive_cost"]
        n = r["cycles"]
        observations.append(dict(month=r["trial"][2],mode=r["trial"][3],cycles=n,tapes=cost["tapes"],
            baseline_tapes=cost["baseline_tapes"],list_calls=cost["list_calls"],list_s=cost["list_s"],
            wait_to_active_s=r.get("webapi_wait_to_active_s"),archive_wait_and_service_s=r.get("archive_wait_and_service_s"),
            transfer_s=r.get("transfer_s"),bytes=r["bytes"],fields=r["fields"],
            seconds_per_cycle=round((cost["list_s"]+r["wall_s"])/n,3)))
    comparisons = []
    for month in (2,12):
        pair = {r["mode"]:r for r in observations if r["month"]==month}
        if pair.keys() != {"single","expanded"}:
            continue
        a,b = pair["single"],pair["expanded"]
        comparable = b["cycles"]>1 and a["tapes"]==b["tapes"]
        wait_gain = None
        if comparable and a["wait_to_active_s"] is not None and b["wait_to_active_s"] is not None:
            wait_gain = round(a["wait_to_active_s"] - b["wait_to_active_s"]/b["cycles"],3)
        comparisons.append(dict(month=month,matched_tape_count=comparable,
            observed_wait_s_saved_per_cycle=wait_gain,observed_total_s_saved_per_cycle=
            round(a["seconds_per_cycle"]-b["seconds_per_cycle"],3) if comparable else None))
    result = dict(year=year,observations=observations,comparisons=comparisons)
    save(root/f"tape_pilot_{year}.json",result)
    print(json.dumps(result),flush=True)
    return result


def annual(root, year, width, plan, monthly_from=1, *, data_root=None):
    timeline = cycles(year)
    folder = root / str(year)
    folder.mkdir(exist_ok=True)
    target = folder / annual_filename(plan["group"], plan["part"], year)
    reuse = None
    if not target.exists() and data_root is not None:
        preceding = list(GROUPS)
        candidates = [source for group in preceding[:preceding.index(plan["group"])]
                      if (source := package(group, plan["part"])) is not None]
        reuse = plan_reuse(data_root, folder, timeline, plan, candidates)
    sources, remote_plan = reuse if reuse else ([], plan)
    if monthly_from is not None and plan["group"] == "hydrology" and (
        not sources or remote_plan["parameters"].keys() != HYDROLOGY_SUPPLEMENTAL
    ):
        raise ValueError("Monthly hydrology requires the verified shared archive and exactly nine supplemental fields.")
    fragment_dir = "supplemental_chunks" if reuse else "chunks"
    ordered = []
    gap_report = folder / "catalogue-gaps.json"
    gaps = {}
    if reuse:
        target = folder / annual_filename(plan["group"], plan["part"], year, supplemental=True)
        print("Referencing verified local fields: " + ", ".join(
            f"{source['group']} ({'/'.join(source['parameters'])})" for source in sources), flush=True)
        print("MARS supplemental fields: " + "/".join(remote_plan["parameters"]), flush=True)
    if target.exists():
        count = validate(target, timeline, remote_plan)
    else:
        # Reuse validated benchmark chunks and any previous partially completed annual run.
        dirs = (fragment_dir,) if reuse else ("chunks", "benchmark_chunks", "tape_pilot_chunks")
        chunks = [p for sub in dirs for p in (folder / sub).glob("*.grib")]
        starts = {}
        for p in chunks:
            first, last = [datetime.strptime(s,"%Y%m%d%H") for s in p.stem.split("_")]
            if first not in starts or last > starts[first][0]:
                starts[first] = (last,p)
        indexes = {item: index for index, item in enumerate(timeline)}
        pending = {}
        for receipt in folder.glob("*.pending.json"):
            first, last = (datetime.strptime(item, "%Y%m%d%H") for item in
                           receipt.name.removesuffix(".pending.json").split("_"))
            if first in starts and starts[first][0] == last:
                validate(starts[first][1], timeline[indexes[first]:indexes[last]+1], remote_plan)
                retire_order(receipt)
            else:
                if reuse:
                    cost = json.loads(receipt.read_text(encoding="utf-8"))["cost"]
                    if cost.get("parameters") != remote_plan["parameters"]:
                        raise ValueError(f"Existing MARS order uses a different selection: {receipt}")
                pending[first] = (last, receipt)

        watch_threads = {}
        bytes_per_field = None
        if monthly_from is not None:
            bytes_per_field = estimate_grib_bytes_per_field(root, remote_plan, supplemental=bool(reuse))

        def skip_verified(index):
            while index < len(timeline) and timeline[index] in starts:
                index = indexes[starts[timeline[index]][0]] + 1
            return index

        def prepare(index, *, ahead=False):
            index = skip_verified(index)
            if index == len(timeline):
                return None
            first = timeline[index]
            if first in pending:
                last, receipt = pending[first]
                batch = timeline[index:indexes[last]+1]
                return batch, json.loads(receipt.read_text(encoding="utf-8"))["cost"], receipt
            monthly = monthly_from is not None and first.month >= monthly_from
            end_index = len(timeline) if monthly else min(index+width,len(timeline))
            end_index = next((j for j in range(index+1,end_index) if timeline[j] in starts
                              or timeline[j] in pending or horizon(timeline[j]) != horizon(first)
                              or (monthly_from is not None and timeline[j].month != first.month)),end_index)
            if first.hour != 0:
                end_index = index+1
            elif (end_index-index) % 2 and end_index-index > 1:
                end_index -= 1
            candidates = timeline[index:end_index]
            if monthly:
                chosen, estimated_bytes = fit_month_order(candidates, remote_plan, bytes_per_field)
                if len(chosen) < len(candidates):
                    print(f"Monthly range {tag(candidates)} split at {tag(chosen)} for request limits", flush=True)
                print(f"Checking MARS catalogue for {tag(chosen)} (estimated {estimated_bytes / 1e9:.2f} GB)",
                      flush=True)
                batch, cost = select_month_order(root, chosen, remote_plan)
                cost["estimated_grib_bytes"] = estimated_bytes
            else:
                batch, cost = select_batch(root, candidates, remote_plan)
            if cost.get("coverage_shortfall"):
                return batch, cost, None
            receipt = None
            if pipeline or reuse:
                if reuse:
                    cost["parameters"] = remote_plan["parameters"]
                receipt = submit_order(folder, batch, remote_plan, cost)
                if ahead:
                    print(f"Prefetch submitted {tag(batch)}", flush=True)
                    stop = Event()
                    thread = Thread(target=watch_order, args=(receipt, stop), daemon=True)
                    watch_threads[receipt] = (stop, thread)
                    thread.start()
            return batch, cost, receipt

        pipeline = plan["group"] == "hydrodynamics" or monthly_from is not None
        future = None
        with ThreadPoolExecutor(max_workers=1) as executor:
            # Pick up saved orders before re-querying earlier gaps. The normal pass
            # below still validates and merges chunks in chronological order.
            first_missing = skip_verified(0)
            if pending and first_missing < indexes[min(pending)]:
                for first in sorted(pending):
                    batch, cost, receipt = prepare(indexes[first])

                    def prefetch_gap():
                        nonlocal future
                        future = executor.submit(prepare, first_missing, ahead=True)

                    path = fetch(root, batch, remote_plan, cost, pending=receipt, chunk_dir=fragment_dir,
                                 on_transfer=prefetch_gap if pipeline and len(pending) == 1 else None)
                    starts[first] = (batch[-1], path)
                    del pending[first]

            i = 0
            while i < len(timeline):
                first = timeline[i]
                if first in starts:
                    last, path = starts[first]
                    end_index = indexes[last]+1
                    validate(path,timeline[i:end_index],remote_plan)
                    ordered.append(path)
                else:
                    batch, cost, receipt = future.result() if future else prepare(i)
                    if batch[0] != first:
                        raise ValueError("Prepared MARS order does not match the next uncovered cycle")
                    future = None
                    end_index = i+len(batch)
                    if cost.get("coverage_shortfall"):
                        name = tag(batch)
                        gaps[name] = {**cost, "parameters": remote_plan["parameters"]}
                        save(gap_report, {"year": year, "batches": gaps})
                        print(f"Deferred {name}: MARS lists {cost['listed_fields']} fields, "
                              f"minimum {cost['minimum_fields']}", flush=True)
                        i = end_index
                        continue

                    def prefetch():
                        nonlocal future
                        if end_index < len(timeline):
                            future = executor.submit(prepare, end_index, ahead=True)

                    if receipt in watch_threads:
                        stop, thread = watch_threads.pop(receipt)
                        stop.set()
                        thread.join()
                    path = fetch(root, batch, remote_plan, cost, pending=receipt, chunk_dir=fragment_dir,
                                 on_transfer=prefetch if pipeline else None)
                    ordered.append(path)
                i = end_index
        if gaps:
            raise IncompleteArchiveError(f"MARS catalogue gaps in {', '.join(gaps)}. Verified batches retained.")
        need = sum(p.stat().st_size for p in ordered)
        if shutil.disk_usage(folder).free < need:
            raise OSError("Insufficient free space for annual merge; verified chunks retained.")
        tmp = target.with_suffix(".part")
        with tmp.open("wb") as dst:
            for p in ordered:
                with p.open("rb") as src:
                    shutil.copyfileobj(src,dst,4*1024*1024)
        count = validate(tmp,timeline,remote_plan)
        tmp.replace(target)
    receipt = dict(year=year, cycles=len(timeline), fields=count, bytes=target.stat().st_size,
                   file=target.name, validation="GRIB headers, coverage, grid and windows")
    if reuse:
        if not references_present(data_root, sources, year, len(timeline)):
            raise ValueError("A shared archive no longer matches the supplemental download plan.")
        receipt.update(kind="supplemental", parameters=remote_plan["parameters"], references=sources)
    if plan["levtype"] == "pl" and plan["parameters"].get("gh") == 156:
        receipt["geopotential_height"] = "gh (156, gpm), derived from z (129, m^2/s^2) / 9.80665 when stored as geopotential"
    save(folder / "verified.json", receipt)
    gap_report.unlink(missing_ok=True)
    if reuse:
        for path in ordered:
            path.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check","plan","benchmark","report","year"])
    parser.add_argument("--year", type=int, default=2024, choices=CONFIG["years"])
    parser.add_argument("--root", type=Path, default=HERE / "output")
    parser.add_argument("--batch", type=int, choices=SIZES, help="explicit cycles per production request")
    parser.add_argument("--monthly-from", type=int, choices=range(1,13), metavar="MONTH",
                        help="use fixed batches before MONTH, then prefer monthly orders (default: January)")
    parser.add_argument("--one-order-per-month", action="store_true",
                        help="explicitly enable the default monthly policy for a year run")
    parser.add_argument("--group",choices=[*GROUPS,"all"],default="hydrodynamics")
    args = parser.parse_args()
    if (args.monthly_from is not None or args.one_order_per_month) and args.action != "year":
        parser.error("monthly order options require the year action")
    if args.one_order_per_month and (args.monthly_from is not None or args.batch is not None):
        parser.error("--one-order-per-month cannot be combined with --monthly-from or --batch")
    if args.action == "year" and args.monthly_from is None and args.batch is None:
        args.monthly_from = 1
    groups = list(GROUPS) if args.group=="all" else [args.group]
    for group in groups:
        run_group(args,group)


def run_group(args, group):
    for part in PARTS:
        plan = package(group,part)
        if plan is None:
            continue
        # Keep the previous seven-day output and all incompatible runs separate.
        root = args.root / "full_range" / group / part
        if group == "shipping":
            root = root / "global"
        if args.action == "plan":
            timeline = cycles(args.year)
            for limit in dict.fromkeys(map(horizon,timeline)):
                eligible = [d for d in timeline if horizon(d)==limit]
                width = args.batch or 1
                # Display an aligned example plus the exact coverage interval.
                start = next((i for i,d in enumerate(eligible) if d.hour==0),0) if width>1 else 0
                print(json.dumps(dict(group=group,part=part,first_utc=eligible[0].isoformat(),
                    last_utc=eligible[-1].isoformat(),cycles=len(eligible),
                    request=request(eligible[start:start+width],plan)),indent=2))
            continue
        with writer(root,plan):
            if args.action == "report":
                summarize(root,args.year)
                continue
            if args.action == "year":
                folder = root / str(args.year)
                folder.mkdir(exist_ok=True)
                with writer_lock(folder / ".writer"):
                    check_access(root)
                    annual(root,args.year,args.batch or max(SIZES),plan,args.monthly_from,data_root=args.root)
                continue
            check_access(root)
            if args.action == "benchmark":
                benchmark(root,args.year,plan)


if __name__ == "__main__":
    try:
        main()
    except IncompleteArchiveError as exc:
        print(exc, file=sys.stderr)
        sys.exit(3)
    except (RuntimeError, ValueError, OSError) as exc:
        sys.exit(str(exc))
