"""SmartRecruiters adapter and registry-check tests.

Network is replaced by httpx.MockTransport serving the real fixture, so the
paging, the relevance-gated detail fetch and the validator's empty-board rule
are exercised without touching the live API.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import date

import httpx
import pytest

from pipeline import validate_registry
from pipeline.registry import CompanyRef
from pipeline.schema import Posting, Seniority, Source
from pipeline.sources import smartrecruiters
from pipeline.sources.smartrecruiters import SmartRecruitersSource

DATA_JOB_ID = "1000000000003993"  # Data Scientist (3-5 years)
OTHER_JOB_ID = "1000000000008540"  # Senior Manager, Consumer Payments Compliance


@pytest.fixture
def phonepe():
    return CompanyRef(
        company="PhonePe", ats="smartrecruiters", slug="PHONEPELIMITED", hq_country="IN"
    )


def _list_item(payload, job_id):
    return next(j for j in payload["list"]["content"] if j["id"] == job_id)


def _run(coro):
    return asyncio.run(coro)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --------------------------------------------------------------------------
# parse_job
# --------------------------------------------------------------------------


def test_parses_real_detail_payload(smartrecruiters_payload, phonepe):
    posting = smartrecruiters.parse_job(smartrecruiters_payload["detail"], phonepe)

    assert isinstance(posting, Posting)
    assert posting.source is Source.SMARTRECRUITERS
    assert posting.posting_id == DATA_JOB_ID
    assert posting.company == "PhonePe"
    assert posting.location == "Bengaluru, Karnataka, India"
    assert posting.url.startswith("https://jobs.smartrecruiters.com/PHONEPELIMITED/")
    assert isinstance(posting.posted_date, date)
    assert posting.key == f"smartrecruiters:{DATA_JOB_ID}"


def test_description_is_role_text_without_company_boilerplate(
    smartrecruiters_payload, phonepe
):
    posting = smartrecruiters.parse_job(smartrecruiters_payload["detail"], phonepe)
    assert posting.description
    assert "<p>" not in posting.description
    assert "&amp;" not in posting.description
    company_blurb = smartrecruiters_payload["detail"]["jobAd"]["sections"][
        "companyDescription"
    ]["text"]
    assert "Formerly PhonePe Private Limited" in company_blurb
    assert "Formerly PhonePe Private Limited" not in posting.description


def test_list_item_parses_without_description(smartrecruiters_payload, phonepe):
    item = _list_item(smartrecruiters_payload, OTHER_JOB_ID)
    posting = smartrecruiters.parse_job(item, phonepe)

    assert posting.description is None
    # No postingUrl on list items: the URL is built from the identifier.
    assert posting.url == f"https://jobs.smartrecruiters.com/PHONEPELIMITED/{OTHER_JOB_ID}"


def test_internship_experience_level_wins(smartrecruiters_payload, phonepe):
    raw = copy.deepcopy(smartrecruiters_payload["detail"])
    raw["experienceLevel"] = {"id": "internship", "label": "Internship"}
    assert smartrecruiters.parse_job(raw, phonepe).seniority is Seniority.INTERN


def test_remote_flag_is_honoured(smartrecruiters_payload, phonepe):
    raw = copy.deepcopy(smartrecruiters_payload["detail"])
    raw["location"]["remote"] = True
    assert smartrecruiters.parse_job(raw, phonepe).is_remote is True


def test_non_public_and_nameless_postings_are_skipped(smartrecruiters_payload, phonepe):
    raw = copy.deepcopy(smartrecruiters_payload["detail"])
    raw["visibility"] = "INTERNAL"
    assert smartrecruiters.parse_job(raw, phonepe) is None
    assert smartrecruiters.parse_job({"id": "1", "name": ""}, phonepe) is None


# --------------------------------------------------------------------------
# SmartRecruitersSource.fetch
# --------------------------------------------------------------------------


def _board_handler(payload, *, total=None, pages=None, seen=None):
    """Serve the fixture: list pages, and the detail for the data role."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url)
        path = request.url.path
        if path.endswith("/postings"):
            offset = int(request.url.params.get("offset", 0))
            body = copy.deepcopy(payload["list"])
            if pages is not None:
                body["content"] = pages.get(offset, [])
            if total is not None:
                body["totalFound"] = total
            return httpx.Response(200, json=body)
        if path.endswith(f"/postings/{DATA_JOB_ID}"):
            return httpx.Response(200, json=payload["detail"])
        return httpx.Response(404, json={})

    return handler


def test_fetch_gets_detail_only_for_data_roles(smartrecruiters_payload, phonepe):
    seen: list[httpx.URL] = []
    handler = _board_handler(smartrecruiters_payload, total=2, seen=seen)

    async def go():
        async with _client(handler) as client:
            return await SmartRecruitersSource([phonepe]).fetch(client)

    result = _run(go())

    assert result.ok
    assert [p.posting_id for p in result.postings] == [DATA_JOB_ID]
    assert result.postings[0].description  # came from the detail call
    detail_calls = [u for u in seen if not u.path.endswith("/postings")]
    assert [u.path.rsplit("/", 1)[-1] for u in detail_calls] == [DATA_JOB_ID]


def test_fetch_pages_until_total_found(smartrecruiters_payload, phonepe):
    data_item = _list_item(smartrecruiters_payload, DATA_JOB_ID)
    other_item = _list_item(smartrecruiters_payload, OTHER_JOB_ID)
    pages = {
        0: [other_item] * smartrecruiters.PAGE_SIZE,
        smartrecruiters.PAGE_SIZE: [data_item],
    }
    seen: list[httpx.URL] = []
    handler = _board_handler(
        smartrecruiters_payload, total=smartrecruiters.PAGE_SIZE + 1, pages=pages, seen=seen
    )

    async def go():
        async with _client(handler) as client:
            return await SmartRecruitersSource([phonepe]).fetch(client)

    result = _run(go())

    list_calls = [u for u in seen if u.path.endswith("/postings")]
    assert len(list_calls) == 2
    assert [p.posting_id for p in result.postings] == [DATA_JOB_ID]


def test_fetch_keeps_list_item_when_detail_is_gone(smartrecruiters_payload, phonepe):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/postings"):
            body = copy.deepcopy(smartrecruiters_payload["list"])
            body["totalFound"] = 2
            return httpx.Response(200, json=body)
        return httpx.Response(404, json={})

    async def go():
        async with _client(handler) as client:
            return await SmartRecruitersSource([phonepe]).fetch(client)

    result = _run(go())

    assert [p.posting_id for p in result.postings] == [DATA_JOB_ID]
    assert result.postings[0].description is None


# --------------------------------------------------------------------------
# validate_registry.check
# --------------------------------------------------------------------------


def _check(phonepe, body):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/companies/PHONEPELIMITED/postings"
        return httpx.Response(200, json=body)

    async def go():
        async with _client(handler) as client:
            return await validate_registry.check(client, phonepe)

    return _run(go())


def test_check_counts_total_found_not_page_length(smartrecruiters_payload, phonepe):
    body = copy.deepcopy(smartrecruiters_payload["list"])
    body["totalFound"] = 180
    result = _check(phonepe, body)
    assert result.status == validate_registry.STATUS_OK
    assert result.job_count == 180


def test_check_reports_empty_board_as_missing(phonepe):
    # What the API returns for an identifier that does not exist.
    result = _check(phonepe, {"offset": 0, "limit": 1, "totalFound": 0, "content": []})
    assert result.status == validate_registry.STATUS_MISSING
    assert not result.healthy
