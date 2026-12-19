"""The agents held in memory (``storage/agents/agent_store.py``): a read
serves what the table holds after every write that ended before it, whatever
load of the cache ran beside that write, and reads the table once between
two writes.

Run: cd proxy && venv/bin/pytest tests/storage/test_agents_cache.py -v
"""

from __future__ import annotations

import inspect
import re
import sys
import threading

from storage.agents import agent_store


def _name(slug: str) -> str:
    return (agent_store.get_agent(slug) or {}).get("display_name", "")


def _loader(*, trace=None) -> threading.Thread:
    """A read of the cache in a thread of its own, as a request's is."""
    def load() -> None:
        sys.settrace(trace)
        try:
            agent_store.get_agent("cache-old")
        finally:
            sys.settrace(None)
    t = threading.Thread(target=load, daemon=True)
    t.start()
    return t


def _held_before_the_store(arrived: threading.Event, go: threading.Event):
    """A trace for the loader's thread: it stops right before the line of
    ``_get_cached`` that stores the map it read, until ``go``."""
    code = agent_store._get_cached.__code__
    lines, first = inspect.getsourcelines(agent_store._get_cached)
    (store,) = [first + i for i, line in enumerate(lines) if re.match(r"\s*_cache\s*=", line)]

    def at_line(frame, event, arg):
        if event == "line" and frame.f_lineno == store:
            arrived.set()
            go.wait(10)
        return at_line

    return lambda frame, event, arg: at_line if frame.f_code is code else None


def test_a_load_that_read_before_an_agent_was_made_never_hides_it(monkeypatch):
    agent_store.create_agent("cache-old", "Old")
    read = agent_store.get_all_agents
    inside, go = threading.Event(), threading.Event()

    def held_read():
        rows = read()
        inside.set()
        go.wait(10)
        return rows

    monkeypatch.setattr(agent_store, "get_all_agents", held_read)
    agent_store._invalidate_cache()
    loader = _loader()
    assert inside.wait(10)
    monkeypatch.setattr(agent_store, "get_all_agents", read)
    agent_store.create_agent("cache-new", "New")
    go.set()
    loader.join(10)
    assert not loader.is_alive() and _name("cache-new") == "New"


def test_an_agent_made_while_a_load_stores_its_map_is_read_at_once():
    agent_store.create_agent("cache-old", "Old")
    agent_store._invalidate_cache()
    arrived, go = threading.Event(), threading.Event()
    loader = _loader(trace=_held_before_the_store(arrived, go))
    assert arrived.wait(10)
    agent_store.create_agent("cache-new", "New")
    go.set()
    loader.join(10)
    assert not loader.is_alive() and _name("cache-new") == "New"


def test_the_table_is_read_once_between_two_writes(monkeypatch):
    agent_store.create_agent("cache-old", "Old")
    reads: list[int] = []
    read = agent_store.get_all_agents

    def counted():
        reads.append(1)
        return read()

    monkeypatch.setattr(agent_store, "get_all_agents", counted)
    agent_store._invalidate_cache()
    assert [_name("cache-old") for _ in range(3)] == ["Old"] * 3 and len(reads) == 1
    agent_store.update_agent("cache-old", display_name="Renamed")
    assert [_name("cache-old") for _ in range(3)] == ["Renamed"] * 3 and len(reads) == 2
