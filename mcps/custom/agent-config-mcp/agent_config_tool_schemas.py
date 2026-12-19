"""The tool schemas of agent-config-mcp — pure data: every tool's
``description``, ``inputSchema`` and ``annotations`` (the MCP tool hints, as
``ToolAnnotations`` keyword arguments) as the MCP ``tools/list`` serves them.
``server.py`` deep-copies the table and fills the engine-typed tools from the
platform's catalog at list time (``_engine_schemas``); nothing here reads
the platform. Kept beside ``server.py`` so the server stays readable — the
tool bodies live there, the schemas here.
"""

from __future__ import annotations

from typing import Any

#: The first words of every tool that proposes a change of the agent's own
#: setup: the change is made only by a person's press on the card.
DOOR_CARD = ("Proposes the change below as a card in the chat: nothing changes until a person "
             "who may make the change presses it. ")

_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "get_agent_config": {
        "description": (
            "Inspect this agent's current settings (display name, description, "
            "color, default model, the engines it may run on and the ones "
            "limited to local models, community-template provenance). "
            "Read-only."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    "list_available_models": {
        "description": (
            "List the models available on the platform's engines, grouped by "
            "engine and ranked by capability tier (1 frontier … 4 fast; "
            "untiered), each with what it is good at. Engines resolve per "
            "person: each engine says whether this agent allows it and whether "
            "the person in this session can run it here. Use it to choose a "
            "default by tier, and before `update_default_model` for the valid "
            "model IDs."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    "update_display_name": {
        "description": (
            "Change this agent's display name (shown in agent picker, chat "
            "header, and cards). The slug stays the same — only the human "
            "label changes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "new_name": {
                    "type": "string",
                    "minLength": 1, "maxLength": 80,
                    "description": "1–80 chars; any printable Unicode.",
                },
            },
            "required": ["new_name"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    "update_description": {
        "description": "Change this agent's description (1–500 chars).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "new_description": {
                    "type": "string",
                    "minLength": 1, "maxLength": 500,
                },
            },
            "required": ["new_description"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    "update_color": {
        "description": (
            "Change this agent's accent color (used in UI badges + cards). "
            "Pass a hex code like `#3B82F6`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "hex_color": {
                    "type": "string",
                    "pattern": "^#[0-9A-Fa-f]{6}$",
                },
            },
            "required": ["hex_color"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    "update_default_model": {
        "description": (
            "Set this agent's default model. Must be one of the model_id "
            "values from `list_available_models`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "model_id": {"type": "string"},
            },
            "required": ["model_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    # The two engine-typed tools name no engine here: `{engines}` and the
    # `enum` are filled from the platform's catalog at tools/list
    # (_engine_schemas). Without a catalog the enum is left out — the proxy
    # validates every PATCH — and the description points at the listing tool.
    "update_execution_layers": {
        "description": (
            "Set the engines this agent may run on: a non-empty subset of the "
            "platform's engines, {engines}. Engines resolve per person: each "
            "person's chats and tasks run on their own engine among these, so "
            "ticking an engine never lends anyone's account. "
            "`local_only_layers` names the engines of the list on which the "
            "agent runs local models only (possible on {local_engines}); "
            "omit it to leave that setting as it is. The current default "
            "engine is preserved at position 0 if it survives the change; "
            "otherwise the new layers[0] becomes the default, which the "
            "platform must hold a subscription for."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "layers": {
                    "type": "array", "minItems": 1,
                    "items": {"type": "string"},
                },
                "local_only_layers": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["layers"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "update_default_layer": {
        "description": (
            "Set the agent's default engine (one of the platform's engines: "
            "{engines}): the engine its own tasks, calls and meetings run on, "
            "and a person's first engine while they have no chats. It stays a "
            "preference: each person's sessions take the allowed engine they "
            "use most. Must already be in "
            "this agent's execution_paths list, and the platform must hold a "
            "subscription for it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer": {"type": "string"},
            },
            "required": ["layer"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "update_default_scope": {
        "description": (
            "Set this agent's `default_scope`: `user` when its people work in "
            "their own space and hand finals over (tasks, notifications and "
            "memories default to the person), `agent` for the team's shared desk, "
            "where most work is shared across all users of this agent. Content "
            "still decides per file, memory and app. (For the full mode, prefer "
            "`set_visibility_mode`.) If this makes the agent Shared only while "
            "people hold the viewer or contributor role, it is refused: a manager "
            "confirms that switch in the agent's settings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "default_scope": {"type": "string", "enum": ["user", "agent"]},
            },
            "required": ["default_scope"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "update_default_execution_mode": {
        "description": (
            "Set this agent's default SESSION MODE for new chats & tasks — "
            "`interactive` runs the native CLI as a live terminal (TUI), `-p` "
            "is the normal headless stream, `` (empty) unsets it (platform "
            "default). Only valid when this agent's DEFAULT model runs on an "
            "engine with a native terminal ({interactive}); the other engines "
            "cannot run interactively. Meetings always run headless regardless."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["interactive", "-p", ""]},
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    "set_visibility_mode": {
        "description": (
            "Set this agent's visibility mode — how it relates to users. One of: "
            "`personal_shared` (each person private + a shared team space: project "
            "work whose finals are handed over), `shared_personal` (one shared "
            "space + personal files too: a department's desk), `personal_only` "
            "(fully private per person, NO shared space: a whole team working "
            "privately, or one person), `shared_only` (ONE shared workspace + ONE "
            "shared chat history for everyone, no personal space: a desk the team "
            "runs together). Changing modes never deletes folders. "
            "Shared only takes the editor role or above to chat, so switching to it "
            "while people hold the viewer or contributor role is refused here: a "
            "manager confirms, in the agent's settings, the people whose assignment "
            "is removed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["personal_shared", "shared_personal",
                             "personal_only", "shared_only"],
                },
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "list_context_files": {
        "description": (
            "List files auto-loaded into this agent's context from "
            "`config/context/`. Read-only."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    "update_persona": {
        "description": (
            "Replace this agent's persona — `config/agent.md`, the first "
            "thing loaded into every session. Use it when the user says who "
            "this agent should be, what it is for, how it should work, or "
            "what standards it holds; facts about people, projects and "
            "state go to memory instead. REPLACES the whole file, so send "
            "the complete persona (the current one is at the top of your "
            "own prompt). Write role, working style, judgment and "
            "boundaries in the second person — never capability lists (each "
            "tool ships its own instructions). Takes effect in the next new "
            "session. Requires manager/admin role with a user present."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "The complete new persona in markdown. Usually 20–60 "
                        "lines, starting with an `# <Agent name>` heading."
                    ),
                },
            },
            "required": ["content"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "get_memory_settings": {
        "description": (
            "Inspect this agent's memory toggle overrides (per-agent layer "
            "above the platform-wide default). Shows the state of "
            "`user_memory_enabled` and `agent_memory_enabled`. Read-only."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    "update_user_memory_enabled": {
        "description": (
            "Enable or disable per-user memory for this agent (the "
            "`/memories/user/` scope). Overrides the platform-wide default. "
            "Disabling stops the user-memory prompt section from injecting "
            "and rejects `memory` tool writes to that scope."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"enabled": {"type": "boolean"}},
            "required": ["enabled"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    "get_outside_people": {
        "description": (
            "Show what external identities (a caller on this agent's phone line, "
            "another person who is not a member) get on this agent, as the "
            "External identities card shows it: each tool with its choice, the "
            "person's own files, web search, whether the agent remembers each "
            "conversation, the knowledge folders, the apps, and what is on offer. Read-only."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    "set_outside_people": {
        "description": (
            DOOR_CARD + "Change what external identities get on this agent. Only what you pass "
            "changes; everything else stays as it is. tools: each named tool's "
            "choice, read_only (the parts its maker labels as only reading), "
            "read_write, or custom with the function names to give; remove_tools: "
            "tools to take away. files: read_only or read_write for the person's "
            "own folder. web: web search, the engine's own search and page reading. "
            "add_folders / remove_folders: knowledge folders they may read, any "
            "folder inside the ones on offer. wrapup: whether the agent writes "
            "down what it learned after each conversation; notes_for_team: whether "
            "that leaves a note for the team; wrapup_model: its model, '' for the "
            "conversation's own. add_apps / remove_apps: this agent's apps by their "
            "short name, opened to them or taken away; a caller uses only the "
            "methods an app opens with min_role external. Run get_outside_people first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tools": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "mcp": {"type": "string"},
                            "access": {"type": "string", "enum": ["read_only", "read_write", "custom"]},
                            "functions": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["mcp", "access"],
                        "additionalProperties": False,
                    },
                },
                "remove_tools": {"type": "array", "items": {"type": "string"}},
                "files": {"type": "string", "enum": ["read_only", "read_write"]},
                "web": {"type": "boolean"},
                "add_folders": {"type": "array", "items": {"type": "string"}},
                "remove_folders": {"type": "array", "items": {"type": "string"}},
                "wrapup": {"type": "boolean"},
                "notes_for_team": {"type": "boolean"},
                "wrapup_model": {"type": "string"},
                "add_apps": {"type": "array", "items": {"type": "string"}},
                "remove_apps": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "get_tool_limits": {
        "description": (
            "Show what this agent may use of each enabled MCP, as the What the agent "
            "may use card shows it: per tool its listed functions and, for external "
            "identities, the agent's own runs and people's chats, all tools or the "
            "limit set. Read-only."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    "set_tool_limits": {
        "description": (
            DOOR_CARD + "Limit what this agent may use of an enabled MCP, for its own runs and "
            "for people's chats. Only what you pass changes. tools: each named tool "
            "with runs and/or chats, each read_only (the functions its maker labels as "
            "only reading) or a list of function names to allow; remove: columns to "
            "set back to all tools. You may only ask for a tighter limit: add one, or "
            "shrink a list. Widening or removing one takes a manager at Agent Settings, "
            "and the platform says so. Run get_tool_limits first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tools": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "mcp": {"type": "string"},
                            "runs": {"anyOf": [{"type": "string", "enum": ["read_only"]},
                                               {"type": "array", "items": {"type": "string"}}]},
                            "chats": {"anyOf": [{"type": "string", "enum": ["read_only"]},
                                                {"type": "array", "items": {"type": "string"}}]},
                        },
                        "required": ["mcp"],
                        "additionalProperties": False,
                    },
                },
                "remove": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "mcp": {"type": "string"},
                            "column": {"type": "string", "enum": ["runs", "chats"]},
                        },
                        "required": ["mcp", "column"],
                        "additionalProperties": False,
                    },
                },
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "update_agent_memory_enabled": {
        "description": (
            "Enable or disable the shared agent memory for this agent "
            "(the `/memories/agent/` scope). Overrides the platform-wide "
            "default. Disabling stops the agent-memory section from "
            "injecting in every session and rejects `memory` tool writes "
            "to that scope."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"enabled": {"type": "boolean"}},
            "required": ["enabled"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "complete_setup": {
        "description": (
            "Mark this agent's post-install setup complete. Two scopes: "
            "'agent' removes the agent-wide `config/context/setup.md` "
            "(manager-level; call ONLY when every checklist item in setup.md "
            "is verified done), 'user' removes the current user's own "
            "`user-setup.md` onboarding from their context (call when their "
            "personal onboarding is finished or they decline it). Omit scope "
            "when only one applies — it is resolved automatically."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Optional one-line summary of what was configured (for the audit trail).",
                },
                "scope": {
                    "type": "string",
                    "enum": ["agent", "user"],
                    "description": "Which setup to complete; omit to auto-resolve when only one applies.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "reload_session": {
        "description": (
            "Rebuild this chat's session, so it starts again with the tools and accounts "
            "this agent has now. Call it after a tool was enabled for this agent or an "
            "account was connected and you need it in this chat. Tell the person first. "
            "Never call it on a guess, and never to retry something that failed. The "
            "session reloads when your turn ends, so end your turn right after the call: "
            "the chat then continues by itself where it was, with a note that says why. "
            "Background commands of this session end with it, and a question you ask in "
            "the same turn may be answered only after the reload, so ask none. A reload "
            "grants nothing: your tools, your role and your mode are read again as they "
            "are stored."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": (
                        "Why, in a few plain words the person reads in the chat, for "
                        "example 'the Notion tool was enabled'."
                    ),
                },
            },
            "required": ["reason"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    "switch_account": {
        "description": (
            "Switch this chat to another account of one tool, for this chat only: one of "
            "the person's own accounts, or in a chat that runs as the agent one of the "
            "agent's own, for everyone in that chat. A Personal only agent has no accounts of "
            "its own. The accounts you may use are named in your "
            "prompt under 'Accounts you may switch to'. Ask the person before you switch. "
            "The session reloads "
            "when your turn ends, so end your turn right after the call: the chat then "
            "continues by itself on the chosen account. The choice stays with this chat "
            "until you switch again. Other chats keep their own accounts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool": {
                    "type": "string",
                    "description": "The tool's (MCP's) name, as your prompt's account lines give it.",
                },
                "account": {
                    "type": "string",
                    "description": (
                        "The account's label, one of those your prompt names for the tool. "
                        "The word 'default' goes back to the default account, "
                        "unless one of the accounts carries that label."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": "Why, in a few plain words the person reads in the chat.",
                },
            },
            "required": ["tool", "account", "reason"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    "list_knowledge_libraries": {
        "description": (
            "Show this agent's shared-knowledge state: which libraries it "
            "shares (whole folder or a knowledge subfolder, and to whom), "
            "which libraries are attached here (at "
            "/knowledge/shared/<source>/<subdir>/), and — for platform "
            "admins/creators — every library on the installation. Read-only."
        ),
        "inputSchema": {"type": "object", "properties": {},
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    "share_knowledge_folder": {
        "description": (
            DOOR_CARD + "Share (or un-share) THIS agent's knowledge folder — or one of "
            "its subfolders — as an installation-wide knowledge library that "
            "other agents can attach. An agent can share several disjoint "
            "subfolders as independent libraries. Platform admins/creators "
            "only — the server rejects everyone else. Un-sharing detaches "
            "that library's consumers and removes their mirrors."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "enable": {
                    "type": "boolean",
                    "description": "true = share, false = un-share.",
                },
                "name": {
                    "type": "string",
                    "description": (
                        "The library's display name, e.g. 'Brand Guidelines' "
                        "— how people pick it out in the dashboard. "
                        "REQUIRED when "
                        "enable=true, ignored when un-sharing. Re-share with "
                        "a different name to rename it. Never part of the "
                        "mirror path (consumers read "
                        "/knowledge/shared/<this-agent>/<subdir>/)."
                    ),
                },
                "subdir": {
                    "type": "string",
                    "description": (
                        "Knowledge subfolder to share, relative to this "
                        "agent's knowledge/ root (e.g. 'marketing' or "
                        "'docs/public'). Empty/omitted = the whole folder. "
                        "Identifies the library on un-share too. Subtrees "
                        "must be disjoint from the agent's other libraries."
                    ),
                },
            },
            "required": ["enable"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "attach_knowledge_library": {
        "description": (
            DOOR_CARD + "Attach a shared knowledge library to THIS agent — its content "
            "mirrors to /knowledge/shared/<source>/<subdir>/ (read-only "
            "unless writable). Also updates the writable flag of an "
            "existing attachment. Platform admins/creators only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_agent": {
                    "type": "string",
                    "description": "Slug of the agent sharing the library.",
                },
                "subdir": {
                    "type": "string",
                    "description": (
                        "The library's subfolder as shown by "
                        "list_knowledge_libraries; empty/omitted for a "
                        "whole-folder library."
                    ),
                },
                "writable": {
                    "type": "boolean",
                    "description": "true = edits here flow back to the source library. Default false (read-only).",
                },
            },
            "required": ["source_agent"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "detach_knowledge_library": {
        "description": (
            DOOR_CARD + "Detach a shared knowledge library from THIS agent and remove "
            "its mirror. Platform admins/creators only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_agent": {
                    "type": "string",
                    "description": "Slug of the attached library's source agent.",
                },
                "subdir": {
                    "type": "string",
                    "description": (
                        "The attachment's library subfolder; empty/omitted "
                        "for a whole-folder library."
                    ),
                },
            },
            "required": ["source_agent"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    "set_department": {
        "description": (
            DOOR_CARD + "Assign THIS agent to a department + level on the company map "
            "(names resolved case-insensitively), or clear the assignment "
            "by passing an empty department. Wires delegation edges per "
            "the department's structure. Platform admins and creators, into a "
            "department they made or whose agents they all manage."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "department": {
                    "type": "string",
                    "description": "Department name or id; empty string clears the assignment.",
                },
                "level": {
                    "type": "string",
                    "description": "Level name or id within the department; may be omitted when the department has exactly one level.",
                },
            },
            "required": ["department"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
}
