"""Resolve classic OLM channel upgrade paths from FBC graph entries."""

from dataclasses import dataclass

from .olm_semver import Version, matches


class PathError(ValueError):
    pass


@dataclass
class Path:
    bundles: list
    head: object
    warnings: list


def upgrades_from(candidate_entry, current_entry, bundles):
    """Whether candidate has a classic OLM replaces/skips/skipRange edge from current."""
    if candidate_entry.replaces == current_entry.name or current_entry.name in candidate_entry.skips:
        return True
    if candidate_entry.skip_range:
        current = bundles.get(current_entry.name)
        if current is None:
            raise PathError(f"channel entry has no bundle: {current_entry.name}")
        return matches(current.version, candidate_entry.skip_range)
    return False


def channel_head(channel, bundles):
    """Find entries from which no other channel entry declares an upgrade."""
    _validate(channel, bundles)
    consumed = {old.name for old in channel.entries
                if any(new.name != old.name and upgrades_from(new, old, bundles)
                       for new in channel.entries)}
    heads = [entry for entry in channel.entries if entry.name not in consumed]
    if not heads:
        raise PathError(f"channel {channel.name} has no head (cycle suspected)")
    heads.sort(key=lambda item: Version.parse(bundles[item.name].version), reverse=True)
    warning = None
    if len(heads) > 1:
        warning = (f"channel {channel.name} has {len(heads)} heads; selected highest version "
                   f"{heads[0].name}")
    return heads[0], warning


def resolve_path(channel, bundles, from_bundle, to_bundle=None):
    """Choose the highest-version legal next hop until the requested target."""
    _validate(channel, bundles)
    entries = {entry.name: entry for entry in channel.entries}
    start = _find_entry(entries, bundles, from_bundle, "starting")
    head, warning = channel_head(channel, bundles)
    target = _find_entry(entries, bundles, to_bundle, "target") if to_bundle else head
    current, path, seen = start, [], {start.name}
    while current.name != target.name:
        current_version = Version.parse(bundles[current.name].version)
        candidates = [entry for entry in channel.entries
                      if (entry.name != current.name
                          and Version.parse(bundles[entry.name].version) > current_version
                          and upgrades_from(entry, current, bundles))]
        candidates = [entry for entry in candidates
                      if Version.parse(bundles[entry.name].version) <= Version.parse(bundles[target.name].version)]
        if not candidates:
            raise PathError(f"target {target.name} not reached; last bundle reached was {current.name}")
        candidates.sort(key=lambda entry: (_version_key(bundles[entry.name]),
                                           -_replaces_distance(entry, head, entries)), reverse=True)
        current = candidates[0]
        if current.name in seen:
            raise PathError(f"cycle detected at {current.name}")
        seen.add(current.name)
        path.append(bundles[current.name])
    return Path(path, bundles[head.name], [warning] if warning else [])


def between(channel, bundles, from_bundle, to_bundle=None):
    """Conservatively return every channel bundle in the version interval (from, to]."""
    _validate(channel, bundles)
    entries = {entry.name: entry for entry in channel.entries}
    start = _find_entry(entries, bundles, from_bundle, "starting")
    head, warning = channel_head(channel, bundles)
    target = _find_entry(entries, bundles, to_bundle, "target") if to_bundle else head
    low, high = Version.parse(bundles[start.name].version), Version.parse(bundles[target.name].version)
    selected = [bundles[entry.name] for entry in channel.entries
                if low < Version.parse(bundles[entry.name].version) <= high]
    selected.sort(key=lambda bundle: Version.parse(bundle.version))
    return Path(selected, bundles[head.name], [warning] if warning else [])


def _find_entry(entries, bundles, value, description):
    if value in entries:
        return entries[value]
    matches_ = [entry for entry in entries.values()
                if bundles.get(entry.name) and bundles[entry.name].version == value]
    if len(matches_) != 1:
        raise PathError(f"{description} bundle/version not found uniquely in channel: {value}")
    return matches_[0]


def _version_key(bundle):
    return Version.parse(bundle.version)


def _replaces_distance(entry, head, entries):
    """Distance following replaces from head to entry; a smaller distance wins a tie."""
    distance, current, seen = 0, head, set()
    while current and current.name not in seen:
        if current.name == entry.name:
            return distance
        seen.add(current.name)
        current = entries.get(current.replaces)
        distance += 1
    return 10 ** 9


def _validate(channel, bundles):
    entries = {entry.name: entry for entry in channel.entries}
    missing = [name for name in entries if name not in bundles]
    if missing:
        raise PathError(f"channel entry has no bundle: {missing[0]}")
    # Refuse any cycle in the complete legal-upgrade relation, not only the chosen path.
    edges = {old.name: [new.name for new in channel.entries
                        if new.name != old.name and upgrades_from(new, old, bundles)]
             for old in channel.entries}
    visiting, visited = set(), set()

    def visit(name):
        if name in visiting:
            raise PathError(f"cycle detected at {name}")
        if name in visited:
            return
        visiting.add(name)
        for successor in edges[name]:
            visit(successor)
        visiting.remove(name)
        visited.add(name)

    for name in edges:
        visit(name)
