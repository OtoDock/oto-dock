"""Departments REST API — org structure behind the 3D agents map.

Permission model (locked):
- Admins: create/edit/delete ALL departments + levels.
- Creators: create; edit/delete ONLY their own (created_by_sub — compared
  against ``acting_sub``, never ``sub``, so an agent-scope session can't
  edit departments as its owning user). Admin-created departments are
  read-only to them.
- Managers (an AGENT role) get NO department powers: assigning an agent to
  a department auto-wires delegation edges into other teams — a capability
  grant, so platform-role territory. Agent ASSIGNMENT itself goes through
  PATCH /v1/agents/{name} (department_id/department_level_id) with its own
  conjunction gate there.

Visibility is membership-scoped: non-admins see a department only when they
can access at least one member agent (or created it themselves); a
department where they have no agent is entirely invisible. Inside a visible
department, member agents they cannot access are flagged ``accessible:
false`` (the map renders them grayed, info-popup only, never enterable).

Every edge-affecting write ends with a global edge-compiler recompile.
"""

import asyncio
import logging
from typing import cast

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth.providers import (
    UserContext,
    get_current_user,
    require_auth,
    require_creator,
    require_user,
)
from services.departments import assignment, edge_compiler
from storage.agents import agent_store, db_departments
from storage.sharing import share_store

logger = logging.getLogger("otodock.departments")

# No route here takes an anonymous caller (auth.providers.require_user).
router = APIRouter(dependencies=[Depends(require_user)])

# The refusal a person reads, here and on a department card.
NAME_TOO_LONG = "A department's name has at most 100 characters."


class CreateDepartmentRequest(BaseModel):
    name: str
    mode: str = db_departments.DEFAULT_MODE  # a db_departments.MODES word
    reach: str = "adjacent"  # 'adjacent' | 'subtree'
    levels: list[str] | None = None  # level names, rank = list order


class UpdateDepartmentRequest(BaseModel):
    name: str | None = None
    mode: str | None = None
    reach: str | None = None
    position_hint: str | None = None


class LevelItem(BaseModel):
    id: str = ""  # existing level id, or "" for a new level
    name: str


class SetLevelsRequest(BaseModel):
    levels: list[LevelItem]


# The rule lives with the placement rules (services/departments/assignment).
_can_edit_department = assignment.can_edit_department


def _require_dept_edit(u: UserContext, dept: dict) -> None:
    if not _can_edit_department(u, dept):
        raise HTTPException(
            403,
            "Only admins or the creator of this department may modify it",
        )


def _members_by_department() -> dict[str, list[dict]]:
    members: dict[str, list[dict]] = {}
    for a in agent_store.get_all_agents():
        dept_id = a.get("department_id") or ""
        if not dept_id:
            continue
        members.setdefault(dept_id, []).append({
            "name": a["slug"],
            "display_name": a.get("display_name") or a["slug"],
            "color": a.get("color", "") or "",
            "description": a.get("description", "") or "",
            "level_id": a.get("department_level_id") or "",
        })
    return members


def _serialize(u: UserContext, dept: dict, members: list[dict], apps: list[dict]) -> dict:
    refusal = assignment.place_refusal(u, dept, [m["name"] for m in members])
    return {
        "id": dept["id"],
        "name": dept["name"],
        "created_by_sub": dept.get("created_by_sub", ""),
        "mode": dept["mode"],
        "reach": dept["reach"],
        "position_hint": dept.get("position_hint", ""),
        "levels": dept["levels"],
        "members": [
            {**m, "accessible": u.can_access_agent(m["name"])} for m in members
        ],
        "can_edit": _can_edit_department(u, dept),
        # Whether this person may place an agent in it (the placement rule's
        # one owner), and its sentence when not: the dashboard offers only
        # these and never spells the rule.
        "can_place": not refusal,
        "place_refusal": refusal,
        # The apps an agent gets by moving in, for who may move one in: the
        # dashboard's question before the move names them.
        "shared_apps": [] if refusal else [{"name": a["name"], "agent": a["agent"]} for a in apps],
    }


@router.get("/v1/departments")
async def list_departments(user: UserContext | None = Depends(get_current_user)):
    """Viewer-scoped department list with levels + member agents."""
    u = require_auth(user)
    depts = await asyncio.to_thread(db_departments.list_departments)
    members = await asyncio.to_thread(_members_by_department)
    apps = await asyncio.to_thread(share_store.department_apps, [d["id"] for d in depts])

    out = []
    for dept in depts:
        dept_members = members.get(dept["id"], [])
        if not assignment.can_see_department(u, dept, (m["name"] for m in dept_members)):
            continue
        out.append(_serialize(u, dept, dept_members, apps.get(dept["id"], [])))
    return {"departments": out}


@router.post("/v1/departments")
async def create_department(
    req: CreateDepartmentRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Create a department (admins + creators)."""
    u = require_creator(user)
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "Department name is required")
    if len(name) > 100:
        raise HTTPException(400, NAME_TOO_LONG)
    try:
        dept = await asyncio.to_thread(
            db_departments.create_department,
            name,
            u.acting_sub or "",
            mode=req.mode,
            reach=req.reach,
            level_names=req.levels,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    logger.info("department created: %s (%s) by %s", dept["id"], name, u.sub)
    return _serialize(u, dept, [], [])


@router.patch("/v1/departments/{department_id}")
async def update_department(
    department_id: str,
    req: UpdateDepartmentRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Edit a department (admin or its creator)."""
    u = require_auth(user)
    dept = await asyncio.to_thread(db_departments.get_department, department_id)
    if not dept:
        raise HTTPException(404, "Department not found")
    _require_dept_edit(u, dept)
    if req.name is not None and not req.name.strip():
        raise HTTPException(400, "Department name cannot be empty")
    # Same bounds as create — PATCH must not grow rows/map payloads unbounded.
    if req.name is not None and len(req.name.strip()) > 100:
        raise HTTPException(400, NAME_TOO_LONG)
    if req.position_hint is not None and len(str(req.position_hint)) > 200:
        raise HTTPException(400, "The department's place on the map takes at most 200 characters.")
    try:
        updated = await asyncio.to_thread(
            db_departments.update_department,
            department_id,
            name=req.name.strip() if req.name is not None else None,
            mode=req.mode,
            reach=req.reach,
            position_hint=req.position_hint,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    # mode / reach change what the department compiles to.
    if req.mode is not None or req.reach is not None:
        await asyncio.to_thread(edge_compiler.recompile)
    members = (await asyncio.to_thread(_members_by_department)).get(
        department_id, []
    )
    apps = await asyncio.to_thread(share_store.department_apps, [department_id])
    return _serialize(u, cast("dict", updated), members, apps.get(department_id, []))


@router.delete("/v1/departments/{department_id}")
async def delete_department(
    department_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Delete a department (admin or its creator); members drop to unassigned."""
    u = require_auth(user)
    dept = await asyncio.to_thread(db_departments.get_department, department_id)
    if not dept:
        raise HTTPException(404, "Department not found")
    _require_dept_edit(u, dept)
    members = await asyncio.to_thread(
        db_departments.delete_department, department_id
    )
    await asyncio.to_thread(edge_compiler.recompile)
    logger.info(
        "department deleted: %s (%s) by %s — %d member(s) unassigned",
        department_id, dept["name"], u.sub, len(members),
    )
    return {"status": "deleted", "unassigned_agents": members}


@router.put("/v1/departments/{department_id}/levels")
async def set_department_levels(
    department_id: str,
    req: SetLevelsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Replace a department's levels (admin or its creator).

    Agents on a removed level drop out of the department; their slugs are
    returned as ``unassigned_agents`` so the UI can surface it."""
    u = require_auth(user)
    dept = await asyncio.to_thread(db_departments.get_department, department_id)
    if not dept:
        raise HTTPException(404, "Department not found")
    _require_dept_edit(u, dept)
    try:
        levels, unassigned = await asyncio.to_thread(
            db_departments.set_department_levels,
            department_id,
            [item.model_dump() for item in req.levels],
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    await asyncio.to_thread(edge_compiler.recompile)
    return {"levels": levels, "unassigned_agents": unassigned}
