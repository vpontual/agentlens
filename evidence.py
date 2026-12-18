"""Bounded, publisher-supplied metadata and visible page content."""
import json
import re
from datetime import datetime, timezone

from bs4 import BeautifulSoup


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean(value, limit=200):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def date_value(value):
    value = clean(value, 50)
    if not re.fullmatch(r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?", value):
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return None
    return value


def names(value):
    if isinstance(value, list):
        return clean(", ".join(filter(None, (names(item) for item in value[:5]))))
    return clean(value.get("name") if isinstance(value, dict) else value)


def article_data(soup, final_url):
    candidates = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
        except (ValueError, RecursionError):
            continue
        items = data if isinstance(data, list) else [data]
        for obj in items:
            if not isinstance(obj, dict):
                continue
            graph = obj.get("@graph")
            for node in [obj] + (graph if isinstance(graph, list) else []):
                if not isinstance(node, dict):
                    continue
                kind = node.get("@type")
                kinds = kind if isinstance(kind, list) else [kind]
                if any(t in ("Article", "NewsArticle", "BlogPosting", "TechArticle", "ReportageNewsArticle") for t in kinds):
                    ref = node.get("mainEntityOfPage") or node.get("url")
                    if isinstance(ref, dict):
                        ref = ref.get("@id")
                    if final_url and isinstance(ref, str) and ref.split("#")[0] == final_url.split("#")[0]:
                        return node
                    candidates.append(node)
    return candidates[0] if len(candidates) == 1 else {}


def metadata(soup, final_url=None):
    # Metadata belongs to the publisher. Never replace the fetched destination
    # with an og:url or canonical supplied by the document.
    meta = {}
    for tag in soup.find_all("meta", content=True):
        key = (tag.get("property") or tag.get("name") or "").lower()
        if key and tag["content"].strip():
            meta.setdefault(key, tag["content"])
    article = article_data(soup, final_url)
    values = {
        "title": clean(meta.get("og:title")) or clean(article.get("headline")) or
                 clean(soup.title.get_text(" ", strip=True) if soup.title else None),
        "author": clean(meta.get("author")) or names(article.get("author")),
        "site_name": clean(meta.get("og:site_name")) or names(article.get("publisher")),
        "published_at": date_value(meta.get("article:published_time")) or date_value(article.get("datePublished")),
        "modified_at": date_value(meta.get("article:modified_time")) or date_value(article.get("dateModified")),
    }
    return {key: value for key, value in values.items() if value}


def remove_hidden(soup: BeautifulSoup):
    # Remove common non-rendered text. Visible text is still untrusted.
    for node in soup.select("template, [hidden], [aria-hidden=true], [style]"):
        if node.attrs is None:
            continue
        if node.name == "template" or node.has_attr("hidden") or node.get("aria-hidden") == "true" or re.search(
            r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!important)?\s*(?:;|$)",
            node.get("style", ""), re.I
        ):
            node.decompose()


def bound_text(result, max_tokens):
    """Budget applies to the extracted text including section headings."""
    remaining = max_tokens * 4
    cut = result.get("truncated", False)
    if "content" in result:
        content = result.get("content") or ""
        result["content"] = content[:remaining]
        cut |= len(content) > remaining
        remaining -= len(result["content"])
    for key, field in (("sections", "content"), ("messages", "text")):
        if key not in result:
            continue
        kept = []
        for item in result[key]:
            header = len(item.get("title", "")) + 6 if key == "sections" else 0
            if remaining <= header:
                cut = True
                break
            text = item[field][:remaining-header]
            kept.append({**item, field: text})
            remaining -= header + len(text)
            if len(text) < len(item[field]):
                cut = True
                break
        result[key] = kept
    if any(k in result for k in ("content", "sections", "messages")):
        result["truncated"] = cut
        result["token_estimate"] = max_tokens - remaining // 4
