"""What a Codex session forwards of a recording: an audio entry's type and
path alone (``audio_paths_only``, applied by ``codex_session``'s forwarder to
every notification). Pure functions, no session state.
"""

# The input entries that may hold a recording's bytes: the app-server's
# ``audio`` (a URL, a data URL among them) and ``localAudio``, the Responses
# API's ``input_audio`` and a dynamic tool's ``inputAudio``. The platform's
# link refuses a frame over 16 MiB and closes the machine's connection with
# every chat on it, so what leaves for it keeps their type and path alone.
_AUDIO_ENTRY_TYPES = frozenset({"audio", "localAudio", "input_audio", "inputAudio"})


def _audio_entry(node) -> bool:
    if not isinstance(node, dict):
        return False
    kind = node.get("type")
    return isinstance(kind, str) and kind in _AUDIO_ENTRY_TYPES


def _containers(node):
    """The dicts and lists directly inside ``node``, with their keys."""
    if isinstance(node, dict):
        pairs = node.items()
    elif isinstance(node, list):
        pairs = enumerate(node)
    else:
        return ()
    return [(key, child) for key, child in pairs if isinstance(child, (dict, list))]


def _reduced(entry: dict) -> dict:
    path = entry.get("path")
    return {"type": entry["type"], **({"path": path} if isinstance(path, str) else {})}


def audio_paths_only(event):
    """``event`` with every audio entry anywhere in it reduced to its ``type``
    and its ``path`` (a string), and ``event`` itself when it holds none.
    The containers on the way to an entry are copied: nothing is changed in
    place. The walks are iterative, so a deep event meets no recursion
    limit, and an event with no audio entry is walked once and not copied."""
    stack = [event]
    while stack:
        node = stack.pop()
        if _audio_entry(node):
            break
        stack.extend(child for _key, child in _containers(node))
    else:
        return event
    if _audio_entry(event):
        return _reduced(event)
    # Where each entry is, as the keys from the event down to it.
    found: list[tuple] = []
    walk: list[tuple] = [(event, ())]
    while walk:
        node, where = walk.pop()
        for key, child in _containers(node):
            if _audio_entry(child):
                found.append((*where, key))
            else:
                walk.append((child, (*where, key)))
    copies: dict[int, object] = {}

    def own(node):
        copy = copies.get(id(node))
        if copy is None:
            copy = copies[id(node)] = dict(node) if isinstance(node, dict) else list(node)
        return copy

    root = own(event)
    for where in found:
        source, target = event, root
        for key in where[:-1]:
            source = source[key]
            child = own(source)
            target[key] = child
            target = child
        target[where[-1]] = _reduced(source[where[-1]])
    return root
