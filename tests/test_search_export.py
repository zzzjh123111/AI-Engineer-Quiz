"""HTTP acceptance tests. Each case builds a fresh, deterministic SQLite catalog."""
import csv
import io
import json
import threading

import pytest
from fastapi.testclient import TestClient


LIST = "/api/assets"
EXPORT = "/api/assets/export.csv"
COLUMNS = {"uuid", "title", "description", "filename", "media_type", "tags", "created_at"}
DESCRIPTION = '北港, "东区"\r\n第二行'
EXTRA_TAG = '带有, "引号"'
MATCHES = {"early", "tie-a", "tie-b", "tie-c", "late"}
FILTERS = {
    "q": "harbor",
    "collection_id": 1,
    "media_type": "document",
    "include_tag": ["APPROVED", "campaign", "approved"],
    "exclude_tag": ["INTERNAL", "embargo", "internal"],
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    from keepstack import db, ingest
    from keepstack.app import app
    from keepstack.config import Config, config

    monkeypatch.setenv("KEEPSTACK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("KEEPSTACK_AI_ENABLED", "false")
    monkeypatch.setenv("KEEPSTACK_OCR_ENABLED", "false")
    monkeypatch.setattr(config, "__dict__", vars(Config()))
    monkeypatch.setattr(db, "_local", threading.local())
    db.init_db()
    conn = db.get_conn()
    conn.execute("INSERT INTO collections (id, uuid, name, created_at) VALUES (1,'c1','Ports','2026-01-01')")

    def add(key, *, day=2, title="Harbor", tags=("approved", "campaign"), member=True,
            media="document", status="active", description=DESCRIPTION):
        date = f"2026-01-{day:02d}T12:00:00Z"
        asset_id = conn.execute(
            """INSERT INTO assets (uuid, sha256, filename, media_type, storage_key, title,
               description, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (key, key, f"{key}.txt", media, key, title, description, status, date, date),
        ).lastrowid
        for tag in tags:
            conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (tag,))
            conn.execute(
                "INSERT INTO asset_tags (asset_id, tag_id) SELECT ?, id FROM tags WHERE name = ?",
                (asset_id, tag),
            )
        if member:
            conn.execute("INSERT INTO collection_assets (asset_id, collection_id) VALUES (?,1)", (asset_id,))
        ingest.reindex_fts(asset_id)

    # Insertion order differs from timestamp order. Three ties cross a two-item page boundary.
    add("late", day=3, title="Harbor Harbor Harbor")
    add("tie-a", tags=("approved", "campaign", EXTRA_TAG))
    add("early", day=1, title='港口, "Harbor"')
    add("tie-b", title="Port", description="Harbor appears in the description")
    add("tie-c")
    add("wrong-collection", member=False)
    add("wrong-type", media="image")
    add("wrong-keyword", title="Mountain")
    add("missing-approved", tags=("campaign",))
    add("partial-tag", tags=("approved", "campaigner"))
    add("internal", tags=("approved", "campaign", "internal"))
    add("embargo", tags=("approved", "campaign", "embargo"))
    add("retired", status="archived")
    add("removed", status="deleted")

    try:
        with TestClient(app) as http:
            login = http.post("/api/auth/login", json={"username": config.admin_user, "password": config.admin_password})
            login.raise_for_status()
            http.headers["Authorization"] = "Bearer " + login.json()["token"]
            yield http
    finally:
        conn.close()


def page(client, **params):
    response = client.get(LIST, params=params)
    response.raise_for_status()
    return response.json()


def export(client, **params):
    response = client.get(EXPORT, params=params)
    response.raise_for_status()
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    reader = csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"), newline=""))
    assert COLUMNS.issubset(reader.fieldnames)
    return list(reader)


def ids(rows):
    return [row["uuid"] for row in rows]


@pytest.mark.parametrize("sort", ["oldest", "newest"])
def test_combined_filters_stable_pages_and_full_export(client, sort):
    filters = dict(FILTERS, sort=sort)
    rows = []
    for offset in (0, 2, 4, 6):
        params = dict(filters, limit=2, offset=offset)
        result = page(client, **params)
        assert result["total"] == 5
        assert len(result["items"]) == max(0, min(2, 5 - offset))
        assert ids(page(client, **params)["items"]) == ids(result["items"])
        rows.extend(result["items"])
    assert set(ids(rows)) == MATCHES
    dates = [row["created_at"] for row in rows]
    assert dates == sorted(dates, reverse=(sort == "newest"))
    exported = export(client, **filters, limit=2, offset=2)
    assert ids(exported) == ids(rows)
    early = next(row for row in exported if row["uuid"] == "early")
    assert early["title"] == '港口, "Harbor"'
    assert early["description"] == DESCRIPTION
    tie = next(row for row in exported if row["uuid"] == "tie-a")
    assert json.loads(tie["tags"]) == sorted(["approved", "campaign", EXTRA_TAG])
    assert tie["filename"] == "tie-a.txt" and tie["media_type"] == "document"


def test_optional_conditions_and_literal_names(client):
    blanks = dict(FILTERS, q=" \t\n ")
    assert set(ids(page(client, **blanks)["items"])) == MATCHES | {"wrong-keyword"}
    all_collections = FILTERS.copy()
    del all_collections["collection_id"]
    assert set(ids(page(client, **all_collections)["items"])) == MATCHES | {"wrong-collection"}
    special = dict(FILTERS, q='"harb"*', include_tag=[EXTRA_TAG])
    assert ids(page(client, **special)["items"]) == ["tie-a"]
    assert ids(export(client, **special)) == ["tie-a"]


@pytest.mark.parametrize("override", [
    {"exclude_tag": ["APproved"]}, {"q": "zzzznomatch"}, {"include_tag": ["camp"]}, {"q": '! * " --'},
])
def test_empty_results_and_header_only_csv(client, override):
    filters = dict(FILTERS, **override)
    result = page(client, **filters)
    assert result["total"] == 0 and result["items"] == []
    assert export(client, **filters) == []


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": -1}, {"limit": 201}, {"offset": -1}, {"offset": "nan"}])
def test_invalid_pagination(client, params):
    assert client.get(LIST, params=params).status_code == 422


def test_edit_refreshes_keyword_index_tag_filters_and_export(client):
    asset = LIST + "/wrong-keyword"

    def check(filters, expected):
        assert set(ids(page(client, **filters)["items"])) == expected
        rows = export(client, **filters)
        assert set(ids(rows)) == expected
        return rows

    edit = client.patch(asset, json={"title": "Harbor seaport", "description": "Breakwater"})
    edit.raise_for_status()
    check({"q": "mountain"}, set())
    check(dict(FILTERS, q="breakwater"), {"wrong-keyword"})
    rows = check(FILTERS, MATCHES | {"wrong-keyword"})
    row = next(row for row in rows if row["uuid"] == "wrong-keyword")
    assert (row["title"], row["description"]) == ("Harbor seaport", "Breakwater")

    client.post(asset + "/tags", json={"name": "Embargo"}).raise_for_status()
    check(FILTERS, MATCHES)
    check({"q": "embargo", "include_tag": ["embargo"]}, {"embargo", "wrong-keyword"})
    client.delete(asset + "/tags/embargo").raise_for_status()
    check({"q": "embargo"}, {"embargo"})
    check(FILTERS, MATCHES | {"wrong-keyword"})
    client.delete(asset + "/tags/campaign").raise_for_status()
    check(FILTERS, MATCHES)
    client.patch(asset, json={"description": "Jetty"}).raise_for_status()
    check({"q": "breakwater"}, set())
    check({"q": "jetty"}, {"wrong-keyword"})


def test_export_requires_login(client):
    del client.headers["Authorization"]
    assert client.get(EXPORT).status_code == 401


def test_remove_literal_tags_without_changing_asset(client):
    uuid = "early"
    tags_url = f"{LIST}/{uuid}/tags"
    names = [".", "..", "folders/../港口"]
    for name in names:
        client.post(tags_url, json={"name": name}).raise_for_status()
    expected = {"approved", "campaign", *names}
    for name in names:
        assert ids(page(client, include_tag=name)["items"]) == [uuid]
        client.delete(tags_url, params={"name": name}).raise_for_status()
        expected.remove(name)
        detail = client.get(f"{LIST}/{uuid}").json()
        assert detail["asset"]["status"] == "active"
        assert {tag["name"] for tag in detail["tags"]} == expected
        assert export(client, include_tag=name) == []


def test_export_exceeds_maximum_list_page(client):
    from keepstack.db import get_conn

    # Batch records only need catalog metadata for a media-type query.
    conn = get_conn()
    conn.executemany(
        """INSERT INTO assets (uuid, sha256, filename, storage_key, media_type, created_at, updated_at)
           VALUES (?, 'batch', 'batch.mp3', 'batch', 'audio', '2026-01-01', '2026-01-01')""",
        [(f"batch-{i:03}",) for i in range(205)],
    )
    conn.commit()
    first = page(client, media_type="audio", limit=200)
    last = page(client, media_type="audio", limit=200, offset=200)
    assert first["total"] == last["total"] == 205
    assert len(first["items"]) == 200 and len(last["items"]) == 5
    exported = ids(export(client, media_type="audio", offset=200))
    assert exported == ids(first["items"]) + ids(last["items"])
    assert set(exported) == {f"batch-{i:03}" for i in range(205)}
