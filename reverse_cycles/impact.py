"""Link Extended receipts to work already known to this pilot. No IDA imports."""

from __future__ import annotations

from collections import defaultdict

from .work import rva


def point(coordinate):
    if isinstance(coordinate, dict) and coordinate.get("rva"):
        return rva(coordinate["rva"])
    return None


def _steps(reply):
    if reply["status"] == "ok":
        rows = reply["result"]["rows"]
        for index, row in enumerate(rows[1:]):
            yield index, row
        return
    details = reply["error"].get("details", {})
    for row in details.get("previous_changes", []):
        yield row["step"], row
    if "failed_step" in details:
        yield details["failed_step"], details


def _objects(tool, row):
    if tool in ("function_edit", "local_edit"):
        identity = row.get("function") or row.get("input_function") or {}
        previous = point(row.get("former_entry"))
        entries = [previous, point(identity.get("entry") or row.get("entry"))]
        for state in ("before", "after"):
            tail = row.get(state, {}).get("tail")
            if tail:
                entries.extend(point(parent) for parent in tail["parents"])
        for address in dict.fromkeys(entries):
            if address:
                yield {"kind": "function", "rva": address}
    elif tool == "location_edit":
        if "ranges" in row:
            for span in row["ranges"]:
                start, end = point(span["start"]), point(span["end"])
                if start and end:
                    yield {"kind": "location", "rva": start, "end": end}
            return
        data = row.get("data", row)
        ranges = [*row.get("cleared", []), *row.get("unknown", [])]
        if "extent" in row:
            ranges.append(row["extent"])
        if "address" in data:
            ranges.append({"start": data["address"], "end": data.get("end")})
        for span in ranges:
            if start := point(span["start"]):
                obj = {"kind": "location", "rva": start}
                if end := point(span.get("end")):
                    obj["end"] = end
                yield obj
    elif tool in ("type_create", "type_edit", "vtable_create", "vtable_edit"):
        for record in (row, *row.get("renamed_vtables", [])):
            if record.get("ordinal"):
                obj = {"kind": "type", "ordinal": record["ordinal"], "name": record.get("name")}
                if record.get("fields"):
                    obj["fields"] = [{k: f[k] for k in ("offset", "bit", "name") if k in f}
                                     for f in record["fields"]]
                if record.get("slots"):
                    obj["slots"] = record["slots"]
                if record.get("affected_ranges"):
                    obj["ranges"] = record["affected_ranges"]
                yield obj
        if "vptr" in row.get("changed", []) and row.get("object"):
            owner = {"kind": "type", "name": row["object"]}
            if row.get("object_ordinal"):
                owner["ordinal"] = row["object_ordinal"]
            yield owner


def _definition_changes(row):
    """Include changed enclosing definitions even if the request named only the nested type."""
    for edit in row["definitions"]:
        ordinal = edit["ordinal"]
        obj = {"kind": "type", "ordinal": ordinal, "name": edit["after"]["name"]}
        ranges = set()
        for state in (edit["before"], edit["after"]):
            for member in (state or {}).get("elements", ()):
                if "bit_offset" in member:
                    start = member["bit_offset"]
                    end = member["bit_end"] if "bit_end" in member else start + member["bit_size"]
                    ranges.add((start, end))
        if ranges:
            obj["ranges"] = [{"bit_offset": lo, "bit_end": hi} for lo, hi in sorted(ranges)]
        properties = list(edit["changed"])
        if ordinal == row.get("ordinal"):
            if row.get("slots"):
                obj["slots"] = row["slots"]
                properties.append("bindings")
            if "vtable_address" in row:
                properties.append("vtable_address")
        yield obj, properties


def changes(steps, reply):
    """Only Extended identifies executed steps. A failed operation may have written properties."""
    changed = []
    uncertain = []
    unmapped = []
    for index, row in _steps(reply):
        tool = steps[index]["tool"]
        if receipt := reply.get("receipt"):
            row = {**row, **receipt[index]}
        properties = list(row.get("changed", []))
        if row.get("other_locals"):
            properties.append("other_locals")
        if row.get("unverified") or ("changed" not in row and (
                row.get("undo_point") or reply.get("error", {}).get("code") == "step_failed")):
            uncertain.append(index)
        if row.get("definitions"):
            for obj, observed in _definition_changes(row):
                changed.append({"step": index, "tool": tool, "properties": observed, "object": obj})
            continue
        if not properties:
            continue
        targets = list(_objects(tool, row))
        if not targets:
            unmapped.append(index)
        for obj in targets:
            changed.append({"step": index, "tool": tool, "properties": properties, "object": obj})
    return changed, sorted(set(uncertain)), sorted(set(unmapped))


def call_facts(rows):
    """Keep operand provenance even when the displayed call text did not change."""
    for row in rows:
        if row.get("kind") == "call" and "effective_signature" in row and (site := point(row.get("address"))):
            yield site, {k: row.get(k) for k in (
                "effective_signature", "target_signature", "has_explicit_prototype")}


async def member_sites(rows, steps):
    """Look up existing field xrefs before a replacement can remove the member ID."""
    sites: list[tuple[int, str, int]] = []
    missing: list[int] = []
    if not isinstance(steps, list):
        return sites, missing
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("tool") not in ("type_edit", "vtable_edit"):
            continue
        args = step.get("arguments")
        if not isinstance(args, dict):
            continue
        name = args.get("name")
        try:
            if not name and args.get("ordinal"):
                card = await rows("type_read", ordinal=args["ordinal"])
                name = card[0]["name"] if card else None
            if not name:
                continue
            for edge in await rows("references_find", to={"type": name}, filter="data"):
                if site := point(edge["from"]["address"]):
                    sites.append((index, site, edge["to"]["bit_offset"]))
        except ValueError:
            # The editor remains the authority on the request, including types created earlier in this batch.
            missing.append(index)
    return sites, missing


async def snapshot(rows, target, reads):
    """Freeze the current ownership and outgoing IDB references before a later edit can remove them."""
    chunks = await rows("function_read", function={"rva": target}, view="chunks")
    header = chunks[0]
    if point(header["entry"]) != target or header.get("diagnostics"):
        raise ValueError(f"Unconfirmed chunks at {target}")
    ranges = []
    for row in chunks[1:]:
        span = row["extent"]
        start, end = point(span["start"]), point(span["end"])
        if not start or not end:
            raise ValueError(f"Chunk outside the main image at {target}")
        ranges.append([start, end])

    if not ranges:
        raise ValueError(f"No confirmed function extent at {target}")
    refs = defaultdict(set)
    for edge in await rows("references_find", **{"from": {"function": header["entry"]}}):
        site = point(edge["from"]["address"])
        obj = edge["to"]
        for key in (point(obj["address"]), point(obj.get("data", {}).get("address"))):
            if site and key:
                refs[key].add(site)

    types, addresses, calls = {}, set(), {}
    for tool, result in reads:
        if tool == "location_read":
            if at := point(result.get("address")):
                addresses.add(at)
            calls.update(call_facts(result.get("rows", [])))
        for row in result.get("rows", []):
            if row.get("kind") == "local_type":
                types[str(row["ordinal"])] = row["name"]
            if row.get("kind") in ("call", "global_locator") and (at := point(row.get("address"))):
                addresses.add(at)
            if row.get("kind") == "function" and (entry := point(row.get("entry"))):
                addresses.add(entry)
    return {"chunks": ranges, "refs": {k: sorted(v) for k, v in refs.items()},
            "types": types, "read": sorted(addresses), "calls": calls}


def _number(value):
    return value if isinstance(value, int) else int(value, 16)


def _overlap(start, end, low, high=None):
    a, b = _number(start), _number(low)
    return a < (_number(high) if high is not None else b + 1) and b < (_number(end) if end is not None else a + 1)


def _uses(change, scope):
    obj = change["object"]
    if obj["kind"] == "type":
        types = scope["types"]
        if isinstance(types, list):
            for ordinal, flags, bits in types:
                if ordinal != obj.get("ordinal"):
                    continue
                properties = set(change["properties"]) - {"comment"}
                if properties & {"name", "definition", "kind", "forward", "declaration", "signed", "bitmask"}:
                    yield "type", None
                    return
                layout = properties & {"size", "size_bytes", "alignment", "packing_code", "flags", "cppobj", "vftable"}
                if layout:
                    # The mask is the wire format of idb.snapshot._TypeUses.
                    if flags & 1:
                        yield "by_value", None
                    if flags & 2 and properties & {"size", "size_bytes"}:
                        yield "stride", None
                if _field_change(change):
                    if any(_touches_field(change, bit) for bit in bits):
                        yield "field", None
                elif properties and not layout:
                    # Enum members and unresolved layouts have no field offsets to narrow by.
                    yield "type", None
                return
        elif str(obj.get("ordinal")) in types or ("ordinal" not in obj and obj["name"] in types.values()):
            yield "type_read", None
        return
    key, end = obj["rva"], obj.get("end")
    for low, high in scope["chunks"]:
        if _overlap(key, end, low, high):
            yield "owner", key
            return
    if change["tool"] == "location_edit" and change["properties"] == ["prototype"]:
        return
    if change["tool"] == "local_edit" or (
            change["tool"] == "function_edit" and set(change["properties"]) <= {"frame", "comment", "body"}):
        return
    if "globals" in scope:
        for low, high in scope["globals"]:
            if _overlap(key, end, low, high):
                yield "global", None
        for site, target in scope["calls"]:
            if target is not None and _overlap(key, end, target):
                yield "call", hex(site)
        return
    for target, sites in scope["refs"].items():
        if _overlap(key, end, target):
            for site in sites:
                yield "xref", site
    for target in scope["read"]:
        if _overlap(key, end, target):
            yield "read", target


def _field_change(change):
    obj = change["object"]
    return (bool(set(change["properties"]) & {"fields", "bindings"})
            and bool(obj.get("fields") or obj.get("ranges") or obj.get("slots")))


def _touches_field(change, offset):
    obj = change["object"]
    if not _field_change(change):
        return True
    if any(slot["offset"] * 8 == offset for slot in obj.get("slots", ())):
        return True
    # A rename may have no geometry change. A replacement can also cover old neighbours.
    return any(f["offset"] * 8 + f.get("bit", 0) == offset for f in obj.get("fields", [])) or any(
        interval["bit_offset"] <= offset < interval["bit_end"] for interval in obj.get("ranges", []))


def match(changed, bodies, scopes, fields=()):
    """Return evidence per affected function. Scheduling belongs to Cycles."""
    by_rva = {b["rva"]: b for b in bodies}
    by_id = {b["id"]: b for b in bodies}
    matches: dict[str, dict] = {}

    def add(body, change, why, site):
        target = body["rva"]
        report = matches.setdefault(target, {"rva": target, "reasons": []})
        reason = {"step": change["step"], "via": why}
        if "call" in change:
            reason["event"] = change
        if site:
            reason["site"] = site
        if reason not in report["reasons"]:
            report["reasons"].append(reason)

    for change in changed:
        if change["properties"] == ["comment"]:
            continue
        obj = change["object"]
        if direct := by_rva.get(obj.get("rva")):
            add(direct, change, "owner", obj["rva"])
        for key, scope in scopes.items():
            for why, site in _uses(change, scope):
                add(by_id[key], change, why, site)
        if obj["kind"] == "type":
            sites = fields.get(change.get("call"), ()) if isinstance(fields, dict) else fields
            for step, site, offset in sites:
                if change["step"] != step or not _touches_field(change, offset):
                    continue
                for key, scope in scopes.items():
                    if "refs" in scope and any(_overlap(site, None, low, high) for low, high in scope["chunks"]):
                        add(by_id[key], change, "field_xref", site)
    # Dependencies on accepted answers are notified by a verdict, not by an intermediate edit.
    return list(matches.values())
