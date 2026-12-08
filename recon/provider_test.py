"""By-hand test of Workday job DATABASES on Apify (lane "apify-test", GitHub Actions only): one small,
capped run each for the top Workday companies (config/workday_top.csv), US software titles. Never an
actor that scrapes Workday live or through proxies: that would be getting around Workday's block.

Prints the run's cost and counts only (logs are public; the token is never printed). The jobs go to
apify-results/<actor>.json, uploaded as a short-lived workflow artifact for the spot check.

    APIFY_TOKEN    GitHub secret
"""
import asyncio
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx

from recon.sources.jobspipe import load_top

API = "https://api.apify.com/v2"
OUT = Path("apify-results")
DAYS = 30
SINCE = (date.today() - timedelta(days=DAYS)).isoformat()
TITLES_OUT = ["Senior", "Sr", "Staff", "Principal", "Lead", "Manager", "Director", "Intern", "Architect"]


def runs(top: list[dict]) -> dict[str, tuple[dict, int, float]]:
    """actor -> (input, most jobs, most dollars). Both stay under $1 together."""
    names = [n for r in top for n in r["names"]]
    return {
        # Fantastic.jobs: a database of Workday postings; no date filter (we count the last 30 days);
        # 200 jobs is its minimum run, $0.002 a job on Apify's free plan
        "fantastic-jobs~workday-jobs-api": ({
            "limit": 200, "organizationSearch": [f"{n}:*" for n in names],
            "titleSearch": ["Software:*", "Developer:*", "Full Stack:*", "Fullstack:*", "Cloud Engineer:*"],
            "titleExclusionSearch": TITLES_OUT, "locationSearch": ["United States"], "descriptionType": "text",
        }, 200, 0.45),
        # jobo.world: a database of Workday postings checked daily; $0.004 a job on the free plan, so 100
        "jobo.world~workday-jobs-scraper-api": ({
            "queries": ["Software Engineer", "Software Developer", "Developer", "Full Stack Engineer", "Cloud Engineer"],
            "locations": ["United States"], "companies_include": names, "posted_after": SINCE,
            "page_size": 100, "description_format": "markdown",
        }, 100, 0.45),
    }


def career_run(top: list[dict]) -> dict[str, tuple[dict, int, float]]:
    """Fantastic.jobs' Career Site Job Listing API: only jobs indexed in the time window are returned
    and billed ($0.012 a job + $0.01 a start on Apify's free plan). One week of new Workday jobs, at
    most 35 (under $0.45)."""
    names = [n for r in top for n in r["names"]]
    return {"fantastic-jobs~career-site-job-listing-api": ({
        "timeRange": "7d", "limit": 35, "ats": ["workday"], "organizationSearch": [f"{n}:*" for n in names],
        "titleSearch": ["Software:*", "Developer:*", "Full Stack:*", "Fullstack:*", "Cloud Engineer:*"],
        "titleExclusionSearch": TITLES_OUT, "locationSearch": ["United States"],
        "aiExperienceLevelFilter": ["0-2", "2-5"], "descriptionType": "text",
    }, 35, 0.45)}


def long_list_run(top: list[dict]) -> dict[str, tuple[dict, int, float]]:
    """Does organizationSearch read a long list? The newest companies first, the known ones last: jobs from
    the end of the list (Nvidia, Snap, HP Inc.) mean the whole list counted. 7 days, 15 jobs (under $0.20)."""
    from recon.sources import fantastic
    names = [n for r in reversed(top) for n in r["names"]]
    return {fantastic.ACTOR: (fantastic.query(names) | {"timeRange": "7d", "limit": 15}, 15, 0.20)}


async def run(client: httpx.AsyncClient, actor: str, body: dict, items: int, dollars: float) -> dict:
    """Start the actor with Apify's own caps (maxItems, maxTotalChargeUsd), wait, return the run and jobs."""
    r = await client.post(f"{API}/acts/{actor}/runs", json=body,
                          params={"maxItems": items, "maxTotalChargeUsd": dollars, "memory": 1024, "waitForFinish": 60})
    r.raise_for_status()
    run = r.json()["data"]
    for _ in range(40):   # up to ~10 more minutes
        if run["status"] not in ("READY", "RUNNING"):
            break
        r = await client.get(f"{API}/actor-runs/{run['id']}", params={"waitForFinish": 15})
        r.raise_for_status()
        run = r.json()["data"]
    jobs = []
    if run.get("defaultDatasetId"):
        r = await client.get(f"{API}/datasets/{run['defaultDatasetId']}/items", params={"clean": 1, "limit": items})
        r.raise_for_status()
        jobs = r.json()
    return {"status": run["status"], "usd": run.get("usageTotalUsd"), "charged": run.get("chargedEventCounts"),
            "jobs": jobs}


async def costs(client: httpx.AsyncClient):
    """What the latest runs and this month actually cost (charges can post a little after a run ends)."""
    r = await client.get(f"{API}/actor-runs", params={"desc": 1, "limit": 5})
    r.raise_for_status()
    for run in r.json()["data"]["items"]:
        r2 = await client.get(f"{API}/actor-runs/{run['id']}")
        r2.raise_for_status()
        d = r2.json()["data"]
        print(f"run {d['startedAt'][:16]} {d.get('actId')}: {d['status']}, usage ${d.get('usageTotalUsd')},"
              f" charged events {d.get('chargedEventCounts')}, pricing {(d.get('pricingInfo') or {}).get('pricingModel')}")
    r = await client.get(f"{API}/users/me/usage/monthly")
    if r.status_code == 200:
        u = r.json()["data"]
        print(f"this month: ${u.get('totalUsageCreditsUsdAfterVolumeDiscount') or u.get('totalUsageCreditsUsdBeforeVolumeDiscount')}"
              f" of Apify usage")
    r = await client.get(f"{API}/users/me/limits")
    if r.status_code == 200:
        c = r.json()["data"].get("current", {})
        print(f"limits: monthly usage so far ${c.get('monthlyUsageUsd')}")


async def main() -> int:
    token = os.environ.get("APIFY_TOKEN")
    if not token:
        print("APIFY_TOKEN is not set")
        return 1
    if "--costs" in sys.argv:
        async with httpx.AsyncClient(timeout=60, headers={"Authorization": f"Bearer {token}"}) as client:
            await costs(client)
        return 0
    OUT.mkdir(exist_ok=True)
    top = load_top()
    async with httpx.AsyncClient(timeout=120, headers={"Authorization": f"Bearer {token}"}) as client:
        plan = (career_run(top) if "--career" in sys.argv else
                long_list_run(load_top(provider="fantastic")) if "--long-list" in sys.argv else runs(top))
        for actor, (body, items, dollars) in plan.items():
            try:
                res = await run(client, actor, body, items, dollars)
            except httpx.HTTPStatusError as e:   # status only: the URL carries no token, the body might
                print(f"{actor}: HTTP {e.response.status_code}")
                continue
            (OUT / f"{actor}.json").write_text(json.dumps(res["jobs"]))
            print(f"{actor}: {res['status']}, {len(res['jobs'])} jobs, cost ${res['usd']} (charged: {res['charged']})")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
