import pytest
from sqlalchemy import select

from duckets.models.portfolio import Category, Tag
from tests.quicken.synth import split_purchase
from tests.quicken.test_importer import _import


@pytest.fixture
def taxonomy(api_db, tmp_path):
    assert _import(api_db, tmp_path, split_purchase()).status == "ok"
    root = api_db.scalars(select(Category).filter_by(name="Food")).one()
    child = api_db.scalars(select(Category).filter_by(name="Groceries")).one()
    child.name = "Grocery 12345678"
    tag = Tag(name="Expense 98765432")
    api_db.add(tag)
    api_db.flush()
    ids = root.id, child.id, tag.id
    api_db.commit()
    return ids


def test_category_routes(api_client, taxonomy):
    root, child, _ = taxonomy
    result = api_client.get("/api/categories")
    assert result.status_code == 200 and "Grocery …5678" in result.text
    assert "12345678" not in result.text
    result = api_client.patch(f"/api/categories/{child}", json={"parent_id": None})
    assert result.status_code == 200 and "Grocery …5678" in result.text
    result = api_client.patch(f"/api/categories/{child}", json={"name": "Pantry"})
    assert result.status_code == 200 and "Pantry" in result.text
    assert api_client.delete(f"/api/categories/{child}?move_to={root}").status_code == 204
    assert "Pantry" not in api_client.get("/api/categories").text


def test_tag_routes(api_client, taxonomy):
    _, _, tag = taxonomy
    result = api_client.get("/api/tags")
    assert result.status_code == 200 and "Expense …5432" in result.text
    assert "98765432" not in result.text
    result = api_client.patch(f"/api/tags/{tag}", json={"name": "Office 11223344"})
    assert result.status_code == 200 and "Office …3344" in result.text
    assert "11223344" not in result.text
    assert api_client.delete(f"/api/tags/{tag}").status_code == 204
    assert "Office" not in api_client.get("/api/tags").text


@pytest.mark.parametrize(
    ("method", "path", "body", "status", "code"),
    [
        (
            "PATCH",
            "/api/categories/{child}",
            {"name": "FOOD", "parent_id": None},
            409,
            "name_taken",
        ),
        ("PATCH", "/api/categories/{child}", {"parent_id": 990}, 422, "invalid_parent"),
        ("DELETE", "/api/categories/{root}", None, 409, "has_children"),
        ("DELETE", "/api/categories/{child}?move_to={child}", None, 422, "invalid_move_target"),
        ("DELETE", "/api/categories/{child}?move_to=990", None, 422, "invalid_move_target"),
        ("DELETE", "/api/categories/990", None, 404, "not_found"),
        ("PATCH", "/api/categories/990", {}, 404, "not_found"),
        ("DELETE", "/api/tags/990", None, 404, "not_found"),
        ("PATCH", "/api/tags/990", {"name": "Absent"}, 404, "not_found"),
    ],
)
def test_category_and_tag_errors(api_client, taxonomy, method, path, body, status, code):
    root, child, tag = taxonomy
    if status == 404:
        existing, valid_status = (
            (tag if "/tags/" in path else child),
            204 if method == "DELETE" else 200,
        )
        assert (
            api_client.request(method, path.replace("990", str(existing)), json=body).status_code
            == valid_status
        )
    response = api_client.request(method, path.format(root=root, child=child, tag=tag), json=body)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert all(name not in response.text for name in ("Food", "Grocery", "Expense", "Absent"))


def test_tag_name_taken(api_client, api_db, taxonomy):
    api_db.add(Tag(name="Other 11223344"))
    api_db.commit()
    response = api_client.patch(f"/api/tags/{taxonomy[2]}", json={"name": "OTHER 11223344"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "name_taken"
    assert "11223344" not in response.text


@pytest.mark.parametrize(("resource", "index"), [("categories", 1), ("tags", 2)])
@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
def test_taxonomy_writes_are_busy_during_import(api_client, taxonomy, resource, index, method):
    from duckets.importers.pipeline import EDIT_BUSY, READ_LOCK

    url = f"/api/{resource}/{taxonomy[index]}"
    with READ_LOCK:
        body = {"name": "Pantry"} if method == "PATCH" else None
        response = api_client.request(method, url, json=body)
    assert response.status_code == 409
    assert response.json() == {"error": {"code": "import_running", "message": EDIT_BUSY}}


@pytest.mark.parametrize(("resource", "index", "limit"), [("categories", 1, 200), ("tags", 2, 100)])
@pytest.mark.parametrize("name", ["", "  \t ", "Household" * 25])
def test_invalid_taxonomy_name_has_fixed_error(api_client, taxonomy, resource, index, limit, name):
    response = api_client.patch(f"/api/{resource}/{taxonomy[index]}", json={"name": name})
    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "invalid", "message": f"Name must be 1 to {limit} characters."}
    }


@pytest.mark.parametrize(("resource", "index", "limit"), [("categories", 1, 200), ("tags", 2, 100)])
def test_name_limit_applies_after_trimming(api_client, taxonomy, resource, index, limit):
    name = "a" * limit
    response = api_client.patch(f"/api/{resource}/{taxonomy[index]}", json={"name": f" {name} "})
    assert response.status_code == 200
    assert response.json()["name"] == name
