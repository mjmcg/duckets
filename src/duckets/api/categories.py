"""List and edit the household's categories and tags."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from duckets.api.deps import get_session
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.importers.pipeline import EDIT_BUSY, EditBusy, lock_now
from duckets.services import categories as service
from duckets.text import mask_numbers

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]


class _CategoryEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = ""
    parent_id: int | None = None


class _TagEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str


def _category(row: service.CategoryNode) -> dict:
    return {
        "id": row.id,
        "name": mask_numbers(row.name),
        "children": [_category(child) for child in row.children],
    }


def _tag(row: service.TagRow) -> dict:
    return {"id": row.id, "name": mask_numbers(row.name)}


@router.get("/categories")
def categories(session: DbSession) -> Response:
    return respond([_category(row) for row in service.list_categories(session)])


@router.patch("/categories/{id}")
def patch_category(id: int, data: _CategoryEdit, request: Request) -> Response:
    fields = data.model_fields_set
    try:
        row = lock_now(
            request.app.state.session_factory,
            lambda session: service.rename_category(
                session,
                id,
                data.name if "name" in fields else service.Unchanged.VALUE,
                parent_id=data.parent_id if "parent_id" in fields else service.Unchanged.VALUE,
            ),
        )
    except EditBusy:
        return error_response(409, "import_running", EDIT_BUSY)
    except service.NotFound:
        return error_response(404, "not_found", "Category not found.")
    except service.NameTaken:
        return error_response(409, "name_taken", "This name is already in use.")
    except service.InvalidName as exc:
        return error_response(422, "invalid", str(exc))
    except service.InvalidParent:
        return error_response(422, "invalid_parent", "Choose a valid parent.")
    return respond(_category(row))


@router.delete("/categories/{id}", status_code=204)
def delete_category(id: int, request: Request, move_to: int | None = None) -> Response:
    try:
        lock_now(
            request.app.state.session_factory,
            lambda session: service.delete_category(session, id, move_to),
        )
    except EditBusy:
        return error_response(409, "import_running", EDIT_BUSY)
    except service.NotFound:
        return error_response(404, "not_found", "Category not found.")
    except service.HasChildren:
        return error_response(409, "has_children", "Move or delete its children first.")
    except service.InvalidMoveTarget:
        return error_response(422, "invalid_move_target", "Choose a valid move target.")
    return Response(status_code=204)


@router.get("/tags")
def tags(session: DbSession) -> Response:
    return respond([_tag(row) for row in service.list_tags(session)])


@router.patch("/tags/{id}")
def patch_tag(id: int, data: _TagEdit, request: Request) -> Response:
    try:
        row = lock_now(
            request.app.state.session_factory,
            lambda session: service.rename_tag(session, id, data.name),
        )
    except EditBusy:
        return error_response(409, "import_running", EDIT_BUSY)
    except service.NotFound:
        return error_response(404, "not_found", "Tag not found.")
    except service.NameTaken:
        return error_response(409, "name_taken", "This name is already in use.")
    except service.InvalidName as exc:
        return error_response(422, "invalid", str(exc))
    return respond(_tag(row))


@router.delete("/tags/{id}", status_code=204)
def delete_tag(id: int, request: Request) -> Response:
    try:
        lock_now(request.app.state.session_factory, lambda session: service.delete_tag(session, id))
    except EditBusy:
        return error_response(409, "import_running", EDIT_BUSY)
    except service.NotFound:
        return error_response(404, "not_found", "Tag not found.")
    return Response(status_code=204)
