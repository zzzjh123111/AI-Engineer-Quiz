"""Search and discovery.

Three complementary modes over one catalog:

  * keyword  - FTS5 full-text across title, description, tags, metadata
  * filter   - faceted structured filters (media type, tag, status, dates)
  * semantic - embedding cosine ranking ("natural language" / more-like-this)

Facet counts are returned alongside results so the UI can render a live,
drill-down sidebar.
"""
from __future__ import annotations

from typing import Optional

from . import ai
from .db import get_conn

SORTS = {
    "newest": "a.created_at DESC, a.id DESC",
    "oldest": "a.created_at ASC, a.id ASC",
    "name": "a.title ASC, a.id ASC",
    "largest": "a.size DESC, a.id DESC",
}


def _fts_query(q: str) -> str:
    """Turn user text into a safe FTS5 prefix query."""
    terms = [t for t in "".join(c if c.isalnum() or c.isspace() else " " for c in q).split() if t]
    return " ".join(f'"{t}"*' for t in terms)


def _matching_assets(q, media_type, collection_id, include_tag, exclude_tag, tag):
    where = ["a.status = 'active'"]
    params = []
    if q.strip():
        expression = _fts_query(q)
        if expression:
            where.append("a.id IN (SELECT rowid FROM asset_fts WHERE asset_fts MATCH ?)")
            params.append(expression)
        else:
            # Nonblank punctuation contains no searchable terms.
            where.append("0")
    if media_type:
        where.append("a.media_type = ?")
        params.append(media_type)
    if collection_id is not None:
        where.append("a.id IN (SELECT asset_id FROM collection_assets WHERE collection_id = ?)")
        params.append(collection_id)
    required = {name.strip().lower() for name in (*include_tag, tag or "") if name.strip()}
    excluded = {name.strip().lower() for name in exclude_tag if name.strip()}
    for names, include in ((required, True), (excluded, False)):
        if not names:
            continue
        placeholders = ", ".join("?" for _ in names)
        matching_tags = ("SELECT at.asset_id FROM asset_tags at JOIN tags t ON t.id = at.tag_id "
                         f"WHERE t.name IN ({placeholders})")
        params.extend(sorted(names))
        if include:
            where.append(f"a.id IN ({matching_tags} GROUP BY at.asset_id HAVING COUNT(*) = ?)")
            params.append(len(names))
        else:
            where.append(f"a.id NOT IN ({matching_tags})")
    return "FROM assets a WHERE " + " AND ".join(where), params


def search(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    collection_id: Optional[int] = None,
    include_tag=(),
    exclude_tag=(),
    tag: Optional[str] = None,
    sort: str = "newest",
    mode: str = "keyword",
    limit: int = 60,
    offset: int = 0,
) -> dict:
    conn = get_conn()
    semantic = mode == "semantic" and q.strip()
    matching, params = _matching_assets("" if semantic else q, media_type, collection_id,
                                        include_tag, exclude_tag, tag)
    if semantic:
        return _semantic_search(q, matching, params, limit, offset)
    order = SORTS.get(sort, SORTS["newest"])
    total = conn.execute(f"SELECT COUNT(*) {matching}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT a.* {matching} ORDER BY {order} LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()

    return {
        "total": total,
        "items": [_card(dict(r)) for r in rows],
        "facets": _facets("active"),
        "mode": mode,
    }


def export_rows(*, q="", media_type=None, collection_id=None, include_tag=(), exclude_tag=(),
                tag=None, sort="newest"):
    matching, params = _matching_assets(q, media_type, collection_id, include_tag, exclude_tag, tag)
    order = SORTS.get(sort, SORTS["newest"])
    return get_conn().execute(
        f"""SELECT a.uuid, a.title, a.description, a.filename, a.media_type,
                   (SELECT json_group_array(name) FROM (
                        SELECT t.name FROM tags t JOIN asset_tags at ON at.tag_id = t.id
                        WHERE at.asset_id = a.id ORDER BY t.name
                   )) AS tags, a.created_at
            {matching} ORDER BY {order}""", params)


def _semantic_search(q, matching, params, limit, offset) -> dict:
    conn = get_conn()
    qvec = ai.embed(q)
    rows = conn.execute(f"SELECT a.* {matching} AND a.embedding IS NOT NULL", params).fetchall()
    scored = []
    for r in rows:
        score = ai.cosine(qvec, ai.unpack_embedding(r["embedding"]))
        scored.append((score, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    page = scored[offset:offset + limit]
    items = []
    for score, r in page:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        items.append(card)
    return {"total": len(scored), "items": items, "facets": _facets("active"), "mode": "semantic"}


def more_like(asset_id: int, limit: int = 12) -> list[dict]:
    conn = get_conn()
    base = conn.execute("SELECT embedding FROM assets WHERE id = ?", (asset_id,)).fetchone()
    if not base or not base["embedding"]:
        return []
    bvec = ai.unpack_embedding(base["embedding"])
    rows = conn.execute(
        "SELECT * FROM assets WHERE id != ? AND status = 'active' AND embedding IS NOT NULL",
        (asset_id,),
    ).fetchall()
    scored = [(ai.cosine(bvec, ai.unpack_embedding(r["embedding"])), r) for r in rows]
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for score, r in scored[:limit]:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        out.append(card)
    return out


def _facets(status: str) -> dict:
    conn = get_conn()
    media = conn.execute(
        "SELECT media_type, COUNT(*) c FROM assets WHERE status = ? GROUP BY media_type ORDER BY c DESC",
        (status,),
    ).fetchall()
    tags = conn.execute(
        """SELECT t.name, COUNT(*) c FROM tags t
           JOIN asset_tags at ON at.tag_id = t.id
           JOIN assets a ON a.id = at.asset_id AND a.status = ?
           GROUP BY t.name ORDER BY c DESC LIMIT 25""",
        (status,),
    ).fetchall()
    return {
        "media_types": [{"value": r["media_type"], "count": r["c"]} for r in media],
        "tags": [{"value": r["name"], "count": r["c"]} for r in tags],
    }


def _card(a: dict) -> dict:
    """Compact asset representation for grid/list views."""
    return {
        "id": a["id"],
        "uuid": a["uuid"],
        "title": a["title"],
        "filename": a["filename"],
        "media_type": a["media_type"],
        "mime_type": a["mime_type"],
        "ext": a["ext"],
        "size": a["size"],
        "width": a["width"],
        "height": a["height"],
        "alt_text": a["alt_text"],
        "status": a["status"],
        "created_at": a["created_at"],
    }
