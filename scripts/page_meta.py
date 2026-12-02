"""Structured data and Open Graph tags for the content pages.

One place, so the generated pages (ach-returns, refusals-sample) and the
hand-written ones (pricing, terms, loadtest) carry the same shape. It reads the
title, description and canonical URL out of the page itself, so the markup can
never describe something the page does not say.
"""
import html
import json
import re

MODIFIED = "2026-12-02"
SITE = "https://failedpaymenthelper.com"
AUTHOR = {"@type": "Person", "name": "Ivan Skachek", "url": "https://www.linkedin.com/in/ivansflow/"}
PUBLISHER = {"@type": "Organization", "name": "Failed Payment Helper", "url": SITE + "/"}


def _grab(page: str, pattern: str) -> str:
    m = re.search(pattern, page)
    if not m:
        raise ValueError(f"page_meta: {pattern} not found")
    return html.unescape(m.group(1))


def head_block(page: str, kind: str) -> str:
    title = _grab(page, r"<title>([^<]*)</title>")
    desc = _grab(page, r'<meta name="description" content="([^"]*)"')
    url = _grab(page, r'<link rel="canonical" href="([^"]*)"')
    name = url.replace(SITE, "").strip("/") or "home"
    data = {
        "@context": "https://schema.org",
        "@type": kind,
        "headline" if kind == "TechArticle" else "name": title.replace("Failed Payment Helper - ", ""),
        "description": desc,
        "url": url,
        "inLanguage": "en",
        "dateModified": MODIFIED,
        "author": AUTHOR,
        "publisher": PUBLISHER,
        "isPartOf": {"@type": "WebSite", "name": "Failed Payment Helper", "url": SITE + "/"},
    }
    crumbs = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Failed Payment Helper", "item": SITE + "/"},
            {"@type": "ListItem", "position": 2, "name": title.replace("Failed Payment Helper - ", ""), "item": url},
        ],
    }
    og = (
        f'<meta property="og:type" content="article" />\n'
        f'<meta property="og:site_name" content="Failed Payment Helper" />\n'
        f'<meta property="og:title" content="{html.escape(title, quote=True)}" />\n'
        f'<meta property="og:description" content="{html.escape(desc, quote=True)}" />\n'
        f'<meta property="og:url" content="{url}" />\n'
        f'<meta property="og:image" content="{SITE}/static/og.png" />\n'
        f'<meta name="twitter:card" content="summary_large_image" />\n'
    )
    ld = "".join(
        f'<script type="application/ld+json">\n{json.dumps(d, indent=2, ensure_ascii=False)}\n</script>\n'
        for d in (data, crumbs)
    )
    _ = name
    return og + ld


def add_meta(page: str, kind: str) -> str:
    """Insert the block after the robots tag; idempotent."""
    if "application/ld+json" in page:
        return page
    marker = '<meta name="robots" content="index,follow" />\n'
    if marker not in page:
        raise ValueError("page_meta: robots marker missing")
    block = head_block(page, kind)
    if 'property="og:title"' in page:
        block = "".join(l + "\n" for l in block.splitlines() if "og:" not in l and "twitter:" not in l)
    return page.replace(marker, marker + block, 1)
