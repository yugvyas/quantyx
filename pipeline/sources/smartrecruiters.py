"""SmartRecruiters job boards — public Posting API, no auth.

    GET https://api.smartrecruiters.com/v1/companies/{id}/postings?limit=100&offset=0
    GET https://api.smartrecruiters.com/v1/companies/{id}/postings/{postingId}

The list endpoint is paged (`limit` at most 100, `totalFound` gives the
total) and carries no description. The detail endpoint adds the job ad, so it
is fetched only for postings whose title survives the data/AI filter: that
costs one request per relevant role rather than one per open role.

The company identifier is case-sensitive and often not the brand name
(PhonePe is `PHONEPELIMITED`). An unknown identifier returns 200 with an
empty list, never 404, so a typo looks exactly like a board with no jobs.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from pipeline.classify import is_data_ai_role
from pipeline.parsing import looks_remote, parse_iso_date
from pipeline.registry import CompanyRef
from pipeline.schema import Posting, Seniority, Source, html_to_text
from pipeline.sources.base import FetchResult, SourceAdapter, gather_bounded, get_json

log = logging.getLogger(__name__)

API_BASE = "https://api.smartrecruiters.com/v1/companies"
PAGE_SIZE = 100
# A runaway pager is worse than a truncated board: 20 pages is 2,000 roles,
# far beyond any single company in the registry.
MAX_PAGES = 20

# Job-ad sections that describe the role. `companyDescription` is the same
# boilerplate on every posting and would add false skill matches.
DESCRIPTION_SECTIONS = ("jobDescription", "qualifications", "additionalInformation")


def _location(raw: dict[str, Any]) -> str | None:
    loc = raw.get("location") or {}
    full = loc.get("fullLocation")
    if full:
        return str(full)
    parts = [loc.get("city"), loc.get("region"), loc.get("country")]
    joined = ", ".join(str(p) for p in parts if p)
    return joined or None


def _description(raw: dict[str, Any]) -> str | None:
    sections = ((raw.get("jobAd") or {}).get("sections")) or {}
    chunks = []
    for key in DESCRIPTION_SECTIONS:
        section = sections.get(key) or {}
        text = html_to_text(section.get("text"))
        if text:
            chunks.append(text)
    return "\n\n".join(chunks) or None


def parse_job(raw: dict[str, Any], company: CompanyRef) -> Posting | None:
    """Normalize one SmartRecruiters posting (list item or detail object).

    The detail object is a superset of the list item, so one parser serves
    both; only the detail carries `jobAd`, and hence a description.
    """
    job_id = raw.get("id")
    title = raw.get("name")
    if not job_id or not title:
        return None

    if str(raw.get("visibility", "PUBLIC")).upper() != "PUBLIC":
        return None

    location = _location(raw)
    loc = raw.get("location") or {}

    url = (
        raw.get("postingUrl") or f"https://jobs.smartrecruiters.com/{company.slug}/{job_id}"
    )

    # experienceLevel "internship" is the employer saying so; trust it over
    # the title heuristic, as with Ashby's employmentType.
    seniority = Seniority.UNKNOWN
    level = str((raw.get("experienceLevel") or {}).get("id", "")).strip().lower()
    if level == "internship":
        seniority = Seniority.INTERN

    # The public Posting API exposes no structured salary, so compensation
    # stays null rather than being guessed from prose.
    return Posting(
        source=Source.SMARTRECRUITERS,
        posting_id=str(job_id),
        title=str(title),
        company=company.company,
        url=str(url),
        location=location,
        is_remote=bool(loc.get("remote")) or looks_remote(location, title),
        posted_date=parse_iso_date(raw.get("releasedDate")),
        description=_description(raw),
        seniority=seniority,
    )


class SmartRecruitersSource(SourceAdapter):
    name = Source.SMARTRECRUITERS.value

    def __init__(self, companies: list[CompanyRef], concurrency: int = 5) -> None:
        self.companies = companies
        self.concurrency = concurrency

    async def _list_postings(
        self, client: httpx.AsyncClient, company: CompanyRef
    ) -> list[dict[str, Any]]:
        postings: list[dict[str, Any]] = []
        for page in range(MAX_PAGES):
            payload = await get_json(
                client,
                f"{API_BASE}/{company.slug}/postings",
                params={"limit": PAGE_SIZE, "offset": page * PAGE_SIZE},
            )
            content = list((payload or {}).get("content") or [])
            postings.extend(content)
            total = int((payload or {}).get("totalFound") or 0)
            if not content or len(postings) >= total:
                break
        return postings

    async def _with_detail(
        self, client: httpx.AsyncClient, company: CompanyRef, item: dict[str, Any]
    ) -> dict[str, Any]:
        """Return the detail object, or the list item if the detail is gone."""
        detail = await get_json(
            client, f"{API_BASE}/{company.slug}/postings/{item['id']}", allow_404=True
        )
        return detail if isinstance(detail, dict) else item

    async def _fetch_board(
        self, client: httpx.AsyncClient, company: CompanyRef
    ) -> list[dict[str, Any]]:
        listed = await self._list_postings(client, company)
        relevant = [
            item
            for item in listed
            if item.get("id") and is_data_ai_role(item.get("name") or "")
        ]
        details = await gather_bounded(
            (self._with_detail(client, company, item) for item in relevant),
            limit=self.concurrency,
        )
        jobs: list[dict[str, Any]] = []
        for item, detail in zip(relevant, details, strict=True):
            if isinstance(detail, BaseException):
                log.warning(
                    "smartrecruiters %s/%s: detail failed, keeping list item: %s",
                    company.slug,
                    item.get("id"),
                    detail,
                )
                jobs.append(item)
            else:
                jobs.append(detail)
        return jobs

    async def fetch(self, client: httpx.AsyncClient) -> FetchResult:
        result = FetchResult(source=self.name)
        if not self.companies:
            return result

        outcomes = await gather_bounded(
            (self._fetch_board(client, company) for company in self.companies),
            limit=self.concurrency,
        )

        for company, jobs in zip(self.companies, outcomes, strict=True):
            if isinstance(jobs, BaseException):
                result.errors.append(f"{company.slug}: {jobs}")
                continue
            if not jobs:
                # Indistinguishable from an unknown identifier; see module doc.
                log.info("smartrecruiters %s: no relevant postings", company.slug)
            for raw in jobs:
                try:
                    posting = parse_job(raw, company)
                except Exception as exc:
                    log.warning(
                        "smartrecruiters %s: unparseable job: %s", company.slug, exc
                    )
                    continue
                if posting is not None:
                    result.postings.append(posting)

        return result
