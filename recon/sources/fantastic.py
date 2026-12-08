"""Fantastic.jobs' Career Site Job Listing API on Apify: a database of company career-site postings.
Recon asks it, once a day, for the Workday postings of your top Workday companies (config/workday_top.csv)
indexed in the last 24 hours, while Workday's own API shows Recon a Security Check page. Recon never
calls Workday here, and never uses an actor that scrapes Workday live or through proxies.

Billing (Apify free plan, Dec 2026): $0.012 per job returned + $0.01 per run start (1 GB). Only jobs
indexed in the window come back, so a daily run pays for that day's new jobs only. Measured: ~8 a day
for the first 19 companies; the 25 in config/workday_top.csv (provider fantastic) were picked by value
(applications, Best bets, entry/SWE II matches, H-1B filings) until the expected cost reached ~$4 a
month (~10 a day, $3.97). One run reads the whole list (tested Dec 8: jobs from positions 1-23 of 25).
Budget: before each run Recon reads this month's Apify usage; at BUDGET_USD it doesn't run, and each run
is capped (maxTotalChargeUsd) at what's left.

    APIFY_TOKEN    GitHub secret. Unset: does nothing
companies.csv row: "Fantastic.jobs (Workday)",fantastic,top,2
"""
import os
from datetime import datetime, timezone

import httpx

from recon.models import Job
from recon.sources.jobspipe import load_top, owner
from recon.sources.workday import link_id

API = "https://api.apify.com/v2"
ACTOR = "fantastic-jobs~career-site-job-listing-api"
RUN_HOUR = 12          # UTC: the first 1-2 lane run after it asks for the last 24 hours
LIMIT = 40             # jobs a run at most (a busy day had ~11)
JOB_USD, START_USD = 0.012, 0.01
BUDGET_USD = 4.50      # this month's Apify usage at which Recon stops asking
WAIT = 300             # seconds Apify waits for a synchronous run
TITLES = ["Software:*", "Developer:*", "Full Stack:*", "Fullstack:*", "Cloud Engineer:*"]
TITLES_OUT = ["Senior", "Sr", "Staff", "Principal", "Lead", "Manager", "Director", "Intern", "Architect"]


def token() -> str | None:
    return os.environ.get("APIFY_TOKEN") or None


def query(names: list[str]) -> dict:
    """New Workday postings at these companies, US, engineering titles, 0-5 years (Fantastic's AI level)."""
    return {"timeRange": "24h", "limit": LIMIT, "ats": ["workday"], "organizationSearch": [f"{n}:*" for n in names],
            "titleSearch": TITLES, "titleExclusionSearch": TITLES_OUT, "locationSearch": ["United States"],
            "aiExperienceLevelFilter": ["0-2", "2-5"], "descriptionType": "text"}


def to_job(item: dict, top: list[dict], tiers: dict[str, int]) -> Job:
    """A Fantastic.jobs posting -> Job, with the Workday scan's own ID when the link is a Workday job page."""
    url = item.get("url") or ""
    found = link_id(url)
    row = owner(item.get("organization") or "", top)
    company = row["company"] if row else (item.get("organization") or "")
    return Job(
        job_id=found[0] if found else f"fantastic:{item.get('id')}",
        company=company,
        title=item.get("title") or "",
        location="; ".join(item.get("locations_derived") or []),   # "Sunnyvale, California, United States"
        url=url,
        posted_at=item.get("date_posted"),
        source="workday" if found else "fantastic",
        tier=min(2, tiers.get(company, 2)),   # your top Workday companies
        description=item.get("description_text") or "",
        via="provider")


async def month_usage(client: httpx.AsyncClient) -> float:
    r = await client.get(f"{API}/users/me/limits", headers={"Authorization": f"Bearer {token()}"})
    r.raise_for_status()
    return float(r.json()["data"]["current"]["monthlyUsageUsd"] or 0)


def cap(used: float) -> float:
    """What this run may spend: a full run, or what's left of the month's budget (0: don't run)."""
    left = round(BUDGET_USD - used, 2)
    full = round(LIMIT * JOB_USD + START_USD, 2)
    return 0 if left < JOB_USD + START_USD else min(full, left)


async def fetch(client: httpx.AsyncClient, company: dict) -> list[Job]:
    """company: its companies.csv row plus, from main, known (job IDs already saved)."""
    company["partial"] = True   # new postings, not a whole board: never used to auto-close
    if not token():
        return []
    from recon import chores, main   # main imports this; main.Store: the run's own database
    t = datetime.now(timezone.utc)
    store = main.Store(url=os.environ.get("DATABASE_URL"))
    try:
        if not store.claim("fantastic", chores.day_start(t, RUN_HOUR).isoformat(timespec="seconds"),
                           t.isoformat(timespec="seconds")):
            return []   # today's run is done (or not due yet)
    finally:
        store.close()
    used = await month_usage(client)
    if not (dollars := cap(used)):
        print(f"Fantastic.jobs: skipped, this month's Apify usage ${used:.2f} reached the ${BUDGET_USD:.2f} budget")
        return []
    top = load_top(provider="fantastic")
    r = await client.post(f"{API}/acts/{ACTOR}/run-sync-get-dataset-items",
                          json=query([n for row in top for n in row["names"]]),
                          params={"maxItems": LIMIT, "maxTotalChargeUsd": dollars, "memory": 1024, "clean": 1},
                          headers={"Authorization": f"Bearer {token()}"}, timeout=WAIT + 15)
    r.raise_for_status()
    tiers = {c["company"]: int(c["tier"]) for c in main.load_companies()}
    jobs = {j.job_id: j for j in (to_job(i, top, tiers) for i in r.json())}
    new = [j for j in jobs.values() if j.job_id not in company.get("known", ())]
    print(f"Fantastic.jobs: {len(jobs)} postings, {len(new)} not seen before; Apify this month before the run"
          f" ${used:.2f} of ${BUDGET_USD:.2f}, this run at most ${dollars:.2f}")
    return new
