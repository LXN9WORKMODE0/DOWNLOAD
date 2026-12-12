"""Reuse fields from compatible, verified annual forecast archives."""

import json
from pathlib import PurePosixPath


def annual_filename(group, part, year, *, supplemental=False):
    suffix = "_supplemental" if supplemental else ""
    return f"{group}_{part}_{year}{suffix}.grib"


def references_present(data_root, references, year, cycles):
    if not isinstance(references, list) or not references:
        return False
    base = data_root.resolve()
    for source in references:
        relative = PurePosixPath(source["path"])
        if relative.is_absolute() or ".." in relative.parts or "\\" in source["path"]:
            return False
        file = (base / relative).resolve()
        if not file.is_relative_to(base):
            return False
        try:
            info = json.loads(file.with_name("verified.json").read_text(encoding="utf-8"))
            size = file.stat().st_size
        except (OSError, ValueError):
            return False
        if (info.get("year") != year or info.get("cycles") != cycles or info.get("file") != file.name
                or not size or info.get("bytes") != size or source["bytes"] != size):
            return False
    return True


def compatible(source, target):
    # Compare request geometry and forecast schedule independently of the variable list.
    keys = ("part", "stream", "levtype", "levels", "area_nwse", "grid_degrees", "cycles_utc",
            "first_upgraded_run_utc", "horizon_before_after_hours", "early_through_hours",
            "early_step_hours", "later_step_hours")
    return all(source[key] == target[key] for key in keys)


def plan_reuse(data_root, folder, timeline, target, candidates):
    year = timeline[0].year
    marker = folder / "field-reuse.json"
    saved = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else None
    outstanding = dict(target["parameters"])
    sources = []
    for source in candidates:
        group = source["group"]
        if saved is not None and not any(item["group"] == group for item in saved["sources"]):
            continue
        if not compatible(source, target):
            continue
        part = target["part"]
        product = data_root / "full_range" / group / part
        if group == "shipping":
            product /= "global"
        receipt = product / str(year) / "verified.json"
        if not receipt.is_file() or not (product / "plan.json").is_file():
            continue
        found = json.loads(receipt.read_text(encoding="utf-8"))
        supplemental = found.get("kind") == "supplemental"
        path = receipt.with_name(annual_filename(group, part, year, supplemental=supplemental))
        if (found.get("year") != year or found.get("cycles") != len(timeline)
                or found.get("fields", 0) <= 0 or found.get("file") != path.name or not path.is_file()
                or found.get("bytes") != path.stat().st_size
                or json.loads((product / "plan.json").read_text(encoding="utf-8")) != source):
            continue
        stored = found.get("parameters", {}) if supplemental else source["parameters"]
        shared = {name: param for name, param in outstanding.items()
                  if stored.get(name) == source["parameters"].get(name) == param
                  and (param in source["accumulated_ids"]) == (param in target["accumulated_ids"])}
        if not shared:
            continue
        stamp = path.stat()
        sources.append({"group": group, "path": path.relative_to(data_root).as_posix(),
                        "parameters": shared, "bytes": stamp.st_size, "mtime_ns": stamp.st_mtime_ns})
        for name in shared:
            del outstanding[name]

    info = {"sources": sources, "download_parameters": outstanding}
    if saved is not None:
        original = info if all("path" in item for item in saved["sources"]) else {
            **info, "sources": [{key: value for key, value in item.items() if key != "path"} for item in sources]}
        if original != saved:
            raise ValueError(f"The previously selected reuse archives changed: {marker}")
    if not sources:
        return None
    if saved != info:
        tmp = marker.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
        tmp.replace(marker)
    selected = set(outstanding.values())
    remote_plan = {**target, "parameters": outstanding,
                   "accumulated_ids": [param for param in target["accumulated_ids"] if param in selected]}
    return sources, remote_plan
