"""JobsPipe (jobspipe.dev): a job database that collects company career sites, Workday among them.
Recon asks it for the Workday jobs of your top Workday companies (config/workday_top.csv) while
Workday's own API shows Recon a Security Check page. Recon never calls Workday here: JobsPipe's
copy is the source.

Billing: one credit per job returned, once per calendar month (UTC); a job already paid for this
month is free and requests themselves cost nothing. The free plan is a one-time 1,000 credits, 25 jobs
per request, no card: when it runs out JobsPipe answers 402 and Recon just stops asking (nothing paid
can start by itself). Each poll uses delta_cursor, so only jobs new since the last poll are bought.

    JOBSPIPE_API_KEY            GitHub secret (and local env file for --estimate). Unset: does nothing
    python -m recon.sources.jobspipe --estimate
        free (JobsPipe's export estimate costs no credits): how many jobs a month the top companies
        and all Workday companies would cost, and what that is on each plan

companies.csv row: "JobsPipe (Workday)",jobspipe,top,2.
"""
import argparse
import asyncio
import csv
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

from recon.filters import with_country
from recon.models import Job
from recon.sources.workday import WORKDAY_HOST
from recon.sources.workday_alerts import JOB_PATH
from recon.text import strip_html

API = "https://api.jobspipe.dev/v1"
TOP = Path(__file__).parent.parent.parent / "config" / "workday_top.csv"
EVERY_HOURS = 3          # one poll per 3-hour slot, whichever 1-2 lane run gets there first
PAGE = 25                # the free plan's page size (and the most one request can cost)
MAX_CREDITS = 100        # per poll: a burst of new postings can't spend the free credits at once
NEW_DAYS = 7             # first poll (no cursor yet): postings from the last week only; new jobs only
CURSOR = "jobspipe-cursor"   # state row: next_delta_cursor from the last complete poll
# What the title rules (recon/filters.py) could keep, so credits go to jobs Recon might match.
# JobsPipe matches "contains"; filters.classify still has the final word on every job.
TITLE_OR = ["software", "developer", "full stack", "fullstack", "full-stack", "backend", "back end", "back-end",
            "frontend", "front end", "front-end", "cloud", "platform engineer", "infrastructure engineer",
            "forward deployed", "applied ai", "devops", "site reliability", "sre", "swe", "sde"]
TITLE_NOT = ["senior", "sr.", "sr ", "staff", "principal", "lead", "manager", "director", "architect", "intern",
             "co-op", "vice president", "distinguished", "head of"]
# plans (jobspipe.dev/pricing.md, Dec 2026): name, $/month, credits/month
PLANS = [("Free", 0, 1000), ("Seeker", 19.60, 10_000), ("Builder", 49, 25_000), ("Growth", 149, 100_000)]


class OutOfCredits(Exception):
    pass


def key() -> str | None:
    return os.environ.get("JOBSPIPE_API_KEY") or None


def load_top(path: Path = TOP) -> list[dict]:
    """company (Recon's name), names (how JobsPipe may write it, |-separated; blank: the company)."""
    with open(path) as f:
        return [dict(r, names=[n for n in (r.get("names") or "").split("|") if n] or [r["company"]])
                for r in csv.DictReader(f)]


def query(names: list[str]) -> dict:
    """The search: Workday postings in the US at these companies, engineering-ish titles."""
    return {"source_or": ["workday"], "job_country_code_or": ["US"], "company_name_or": names,
            "job_title_or": TITLE_OR, "job_title_not": TITLE_NOT}


def owner(company: str, top: list[dict]) -> dict | None:
    """The top-companies row JobsPipe's company name belongs to (same normalising idea as its own)."""
    norm = lambda s: " ".join("".join(ch if ch.isalnum() else " " for ch in s.lower()).split())
    c = norm(company)
    for row in top:
        for n in map(norm, row["names"]):
            if c == n or c.startswith(n + " "):
                return row
    return None


def to_job(item: dict, top: list[dict], tiers: dict[str, int]) -> Job:
    """A JobsPipe posting -> Job. A Workday link gives the Workday scan's own ID (workday:<tenant>:<req>),
    so it is the same job when Workday answers again."""
    url = item.get("url") or item.get("source_url") or ""
    u = urlparse(url)
    m = JOB_PATH.match(u.path) if WORKDAY_HOST.search(u.hostname or "") else None
    row = owner(item.get("company") or "", top)
    company = row["company"] if row else (item.get("company") or "")
    return Job(
        job_id=f"workday:{u.hostname.split('.')[0].lower()}:{m['req']}" if m else f"jobspipe:{item['id']}",
        company=company,
        title=item.get("job_title") or "",
        location=with_country(item.get("location") or "", item.get("country")   # the sandbox leaves it empty
                              or ("United States" if item.get("country_code") == "US" else None)),
        url=url,
        posted_at=item.get("date_posted"),
        source="workday" if m else "jobspipe",
        tier=min(2, tiers.get(company, 2)),   # your top Workday companies
        description=strip_html(item.get("description")),
        via="provider")


async def search(client: httpx.AsyncClient, body: dict) -> dict:
    r = await client.post(f"{API}/jobs/search", json=body, headers={"Authorization": f"Bearer {key()}"})
    if r.status_code == 402:
        raise OutOfCredits(r.text[:200])
    r.raise_for_status()
    return r.json()


async def poll(client: httpx.AsyncClient, names: list[str], cursor: str | None) -> tuple[list[dict], str | None, dict]:
    """One poll: every page of what's new since `cursor` (first poll: the last NEW_DAYS days), at most
    MAX_CREDITS credits. Returns (postings, the cursor for next time, the last page's metadata). The
    cursor only moves on after a complete poll: a poll cut short is asked again next time (jobs
    already paid this month cost nothing then)."""
    body = query(names) | {"limit": PAGE} | ({"delta_cursor": cursor} if cursor else {"posted_at_max_age_days": NEW_DAYS})
    items, spent, page_cursor = [], 0, None
    while True:
        data = await search(client, body | ({"cursor": page_cursor} if page_cursor else {}))
        meta = data.get("metadata") or {}
        if meta.get("delta_delayed"):   # JobsPipe can't answer this delta right now: ask next time
            return items, cursor, meta
        items += data.get("data") or []
        spent += meta.get("credits_charged") or 0
        page_cursor = meta.get("next_cursor")
        if not page_cursor:
            return items, meta.get("next_delta_cursor") or cursor, meta
        if spent >= MAX_CREDITS:
            return items, cursor, meta


def due(store, t: datetime) -> bool:
    from recon.chores import slot_start
    return store.claim("jobspipe", slot_start(t, EVERY_HOURS).isoformat(timespec="seconds"),
                       t.isoformat(timespec="seconds"))


async def fetch(client: httpx.AsyncClient, company: dict) -> list[Job]:
    """company: its companies.csv row plus, from main, known (job IDs already saved)."""
    company["partial"] = True   # a feed of new postings, not a whole board: never used to auto-close
    if not key():
        return []
    from recon import main   # imports this; main.Store: the run's own database
    store = main.Store(url=os.environ.get("DATABASE_URL"))
    try:
        if not due(store, datetime.now(timezone.utc)):
            return []
        cursor = store.get_state(CURSOR)
    finally:
        store.close()
    top = load_top()
    tiers = {c["company"]: int(c["tier"]) for c in main.load_companies()}
    try:
        items, cursor, meta = await poll(client, [n for r in top for n in r["names"]], cursor)
    except OutOfCredits:
        print("JobsPipe: out of credits (402); nothing bought. Recon asks again next poll")
        return []
    store = main.Store(url=os.environ.get("DATABASE_URL"))
    store.set_state(CURSOR, cursor)
    store.commit()
    store.close()
    jobs = {j.job_id: j for j in (to_job(i, top, tiers) for i in items)}
    new = [j for j in jobs.values() if j.job_id not in company.get("known", ())]
    print(f"JobsPipe: {len(items)} postings, {len(new)} not seen before, credits left: {meta.get('credits_remaining')}")
    return new


async def estimate_one(client: httpx.AsyncClient, names: list[str], days: int = 30) -> dict:
    """Free: JobsPipe's count of the jobs these companies posted in the last `days` days."""
    r = await client.post(f"{API}/jobs/export/estimate", json=query(names) | {"posted_at_max_age_days": days},
                          headers={"Authorization": f"Bearer {key()}"})
    r.raise_for_status()
    return r.json()


def cost(jobs_a_month: int) -> str:
    """The cheapest plan that covers jobs_a_month, as text."""
    for name, price, credits in PLANS[1:]:
        if jobs_a_month <= credits:
            return f"{name} ${price:g}/month ({credits:,} credits)"
    return f"more than {PLANS[-1][0]} ({PLANS[-1][2]:,} credits)"


async def estimate() -> list[str]:
    """(a) the top Workday companies, (b) every Workday company in companies.csv: postings in the last
    30 days (about a month of new jobs) and the plan that covers it. Free: no credits used."""
    from recon.main import load_companies
    top = load_top()
    everyone = sorted({c["company"] for c in load_companies() if c["ats"] == "workday"} | {r["company"] for r in top})
    out = []
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.get(f"{API}/account", headers={"Authorization": f"Bearer {key()}"})
        r.raise_for_status()
        acct = r.json()
        out.append(f"Account: plan {acct.get('plan')}, credits left {acct.get('credits_remaining')}")
        for label, names in [(f"(a) top {len(top)} Workday companies", [n for r in top for n in r["names"]]),
                             (f"(b) all {len(everyone)} Workday companies", everyone)]:
            rows, exact = 0, True
            for i in range(0, len(names), 100):   # company_name_or takes 100 names at most
                e = await estimate_one(client, names[i:i + 100])
                rows += e.get("rows") or 0
                exact = exact and bool(e.get("rows_counted")) and not e.get("rows_approximate")
            out.append(f"{label}: {'' if exact else 'about '}{rows:,} US engineering-title postings in the last 30 days"
                       f" -> {cost(rows)}; the free 1,000 credits last about {1000 / max(rows, 1):.1f} months")
    return out


if __name__ == "__main__":
    from recon.env import load_env
    load_env()
    p = argparse.ArgumentParser()
    p.add_argument("--estimate", action="store_true")
    if p.parse_args().estimate:
        if not key():
            raise SystemExit("JOBSPIPE_API_KEY is not set")
        print("\n".join(asyncio.run(estimate())))
