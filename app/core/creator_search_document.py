"""Shared Vietnamese document for newly crawled creators and stored-data vector rebuilds."""
from app.core.discovery_contract import vietnamese_label, vietnamese_niche


def build_creator_search_document(name, category, niche, summary, captions):
    parts = [f"KOL/KOC: {name or ''}",
             f"Ngành: {vietnamese_label(category)}. Ngách: {vietnamese_niche(niche)}",
             f"Tóm tắt nội dung: {summary or ''}"]
    evidence = [caption.strip() for caption in captions if caption and caption.strip()]
    if evidence:
        parts.append(f"Nội dung bài đăng gần đây: {' | '.join(evidence[:3])}")
    return "\n".join(parts)
