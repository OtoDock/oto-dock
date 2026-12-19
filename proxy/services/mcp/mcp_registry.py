"""MCP Framework: the registry's public surface.

The manifest store and its readers, the session filters, the egress rules, the
prompt's skill lists, one server's runtime entry and the per-session config
each live in a module of their own (``mcp_manifest_store``,
``mcp_session_filter``, ``mcp_egress``, ``mcp_agent_skills``,
``mcp_server_resolve``, ``mcp_session_config``), and this module re-exports what
importers take from here. ``_manifests`` is not re-exported: a scan rebinds it,
so a copy here would go stale. A test patches a name in the module whose code
reads it.
"""

import config  # noqa: F401
from services.mcp.mcp_agent_skills import (  # noqa: F401
    _first_sentence,
    _role_of_username,
    build_available_mcps_section,
    get_on_demand_skills_for_materialization,
    get_skill_catalog_for_agent,
    get_skills_for_agent,
)
from services.mcp.mcp_egress import (  # noqa: F401
    _is_local_host_ip,
    _resolve_to_ips,
    enumerate_mcp_network_targets,
    loopback_if_host_self,
    network_access_enabled,
    resolve_sandbox_egress,
)
from services.mcp.mcp_manifest_parse import (  # noqa: F401
    _parse_agent_context,
    _parse_builder_block,
    _parse_costs_block,
    _parse_hosted_block,
    _parse_manifest,
    _parse_path_env,
    _parse_permissions_block,
    _parse_tool_arg_paths,
    _parse_tool_filter,
    _validate_tool_arg_json_path,
)
from services.mcp.mcp_manifest_store import (  # noqa: F401
    _agent_base_manifests,
    _get_agent_mcps_with_device_exclusions,
    _resolve_tool_mcp,
    _validate_builder_block_transports,
    assign_core_mcps,
    authorization_server_conflict,
    build_oauth_scopes,
    core_mcp_names,
    device_capability_for_server,
    effective_config,
    find_skill_provider,
    get_agent_mcps,
    get_agent_mcps_all_placements,
    get_all_credential_schemas,
    get_all_manifests,
    get_credential_schema,
    get_manifest,
    get_manifest_by_config_key,
    get_mcps_by_provider,
    get_protected_credentials_subpaths,
    get_tool_filter,
    get_unauthorized_explicit_mcps_for_agent,
    get_visible_mcps_for_agent,
    manifest_capability_available,
    rescan,
    scan_manifests,
)
from services.mcp.mcp_manifest_types import (  # noqa: F401
    _ENV_VAR_NAME_RE,
    _HTTP_TRANSPORTS,
    _VALID_DEVICE_CAPABILITIES,
    _VALID_PLACEMENTS,
    _VALID_TOOL_ARG_MODES,
    AgentContextBlock,
    AgentContextBuilder,
    ConfigField,
    CostRule,
    CostsBlock,
    CredentialConfig,
    HostedApiKeyRelay,
    HostedConfig,
    HostedOAuthApp,
    InstanceConfig,
    InstanceFieldDef,
    McpManifest,
    NetworkTargetDecl,
    OutputRelocationDef,
    PathEnvDecl,
    PathEnvValueRef,
    SandboxMountDef,
    ServerConfig,
    SkillDef,
    SystemRequirements,
    ToolArgPathDeclaration,
    ToolFilterConfig,
    _parse_companion_app,
)
from services.mcp.mcp_server_resolve import (  # noqa: F401
    BROWSER_SERVER_KEY,
    BROWSER_TOKEN_ENV,
    _gateway_bearer_source,
    _generate_instance_config_file,
    env_instance_values,
    gateway_entry,
    resolve_server_config,
)
from services.mcp.mcp_session_config import (  # noqa: F401
    _servers_to_toml,
    _toml_escape,
    build_session_mcp_config,
    inject_credential_env_into_toml,
    inject_toml_credentials,
)
from services.mcp.mcp_session_filter import (  # noqa: F401
    EXTERNAL_CONTEXT,
    EXTERNAL_CONTEXT_REASON,
    EXTERNAL_DENIED_MCPS,
    EXTERNAL_DENIED_REASON,
    SHARED_CHAT_CONTEXT,
    audience_admits,
    audience_refusal,
    filter_manifests_for_session,
    preview_session_mcps,
    session_exclusion_reason,
    skill_audience_admits,
)
from services.mcp.mcp_templating import (  # noqa: F401
    _SECRET_TEMPLATE_TOKENS,
    _resolve_template,
)
from services.mcp.mcp_validate_oauth import (  # noqa: F401
    _validate_oauth_services,
)
from services.mcp.mcp_validate_webhooks import (  # noqa: F401
    _validate_webhooks_block,
)
from storage.mcp import mcp_store  # noqa: F401

# Public alias of the device-capability set — kept on the registry surface for
# external callers (api/remote/machine_settings.py). One source of truth.
DEVICE_CAPABILITIES = _VALID_DEVICE_CAPABILITIES
