"""The per-domain schema layout.

``storage.schema`` stays the facade: ``init_schema`` runs the per-domain
``init_*`` functions in the foreign-key order pinned here, and each function
lives next to the stores of its tables. The autouse database fixture runs the
real ``init_schema`` before each test as usual; the tests themselves use no
rows.
"""

from storage import schema, schema_base

# The order init_schema has always used. Cross-domain foreign keys it
# satisfies: identity before the phone routes, the audio prefs and the pinned
# apps (users), identity and agents before remote machines (user/agent
# targets); in-domain ones:
# webhooks before triggers, agents before memory, telephony before the call
# log, pinned apps before their hides.
EXPECTED_ORDER = [
    "init_tasks",
    "init_identity",
    "init_chats",
    "init_cards",
    "init_usage",
    "init_mcp",
    "init_agents",
    "init_outside",
    "init_departments",
    "init_storage_quotas",
    "init_community_requests",
    "init_audio_telephony",
    "init_phone_call_log",
    "init_remote_machines",
    "init_chat_moves",
    "init_engine_switch_leftovers",
    "init_meetings",
    "init_execution_layers",
    "init_notifications",
    "init_mcp_autoupdate",
    "init_mcp_tool_listings",
    "init_tool_jobs",
    "init_push",
    "init_webhooks",
    "init_triggers",
    "init_memory",
    "init_recover_bin",
    "init_pinned_apps",
    "init_pinned_app_user_hides",
    "init_app_state",
    "init_app_handler_deliveries",
    "init_app_secrets",
    "init_shares",
    "init_pinned_files",
    "init_file_sync",
    "init_file_transfers",
    "init_recover_bin_notice",
    "init_recover_bin_based",
    "init_document_bases",
    "init_knowledge_libraries",
    "init_checks",
    "init_reply_reports",
    "init_notebook",
    "init_schema_meta",
]

HOMES = {
    "storage.identity.schema": ["init_identity"],
    "storage.agents.schema": ["init_agents", "init_outside", "init_departments", "init_memory"],
    "storage.knowledge.schema": ["init_knowledge_libraries"],
    "storage.chat.schema": ["init_chats", "init_meetings", "init_reply_reports"],
    "storage.cards.schema": ["init_cards"],
    "storage.notebook.schema": ["init_notebook"],
    "storage.automation.schema": [
        "init_tasks", "init_notifications", "init_push", "init_webhooks", "init_triggers",
    ],
    "storage.mcp.schema": ["init_mcp", "init_community_requests", "init_mcp_autoupdate",
                           "init_mcp_tool_listings", "init_tool_jobs"],
    "storage.files.schema": [
        "init_recover_bin", "init_pinned_files", "init_file_sync", "init_file_transfers",
        "init_recover_bin_notice", "init_recover_bin_based", "init_document_bases",
    ],
    "storage.phone.schema": ["init_audio_telephony", "init_phone_call_log"],
    "storage.billing.schema": ["init_usage", "init_execution_layers"],
    "storage.sharing.schema": ["init_shares"],
    "storage.checks.schema": ["init_checks"],
    "storage.move_schema": ["init_chat_moves", "init_engine_switch_leftovers"],
    "storage.apps.schema": [
        "init_pinned_apps", "init_pinned_app_user_hides", "init_app_state",
        "init_app_handler_deliveries", "init_app_secrets",
    ],
    "storage.schema": ["init_storage_quotas", "init_remote_machines", "init_schema_meta"],
}


def test_init_schema_runs_every_domain_in_foreign_key_order(monkeypatch):
    calls: list[str] = []
    for name in EXPECTED_ORDER:
        monkeypatch.setattr(schema, name, lambda conn, _n=name: calls.append(_n))
    schema.init_schema(object())
    assert calls == EXPECTED_ORDER


def test_each_init_lives_next_to_its_stores():
    assert sorted(n for names in HOMES.values() for n in names) == sorted(EXPECTED_ORDER)
    for module, names in HOMES.items():
        for name in names:
            assert getattr(schema, name).__module__ == module, name


def test_index_exists_is_the_shared_leaf():
    assert schema._index_exists is schema_base._index_exists
