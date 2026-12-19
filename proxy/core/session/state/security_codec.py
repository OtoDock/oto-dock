"""How a session's security context is kept in the security index: the placement's fields under
the index's frozen keys, the context to a JSON-safe dict, and back to a context with every
field as kept (unknown keys dropped, missing ones defaulted)."""



# The security index's keys for the placement (FROZEN: an older file still
# loads, a key it does not carry reads as the field's default): index key →
# ``PlacementCapabilities`` field, every field of it. The index flattens the
# object into them and rebuilds it from them. ``target_os`` is absent in an
# older file, and the family is inferred from the paths.
_PLACEMENT_KEYS = {
    "target_kind": "kind",
    "target_label": "label",
    "target_agents_dir": "agents_dir",
    "target_machine_id": "machine_id",
    "target_home_dir": "home_dir",
    "target_allow_full_fs": "allow_full_fs",
    "target_claude_runtime_root": "claude_runtime_root",
    "target_os_user": "os_user",
    "target_os": "os",
    "target_user_dirs": "user_dirs",
    "target_device_grants": "device_grants",
    "target_otodock_dir": "reported_otodock_dir",
    "target_mcps_dir": "mcps_dir",
    "target_unresolved_home_dir": "unresolved_home_dir",
    "target_unresolved_otodock_dir": "unresolved_otodock_dir",
    "target_own_copy": "own_copy",
    "target_session_homes": "session_homes",
    "target_satellite_version": "satellite_version",
    "target_exit_port": "exit_port",
    "target_exit_ok": "exit_ok",
    "target_exit_why": "exit_why",
    "target_exit_upstream": "exit_upstream",
    "target_has_display": "has_display",
}


def _serialize_security_ctx(ctx) -> dict:
    """Serialize a SecurityContext to a JSON-safe dict. No secrets in it (see
    _session_security). The placement is flattened into the index's own
    ``target_*`` keys; its two sets are sorted lists there."""
    import dataclasses
    d = dataclasses.asdict(ctx)
    d.pop("placement", None)
    for key, name in _PLACEMENT_KEYS.items():
        d[key] = getattr(ctx.placement, name)
    d["target_device_grants"] = sorted(ctx.placement.device_grants or ())
    d["target_session_homes"] = sorted(ctx.placement.session_homes or ())
    return d


def _deserialize_security_ctx(d: dict):
    """Rebuild a SecurityContext from a persisted dict, tolerant of field drift
    (unknown keys dropped, missing keys default)."""
    import dataclasses

    from auth.path_policy import SecurityContext
    from core.placement import PlacementCapabilities
    fields = {f.name for f in dataclasses.fields(SecurityContext)}
    kw = {k: v for k, v in d.items() if k in fields and k != "placement"}
    pkw = {name: d[key] for key, name in _PLACEMENT_KEYS.items() if key in d}
    pkw["device_grants"] = set(pkw.get("device_grants") or ())
    pkw["session_homes"] = frozenset(pkw.get("session_homes") or ())
    if pkw.get("user_dirs") is None:
        pkw["user_dirs"] = {}
    for name in ("kind", "label", "agents_dir", "machine_id", "home_dir",
                 "claude_runtime_root", "os_user", "os", "reported_otodock_dir", "mcps_dir",
                 "unresolved_home_dir", "unresolved_otodock_dir", "satellite_version", "exit_why"):
        if pkw.get(name) is None and name in pkw:
            pkw[name] = ""
    kw["placement"] = PlacementCapabilities(**pkw) if pkw else PlacementCapabilities()
    # JSON has no tuple type — restore the tuple-typed fields so a reloaded
    # context compares equal to a freshly-built one.
    for _tup in ("session_allowed_roots", "available_scopes", "outside_knowledge", "outside_apps"):
        if isinstance(kw.get(_tup), list):
            kw[_tup] = tuple(kw[_tup])
    # outside_grants is a tuple of (server key, names | None) PAIRS, and
    # tool_limits one of (server key, names) pairs.
    if isinstance(kw.get("outside_grants"), list):
        kw["outside_grants"] = tuple(
            (p[0], None if p[1] is None else tuple(p[1])) for p in kw["outside_grants"]
        )
    if isinstance(kw.get("tool_limits"), list):
        kw["tool_limits"] = tuple((p[0], tuple(p[1] or ())) for p in kw["tool_limits"])
    if isinstance(kw.get("agent_accounts"), list):
        kw["agent_accounts"] = tuple(tuple(t) for t in kw["agent_accounts"])
    # knowledge_libraries is a tuple of (slug, subdir, writable) TRIPLES —
    # restore both levels or the reloaded context stops comparing equal. A
    # PRE-SUBDIR persisted pair (slug, writable) — a session that survived
    # the upgrade restart — normalizes to (slug, '', writable): the old
    # rows were whole-folder attachments, which IS subdir ''.
    if isinstance(kw.get("knowledge_libraries"), list):
        kw["knowledge_libraries"] = tuple(
            (p[0], "", p[1]) if len(p) == 2 else tuple(p)
            for p in kw["knowledge_libraries"]
        )
    return SecurityContext(**kw)
