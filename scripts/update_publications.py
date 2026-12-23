#!/usr/bin/env python3
"""Synchronize the #publications section of index.html from ORCID, HAL, and OpenAlex.

Link priority:
1. arXiv (https://arxiv.org/abs/<id>)
2. HAL with full-text file (https://hal.science/<halId>)
3. Official open-access link (verified via OpenAlex / Zenodo / MPEC)
4. Fallback DOI / URL if no open-access version is found
"""

from __future__ import annotations

import html
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

ORCID_ID = "0009-0003-6339-4510"
USER_AGENT = "LukasdlySiteUpdater/1.0 (mailto:lukas.delaye@obspm.fr)"
REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_PATH = REPO_ROOT / "index.html"

# Optional overrides for brand-new works before they are added to index.html.
# Existing entries in index.html are never modified by this script.
OVERRIDES: dict[str, dict[str, str]] = {}


@dataclass
class Work:
    title: str
    year: str
    work_type: str
    authors: list[str] = field(default_factory=list)
    venue: str = ""
    doi: str | None = None
    arxiv_id: str | None = None
    hal_id: str | None = None
    hal_has_file: bool = False
    official_oa_url: str | None = None
    fallback_url: str | None = None
    category: str = ""

    def keys(self) -> list[str]:
        out: list[str] = []
        if self.arxiv_id:
            out.append(strip_arxiv_version(self.arxiv_id).lower())
        if self.hal_id:
            out.append(self.hal_id.lower())
        if self.doi:
            out.append(self.doi.lower())
        return out


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def strip_arxiv_version(arxiv_id: str) -> str:
    return re.sub(r"v\d+$", "", arxiv_id.strip(), flags=re.IGNORECASE)


def norm_title(title: str) -> str:
    t = title.lower().strip()
    t = re.sub(r"[\u2010-\u2015]", "-", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


AUTHOR_FIXES: dict[str, str] = {
    "Dionnet Zélia": "DIONNET, Z.",
    "Zelia Dionnet": "DIONNET, Z.",
}


def format_author_name(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    if raw in AUTHOR_FIXES:
        return AUTHOR_FIXES[raw]
    if "," in raw:
        last, first = [part.strip() for part in raw.split(",", 1)]
    else:
        parts = raw.split()
        if len(parts) == 1:
            return parts[0].upper()
        # Handle initials already at front like "A. J. Riggs" or "A.-M. Lagrange"
        last = parts[-1]
        first = " ".join(parts[:-1])

    initials: list[str] = []
    for token in first.replace(".", " ").split():
        if "-" in token:
            sub = "-".join(f"{p[0].upper()}." for p in token.split("-") if p)
            if sub:
                initials.append(sub)
        elif token:
            initials.append(f"{token[0].upper()}.")

    formatted_first = " ".join(initials)
    return f"{last.upper()}, {formatted_first}".strip()


def is_lukas(formatted_name: str) -> bool:
    return formatted_name.startswith("DELAYE, L.")


def format_authors_html(raw_authors: list[str]) -> str:
    formatted: list[str] = []
    for a in raw_authors:
        name = format_author_name(a)
        if name and name not in formatted:
            formatted.append(name)

    if not formatted:
        return "<strong>DELAYE, L.</strong>"

    lukas_idx = next((i for i, n in enumerate(formatted) if is_lukas(n)), None)

    def render(name: str) -> str:
        esc = html.escape(name)
        return f"<strong>{esc}</strong>" if is_lukas(name) else esc

    if lukas_idx is not None and lukas_idx <= 2:
        shown = [render(n) for n in formatted[:3]]
        if len(formatted) > 3:
            shown.append("et al.")
        return ", ".join(shown)

    # Lukas is after the 3rd author or omitted from truncated API contributor list
    shown = [render(n) for n in formatted[:3]]
    shown.append("[...]")
    shown.append("<strong>DELAYE, L.</strong>")
    shown.append("et al.")
    return ", ".join(shown)


def parse_orcid_works() -> list[Work]:
    summary_data = fetch_json(f"https://pub.orcid.org/v3.0/{ORCID_ID}/works")
    works: list[Work] = []

    for group in summary_data.get("group", []):
        # Prefer the most informative summary in each ORCID group, and merge external IDs
        summaries = group.get("work-summary", [])
        if not summaries:
            continue

        # Fetch full details for each put-code in the group to get contributors & full IDs
        group_works: list[Work] = []
        for s in summaries:
            put_code = s["put-code"]
            detail = fetch_json(f"https://pub.orcid.org/v3.0/{ORCID_ID}/work/{put_code}")
            title = ((detail.get("title") or {}).get("title") or {}).get("value", "").strip()
            if not title:
                continue
            wtype = detail.get("type") or "other"
            year = str(((detail.get("publication-date") or {}).get("year") or {}).get("value") or "")
            journal = ((detail.get("journal-title") or {}).get("value") or "").strip()
            if journal.lower() == "arxiv e-prints":
                journal = ""

            contribs = [
                c["credit-name"]["value"]
                for c in (detail.get("contributors") or {}).get("contributor", [])
                if c.get("credit-name") and c["credit-name"].get("value")
            ]

            doi = None
            arxiv_id = None
            hal_id = None
            for ext in (detail.get("external-ids") or {}).get("external-id", []):
                etype = (ext.get("external-id-type") or "").lower()
                evalue = (ext.get("external-id-value") or "").strip()
                if not evalue:
                    continue
                if etype == "arxiv":
                    arxiv_id = strip_arxiv_version(evalue)
                elif etype == "hal":
                    hal_id = evalue
                elif etype == "doi":
                    if evalue.lower().startswith("10.48550/arxiv."):
                        arxiv_id = arxiv_id or strip_arxiv_version(evalue.split("arXiv.", 1)[-1])
                    elif not doi:
                        doi = evalue

            url_val = ((detail.get("url") or {}).get("value") or "").strip() or None
            if wtype != "conference-poster" and url_val and "arxiv.org/abs/" in url_val and not arxiv_id:
                arxiv_id = strip_arxiv_version(url_val.rsplit("/", 1)[-1])
            if url_val and "hal.science/hal-" in url_val and not hal_id:
                hal_id = url_val.rsplit("/", 1)[-1]

            group_works.append(
                Work(
                    title=title,
                    year=year,
                    work_type=wtype,
                    authors=contribs,
                    venue=journal,
                    doi=doi,
                    arxiv_id=arxiv_id,
                    hal_id=hal_id,
                    fallback_url=url_val,
                )
            )

        if group_works:
            works.append(merge_work_list(group_works))

    return deduplicate_works(works)


def merge_two_works(a: Work, b: Work) -> Work:
    # Prefer non-working-paper metadata (journal-article / conference-paper) when merging
    primary, secondary = (a, b)
    if a.work_type == "working-paper" and b.work_type != "working-paper":
        primary, secondary = (b, a)

    return Work(
        title=primary.title if len(primary.title) >= len(secondary.title) else secondary.title,
        year=primary.year or secondary.year,
        work_type=primary.work_type,
        authors=primary.authors if len(primary.authors) >= len(secondary.authors) else secondary.authors,
        venue=primary.venue or secondary.venue,
        doi=primary.doi or secondary.doi,
        arxiv_id=primary.arxiv_id or secondary.arxiv_id,
        hal_id=primary.hal_id or secondary.hal_id,
        hal_has_file=primary.hal_has_file or secondary.hal_has_file,
        official_oa_url=primary.official_oa_url or secondary.official_oa_url,
        fallback_url=primary.fallback_url or secondary.fallback_url,
    )


def merge_work_list(items: list[Work]) -> Work:
    cur = items[0]
    for nxt in items[1:]:
        cur = merge_two_works(cur, nxt)
    return cur


def should_merge(a: Work, b: Work) -> bool:
    # Never merge a poster with a paper/proceeding even if they share a title
    if (a.work_type == "conference-poster") != (b.work_type == "conference-poster"):
        return False
    if a.arxiv_id and b.arxiv_id and a.arxiv_id.lower() == b.arxiv_id.lower():
        return True
    if a.doi and b.doi and a.doi.lower() == b.doi.lower():
        return True
    if a.hal_id and b.hal_id and a.hal_id.lower() == b.hal_id.lower():
        return True
    na, nb = norm_title(a.title), norm_title(b.title)
    if na == nb:
        return True
    # Merge if one is the base title and the other adds a subtitle (e.g. arXiv vs A&A)
    if len(na) >= 25 and len(nb) >= 25 and (na.startswith(nb) or nb.startswith(na)):
        return True
    return False


def deduplicate_works(works: list[Work]) -> list[Work]:
    merged: list[Work] = []
    for w in works:
        matched = False
        for i, existing in enumerate(merged):
            if should_merge(existing, w):
                merged[i] = merge_two_works(existing, w)
                matched = True
                break
        if not matched:
            merged.append(w)
    return merged


def enrich_from_hal(works: list[Work]) -> None:
    q = f'authOrcidIdExt_s:{ORCID_ID} OR authFullName_t:"Lukas Delaye"'
    fields = "halId_s,submitType_s,title_s,doiId_s,arxivId_s,docType_s,conferenceTitle_s,journalTitle_s,authFullName_s"
    url = f"https://api.archives-ouvertes.fr/search/?q={urllib.parse.quote(q)}&fl={fields}&rows=100&wt=json"
    try:
        docs = fetch_json(url).get("response", {}).get("docs", [])
    except (urllib.error.URLError, TimeoutError):
        docs = []

    # Also query HAL directly for any arXiv/DOI not returned by author search
    extra_terms: list[str] = []
    for w in works:
        if w.arxiv_id:
            extra_terms.append(f"arxivId_s:{w.arxiv_id}*")
        if w.doi:
            extra_terms.append(f'doiId_s:"{w.doi}"')
    if extra_terms:
        extra_q = " OR ".join(extra_terms)
        extra_url = f"https://api.archives-ouvertes.fr/search/?q={urllib.parse.quote(extra_q)}&fl={fields}&rows=100&wt=json"
        try:
            extra_docs = fetch_json(extra_url).get("response", {}).get("docs", [])
            seen_ids = {d.get("halId_s") for d in docs}
            for d in extra_docs:
                if d.get("halId_s") not in seen_ids:
                    docs.append(d)
        except (urllib.error.URLError, TimeoutError):
            pass

    for w in works:
        for d in docs:
            doc_hal = d.get("halId_s")
            doc_arxiv = strip_arxiv_version(d.get("arxivId_s", "")) if d.get("arxivId_s") else None
            doc_doi = (d.get("doiId_s") or "").strip() or None
            doc_type = d.get("docType_s", "")

            # Keep poster HAL records separate from paper/proceeding records
            if (w.work_type == "conference-poster") != (doc_type == "POSTER"):
                continue

            matched = (
                (w.hal_id and doc_hal and w.hal_id.lower() == doc_hal.lower())
                or (w.arxiv_id and doc_arxiv and w.arxiv_id.lower() == doc_arxiv.lower())
                or (w.doi and doc_doi and w.doi.lower() == doc_doi.lower())
            )
            if not matched:
                continue

            if doc_hal:
                w.hal_id = doc_hal
                w.hal_has_file = d.get("submitType_s") in {"file", "annex"}
            if doc_arxiv and not w.arxiv_id:
                w.arxiv_id = doc_arxiv
            if not w.venue:
                w.venue = (d.get("journalTitle_s") or d.get("conferenceTitle_s") or "").strip()
            hal_authors = d.get("authFullName_s") or []
            if hal_authors:
                w.authors = merge_author_lists(w.authors, hal_authors)


def _initials_score(raw_name: str) -> tuple[int, int]:
    """Score an author string by number of initials, then raw length."""
    fmt = format_author_name(raw_name)
    initials_part = fmt.split(",", 1)[1] if "," in fmt else ""
    return (initials_part.count("."), len(fmt))


def merge_author_lists(existing: list[str], candidate: list[str]) -> list[str]:
    """Merge two author lists position-by-position, keeping the richer initials at each slot."""
    if not existing:
        return list(candidate)
    if not candidate:
        return list(existing)

    merged: list[str] = []
    max_len = max(len(existing), len(candidate))
    for i in range(max_len):
        if i < len(existing) and i < len(candidate):
            a, b = existing[i], candidate[i]
            merged.append(b if _initials_score(b) > _initials_score(a) else a)
        elif i < len(existing):
            merged.append(existing[i])
        else:
            merged.append(candidate[i])
    return merged


def enrich_from_arxiv(works: list[Work]) -> None:
    """Fetch complete, non-truncated author lists from the official arXiv Atom API."""
    arxiv_works = [w for w in works if w.arxiv_id]
    if not arxiv_works:
        return

    ids = ",".join(w.arxiv_id for w in arxiv_works if w.arxiv_id)
    url = f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(ids)}&max_results={len(arxiv_works) + 10}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            root = ET.fromstring(resp.read())
    except (urllib.error.URLError, TimeoutError, ET.ParseError):
        return

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    by_id: dict[str, list[str]] = {}
    for entry in root.findall("atom:entry", ns):
        id_el = entry.find("atom:id", ns)
        if id_el is None or not id_el.text:
            continue
        aid = strip_arxiv_version(id_el.text.rsplit("/abs/", 1)[-1]).lower()
        authors = [
            name_el.text.strip()
            for author_el in entry.findall("atom:author", ns)
            if (name_el := author_el.find("atom:name", ns)) is not None and name_el.text
        ]
        if authors:
            by_id[aid] = authors

    for w in arxiv_works:
        if w.arxiv_id and w.arxiv_id.lower() in by_id:
            w.authors = merge_author_lists(w.authors, by_id[w.arxiv_id.lower()])


def enrich_from_openalex(works: list[Work]) -> None:
    for w in works:
        if w.arxiv_id or (w.hal_id and w.hal_has_file) or not w.doi:
            continue
        try:
            data = fetch_json(f"https://api.openalex.org/works/https://doi.org/{urllib.parse.quote(w.doi)}")
        except (urllib.error.URLError, TimeoutError, urllib.error.HTTPError):
            continue
        oa = data.get("open_access") or {}
        if oa.get("is_oa"):
            w.official_oa_url = f"https://doi.org/{w.doi}"


def apply_overrides_and_classify(works: list[Work]) -> None:
    for w in works:
        override: dict[str, str] = {}
        for k in w.keys():
            if k in OVERRIDES:
                override = OVERRIDES[k]
                break

        if override.get("venue"):
            w.venue = override["venue"]
        if override.get("year"):
            w.year = override["year"]
        if override.get("category"):
            w.category = override["category"]
            continue

        is_first_author = bool(w.authors) and is_lukas(format_author_name(w.authors[0]))

        if w.work_type == "conference-poster":
            w.category = "posters"
        elif w.work_type in {"research-technique", "research-tool", "software", "data-set"}:
            w.category = "software"
        elif w.work_type == "conference-paper":
            w.category = "proceedings" if is_first_author else "other-works"
        elif w.work_type == "journal-article":
            w.category = "peer-reviewed" if is_first_author else "other-works"
        elif w.work_type == "working-paper":
            w.category = "proceedings" if is_first_author else "other-works"
        else:
            w.category = "other-works"


def select_url(w: Work) -> str:
    # 1. arXiv first
    if w.arxiv_id:
        return f"https://arxiv.org/abs/{w.arxiv_id}"
    # 2. HAL with full-text file second
    if w.hal_id and w.hal_has_file:
        return f"https://hal.science/{w.hal_id}"
    # 3. Official open-access URL
    if w.official_oa_url:
        return w.official_oa_url
    # 4. Fallback
    if w.doi:
        return f"https://doi.org/{w.doi}"
    if w.hal_id:
        return f"https://hal.science/{w.hal_id}"
    return w.fallback_url or "#"


def render_item(w: Work, category: str) -> str:
    authors_html = format_authors_html(w.authors)
    year_str = html.escape(w.year or "2026")
    title_str = html.escape(w.title.rstrip("."))
    venue_clean = w.venue.strip()
    if venue_clean and not venue_clean.endswith("."):
        venue_clean += "."
    venue_str = html.escape(venue_clean) if venue_clean else ""
    url = html.escape(select_url(w))

    if category == "posters":
        icon = "fa-image"
        label = "View poster"
        margin = "1rem"
    elif category == "proceedings" or (category == "other-works" and "spie" in venue_clean.lower()):
        icon = "fa-file-alt"
        label = "View proceeding"
        margin = "1.5rem"
    elif category == "software":
        icon = "fa-code" if "zenodo" in url.lower() else "fa-external-link-alt"
        label = "View work"
        margin = "1.5rem"
    else:
        icon = "fa-file-alt"
        label = "View publication"
        margin = "1.5rem"

    lines = [
        f'                            <li style="margin-bottom: {margin};">',
        f"                                {authors_html} ({year_str}).<br />",
        f"                                <em>{title_str}.</em><br />",
    ]
    if venue_str:
        lines.append(f'                                <span style="font-size: 0.85rem; opacity: 0.7;">{venue_str}</span><br />')
    lines.append(
        f'                                <a href="{url}" target="_blank" class="button small icon solid {icon}" style="margin-top: 0.5rem;">{label}</a>'
    )
    lines.append("                            </li>")
    return "\n".join(lines)


def extract_section(content: str, section_id: str) -> str:
    pattern = re.compile(
        rf"<!-- AUTO-PUBLICATIONS:{re.escape(section_id)}:START -->\r?\n(.*?)\r?\n[ \t]*<!-- AUTO-PUBLICATIONS:{re.escape(section_id)}:END -->",
        re.DOTALL,
    )
    m = pattern.search(content)
    if not m:
        raise RuntimeError(f"Markers for section '{section_id}' not found in {INDEX_PATH}")
    return m.group(1)


def prepend_to_section(content: str, section_id: str, new_items_html: str) -> str:
    pattern = re.compile(
        rf"(<!-- AUTO-PUBLICATIONS:{re.escape(section_id)}:START -->\r?\n)",
        re.DOTALL,
    )
    if not pattern.search(content):
        raise RuntimeError(f"Start marker for section '{section_id}' not found in {INDEX_PATH}")
    return pattern.sub(rf"\g<1>{new_items_html}\n", content, count=1)


def is_work_already_present(w: Work, sections_html: dict[str, str]) -> bool:
    """Check if a work is already in index.html (by identifier or normalized title)."""
    if w.work_type == "conference-poster":
        haystack = sections_html.get("posters", "")
    else:
        haystack = "\n".join(
            html_part for sec, html_part in sections_html.items() if sec != "posters"
        )

    haystack_lower = haystack.lower()
    for ident in w.keys():
        if ident in haystack_lower:
            return True

    # Also match by normalized title against existing <em>...</em> titles in that scope
    target_title = norm_title(w.title)
    for em_match in re.finditer(r"<em>(.*?)</em>", haystack, re.DOTALL | re.IGNORECASE):
        existing_title = norm_title(html.unescape(em_match.group(1)))
        if not existing_title:
            continue
        if target_title == existing_title:
            return True
        if len(target_title) >= 25 and len(existing_title) >= 25 and (
            target_title.startswith(existing_title) or existing_title.startswith(target_title)
        ):
            return True
    return False


def main() -> int:
    works = parse_orcid_works()
    enrich_from_hal(works)
    enrich_from_arxiv(works)
    enrich_from_openalex(works)
    apply_overrides_and_classify(works)

    original = INDEX_PATH.read_text(encoding="utf-8")
    sections = ("peer-reviewed", "proceedings", "posters", "other-works", "software")
    sections_html = {sec: extract_section(original, sec) for sec in sections}

    new_by_cat: dict[str, list[Work]] = {sec: [] for sec in sections}
    for w in works:
        if not is_work_already_present(w, sections_html):
            new_by_cat.setdefault(w.category, []).append(w)

    # Sort newly discovered works by year descending
    for items in new_by_cat.values():
        items.sort(key=lambda item: item.year or "0000", reverse=True)

    updated = original
    added_count = 0
    for cat, items in new_by_cat.items():
        if not items:
            continue
        added_count += len(items)
        rendered = "\n".join(render_item(w, cat) for w in items)
        updated = prepend_to_section(updated, cat, rendered)

    if updated != original:
        INDEX_PATH.write_text(updated, encoding="utf-8")
        print(f"Added {added_count} new publication(s) to index.html.")
    else:
        print("No new publications found; index.html left untouched.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
