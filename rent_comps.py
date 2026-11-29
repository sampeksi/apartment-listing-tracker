#!/usr/bin/env python3
"""Rent-comp estimation from a sibling rental-listing site's public search API.

Same anonymous-POST shape as the sale-listing search, just under a different
subdomain/path and with rental-specific fields (searchRent instead of
searchPrice, etc.) - confirmed working with no auth needed.

RENTAL_SITE_BASE_URL is not hardcoded, same reasoning as LISTING_SITE_BASE_URL
in fetch_listings.py: it's the same company as the sale-listing site, so the
same de-branding applies.

Comp matching is adaptive: start at city + room count (the same granularity
the business search criteria already uses - no district-level narrowing
needed here, unlike the hobby pipeline), and if that yields too few comps
(sparse markets in the smaller towns), widen to the whole configured city
cluster before giving up. Sample size is always reported alongside the
aggregate, so a thin sample doesn't get presented with false confidence.

The blended comp above mixes different conditions and construction eras
together. Real evidence (two independent Alma Insights rent-model
breakdowns) shows construction year matters a lot more to rent than overall
condition - both examples were pre-1980 buildings with an 11-12% negative
rent impact from CONSTRUCTION_YEAR, while CONDITION was negligible or
absent entirely. So estimate_rent_by_era() (pre_1980/1980_2000/2000_plus
buckets, via the same yearMin/yearMax filters the sale search already
supported) is the primary stratified fallback; estimate_rent_by_condition()
is kept too but only as a secondary cross-check, not the main driver.

Both run the same underlying bucketing, now three geographic tiers deep:
district (client-side filtered on addressLine2, free - no extra query
beyond the city-level one already needed) -> city -> region, trying each
only if every bucket meets MIN_COMPS there, same tier for every bucket at
once rather than independently - confirmed by testing that independent
widening produces a geography confound (a thin bucket's wider-scope sample
can pull in a pricier/cheaper area than another bucket's narrower-scope
sample, making the comparison compare location, not the bucketed
dimension). District-level often has zero matches at all (confirmed - a
specific neighborhood can have no recent rentals of a given room count),
so it's a bonus tier, not a replacement for city/region. If every bucket
for the apartment's own room count comes back empty, also reports the same
breakdown for an adjacent room count, so there's at least something to
derive a relative adjustment from.
"""
import statistics
from dataclasses import dataclass

import requests

PAGE_SIZE = 100
MIN_COMPS = 5
CONDITIONS = ("GOOD", "SATISFACTORY", "TOLERABLE")
CONDITION_FILTERS = {c: {"overall_conditions": [c]} for c in CONDITIONS}
# inflection points in Finnish housing stock (pre- vs post- major
# renovation-cycle norms), not a fine-grained grid - the two Alma Insights
# examples we have evidence for are both pre-1980 buildings; no evidence
# the construction-year effect is anywhere near as large for newer stock,
# so bucketing finely there would mostly fit noise
ERA_FILTERS = {
    "pre_1980": {"year_max": 1979},
    "1980_2000": {"year_min": 1980, "year_max": 2000},
    "2000_plus": {"year_min": 2001},
}
ROOM_COUNT_ORDER = ["ONE_ROOM", "TWO_ROOMS", "THREE_ROOMS", "FOUR_ROOMS", "FIVE_ROOMS"]
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    })
    return session


def fetch_rental_listings(
    session: requests.Session, cities: list[str], room_count: str, base_url: str,
    overall_conditions: list[str] | None = None,
    year_min: int | None = None, year_max: int | None = None,
) -> list[dict]:
    url = f"{base_url}/distant/swordsman/v3/announcements/rental/search/listpage"
    body = {
        "locationSearchCriteria": {"unclassifiedLocationTerms": cities},
        "lessorType": "ALL",
        "publishingTimeSearchCriteria": "ANY_DAY",
        "propertyType": "RESIDENTIAL",
        "freeTextSearch": "",
        "residentialPropertyTypes": ["APARTMENT_HOUSE"],
        "roomCounts": [room_count],
        "rightOfOccupancy": "NO_LIVING_RIGHT",
        "newBuildingSearchCriteria": "ALL_PROPERTIES",
    }
    if overall_conditions:
        body["overallConditions"] = overall_conditions
    if year_min is not None:
        body["yearMin"] = year_min
    if year_max is not None:
        body["yearMax"] = year_max

    listings = []
    first_result = 0
    while True:
        body["pagination"] = {
            "firstResult": first_result,
            "maxResults": PAGE_SIZE,
            "page": first_result // PAGE_SIZE + 1,
            "sortingOrder": {"property": "PUBLISHED_OR_UPDATED_AT", "direction": "DESC"},
        }
        resp = session.post(url, json=body, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        batch = data.get("announcements", [])
        listings.extend(batch)
        total = data.get("countOfAllResults", 0)
        first_result += len(batch)
        if not batch or first_result >= total:
            break
    return listings


@dataclass
class RentEstimate:
    median_rent: float
    median_rent_per_sqm: float
    sample_size: int
    scope: str  # "district" | "city" | "region" - which geographic tier this was aggregated at

    @property
    def widened_to_region(self) -> bool:
        return self.scope == "region"


def aggregate(listings: list[dict]) -> tuple[float, float, int] | None:
    rents = []
    rents_per_sqm = []
    for listing in listings:
        rent = listing.get("searchRent")
        area = listing.get("area") or listing.get("totalArea")
        if rent is None:
            continue
        rents.append(rent)
        if area:
            rents_per_sqm.append(rent / area)
    if not rents:
        return None
    return (
        statistics.median(rents),
        statistics.median(rents_per_sqm) if rents_per_sqm else 0.0,
        len(rents),
    )


def _filter_by_district(listings: list[dict], district_label: str) -> list[dict]:
    return [l for l in listings if l.get("addressLine2") == district_label]


def _tiered_bucket_aggs(
    session: requests.Session, city: str, room_count: str, all_cities: list[str], base_url: str,
    bucket_filters: dict[str, dict], district_label: str | None = None,
) -> tuple[str, dict]:
    """(scope, {label: agg_or_None}) - tries district (if a label is given,
    client-side filtered on addressLine2 - free, no extra query beyond the
    city-level one already needed) -> city -> region, using the first tier
    where EVERY bucket meets MIN_COMPS there. Never mixes tiers across
    buckets - see module docstring for why that would confound the
    bucketed dimension (condition/era) with geography."""
    city_listings_by_bucket = {
        label: fetch_rental_listings(session, [city], room_count, base_url, **filters)
        for label, filters in bucket_filters.items()
    }

    if district_label:
        district_aggs = {
            label: aggregate(_filter_by_district(listings, district_label))
            for label, listings in city_listings_by_bucket.items()
        }
        if all(agg and agg[2] >= MIN_COMPS for agg in district_aggs.values()):
            return "district", district_aggs

    city_aggs = {label: aggregate(listings) for label, listings in city_listings_by_bucket.items()}
    if all(agg and agg[2] >= MIN_COMPS for agg in city_aggs.values()):
        return "city", city_aggs

    region_aggs = {
        label: aggregate(fetch_rental_listings(session, all_cities, room_count, base_url, **filters))
        for label, filters in bucket_filters.items()
    }
    return "region", region_aggs


def _widened_estimate(
    session: requests.Session, city: str, room_count: str, all_cities: list[str], base_url: str,
    overall_conditions: list[str] | None = None, district_label: str | None = None,
) -> RentEstimate | None:
    filters = {"overall_conditions": overall_conditions} if overall_conditions else {}
    scope, aggs = _tiered_bucket_aggs(
        session, city, room_count, all_cities, base_url, {"only": filters}, district_label
    )
    agg = aggs["only"]
    if not agg:
        return None
    rent, rent_per_sqm, n = agg
    return RentEstimate(rent, rent_per_sqm, n, scope=scope)


def estimate_rent(
    session: requests.Session, city: str, room_count: str, all_cities: list[str], base_url: str,
    district_label: str | None = None,
) -> RentEstimate | None:
    return _widened_estimate(session, city, room_count, all_cities, base_url, district_label=district_label)


def _bucketed_estimates(
    session: requests.Session, city: str, room_count: str, all_cities: list[str], base_url: str,
    bucket_filters: dict[str, dict], district_label: str | None = None,
) -> dict:
    scope, aggs = _tiered_bucket_aggs(
        session, city, room_count, all_cities, base_url, bucket_filters, district_label
    )
    return {
        label: (RentEstimate(agg[0], agg[1], agg[2], scope=scope) if agg and agg[2] >= MIN_COMPS else None)
        for label, agg in aggs.items()
    }


def _adjacent_room_count(room_count: str) -> str | None:
    if room_count not in ROOM_COUNT_ORDER:
        return None
    idx = ROOM_COUNT_ORDER.index(room_count)
    for candidate_idx in (idx - 1, idx + 1):
        if 0 <= candidate_idx < len(ROOM_COUNT_ORDER):
            return ROOM_COUNT_ORDER[candidate_idx]
    return None


def _bucketed_estimate_with_fallback(
    session: requests.Session, city: str, room_count: str, all_cities: list[str], base_url: str,
    bucket_filters: dict[str, dict], subject_bucket: str | None, district_label: str | None = None,
) -> dict:
    """Bucketed comps for room_count. If the bucket matching the subject's
    own value has no data (or, with no known subject value, if no bucket
    has any data), also returns the same breakdown for an adjacent room
    count - not a substitute, just enough to derive a relative adjustment
    from a bigger sample rather than having nothing at all."""
    primary = _bucketed_estimates(session, city, room_count, all_cities, base_url, bucket_filters, district_label)

    have_enough = primary.get(subject_bucket) if subject_bucket else any(primary.values())
    if have_enough:
        return {"roomCount": room_count, "estimates": primary, "fallbackRoomCount": None, "fallbackEstimates": None}

    fallback_room_count = _adjacent_room_count(room_count)
    fallback_estimates = (
        _bucketed_estimates(session, city, fallback_room_count, all_cities, base_url, bucket_filters, district_label)
        if fallback_room_count else None
    )
    return {
        "roomCount": room_count,
        "estimates": primary,
        "fallbackRoomCount": fallback_room_count,
        "fallbackEstimates": fallback_estimates,
    }


def estimate_rent_by_condition(
    session: requests.Session, city: str, room_count: str, all_cities: list[str], base_url: str,
    subject_condition: str | None = None, district_label: str | None = None,
) -> dict:
    """GOOD/SATISFACTORY/TOLERABLE rent estimates for room_count. A listing's
    condition is inferred purely from which of the three queries returned
    its friendlyId - no per-listing detail fetch needed. Secondary signal
    only now - see estimate_rent_by_era(), which the evidence favors."""
    return _bucketed_estimate_with_fallback(
        session, city, room_count, all_cities, base_url, CONDITION_FILTERS, subject_condition, district_label
    )


def era_bucket_for_year(construction_year: int | None) -> str | None:
    if construction_year is None:
        return None
    if construction_year <= 1979:
        return "pre_1980"
    if construction_year <= 2000:
        return "1980_2000"
    return "2000_plus"


def estimate_rent_by_era(
    session: requests.Session, city: str, room_count: str, all_cities: list[str], base_url: str,
    subject_construction_year: int | None = None, district_label: str | None = None,
) -> dict:
    """pre_1980/1980_2000/2000_plus rent estimates for room_count - the
    primary stratified fallback (see module docstring for why era beats
    condition as a rent predictor)."""
    return _bucketed_estimate_with_fallback(
        session, city, room_count, all_cities, base_url,
        ERA_FILTERS, era_bucket_for_year(subject_construction_year), district_label,
    )
