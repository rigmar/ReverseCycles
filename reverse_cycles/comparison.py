"""Differences between two observations of one function. Neither scope is modified."""


def _fields(scope):
    return {(ordinal, bit) for ordinal, _, bits in scope["types"] for bit in bits}


def compare(previous, current):
    result: dict = {}
    if "chunks" in previous and previous["chunks"] != current.get("chunks"):
        result["chunks"] = {"before": previous["chunks"], "after": current.get("chunks", [])}
    old_types = {n: mask for n, mask, _ in previous["types"]}
    new_types = {n: mask for n, mask, _ in current["types"]}
    usage = [{"ordinal": n, "before": old_types.get(n), "after": new_types.get(n)}
             for n in sorted(old_types.keys() | new_types.keys()) if old_types.get(n) != new_types.get(n)]
    if usage:
        result["types"] = usage
    old, new = _fields(previous), _fields(current)
    for label, fields in (("added_fields", new - old), ("lost_fields", old - new)):
        if fields:
            result[label] = [{"ordinal": n, "bit_offset": bit} for n, bit in sorted(fields)]

    calls = []
    left, right = dict(previous["calls"]), dict(current["calls"])
    for site in sorted(left.keys() | right.keys()):
        if site in left and site in right and left[site] == right[site]:
            continue
        row: dict = {"site": hex(site)}
        # Missing side = no such instruction. Null target = known instruction, unknown destination.
        for key, values in (("before", left), ("after", right)):
            if site in values:
                target = values[site]
                row[key] = hex(target) if target is not None else None
        calls.append(row)
    if calls:
        result["calls"] = calls

    before, after = dict(previous["globals"]), dict(current["globals"])
    for label, diff in (("added_globals", after.items() - before.items()),
                        ("lost_globals", before.items() - after.items())):
        if diff:
            result[label] = [[hex(start), hex(end)] for start, end in sorted(diff)]
    return result


async def find_new_uses(changes, bodies, scopes, matches, read_scope):
    """Probe each otherwise unscheduled consumer once. Already assigned bodies compare on delivery."""
    by_type: dict[int, list[dict]] = {}
    for change in changes:
        obj = change["object"]
        if obj.get("ordinal") is not None and set(change["properties"]) - {"comment", "name"}:
            by_type.setdefault(obj["ordinal"], []).append(change)
    if not by_type:
        return
    selected = {hit["rva"] for hit in matches}
    for body in bodies:
        scope = scopes.get(body["id"])
        if (body["phase"] != "ready" or body["rva"] in selected or not scope or "entry" not in scope):
            continue
        events = [event for ordinal, _, _ in scope["types"] for event in by_type.get(ordinal, ())]
        if not events:
            continue
        delta = compare(scope, await read_scope(body))
        if delta:
            resolved = [v for v in delta.get("calls", ()) if v.get("before") is None and v.get("after") is not None]
            matches.append({"rva": body["rva"], "reasons": [
                {"via": "resolved_call" if resolved else "snapshot", "step": event["step"], "event": event,
                 **({"calls": resolved} if resolved else {})} for event in events]})
