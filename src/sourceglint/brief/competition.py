"""Bounded, extractive coverage for explicitly named competitors."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

DIMENSIONS = ("Product updates and availability", "Positioning and intended workflows",
              "Firsthand use and counterexamples")
_POSITIONING = re.compile(r"\b(?:designed for|built for|aimed at|targeted at|positioned as)\b", re.I)
_FIRSTHAND = re.compile(
    r"\b(?:i|we)\s+(?:used|use|tried|tested|installed|switched|stopped|found|experienced)\b|"
    r"\b(?:i've|we've)\s+(?:used|tried|tested|installed|switched)\b|実際に使|使ってみ|我用|我试",
    re.I,
)
_HYPOTHETICAL = re.compile(r"\b(?:if|what if|suppose)\b|もし|仮に|如果|假如", re.I)
# Product-to-publisher relationships, restricted to the publisher's domains.
_PRODUCT_PUBLISHERS = {
    ("codex",): ("openai.com", "chatgpt.com"),
    ("claude", "code"): ("claude.com", "anthropic.com"),
}
_GENERIC = {"ai", "app", "tool", "assistant", "editor", "platform", "software"}
_PRODUCT_NAME = r"[A-Za-z][A-Za-z0-9.+_-]*(?:[ \t]+[A-Z][A-Za-z0-9.+_-]*){0,3}"
_SEPARATOR = r"[ \t]*(?:[、,，]|\bvs\.?\s+)[ \t]*"
_EXPLICIT_LIST = re.compile(rf"{_PRODUCT_NAME}(?:{_SEPARATOR}{_PRODUCT_NAME}){{1,3}}")


def _words(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", value.casefold()))


def _contains(text: tuple[str, ...], phrase: tuple[str, ...]) -> bool:
    return bool(phrase) and any(text[i:i + len(phrase)] == phrase for i in range(len(text)))


def _reports_firsthand(sentence: str, product: tuple[str, ...]) -> bool:
    experience = _FIRSTHAND.search(sentence)
    if experience is None:
        return False
    return not _HYPOTHETICAL.search(sentence[:experience.start()]) and _contains(_words(sentence), product)


def comparison_products(query, plan) -> tuple[str, ...]:
    question = _words(query)
    explicit = _EXPLICIT_LIST.search(query)
    candidates = {}
    for product in (*(plan.get("research_objects") or ()), *(plan.get("entities") or ())):
        if isinstance(product, str) and _contains(question, _words(product)):
            name = _words(product)
            if set(name) - _GENERIC:
                candidates.setdefault(name, product)
    # The fallback parser may emit adjacent tokens as separate entities.
    for phrase in re.findall(r"[A-Z][\w.+-]*(?:[ \t]+[A-Z][\w.+-]*)+", query):
        name = _words(phrase)
        if len(name) > 1 and (all((word,) in candidates for word in name)
                              or name in _PRODUCT_PUBLISHERS):
            candidates.setdefault(name, phrase)
    names = [name for name in candidates if not any(
        len(other) > len(name) and _contains(other, name) for other in candidates
    )]
    names.sort(key=lambda name: next(
        index for index in range(len(question)) if question[index:index + len(name)] == name
    ))
    products = tuple(candidates[name] for name in names[:4])
    if explicit:
        names_in_list = re.split(_SEPARATOR, explicit[0])
        names_in_list[0] = re.sub(r"^(?:compare|evaluate|between)\s+", "", names_in_list[0], flags=re.I)
        named_products = tuple(dict.fromkeys(name for name in names_in_list if set(_words(name)) - _GENERIC))
        if len(named_products) >= 2:
            products = named_products
    return products if len(products) >= 2 else ()


def collect_comparison(query, plan, ledger) -> tuple[tuple[str, ...], list[dict]]:
    """Select literal, product-attributable observations without assigning new FACTs."""
    products = comparison_products(query, plan)

    rows = []
    for item in ledger:
        row = item.to_payload()
        title = _words(item.title)
        excerpt = str(row.get("snippet") or row.get("content") or "").strip()
        if not excerpt or not item.url or not item.published_at or row.get("window") == "baseline":
            continue
        location = urlsplit(item.url)
        hostname = location.hostname or ""
        host = hostname.split(".")[:-1]
        shared_hosting = location.hostname in {"github.com", "gitlab.com", "codeberg.org", "medium.com", "substack.com"}
        kind = row.get("source_type")
        publisher_owner = (
            location.path.split("/")[1].casefold()
            if shared_hosting and "/releases/" in location.path else ""
        )

        for product in products:
            name = _words(product)
            brand = name[0]
            specific = tuple(word for word in name if word not in _GENERIC)
            if not specific:
                continue
            title_matches = _contains(title, name) or _contains(title, specific)
            site_matches = brand in host and not shared_hosting or _words(publisher_owner) == name
            description_matches = len(specific) == 1 or any(word in title or word in host for word in specific[1:])
            official_domain = any(
                hostname == domain or hostname.endswith("." + domain)
                for domain in _PRODUCT_PUBLISHERS.get(name, ())
            )
            release_path = any(part in location.path.lower() for part in ("/changelog", "/release-notes", "/releases"))
            product_mentioned = title_matches or _contains(_words(excerpt), name)
            if kind in {"release", "page"} and (
                (site_matches and description_matches and (kind == "release" or release_path))
                or (official_domain and product_mentioned)
                or (row.get("source") == "official_web" and title_matches)
            ):
                rows.append({"product": product, "dimension": DIMENSIONS[0],
                             "id": item.evidence_id, "label": "Publisher excerpt",
                             "text": excerpt})
                if _POSITIONING.search(excerpt):
                    rows.append({"product": product, "dimension": DIMENSIONS[1],
                                 "id": item.evidence_id, "label": "Publisher excerpt",
                                 "text": excerpt})
            elif kind in {"post", "comment", "review", "page"} and (
                any(
                    _reports_firsthand(sentence, specific)
                    for sentence in re.split(r"[.!?。！？\n]", excerpt)
                )
            ):
                rows.append({"product": product, "dimension": DIMENSIONS[2],
                             "id": item.evidence_id, "label": "First-person account",
                             "text": excerpt})
    return products, rows
