"""Reduce confirmed step observations within one turn. History stays in calls."""

from dataclasses import dataclass
from typing import Any

from .work import encode


@dataclass
class _Change:
    event: dict
    before: Any
    after: Any


def _element_rows(state):
    for row in (state or {}).get("elements", ()):
        if "bit_offset" not in row:
            continue
        low = row["bit_offset"]
        high = row["bit_end"] if "bit_end" in row else low + row["bit_size"]
        yield (low, high), {k: v for k, v in row.items() if k != "has_comment"}


def _properties(change, record):
    """Match only values with the same stable identity and comparable readings."""
    obj = change["object"]
    prop_set = set(change["properties"]) - {"comment"}
    if not prop_set:
        return
    if obj["kind"] == "type":
        ordinal = obj.get("ordinal")
        definition = next((d for d in record.get("definitions", ()) if d["ordinal"] == ordinal), None)
        if definition:
            before, after = definition["before"], definition["after"]
            if before is not None:
                for prop in sorted(prop_set):
                    if prop in before and prop in after:
                        yield (prop,), before[prop], after[prop], obj
                        prop_set.remove(prop)
                if "fields" in prop_set and after["kind"] == before["kind"] == "struct":
                    old, new = dict(_element_rows(before)), dict(_element_rows(after))
                    if old or new:
                        for lo, hi in sorted(old.keys() | new.keys()):
                            field = {**obj, "ranges": [{"bit_offset": lo, "bit_end": hi}]}
                            field.pop("slots", None)
                            yield ("fields", lo, hi), old.get((lo, hi)), new.get((lo, hi)), field
                        prop_set.remove("fields")
        if "bindings" in prop_set and obj.get("slots"):
            for slot in obj["slots"]:
                yield ("bindings", slot["offset"]), slot["before"], slot["after"], {
                    "kind": "type", "ordinal": ordinal, "name": obj.get("name"), "slots": [slot]}
            prop_set.remove("bindings")
    else:
        before, after = record.get("before", {}), record.get("after", {})
        if change["tool"] == "local_edit" and "locator" in record:
            locator = encode(record["locator"])
            for prop in sorted(prop_set & {"name", "type"}):
                # Width and the saved value are independent of the displayed declaration.
                def local(state):
                    return [(state.get("saved") or {}).get(prop), (state.get("effective") or {}).get(prop),
                            (state.get("effective") or {}).get("width")]
                yield (prop, locator), local(before), local(after), {**obj, "locator": record["locator"]}
                prop_set.remove(prop)
        for prop in sorted(prop_set):
            key = "tail" if prop == "body" and "tail" in before else prop
            if key not in before or key not in after:
                continue
            old, new = before[key], after[key]
            if key == "frame":
                identity = tuple(sorted({side["offset"] for side in (old, new) if side}))
            elif key == "tail":
                identity = (encode((old or new)["extent"]),)
            else:
                identity = (obj.get("end"), record.get("operand"))
            yield (prop, *identity), old, new, obj
            prop_set.remove(prop)
    # Never infer cancellation from a request, a missing reading or a side effect.
    for prop in sorted(prop_set):
        yield (prop, None), ..., ..., obj


def net_changes(calls):
    """Use the first before and final after, with the last contributing step as source."""
    pending: dict[tuple, _Change] = {}
    kept = []
    for call, reply in calls:
        receipt = reply.get("receipt", ())
        for change in reply["impact"]["changes"]:
            index = change["step"]
            record = receipt[index] if receipt else {}
            for part, old, new, obj in _properties(change, record):
                event = {**change, "call": call, "object": obj, "properties": [part[0]]}
                target = obj.get("ordinal") if obj["kind"] == "type" else obj.get("rva")
                if old is ... or target is None or record.get("unverified"):
                    kept.append(event)
                    continue
                key = (obj["kind"], target, *part)
                previous = pending.get(key)
                if previous is not None:
                    if previous.after != old:
                        kept.append(previous.event)
                    else:
                        old = previous.before
                pending[key] = _Change(event, old, new)
    for value in pending.values():
        if value.before == value.after:
            continue
        event = value.event
        if event["properties"] == ["bindings"]:
            obj = event["object"]
            obj["slots"] = [{**obj["slots"][0], "before": value.before}]
        elif event["tool"] == "local_edit":
            # Saved names/types stay in the private receipt. Roles see the effective result.
            event.update(before=value.before[1], after=value.after[1])
        elif event["properties"][0] in ("prototype", "name", "type"):
            event.update(before=value.before, after=value.after)
        kept.append(event)
    return sorted(kept, key=lambda event: (event["call"], event["step"]))
