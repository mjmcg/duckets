"""Duckets' categories and tags, independent of the source names linked to them."""

import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from duckets.models.portfolio import (
    ActivityLine,
    ActivityTag,
    Category,
    SourceCategory,
    SourceTag,
    Tag,
)
from duckets.services.accounts import _sqlite_id


class NotFound(Exception):
    pass


class NameTaken(Exception):
    pass


class InvalidName(ValueError):
    pass


class InvalidParent(Exception):
    pass


class HasChildren(Exception):
    pass


class InvalidMoveTarget(Exception):
    pass


class Unchanged(Enum):
    VALUE = 0


@dataclass(frozen=True)
class CategoryNode:
    id: int
    name: str
    children: list["CategoryNode"]


@dataclass(frozen=True)
class TagRow:
    id: int
    name: str


def _tree(session: Session) -> dict[int | None, list[CategoryNode]]:
    children: dict[int | None, list[CategoryNode]] = defaultdict(list)
    rows = session.scalars(select(Category).order_by(Category.id))
    for row in sorted(rows, key=lambda row: row.name.casefold()):
        children[row.parent_id].append(CategoryNode(row.id, row.name, children[row.id]))
    return children


def list_categories(session: Session) -> list[CategoryNode]:
    return _tree(session).get(None, [])


def list_tags(session: Session) -> list[TagRow]:
    return [
        TagRow(row.id, row.name) for row in session.scalars(select(Tag).order_by(Tag.name, Tag.id))
    ]


def find_category(session: Session, name: str, parent_id: int | None) -> Category | None:
    return session.scalar(
        select(Category).where(
            Category.parent_id == parent_id, Category.name.collate("NOCASE") == name
        )
    )


def nocase_name_keys(session: Session, names: Iterable[str]) -> dict[str, int]:
    """Rank equivalent spellings together with the taxonomy indexes' SQLite collation."""
    spellings = func.json_each(json.dumps(sorted(set(names)))).table_valued("value")
    return dict(
        session.execute(
            select(
                spellings.c.value,
                func.dense_rank().over(order_by=spellings.c.value.collate("NOCASE")),
            )
        ).all()
    )


def would_cycle(session: Session, category_id: int, parent_id: int | None) -> bool:
    seen = {category_id}
    while parent_id is not None:
        if parent_id in seen:
            return True
        seen.add(parent_id)
        parent = session.get(Category, parent_id)
        if parent is None:
            return True
        parent_id = parent.parent_id
    return False


def _edit_name(name: str, limit: int) -> str:
    stripped = name.strip()
    if not 1 <= len(stripped) <= limit:
        raise InvalidName(f"Name must be 1 to {limit} characters.")
    return stripped


def rename_category(
    session: Session,
    category_id: int,
    name: str | Unchanged = Unchanged.VALUE,
    parent_id: int | None | Unchanged = Unchanged.VALUE,
) -> CategoryNode:
    row = session.get(Category, category_id) if _sqlite_id(category_id) else None
    if row is None:
        raise NotFound()
    if name is Unchanged.VALUE and parent_id is Unchanged.VALUE:
        return CategoryNode(row.id, row.name, _tree(session).get(row.id, []))
    if parent_id is Unchanged.VALUE:
        parent_id = row.parent_id
    elif parent_id is not None and (
        not _sqlite_id(parent_id) or would_cycle(session, category_id, parent_id)
    ):
        raise InvalidParent()
    if name is Unchanged.VALUE:
        name = row.name
    else:
        name = _edit_name(name, 200)
    taken = find_category(session, name, parent_id)
    if taken is not None and taken.id != category_id:
        raise NameTaken()
    row.name, row.parent_id, row.name_set_by_user = name, parent_id, True
    session.flush()
    return CategoryNode(row.id, row.name, _tree(session).get(row.id, []))


def delete_category(session: Session, category_id: int, move_to: int | None) -> None:
    row = session.get(Category, category_id) if _sqlite_id(category_id) else None
    if row is None:
        raise NotFound()
    if move_to is not None and (
        not _sqlite_id(move_to) or move_to == category_id or session.get(Category, move_to) is None
    ):
        raise InvalidMoveTarget()
    if session.scalar(select(Category.id).filter_by(parent_id=category_id).limit(1)) is not None:
        raise HasChildren()
    for line in session.scalars(select(ActivityLine).filter_by(category_id=category_id)):
        line.category_id = move_to
    for link in session.scalars(select(SourceCategory).filter_by(category_id=category_id)):
        link.category_id = move_to
        link.category_set_by_user = True
    session.flush()
    session.delete(row)
    session.flush()


def rename_tag(session: Session, tag_id: int, name: str) -> TagRow:
    row = session.get(Tag, tag_id) if _sqlite_id(tag_id) else None
    if row is None:
        raise NotFound()
    name = _edit_name(name, 100)
    taken = session.scalar(select(Tag.id).filter_by(name=name))
    if taken is not None and taken != tag_id:
        raise NameTaken()
    row.name = name
    session.flush()
    return TagRow(row.id, row.name)


def delete_tag(session: Session, tag_id: int) -> None:
    row = session.get(Tag, tag_id) if _sqlite_id(tag_id) else None
    if row is None:
        raise NotFound()
    for link in session.scalars(select(SourceTag).filter_by(tag_id=tag_id)):
        link.tag_id = None
    for link in session.scalars(select(ActivityTag).filter_by(tag_id=tag_id)):
        session.delete(link)
    session.flush()
    session.delete(row)
    session.flush()


def linked_category_ids(session: Session, source: str) -> dict[str, int | None]:
    return {
        ref: id_
        for ref, id_ in session.execute(
            select(SourceCategory.source_ref, SourceCategory.category_id).where(
                SourceCategory.source == source
            )
        )
    }


def linked_tag_ids(
    session: Session, source: str, names: Iterable[str], *, create: bool = False
) -> dict[str, int | None]:
    result: dict[str, int | None] = {}
    for name in dict.fromkeys(names):
        link = session.scalar(select(SourceTag).filter_by(source=source, name=name))
        if link is not None:
            result[name] = link.tag_id
        elif create:
            tag = session.scalar(select(Tag).filter_by(name=name))
            if tag is None:
                tag = Tag(name=name)
                session.add(tag)
                session.flush()
            session.add(SourceTag(source=source, name=name, tag_id=tag.id))
            result[name] = tag.id
    if create:
        session.flush()
    return result
