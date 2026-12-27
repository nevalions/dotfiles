"""Stdlib-only, strictly read-only search engine over local RW/ wiki pages."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Mapping

from .wiki_hub import WikiHubConfig, load_wiki_config, resolve_wiki_dir

SEARCH_CATEGORIES = ("topics", "entities", "synthesis", "sources")
VALID_SEARCH_CATEGORY_CHOICES = ("all", "topics", "sources", "entities", "synthesis")
RAW_EVIDENCE_CATEGORY = "raw-evidence"

_CATEGORY_PRIORITY = {
    "topics": 0,
    "entities": 1,
    "synthesis": 2,
    "sources": 3,
    "raw-evidence": 4,
}
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_FRONTMATTER_KV_RE = re.compile(r"^([A-Za-z0-9_-]+)[ \t]*:[ \t]*(.*)$")
_BLOCK_ITEM_RE = re.compile(r"^[ \t]+-[ \t]+(.+)$")
_WS_RE = re.compile(r"\s+")
_MAX_SNIPPET_LEN = 200


def _unquote_scalar(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        inner = text[1:-1]
        if text[0] == '"':
            return inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner.replace("''", "'")
    return text


def _parse_inline_list(value: str) -> list[str]:
    inner = value.strip()[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch == ",":
            token = _unquote_scalar("".join(buf))
            if token:
                items.append(token)
            buf = []
            continue
        buf.append(ch)
    token = _unquote_scalar("".join(buf))
    if token:
        items.append(token)
    return items


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, normalized
    close_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            close_idx = idx
            break
    if close_idx is None:
        return {}, normalized

    fm_lines = lines[1:close_idx]
    body = "\n".join(lines[close_idx + 1 :])
    meta: dict[str, Any] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        match = _FRONTMATTER_KV_RE.match(line)
        if not match:
            i += 1
            continue
        key = match.group(1).strip().lower()
        raw_val = match.group(2).strip()
        if key == "tags":
            if raw_val.startswith("[") and raw_val.endswith("]"):
                meta["tags"] = _parse_inline_list(raw_val)
            elif not raw_val:
                tag_items: list[str] = []
                j = i + 1
                while j < len(fm_lines):
                    next_line = fm_lines[j]
                    if not next_line.strip():
                        j += 1
                        continue
                    item_match = _BLOCK_ITEM_RE.match(next_line)
                    if not item_match:
                        break
                    item = _unquote_scalar(item_match.group(1))
                    if item:
                        tag_items.append(item)
                    j += 1
                meta["tags"] = tag_items
                i = j
                continue
            else:
                single = _unquote_scalar(raw_val)
                meta["tags"] = [single] if single else []
        elif key in ("title", "updated", "created", "status", "type"):
            meta[key] = _unquote_scalar(raw_val)
        i += 1
    return meta, body


def _extract_headings(body: str) -> tuple[list[str], str]:
    headings: list[str] = []
    first_h1 = ""
    fence_char: str | None = None
    fence_len = 0
    for line in body.split("\n"):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            trailing = fence_match.group(2)
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not trailing.strip():
                fence_char = None
                fence_len = 0
            continue
        if fence_char is not None:
            continue
        h_match = _HEADING_RE.match(line)
        if h_match:
            level = len(h_match.group(1))
            heading_text = h_match.group(2).strip()
            if heading_text:
                headings.append(heading_text)
                if level == 1 and not first_h1:
                    first_h1 = heading_text
    return headings, first_h1


def parse_wiki_page(path: Path, rw_dir: Path, category: str) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta, body = _split_frontmatter(raw)
    headings, first_h1 = _extract_headings(body)

    slug = path.stem
    title = str(meta.get("title") or "").strip() or first_h1 or (headings[0] if headings else "") or slug
    raw_tags = meta.get("tags")
    tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
    updated = str(meta.get("updated") or "").strip() or str(meta.get("created") or "").strip()
    status = str(meta.get("status") or "").strip()
    page_type = str(meta.get("type") or "").strip()

    try:
        rel = path.relative_to(rw_dir).as_posix()
    except ValueError:
        rel = f"{category}/{path.name}"

    return {
        "path": f"RW/{rel}",
        "slug": slug,
        "category": category,
        "title": title,
        "tags": tags,
        "updated": updated,
        "status": status,
        "type": page_type,
        "headings": headings,
        "body": body,
    }


def _truncate_snippet(text: str, anchor: str = "", max_len: int = _MAX_SNIPPET_LEN) -> str:
    compact = _WS_RE.sub(" ", text).strip()
    if len(compact) <= max_len:
        return compact
    if anchor:
        pos = compact.lower().find(anchor.lower())
        if pos >= 0:
            half = max((max_len - len(anchor) - 6) // 2, 0)
            start = max(pos - half, 0)
            end = min(start + max_len - (3 if start > 0 else 0), len(compact))
            if end < len(compact):
                end = max(start, end - 3)
            prefix = "..." if start > 0 else ""
            suffix = "..." if end < len(compact) else ""
            candidate = f"{prefix}{compact[start:end].strip()}{suffix}"
            return candidate[:max_len]
    return compact[: max_len - 3].rstrip() + "..."


def _build_snippet(page: Mapping[str, Any], phrase: str, terms: list[str]) -> str:
    body = str(page.get("body") or "")
    lines = body.split("\n")
    prose_lines: list[str] = []
    best_line = ""
    best_rank = (0, 0)
    best_anchor = ""

    fence_char: str | None = None
    fence_len = 0
    for line in lines:
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            trailing = fence_match.group(2)
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not trailing.strip():
                fence_char = None
                fence_len = 0
            continue
        if fence_char is not None:
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if not _HEADING_RE.match(stripped):
            prose_lines.append(stripped)
        if phrase:
            low = stripped.lower()
            has_phrase = 1 if phrase in low else 0
            term_hits = sum(1 for t in terms if t in low)
            if has_phrase or term_hits:
                is_prose = 0 if _HEADING_RE.match(stripped) else 1
                rank = (has_phrase * 100 + term_hits * 10 + is_prose, term_hits)
                if rank > best_rank:
                    best_rank = rank
                    best_line = stripped
                    best_anchor = phrase if has_phrase else next((t for t in terms if t in low), "")

    if best_line:
        return _truncate_snippet(best_line, anchor=best_anchor)
    if phrase:
        for heading in page.get("headings") or ():
            low = heading.lower()
            if phrase in low:
                return _truncate_snippet(heading, anchor=phrase)
            for t in terms:
                if t in low:
                    return _truncate_snippet(heading, anchor=t)
    if prose_lines:
        return _truncate_snippet(prose_lines[0])
    headings = page.get("headings") or ()
    if headings:
        return _truncate_snippet(str(headings[0]))
    return _truncate_snippet(str(page.get("title") or page.get("slug") or ""))


def _score_page(page: Mapping[str, Any], phrase: str, terms: list[str]) -> tuple[int, list[str]]:
    if not phrase:
        return 90, ["tags"]

    slug_lc = str(page["slug"]).lower()
    title_lc = str(page["title"]).lower()
    tags_lc = [str(t).lower() for t in page["tags"]]
    headings_lc = [str(h).lower() for h in page["headings"]]
    body_lc = str(page["body"]).lower()

    score = 0
    matched: set[str] = set()

    if slug_lc == phrase:
        score += 120
        matched.add("slug")
    elif phrase in slug_lc:
        score += 60
        matched.add("slug")
    for term in terms:
        if term in slug_lc:
            score += 30
            matched.add("slug")

    if title_lc == phrase:
        score += 110
        matched.add("title")
    elif phrase in title_lc:
        score += 55
        matched.add("title")
    for term in terms:
        if term in title_lc:
            score += 28
            matched.add("title")

    if any(t == phrase for t in tags_lc):
        score += 90
        matched.add("tags")
    for term in terms:
        if any(t == term for t in tags_lc):
            score += 35
            matched.add("tags")
        elif any(term in t for t in tags_lc):
            score += 18
            matched.add("tags")

    if any(phrase in h for h in headings_lc):
        score += 25
        matched.add("headings")
    for term in terms:
        if any(term in h for h in headings_lc):
            score += 12
            matched.add("headings")

    if phrase in body_lc:
        score += 12
        matched.add("body")
    for term in terms:
        count = body_lc.count(term)
        if count > 0:
            score += 5 + min(count - 1, 5)
            matched.add("body")

    if score > 0 and len(terms) > 1:
        if all(
            (term in slug_lc)
            or (term in title_lc)
            or any(term in t for t in tags_lc)
            or any(term in h for h in headings_lc)
            or (term in body_lc)
            for term in terms
        ):
            score += 40

    ordered = [field for field in ("slug", "title", "tags", "headings", "body") if field in matched]
    return score, ordered


def search_wiki(
    query: str,
    *,
    category: str = "all",
    tag: str | None = None,
    limit: int = 15,
    include_raw: bool = False,
    wiki_dir: Path | None = None,
    cfg: WikiHubConfig | None = None,
) -> dict[str, Any]:
    if category not in VALID_SEARCH_CATEGORY_CHOICES:
        raise ValueError(
            f"Invalid category {category!r}; expected one of {', '.join(VALID_SEARCH_CATEGORY_CHOICES)}"
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit must be a positive integer, got {limit!r}")

    clean_query = (query or "").strip()
    clean_tag = (tag or "").strip() if tag is not None else ""
    if not clean_query and not clean_tag:
        raise ValueError("Provide a non-empty search query or --tag filter")

    root = Path(wiki_dir).expanduser() if wiki_dir is not None else resolve_wiki_dir(cfg or load_wiki_config())
    rw_dir = root / "RW"
    if not rw_dir.is_dir():
        raise FileNotFoundError(f"Wiki RW directory not found: {rw_dir}")

    if category == "all":
        categories = SEARCH_CATEGORIES + ((RAW_EVIDENCE_CATEGORY,) if include_raw else ())
    else:
        categories = (category,)

    phrase = " ".join(clean_query.lower().split()) if clean_query else ""
    terms = phrase.split(" ") if phrase else []
    tag_lc = clean_tag.lower() if clean_tag else ""

    matches: list[dict[str, Any]] = []
    for cat in categories:
        cat_dir = rw_dir / cat
        if not cat_dir.is_dir():
            continue
        for entry in sorted(cat_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or entry.suffix != ".md" or not entry.is_file():
                continue
            page = parse_wiki_page(entry, rw_dir, cat)
            if tag_lc and tag_lc not in {t.lower() for t in page["tags"]}:
                continue
            score, matched_in = _score_page(page, phrase, terms)
            if score <= 0:
                continue
            matches.append(
                {
                    "path": page["path"],
                    "slug": page["slug"],
                    "category": page["category"],
                    "title": page["title"],
                    "tags": page["tags"],
                    "updated": page["updated"],
                    "status": page["status"],
                    "score": score,
                    "matched_in": matched_in,
                    "snippet": _build_snippet(page, phrase, terms),
                }
            )

    matches.sort(key=lambda r: r["path"])
    matches.sort(key=lambda r: _CATEGORY_PRIORITY.get(r["category"], 99))
    matches.sort(key=lambda r: r["updated"], reverse=True)
    matches.sort(key=lambda r: r["score"], reverse=True)

    total_matches = len(matches)
    return {
        "ok": True,
        "wiki_dir": str(root),
        "query": clean_query,
        "category": category,
        "tag": clean_tag or None,
        "include_raw": bool(include_raw),
        "limit": limit,
        "total_matches": total_matches,
        "results": matches[:limit],
    }


def format_search_results(payload: Mapping[str, Any]) -> str:
    results = list(payload.get("results") or [])
    total = int(payload.get("total_matches") or 0)
    query = str(payload.get("query") or "")
    category = str(payload.get("category") or "all")
    tag = payload.get("tag")
    if not results:
        parts = [f"category={category}"]
        if query:
            parts.insert(0, f'query="{query}"')
        if tag:
            parts.append(f"tag={tag}")
        return f"No matches in RW/ ({', '.join(parts)})."

    header = f"Found {total} match{'es' if total != 1 else ''} in RW/ (showing {len(results)}):"
    lines = [header]
    for item in results:
        meta_bits: list[str] = []
        if item.get("updated"):
            meta_bits.append(str(item["updated"]))
        tags = item.get("tags") or []
        if tags:
            meta_bits.append("tags: " + ", ".join(str(t) for t in tags))
        meta = f" ({'; '.join(meta_bits)})" if meta_bits else ""
        lines.append(f"[{item['score']}] {item['path']} — {item['title']}{meta}")
        snippet = str(item.get("snippet") or "").strip()
        if snippet:
            lines.append(f"    {snippet}")
    return "\n".join(lines)
