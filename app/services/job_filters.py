"""Deterministic recruitment-agency detection and secondary city extraction."""
from __future__ import annotations

import html
import re
from collections import Counter
from typing import Iterable

from sqlalchemy import and_, func, or_

from app.models.job import Job

# Explicit staffing / recruitment terms inside company names (lowercase).
AGENCY_COMPANY_SUBSTRINGS: tuple[str, ...] = (
    "personalberatung",
    "personalvermittlung",
    "personaldienstleistung",
    "personaldienstleister",
    "personalservice",
    "personalmanagement",
    "zeitarbeit",
    "arbeitnehmerüberlassung",
    "headhunter",
    "executive search",
    "recruiting",
    "recruitment",
    "staffing",
    "talent acquisition",
    "hr consulting",
    "michael page",
    "page personnel",
    "page executive",
    "robert half",
    "robert walters",
    "randstad",
    "adecco",
    "manpower",
    "amadeus fire",
    "kienbaum",
    "korn ferry",
    "egon zehnder",
    "spencer stuart",
    "russell reynolds",
    "heidelberg recruiting",
    "ratbacher",
    "austin fraser",
    "harvey nash",
    "computer futures",
    "progressive recruitment",
    "sthree",
    "real staffing",
    "experis",
    "akkodis",
    "kelly services",
    "gi group",
    "trenkwalder",
    "persona service",
    "hofmann personal",
    "zeitkraft",
    "antal international",
)

# Short brand names matched as whole leading/standalone tokens on company_name
# so e.g. "hays" never false-matches an unrelated substring.
AGENCY_EXACT_OR_PREFIX_BRANDS: tuple[str, ...] = (
    "hays",
    "brunel",
    "ferchau",
    "dis ag",
    "gulp",
    "orizon",
    "grafton",
    "boyden",
)

# Unambiguous third-party intermediary phrases in vacancy descriptions.
AGENCY_DESCRIPTION_PHRASES: tuple[str, ...] = (
    "im auftrag unseres kunden",
    "im auftrag eines mandanten",
    "im auftrag unseres mandanten",
    "für unseren mandanten",
    "für unseren kunden suchen wir",
    "unser mandant ist",
    "on behalf of our client",
    "for our client, a leading",
    "our client is a leading",
)

_BRAND_REGEX = re.compile(
    r"^(?:" + "|".join(re.escape(b) for b in AGENCY_EXACT_OR_PREFIX_BRANDS) + r")(?:\b|\s|$)",
    re.IGNORECASE,
)


def normalise_company_key(value: str | None) -> str:
    """Canonical lowercase company key for matching across postings."""
    cleaned = " ".join(html.unescape(value or "").strip().casefold().split())
    return cleaned


def is_agency_job(company_name: str | None, description: str | None = None) -> bool:
    """Return True when the employer or posting text signals a recruiting intermediary."""
    comp = normalise_company_key(company_name)
    if comp:
        if any(marker in comp for marker in AGENCY_COMPANY_SUBSTRINGS):
            return True
        if _BRAND_REGEX.search(comp):
            return True
    desc = (description or "")[:4000].casefold()
    if desc and any(phrase in desc for phrase in AGENCY_DESCRIPTION_PHRASES):
        return True
    return False


def agency_sql_condition():
    """SQLAlchemy predicate matching :func:`is_agency_job` for SQL filtering & ranking."""
    comp_col = func.lower(func.coalesce(Job.company_name, ""))
    desc_col = func.lower(func.coalesce(Job.description, ""))
    clauses = [comp_col.like(f"%{marker}%") for marker in AGENCY_COMPANY_SUBSTRINGS]
    for brand in AGENCY_EXACT_OR_PREFIX_BRANDS:
        clauses.append(comp_col == brand)
        clauses.append(comp_col.like(f"{brand} %"))
        clauses.append(comp_col.like(f"{brand},%"))
        clauses.append(comp_col.like(f"{brand}-%"))
    for phrase in AGENCY_DESCRIPTION_PHRASES:
        clauses.append(desc_col.like(f"%{phrase}%"))
    return or_(*clauses)


# ─── Secondary City Extraction & Bilingual Alias Normalisation ──────────────

# key -> (display_label, search_substrings_lowercase)
CITY_ALIASES: dict[str, tuple[str, tuple[str, ...]]] = {
    "munich": ("Munich / München", ("munich", "münchen", "muenchen")),
    "frankfurt": ("Frankfurt am Main", ("frankfurt",)),
    "cologne": ("Cologne / Köln", ("cologne", "köln", "koeln")),
    "nuremberg": ("Nuremberg / Nürnberg", ("nuremberg", "nürnberg", "nuernberg")),
    "dusseldorf": ("Düsseldorf", ("düsseldorf", "duesseldorf", "dusseldorf")),
    "hanover": ("Hannover", ("hannover", "hanover")),
    "vienna": ("Vienna / Wien", ("vienna", "wien")),
    "zurich": ("Zurich / Zürich", ("zurich", "zürich", "zuerich")),
    "geneva": ("Geneva / Genève", ("geneva", "genève", "geneve", "genf")),
    "warsaw": ("Warsaw / Warszawa", ("warsaw", "warszawa")),
    "prague": ("Prague / Praha", ("prague", "praha")),
    "brussels": ("Brussels / Bruxelles", ("brussels", "bruxelles", "brüssel")),
    "milan": ("Milan / Milano", ("milan", "milano")),
    "rome": ("Rome / Roma", ("rome", "roma")),
    "lisbon": ("Lisbon / Lisboa", ("lisbon", "lisboa")),
    "copenhagen": ("Copenhagen / København", ("copenhagen", "københavn", "kobenhavn")),
}

_ALIAS_BY_VARIANT: dict[str, str] = {}
for _canonical_key, (_lbl, _variants) in CITY_ALIASES.items():
    _ALIAS_BY_VARIANT[_canonical_key] = _canonical_key
    for _v in _variants:
        _ALIAS_BY_VARIANT[_v] = _canonical_key

_NON_CITY_TOKENS: frozenset[str] = frozenset({
    "",
    "n/a",
    "na",
    "none",
    "null",
    "unknown",
    "remote",
    "hybrid",
    "onsite",
    "on-site",
    "home office",
    "homeoffice",
    "anywhere",
    "worldwide",
    "europe",
    "emea",
    "dach",
    "eu",
    "bundesweit",
    "deutschlandweit",
    "nationwide",
    # Countries
    "germany",
    "deutschland",
    "de",
    "austria",
    "österreich",
    "oesterreich",
    "at",
    "switzerland",
    "schweiz",
    "suisse",
    "ch",
    "netherlands",
    "nederland",
    "nl",
    "belgium",
    "belgique",
    "be",
    "poland",
    "polska",
    "pl",
    "czechia",
    "czech republic",
    "cz",
    "france",
    "fr",
    "spain",
    "españa",
    "es",
    "italy",
    "italia",
    "it",
    "portugal",
    "pt",
    "uk",
    "united kingdom",
    "great britain",
    "england",
    "ireland",
    "denmark",
    "sweden",
    "norway",
    "finland",
    "romania",
    "hungary",
    "slovakia",
    "slovenia",
    "uae",
    "united arab emirates",
    "singapore",
    "brazil",
    "brasil",
    "south korea",
    "korea",
    "australia",
    "new zealand",
    # Non-city German/Austrian federal states (Berlin/Hamburg/Bremen are cities!)
    "bayern",
    "bavaria",
    "sachsen",
    "saxony",
    "hessen",
    "hesse",
    "nordrhein-westfalen",
    "north rhine-westphalia",
    "nrw",
    "baden-württemberg",
    "baden-wuerttemberg",
    "baden württemberg",
    "niedersachsen",
    "lower saxony",
    "rheinland-pfalz",
    "rhineland-palatinate",
    "schleswig-holstein",
    "brandenburg",
    "thüringen",
    "thuringia",
    "sachsen-anhalt",
    "saxony-anhalt",
    "mecklenburg-vorpommern",
    "saarland",
})

_PAREN_RE = re.compile(r"\([^)]*\)")
_POSTAL_PREFIX_RE = re.compile(r"^(?:[A-Z]{1,2}[-\s])?\d{4,5}\s+", re.IGNORECASE)
_POSTAL_SUFFIX_RE = re.compile(r"\s+\d{4,5}$")
_METRO_PREFIX_RE = re.compile(
    r"^(?:greater\s+|großraum\s+|grossraum\s+|region\s+|area\s+|raum\s+)",
    re.IGNORECASE,
)
_METRO_SUFFIX_RE = re.compile(
    r"\s+(?:area|region|metropolitan area|metro|umland|und umgebung)$",
    re.IGNORECASE,
)


def extract_city_from_location(location: str | None) -> tuple[str, str] | None:
    """Extract ``(city_key, display_label)`` from a raw ``Job.location`` string."""
    if not location:
        return None
    cleaned = html.unescape(location).strip()
    cleaned = _PAREN_RE.sub(" ", cleaned)
    parts = [seg.strip() for seg in re.split(r"[,/|;·•]+|\s+-\s+", cleaned) if seg.strip()]
    for raw_part in parts:
        candidate = _POSTAL_PREFIX_RE.sub("", raw_part).strip()
        candidate = _POSTAL_SUFFIX_RE.sub("", candidate).strip()
        candidate = _METRO_PREFIX_RE.sub("", candidate).strip()
        candidate = _METRO_SUFFIX_RE.sub("", candidate).strip()
        candidate = " ".join(candidate.split())
        if not candidate or len(candidate) < 2 or len(candidate) > 45:
            continue
        if any(ch.isdigit() for ch in candidate):
            continue
        low = candidate.casefold()
        if low in _NON_CITY_TOKENS:
            continue
        # Collapse hyphenated districts for major cities ("Berlin-Mitte" -> "Berlin")
        if "-" in low:
            prefix = low.split("-", 1)[0].strip()
            if prefix in _ALIAS_BY_VARIANT or prefix in {
                "berlin", "hamburg", "leipzig", "dresden", "stuttgart", "bremen",
                "dortmund", "essen", "bonn", "mannheim", "karlsruhe", "augsburg",
            }:
                low = prefix
                candidate = candidate.split("-", 1)[0].strip()
        if low.startswith("frankfurt"):
            return "frankfurt", CITY_ALIASES["frankfurt"][0]
        alias_key = _ALIAS_BY_VARIANT.get(low)
        if alias_key:
            return alias_key, CITY_ALIASES[alias_key][0]
        label = candidate if not candidate.islower() and not candidate.isupper() else candidate.title()
        return low, label
    return None


def aggregate_cities(locations: Iterable[str | None], *, limit: int = 80) -> list[dict[str, object]]:
    """Aggregate raw location strings into sorted ``[{key, label, count}]`` entries."""
    counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for loc in locations:
        extracted = extract_city_from_location(loc)
        if extracted is None:
            continue
        key, label = extracted
        counts[key] += 1
        if key not in labels:
            labels[key] = label
    return [
        {"key": key, "label": labels[key], "count": count}
        for key, count in sorted(counts.items(), key=lambda item: (-item[1], labels[item[0]]))[:limit]
    ]


def city_sql_condition(city_keys: Iterable[str]):
    """Build SQLAlchemy filter matching any of the selected canonical city keys."""
    clauses = []
    for raw_key in city_keys:
        key = (raw_key or "").strip().casefold()
        if not key or len(key) > 45:
            continue
        alias = CITY_ALIASES.get(key)
        terms = alias[1] if alias else (key,)
        for term in terms:
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append(and_(Job.location.is_not(None), Job.location.ilike(f"%{escaped}%", escape="\\")))
    if not clauses:
        return None
    return or_(*clauses)
