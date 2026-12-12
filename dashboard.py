"""Serve read-only dashboards for local forecast downloads."""

import argparse
import json
import os
import re
import shutil
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from download import CONFIG, GROUPS, HERE, PARTS, cycles, horizon, package
from reuse_fields import annual_filename, references_present


GROUP = "hydrodynamics"
PRODUCTS = {group: tuple(part for part in PARTS if config.get(part)) for group, config in GROUPS.items()}
BATCH_NAME = re.compile(r"(\d{10})_(\d{10})")
QUEUE_NAME = re.compile(rf"{GROUP}-(\d{{4}})-(\d{{4}})\.queue\.stdout\.log")
QUEUE_EVENT = re.compile(r"^\S+ (Starting|Verified) (\d{4})(?:\s|$)")
GROUP_QUEUE_NAME = re.compile(r"mars-(\d{4})-other-groups\..*stdout\.log")
GROUP_EVENT = re.compile(r"^\S+ (Starting|Verified) (\w+) (\d{4})(?: (archive samples))?$")
CHUNK_DIRS = ("chunks", "benchmark_chunks", "tape_pilot_chunks")
JOB_STATES = {
    "Request submitted": "submitted",
    "Request is submitted": "submitted",
    "Request is queued": "queued",
    "Request is active": "processing",
    "Request is complete": "ready",
    "Request is aborted": "error",
    "Request is failed": "error",
}
ORDER_STATES = {"active": "processing", "complete": "ready", "aborted": "error",
                "failed": "error", "cancelled": "error"}
ASSETS = {"/": ("index.html", "text/html"), "/dashboard.css": ("dashboard.css", "text/css"),
          "/dashboard.js": ("dashboard.js", "text/javascript")}


def file_stat(path):
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError):
        return None


def log_rows(path, year):
    try:
        with path.open(encoding="utf-8") as source:
            for line in source:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # A writer may still be appending its last line.
                tag = row.get("batch", "") if isinstance(row, dict) else ""
                if isinstance(tag, str) and BATCH_NAME.fullmatch(tag) and tag[:4] == str(year):
                    yield row
    except FileNotFoundError:
        return


def tail(path):
    try:
        with path.open("rb") as source:
            end = source.seek(0, 2)
            source.seek(max(end - 32_768, 0))
            return source.read(32_768).decode("utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []


def writer_running(path):
    try:
        with path.open("r+b") as lock:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (11, 13):
                    return True
                return None
            return False  # Closing the handle releases the probe lock.
    except FileNotFoundError:
        return False
    except OSError:
        return None


def activity_from_logs(log_dir, year, group=GROUP):
    logs = [(stamp.st_mtime, path) for path in log_dir.glob(f"{group}-{year}.*stdout.log")
            if (stamp := file_stat(path))]
    if not logs:
        return None, None, None
    _, latest = max(logs, key=lambda entry: entry[0])
    state = None
    active_batch = None
    for line in tail(latest):
        if line.startswith("Picking up ") and BATCH_NAME.fullmatch(line.removeprefix("Picking up ")):
            active_batch = line.removeprefix("Picking up ")
            state = "submitted"
        elif line in JOB_STATES:
            state = JOB_STATES[line]
        elif line.startswith(("Transfering ", "Transferring ")):
            state = "transferring"
            match = re.search(BATCH_NAME.pattern + r"\.part\s*$", line)
            active_batch = match[0].removesuffix(".part") if match else None
        elif line == "Validation started":
            state = "validation"
        elif line.startswith("{"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if "batch" in row:
                state = "catalogue" if row.get("ok") else "error"
                active_batch = None
    stderr = latest.with_name(latest.name.removesuffix(".stdout.log") + ".stderr.log")
    error_log = file_stat(stderr)
    return state, active_batch, stderr.name if error_log and error_log.st_size else None


def difference(end, start):
    return round(max(0, end - start), 3) if end is not None and start is not None else None


def timing_detail(timing, catalogue_s):
    wall = timing.get("wall_s")
    queue = timing.get("queue_s", timing.get("webapi_wait_to_active_s"))
    validation = timing.get("validation_s")
    if validation is None and timing.get("ok"):
        validation = difference(wall, timing.get("retrieve_s"))
    total = round(catalogue_s + wall, 3) if catalogue_s is not None and wall is not None else None
    return {"catalogue": catalogue_s, "prefetch": timing.get("submission_lead_s"),
            "pickup_wait": timing.get("pickup_to_ready_s"),
            "queue": queue,
            "processing": timing.get("service_s", difference(timing.get("to_ready_s"), queue)),
            "pickup": timing.get("ready_to_pickup_s"),
            "transferring": timing.get("transfer_s"), "validation": validation,
            "total": total, "per_cycle": round(total / timing["cycles"], 3)
            if total is not None and timing.get("cycles") else None}


def product_path(root, group, part):
    directory = root / "full_range" / group / part
    return directory / "global" if group == "shipping" else directory


def snapshot(root, log_dir, year, *, running, group=GROUP, part="surface"):
    product = product_path(root, group, part)
    folder = product / str(year)
    plan = package(group, part)
    timeline = cycles(year)
    cycle_index = {cycle.strftime("%Y%m%d%H"): i for i, cycle in enumerate(timeline)}
    receipt = read_json(folder / "verified.json")
    reuse = read_json(folder / "field-reuse.json")
    supplemental = (receipt.get("kind") == "supplemental" if isinstance(receipt, dict)
                    else isinstance(reuse, dict))
    stored_params = ((receipt or {}).get("parameters") or (reuse or {}).get("download_parameters", {})
                     if supplemental else plan["parameters"])
    references = ((receipt or {}).get("references") or (reuse or {}).get("sources", [])
                  if supplemental else [])
    now = datetime.now(timezone.utc)
    log_state, active_batch, error_log = activity_from_logs(log_dir, year, group)
    confirmed = set()
    files = {}
    partials = {}
    stored_bytes = 0
    for name in (("supplemental_chunks",) if supplemental else CHUNK_DIRS):
        directory = folder / name
        for path in directory.glob("*"):
            if path.suffix not in (".grib", ".part"):
                continue
            match = BATCH_NAME.fullmatch(path.stem)
            stamp = file_stat(path)
            if not match or not stamp:
                continue
            first, last = (cycle_index.get(tag) for tag in match.groups())
            if first is None or last is None or first > last:
                continue
            if path.suffix == ".part":
                partials[path.stem] = stamp.st_size
            elif stamp.st_size:
                confirmed.update(range(first, last + 1))
                files[path.stem] = stamp.st_size
                stored_bytes += stamp.st_size

    target = folder / annual_filename(group, part, year, supplemental=supplemental)
    stamp = file_stat(target)
    complete = bool(stamp and stamp.st_size and isinstance(receipt, dict)
                    and receipt.get("bytes") == stamp.st_size and receipt.get("file") == target.name
                    and receipt.get("year") == year and receipt.get("cycles") == len(timeline)
                    and (not supplemental or references_present(root, references, year, len(timeline))))
    if complete:
        confirmed.update(range(len(timeline)))
        stored_bytes += stamp.st_size

    months = [{"month": i, "verified": 0, "total": 0} for i in range(1, 13)]
    for i, cycle in enumerate(timeline):
        month = months[cycle.month - 1]
        month["total"] += 1
        month["verified"] += i in confirmed

    transfer = read_json(folder / "active-transfer.json")
    if (not running or not isinstance(transfer, dict) or not isinstance(transfer.get("batch"), str)
            or not BATCH_NAME.fullmatch(transfer["batch"]) or transfer["batch"] not in partials):
        transfer = None
    elif transfer.get("sampled_utc") and (now - datetime.fromisoformat(transfer["sampled_utc"])).total_seconds() > 12:
        transfer["speed_bytes_s"] = 0
    transfer_state = None
    if transfer:
        speed = transfer.get("speed_bytes_s")
        transfer["eta_s"] = ((transfer["total_bytes"] - transfer["downloaded_bytes"]) / speed
                             if speed and speed > 0 else None)
        transfer_state = "transferring"
        if log_state == "validation" and transfer["downloaded_bytes"] >= transfer["total_bytes"]:
            transfer_state = "validation"

    pending_orders = {}
    for receipt_path in folder.glob("*.pending.json"):
        batch = receipt_path.name.removesuffix(".pending.json")
        receipt = read_json(receipt_path)
        if not BATCH_NAME.fullmatch(batch) or not isinstance(receipt, dict) or batch in files:
            continue
        events = receipt.get("status_events", [])
        stamps = {event["status"]: datetime.fromisoformat(event["utc"]) for event in events if event["status"]}
        submitted = receipt.get("submitted_utc")
        submitted_at = datetime.fromisoformat(submitted) if submitted else None
        active_at = stamps.get("active")
        ready_at = stamps.get("complete")
        status = events[-1]["status"] if events else "submitted"
        queue_end = now if status in ("submitted", "queued") and running else active_at
        service_end = now if status == "active" and running else ready_at
        pending_orders[batch] = {"batch": batch, "submitted_utc": receipt.get("submitted_utc"),
                                 "status": status,
                                 "queue": (queue_end - submitted_at).total_seconds()
                                 if queue_end and submitted_at else None,
                                 "processing": (service_end - active_at).total_seconds()
                                 if service_end and active_at else None}

    if running and pending_orders and not transfer and active_batch not in pending_orders:
        active_batch = min(pending_orders)
        order_state = pending_orders[active_batch]["status"]
        log_state = ORDER_STATES.get(order_state, order_state)

    costs = list(log_rows(product / "costs.jsonl", year))
    timings = {row["batch"]: row for row in log_rows(product / "timings.jsonl", year)}
    recent = []
    tags = dict.fromkeys([*files, *partials, *timings, *pending_orders])
    cost_by_batch = {row["batch"]: row for row in costs}
    for tag in sorted(tags, reverse=True):
        timing = timings.get(tag, {})
        cost = cost_by_batch.get(tag, {})
        start, end = (cycle_index.get(part) for part in tag.split("_"))
        listed_s = (timing.get("archive_cost") or {}).get("list_s", cost.get("list_s"))
        is_transfer = transfer is not None and transfer["batch"] == tag
        size = transfer["downloaded_bytes"] if is_transfer else partials.get(tag, files.get(tag))
        transfer_s = timing.get("transfer_s")
        transferred = size - timing.get("transfer_start_bytes", timing.get("resumed_from_bytes", 0)) if size else None
        if ("transfer_start_bytes" not in timing and timing.get("pickup_to_ready_s") is not None
                and not timing.get("order_submitted_utc")):
            transferred = None  # Older adopted orders did not record the original partial size.
        speed = transferred / transfer_s if transferred is not None and transfer_s and transfer_s > 0 else None
        details = timing_detail(timing, listed_s)
        order = pending_orders.get(tag)
        if order and running:
            details.update(queue=order["queue"], processing=order["processing"])
        if is_transfer:
            details["transferring"] = transfer["elapsed_s"]
            batch_state = transfer_state
        elif tag in files:
            batch_state = "verified"
        elif order and running:
            batch_state = ORDER_STATES.get(order["status"], order["status"])
        else:
            batch_state = "error" if timing.get("ok") is False else "listed"
        recent.append({"batch": tag, "cycles": end - start + 1 if start is not None and end is not None else None,
                       "horizon": horizon(timeline[start]) if start is not None else None,
                       "fields": timing.get("fields") or cost.get("number_of_fields"),
                       "tapes": cost.get("number_of_tapes"), "bytes": size,
                       "timing": details,
                       "progress": round(100 * size / transfer["total_bytes"], 1)
                       if is_transfer and transfer.get("total_bytes") else 100 if tag in files else 0,
                       "speed_bytes_s": transfer.get("speed_bytes_s") if is_transfer else speed,
                       "state": batch_state})

    merge = file_stat(target.with_suffix(".part"))
    partial = None
    if complete:
        state = "verified"
    elif running and len(confirmed) == len(timeline):
        state = "merging"
        if merge:
            partial = {"batch": None, "bytes": merge.st_size}
    elif transfer:
        state = transfer_state
        partial = {"batch": transfer["batch"], "bytes": transfer["downloaded_bytes"]}
    elif running:
        state = log_state or "catalogue"
        match = active_batch in partials if active_batch else False
        if state == "transferring" and match:
            partial = {"batch": active_batch, "bytes": partials[active_batch]}
    elif error_log or log_state == "error":
        state = "error"
    else:
        state = "idle" if running is False else "unknown"

    last_cost = costs[-1] if costs else None
    next_order = next((pending_orders[batch] for batch in sorted(pending_orders)
                       if batch != active_batch and (not transfer or batch != transfer["batch"])), None)
    return {"year": year, "updated": now.isoformat(),
            "verified": len(confirmed), "total": len(timeline), "months": months, "state": state,
            "files": len(files), "bytes": stored_bytes, "free": shutil.disk_usage(root).free,
            "partial": partial, "error_log": error_log if state == "error" else None,
            "last_cost": {key: last_cost.get(key) for key in
                          ("batch", "number_of_fields", "number_of_tapes", "list_s")} if last_cost else None,
            "recent": recent, "transfer": transfer, "next_order": next_order,
            "area": plan["area_nwse"], "grid": plan["grid_degrees"],
            "parameters": list(stored_params), "supplemental": supplemental,
            "references": [{"label": GROUPS[source["group"]]["name"], "count": len(source["parameters"])}
                           for source in references],
            "levels": plan["levels"], "cycles_utc": plan["cycles_utc"],
            "horizons": plan["horizon_before_after_hours"], "cutover": plan["first_upgraded_run_utc"],
            "directory": str(folder)}


def queue_progress(log_dir):
    latest = None
    for path in log_dir.glob(f"{GROUP}-*.queue.stdout.log"):
        name = QUEUE_NAME.fullmatch(path.name)
        stamp = file_stat(path)
        if not name or not stamp or (latest and stamp.st_mtime <= latest[0]):
            continue
        first, last = map(int, name.groups())
        for line in reversed(tail(path)):
            event = QUEUE_EVENT.match(line)
            if event and int(event[2]) in CONFIG["years"] and first <= int(event[2]) <= last:
                latest = stamp.st_mtime, int(event[2]), last, event[1]
                break
    return latest[1:] if latest else (None, None, None)


def group_queue_progress(log_dir):
    logs = [(stamp.st_mtime, path, int(name[1])) for path in log_dir.glob("mars-*-other-groups.*stdout.log")
            if (name := GROUP_QUEUE_NAME.fullmatch(path.name)) and (stamp := file_stat(path))]
    if not logs:
        return None, None, None
    _, latest, year = max(logs)
    for line in reversed(tail(latest)):
        if "Shipping samples verified. Annual merge needs" in line:
            return "shipping", year, "paused"
        event = GROUP_EVENT.fullmatch(line)
        if event and event[2] in PRODUCTS:
            phase = "sampling" if event[4] else event[1].lower()
            return event[2], int(event[3]), phase
    return None, None, None


def dashboard_status(root, log_dir, preferred_year, requested_year, requested_group=None, requested_part=None):
    years = sorted(CONFIG["years"])
    legacy_year, legacy_end, legacy_event = queue_progress(log_dir)
    queue_group, queue_year, queue_phase = group_queue_progress(log_dir)
    active = {}
    for group, parts in PRODUCTS.items():
        for part in parts:
            product = product_path(root, group, part)
            if not writer_running(product / ".writer"):
                continue
            year = next((y for y in years if writer_running(product / str(y) / ".writer")), None)
            if year is None and group == GROUP and legacy_event == "Starting":
                year = legacy_year  # Older hydrodynamics runs predate the per-year lock.
            if year is None and group == queue_group and queue_phase == "sampling":
                year = queue_year
            if year in years:
                active[group, part] = year

    active_group, active_part = next(iter(active), (None, None))
    active_year = active.get((active_group, active_part))
    group = requested_group or active_group or queue_group or GROUP
    group_part, group_active_year = next(((p, y) for (g, p), y in active.items() if g == group), (None, None))
    part = requested_part or group_part or PRODUCTS[group][0]
    overview_year = active_year or queue_year or preferred_year or years[-1]
    if overview_year not in years:
        overview_year = years[-1]

    queued_groups = list(PRODUCTS)
    queue_running = queue_group == active_group and queue_year == active_year and queue_phase in {"starting", "sampling"}
    after_current = queued_groups[queued_groups.index(queue_group) + 1:] if queue_running else []
    snapshots = {}

    def get_snapshot(group, part, year):
        key = group, part, year
        if key not in snapshots:
            running = active.get((group, part)) == year
            data = snapshot(root, log_dir, year, group=group, part=part, running=running)
            if data["state"] == "idle":
                if group in after_current and year == queue_year:
                    data["state"] = "waiting"
                elif group == GROUP and legacy_year is not None and legacy_year < year <= legacy_end:
                    data["state"] = "waiting"
                elif (group, year, queue_phase) == (queue_group, queue_year, "paused"):
                    data["state"] = "paused"
            if running and (group, year, queue_phase) == (queue_group, queue_year, "sampling") and not writer_running(
                    product_path(root, group, part) / str(year) / ".writer"):
                data["state"] = "sampling"
            snapshots[key] = data
        return snapshots[key]

    def summary(data):
        return {key: data[key] for key in ("year", "state", "verified", "total")}

    history = [summary(get_snapshot(group, part, year)) for year in years]
    selected_year = requested_year or group_active_year or preferred_year or (queue_year if group == queue_group else None)
    if selected_year not in years:
        selected_year = next((item["year"] for item in reversed(history) if item["state"] == "verified"), overview_year)
    products = [{"part": p, **summary(get_snapshot(group, p, selected_year))} for p in PRODUCTS[group]]
    groups = []
    for name, parts in PRODUCTS.items():
        items = [get_snapshot(name, p, overview_year) for p in parts]
        states = [item["state"] for item in items]
        current = next((p for p in parts if active.get((name, p)) == overview_year), None)
        state = get_snapshot(name, current, overview_year)["state"] if current else None
        if state is None:
            state = next((s for s in states if s not in {"verified", "idle", "waiting"}), None)
        if state is None:
            state = "verified" if all(s == "verified" for s in states) else "waiting" if "waiting" in states else "idle"
        groups.append({"group": name, "label": GROUPS[name]["name"], "year": overview_year, "state": state,
                       "products": len(parts), "verified": sum(item["verified"] for item in items),
                       "total": sum(item["total"] for item in items)})
    return {**get_snapshot(group, part, selected_year), "group": group, "group_label": GROUPS[group]["name"],
            "part": part, "products": products, "years": history, "active_year": active.get((group, part)),
            "active_group": active_group, "active_part": active_part, "groups": groups, "overview_year": overview_year}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, choices=CONFIG["years"], help="default year when no annual download is active")
    parser.add_argument("--root", type=Path, default=HERE / "output")
    parser.add_argument("--log-dir", type=Path, default=HERE / ".local")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    root = args.root.resolve()
    log_dir = args.log_dir.resolve()
    if not root.is_dir():
        parser.error(f"Output root does not exist: {root}")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            host, port = self.server.server_address
            if self.headers.get("Host") not in {f"{host}:{port}", f"localhost:{port}"}:
                self.send_error(400)
                return
            url = urlsplit(self.path)
            path = url.path
            if path == "/api/status":
                query = parse_qs(url.query, keep_blank_values=True)
                selection = query.get("year")
                if selection is not None and (len(selection) != 1 or selection[0] not in map(str, CONFIG["years"])):
                    self.send_error(400, "Unknown download year")
                    return
                requested_year = int(selection[0]) if selection else None
                group = query.get("group", [None])
                part = query.get("part", [None])
                if len(group) != 1 or (group[0] is not None and group[0] not in PRODUCTS):
                    self.send_error(400, "Unknown download group")
                    return
                if len(part) != 1 or (part[0] is not None and part[0] not in PRODUCTS.get(group[0], ())):
                    self.send_error(400, "Unknown download product")
                    return
                try:
                    body = json.dumps(dashboard_status(root, log_dir, args.year, requested_year,
                                                       group[0], part[0])).encode("utf-8")
                except OSError:
                    self.send_error(503, "Download status unavailable")
                    return
                media_type = "application/json"
            elif path in ASSETS:
                name, media_type = ASSETS[path]
                body = (HERE / "dashboard" / name).read_bytes()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", f"{media_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"Dashboard: http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
