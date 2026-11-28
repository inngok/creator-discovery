"""Preview/apply Vietnamese niche spelling and rebuild BKAI vectors without crawling.

Uses an explicitly selected database. Backups contain the original labels/vector.
Refines broad beauty labels only with two independent stored captions as evidence.
Does not change observations, freshness, or metrics.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import re
import unicodedata
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import dotenv_values
from psycopg2.extras import RealDictCursor
from psycopg2.extras import execute_values
from app.core.discovery_contract import CONTRACT, canonical_label, vietnamese_niche, parent_category
from app.core.creator_search_document import build_creator_search_document
from app.core.postgres_connection import connect_postgres

MODEL = "bkai-foundation-models/vietnamese-bi-encoder"
REPORTS = Path(__file__).resolve().parents[1] / "data/db_normalization"
CONTRACT_HASH = hashlib.sha256(json.dumps(CONTRACT, sort_keys=True).encode()).hexdigest()
SELECT = """SELECT c.id::text AS creator_id, c.display_name, c.user_name,
 c.embedding::text AS embedding, m.id::text AS metric_id, m.category, m.niche,
 m.content_summary, m.collected_at, m.freshness_status, m.quality_reviewed_at
 FROM creator c JOIN public_creator_metric m ON m.id=(
 SELECT latest.id FROM public_creator_metric latest WHERE latest.creator_id=c.id
 ORDER BY latest.collected_at DESC,latest.id DESC LIMIT 1)"""
HISTORICAL_SELECT = """SELECT m.id::text AS metric_id,m.category,m.niche,m.collected_at,m.quality_reviewed_at
 FROM public_creator_metric m WHERE m.id<>(SELECT latest.id FROM public_creator_metric latest
 WHERE latest.creator_id=m.creator_id ORDER BY latest.collected_at DESC,latest.id DESC LIMIT 1)"""


def serializable(value):
    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


def fingerprint(row):
    return hashlib.sha256(json.dumps(serializable(row), sort_keys=True).encode()).hexdigest()


def save(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    temporary.replace(path)


def read_row(cursor, creator_id):
    cursor.execute(SELECT + " WHERE c.id=%s", (creator_id,))
    row = cursor.fetchone()
    if row is None:
        return None
    row = dict(row)
    cursor.execute("""SELECT id::text, caption, posted_at FROM post WHERE creator_id=%s
        ORDER BY posted_at DESC NULLS LAST,id DESC LIMIT %s""", (creator_id, CONTRACT["maxRecentPosts"]))
    row["posts"] = [dict(post) for post in cursor.fetchall()]
    return serializable(row)


def read_rows(cursor, creator_ids=None, limit=10000):
    cursor.execute(SELECT + (" WHERE c.id::text=ANY(%s)" if creator_ids is not None else "")
                   + " ORDER BY c.id LIMIT %s", (creator_ids, limit) if creator_ids is not None else (limit,))
    rows = [dict(row) for row in cursor.fetchall()]
    indexed = {row["creator_id"]: row for row in rows}
    for row in rows:
        row["posts"] = []
    cursor.execute("""SELECT c.id::text AS creator_id,p.* FROM creator c CROSS JOIN LATERAL (
        SELECT id::text,caption,posted_at FROM post WHERE creator_id=c.id
        ORDER BY posted_at DESC NULLS LAST,id DESC LIMIT %s) p WHERE c.id::text=ANY(%s)
        ORDER BY c.id,p.posted_at DESC NULLS LAST,p.id DESC""", (CONTRACT["maxRecentPosts"], list(indexed)))
    for post in cursor.fetchall():
        post = dict(post)
        indexed[post.pop("creator_id")]["posts"].append(post)
    return [serializable(row) for row in rows]


def evidenced_beauty_niches(posts):
    """Refine only from the same explicit product topic in two independent public captions."""
    topics = {
        "SKINCARE": ["kem chống nắng", "chăm sóc da", "dưỡng da", "sữa rửa mặt", "trị mụn"],
        "MAKEUP": ["trang điểm", "makeup", "son môi", "phấn nền", "mascara"],
        "HAIRCARE": ["dầu gội", "dầu xả", "chăm sóc tóc", "nhuộm tóc"],
    }
    def fold(text):
        return "".join(c for c in unicodedata.normalize("NFD", text.lower()) if not unicodedata.combining(c)).replace("đ", "d")
    evidence = {}
    for topic, terms in topics.items():
        quotes = []
        for post in posts:
            caption = re.sub(r"#[^\s#]+", " ", post.get("caption") or "").strip()
            if len(caption) >= 12 and any(re.search(r"(?<!\w)" + re.escape(fold(term)) + r"(?!\w)", fold(caption)) for term in terms):
                if caption not in [quote["quote"] for quote in quotes]:
                    quotes.append({"postId": post["id"], "quote": caption})
        if len(quotes) >= 2:
            evidence[topic] = quotes
    return evidence


def propose(row):
    # Alias translation only: a broad beauty label must not become skincare without evidence.
    category = parent_category(row["category"]) or canonical_label(row["category"])
    niche = vietnamese_niche(row["niche"])
    evidence = {}
    # Preserve manager decisions and specific niches; refine broad beauty only with stored evidence.
    parts = [canonical_label(part) for part in niche.split(",")]
    if (category == "BEAUTY" and any(part in {"BEAUTY", "UNKNOWN"} for part in parts)
            and not row.get("quality_reviewed_at")):
        evidence = evidenced_beauty_niches(row["posts"])
        if evidence:
            parts = [part for part in parts if part not in {"BEAUTY", "UNKNOWN"}]
            niche = vietnamese_niche(", ".join([*parts, *evidence]))
    text = build_creator_search_document(row["display_name"] or row["user_name"], category, niche,
                                         row["content_summary"], [p["caption"] for p in row["posts"]])
    codes = {label["code"] for label in CONTRACT["categories"]}
    parts = [canonical_label(part) for part in niche.split(",")]
    return {"creatorId": row["creator_id"], "metricId": row["metric_id"], "before": row,
            "fingerprint": fingerprint(row), "category": category, "niche": niche,
            "embeddingText": text,
            "labelsChanged": category != row["category"] or niche != row["niche"],
            "refinementEvidence": evidence,
            "needsContentReview": ("Sức khỏe và Làm đẹp" in niche or not parts
                                   or all(part in codes or part == "UNKNOWN" for part in parts)),
            "recrawlRecommended": row["freshness_status"] != "FRESH" or not row["posts"]}


def validate_vector(vector):
    if (not isinstance(vector, list) or len(vector) != CONTRACT["embeddingDimensions"]
            or not all(type(v) in (int, float) and math.isfinite(v) for v in vector)
            or not any(vector)):
        raise ValueError("Embedding must contain 768 finite values and have nonzero norm")
    return vector


def preview(config, *, limit=100, rebuild_all=False, fresh_vectors_only=False):
    connection = connect_postgres(configuration=config)
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            items = [propose(row) for row in read_rows(cursor, limit=limit)]
            cursor.execute(HISTORICAL_SELECT + " ORDER BY m.id")
            historical = []
            for row in cursor.fetchall():
                before = serializable(dict(row))
                category = parent_category(row["category"]) or canonical_label(row["category"])
                niche = vietnamese_niche(row["niche"])
                if category != row["category"] or niche != row["niche"]:
                    historical.append({"before": before, "fingerprint": fingerprint(before),
                                       "category": category, "niche": niche})
        now = datetime.now(timezone.utc)
        return {"runId": "vi-niches-" + uuid.uuid4().hex, "status": "PREVIEW", "dryRun": True,
                "target": {k: connection.get_dsn_parameters().get(k) for k in ("host", "port", "dbname")},
                "createdAt": now.isoformat(), "expiresAt": (now + timedelta(hours=1)).isoformat(),
                "contractHash": CONTRACT_HASH, "embeddingModel": MODEL, "rebuildAll": rebuild_all,
                "freshVectorsOnly": fresh_vectors_only,
                "audited": len(items), "labelsChanged": sum(item["labelsChanged"] for item in items),
                "refinedFromCaptions": sum(bool(item["refinementEvidence"]) for item in items),
                "needsContentReview": sum(item["needsContentReview"] for item in items),
                "recrawlRecommended": sum(item["recrawlRecommended"] for item in items),
                "historicalChanged": len(historical), "historical": historical, "items": items}
    finally:
        connection.rollback()
        connection.close()


def apply(config, path, report, embed, embed_batch=None):
    if report.get("status") != "PREVIEW" or report.get("contractHash") != CONTRACT_HASH:
        raise ValueError("Use a fresh preview from this contract")
    if datetime.now(timezone.utc) >= datetime.fromisoformat(report["expiresAt"]):
        raise ValueError("Preview expired; create a new preview")
    connection = connect_postgres(readonly=False, configuration=config)
    try:
        target = {k: connection.get_dsn_parameters().get(k) for k in ("host", "port", "dbname")}
        if target != report["target"]:
            raise ValueError("Database target differs from preview")
        selected = [item for item in report["items"] if item["labelsChanged"] or report["rebuildAll"]]
        historical = report.get("historical", [])
        for item in selected:
            expected = propose(item["before"])
            if (fingerprint(item["before"]) != item["fingerprint"]
                    or any(item[field] != expected[field] for field in
                           ("creatorId", "metricId", "category", "niche", "embeddingText"))):
                raise ValueError("Plan content differs from the deterministic preview; create a new preview")
        for item in historical:
            before = item["before"]
            if (fingerprint(before) != item["fingerprint"]
                    or item["category"] != (parent_category(before["category"]) or canonical_label(before["category"]))
                    or item["niche"] != vietnamese_niche(before["niche"])):
                raise ValueError("Historical plan content differs from preview")
        # Stale creators are ineligible for discovery. In demo mode clear their obsolete vectors;
        # a genuine recrawl will regenerate them when the observation becomes fresh again.
        vector_items = []
        for item in selected:
            if report.get("freshVectorsOnly") and item["before"]["freshness_status"] != "FRESH":
                item["newEmbedding"] = None
            else:
                vector_items.append(item)
        # Complete expensive inference before taking row locks or modifying any data.
        for start in range(0, len(vector_items), 16):
            batch = vector_items[start:start + 16]
            vectors = embed_batch([item["embeddingText"] for item in batch]) if embed_batch else [embed(item["embeddingText"]) for item in batch]
            if len(vectors) != len(batch):
                raise ValueError("Embedding batch length differs from requested documents")
            for item, vector in zip(batch, vectors):
                item["newEmbedding"] = validate_vector(vector)
            print(f"Prepared vectors: {start + len(batch)}/{len(vector_items)}", flush=True)
        backup = {**report, "status": "PREPARED", "dryRun": False}
        save(path.with_name(path.stem + "-backup.json"), backup)
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SET LOCAL lock_timeout='10s'")
            ids = sorted(item["creatorId"] for item in selected)
            if ids:
                cursor.execute("SELECT id FROM creator WHERE id::text=ANY(%s) ORDER BY id FOR UPDATE", (ids,))
            metric_ids = [item["metricId"] for item in selected] + [item["before"]["metric_id"] for item in historical]
            if metric_ids:
                cursor.execute("SELECT id FROM public_creator_metric WHERE id::text=ANY(%s) ORDER BY id FOR UPDATE",
                               (metric_ids,))
            if ids:
                cursor.execute("SELECT id FROM post WHERE creator_id::text=ANY(%s) ORDER BY id FOR UPDATE", (ids,))
            current_rows = {row["creator_id"]: row for row in read_rows(cursor, ids)} if ids else {}
            for item in selected:
                current = current_rows.get(item["creatorId"])
                if current is None or fingerprint(current) != item["fingerprint"]:
                    raise ValueError(f"Source changed since preview: {item['creatorId']}; nothing applied")
            if historical:
                cursor.execute(HISTORICAL_SELECT + " AND m.id::text=ANY(%s)",
                               ([item["before"]["metric_id"] for item in historical],))
                current_history = {row["metric_id"]: row for row in cursor.fetchall()}
                for item in historical:
                    if fingerprint(current_history.get(item["before"]["metric_id"])) != item["fingerprint"]:
                        raise ValueError("Historical snapshot changed since preview; nothing applied")
                execute_values(cursor, """UPDATE public_creator_metric m SET category=v.category,niche=v.niche
                    FROM (VALUES %s) v(id,category,niche) WHERE m.id=v.id::uuid""",
                    [(item["before"]["metric_id"], item["category"], item["niche"]) for item in historical])
            if selected:
                execute_values(cursor, """UPDATE public_creator_metric m SET category=v.category,niche=v.niche
                    FROM (VALUES %s) v(id,category,niche) WHERE m.id=v.id::uuid""",
                    [(item["metricId"], item["category"], item["niche"]) for item in selected])
                execute_values(cursor, """UPDATE creator c SET embedding=v.embedding::vector
                    FROM (VALUES %s) v(id,embedding) WHERE c.id=v.id::uuid""",
                    [(item["creatorId"], json.dumps(item["newEmbedding"]) if item["newEmbedding"] is not None else None)
                     for item in selected], page_size=50)
        connection.commit()
        report.update(status="APPLIED", dryRun=False, applied=len(selected), historicalApplied=len(historical),
                      vectorsRebuilt=len(vector_items), staleVectorsCleared=len(selected)-len(vector_items))
        save(path, report)
        return report
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--host")
    commands = parser.add_subparsers(dest="command", required=True)
    pre = commands.add_parser("preview")
    pre.add_argument("--limit", type=int, default=100)
    pre.add_argument("--rebuild-all", action="store_true")
    pre.add_argument("--fresh-vectors-only", action="store_true")
    app = commands.add_parser("apply")
    app.add_argument("--plan", required=True, type=Path)
    app.add_argument("--embedding-url", help="Existing crawler /api/v1/ai/embed endpoint; otherwise use local BKAI")
    args = parser.parse_args()
    if not args.env_file.is_file():
        parser.error("Environment file does not exist")
    config = dict(dotenv_values(args.env_file))
    if args.host:
        if config.get("NORMALIZATION_DATABASE_URL") or config.get("DATABASE_URL"):
            parser.error("Do not combine --host with a database URL")
        config["DB_HOST"] = args.host
    if args.command == "preview":
        if not 1 <= args.limit <= 10000:
            parser.error("Limit must be between 1 and 10000")
        report = preview(config, limit=args.limit, rebuild_all=args.rebuild_all, fresh_vectors_only=args.fresh_vectors_only)
        path = REPORTS / (report["runId"] + ".json")
        save(path, report)
    else:
        path = args.plan
        report = json.loads(path.read_text(encoding="utf-8"))
        if args.embedding_url:
            import httpx
            def embed(text):
                response = httpx.post(args.embedding_url, json={"text": text}, timeout=180)
                response.raise_for_status()
                data = response.json()
                if data.get("model") != MODEL:
                    raise ValueError("Embedding endpoint must use the same BKAI model as discovery queries")
                return data["vector"]
        else:
            from app.ai.services.embedding_service import embedding_service
            embed = embedding_service.get_search_embedding
        report = apply(config, path, report, embed,
                       embed_batch=None if args.embedding_url else embedding_service.get_search_embedding)
    print(json.dumps({key: value for key, value in report.items() if key not in {"items", "historical"}}, indent=2))
    print(f"Full report and source backup: {path}")


if __name__ == "__main__":
    main()
