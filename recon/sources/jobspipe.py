"""JobsPipe (jobspipe.dev): a job database that collects company career sites, Workday among them.
Recon asks it for the Workday jobs of your top Workday companies (config/workday_top.csv) while
Workday's own API shows Recon a Security Check page. Recon never calls Workday here: JobsPipe's
copy is the source.

Billing: one credit per job returned, once per calendar month (UTC); a job already paid for this
month is free and requests themselves cost nothing. The free plan is a one-time 1,000 credits, 25 jobs
per request, no card: when it runs out JobsPipe answers 402 and Recon just stops asking (nothing paid
can start by itself). Each poll uses delta_cursor, so only jobs new since the last poll are bought.

    JOBSPIPE_API_KEY            GitHub secret (and local env file for --estimate). Unset: does nothing
    python -m recon.sources.jobspipe --estimate [--coverage]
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

import httpx

from recon.filters import with_country
from recon.models import Job
from recon.sources.workday import link_id
from recon.text import strip_html

API = "https://api.jobspipe.dev/v1"
TOP = Path(__file__).parent.parent.parent / "config" / "workday_top.csv"
EVERY_HOURS = 3          # one poll per 3-hour slot, whichever 1-2 lane run gets there first
PAGE = 25                # the free plan's page size (and the most one request can cost)
MAX_CREDITS = 100        # per poll: a burst of new postings can't spend the free credits at once
NEW_DAYS = 7             # first poll (no cursor yet): postings from the last week only; new jobs only
CURSOR = "jobspipe-cursor"   # state row: next_delta_cursor from the last complete poll (per company list:
#                              a cursor only holds for the query that made it)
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


def load_top(path: Path = TOP, provider: str | None = None) -> list[dict]:
    """company (Recon's name), names (how a provider may write it, |-separated; blank: the company),
    provider (who covers it daily: fantastic or jobspipe). provider given: only its companies."""
    with open(path) as f:
        rows = [dict(r, names=[n for n in (r.get("names") or "").split("|") if n] or [r["company"]])
                for r in csv.DictReader(f)]
    return [r for r in rows if not provider or r.get("provider") == provider]


def query(names: list[str], source: str = "workday") -> dict:
    """The search: postings in the US at these companies, engineering-ish titles, on one job system
    (source "any": every system JobsPipe collects, job boards included: Granite's ADP site turns
    Recon away, and its postings reach JobsPipe through the boards)."""
    return ({} if source == "any" else {"source_or": [source]}) | {
        "job_country_code_or": ["US"], "company_name_or": names, "job_title_or": TITLE_OR, "job_title_not": TITLE_NOT}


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
    found = link_id(url)
    row = owner(item.get("company") or "", top)
    company = row["company"] if row else (item.get("company") or "")
    return Job(
        job_id=found[0] if found else f"jobspipe:{item['id']}",
        company=company,
        title=item.get("job_title") or "",
        location=with_country(item.get("location") or "", item.get("country")   # the sandbox leaves it empty
                              or ("United States" if item.get("country_code") == "US" else None)),
        url=url,
        posted_at=item.get("date_posted"),
        source="workday" if found else "jobspipe",
        tier=min(2, tiers.get(company, 2)),   # your top Workday companies
        description=strip_html(item.get("description")),
        via="provider")


async def search(client: httpx.AsyncClient, body: dict) -> dict:
    r = await client.post(f"{API}/jobs/search", json=body, headers={"Authorization": f"Bearer {key()}"})
    if r.status_code == 402:
        raise OutOfCredits(r.text[:200])
    r.raise_for_status()
    return r.json()


async def poll(client: httpx.AsyncClient, names: list[str], cursor: str | None,
               source: str = "workday") -> tuple[list[dict], str | None, dict]:
    """One poll: every page of what's new since `cursor` (first poll: the last NEW_DAYS days), at most
    MAX_CREDITS credits. Returns (postings, the cursor for next time, the last page's metadata). The
    cursor only moves on after a complete poll: a poll cut short is asked again next time (jobs
    already paid this month cost nothing then)."""
    body = query(names, source) | {"limit": PAGE} | ({"delta_cursor": cursor} if cursor else {"posted_at_max_age_days": NEW_DAYS})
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
    top = load_top(provider="jobspipe")   # Cisco and the others Fantastic.jobs doesn't have; Granite on any source
    groups = {}   # source -> its rows: one search (and one cursor) each
    for r in top:
        groups.setdefault(r.get("source") or "workday", []).append(r)
    store = main.Store(url=os.environ.get("DATABASE_URL"))
    try:
        if not top or not due(store, datetime.now(timezone.utc)):
            return []
        cursors = {}
        for source, rows in groups.items():
            names = [n for r in rows for n in r["names"]]
            # a cursor only holds for the query that made it (the Workday one keeps its old key)
            ck = f"{CURSOR}:{'|'.join(names)}" if source == "workday" else f"{CURSOR}:{source}:{'|'.join(names)}"
            cursors[source] = (names, ck, store.get_state(ck))
    finally:
        store.close()
    tiers = {c["company"]: int(c["tier"]) for c in main.load_companies()}
    jobs, bought, left = {}, 0, None
    for source, (names, ck, cursor) in cursors.items():
        try:
            items, cursor, meta = await poll(client, names, cursor, source)
        except OutOfCredits:
            print("JobsPipe: out of credits (402); nothing bought. Recon asks again next poll")
            break
        store = main.Store(url=os.environ.get("DATABASE_URL"))
        store.set_state(ck, cursor)
        store.commit()
        store.close()
        bought, left = bought + len(items), meta.get("credits_remaining", left)
        jobs |= {j.job_id: j for j in (to_job(i, top, tiers) for i in items)}
    new = [j for j in jobs.values() if j.job_id not in company.get("known", ())]
    print(f"JobsPipe: {bought} postings, {len(new)} not seen before, credits left: {left}")
    return new


async def estimate_one(client: httpx.AsyncClient, names: list[str] | None, days: int = 30,
                       source: str | None = "workday", titles: bool = True, us: bool = True) -> dict:
    """Free: JobsPipe's count of US engineering-title postings from the last `days` days, at these
    companies (None: every company) on this job system. Paced for the free plan's 2 requests a second."""
    body = query(names or []) | {"source_or": [source], "posted_at_max_age_days": days}
    for k, drop in [("company_name_or", not names), ("source_or", not source), ("job_title_or", not titles),
                    ("job_title_not", not titles), ("job_country_code_or", not us)]:
        if drop:
            body.pop(k)
    r = await client.post(f"{API}/jobs/export/estimate", json=body, headers={"Authorization": f"Bearer {key()}"})
    await asyncio.sleep(0.6)
    r.raise_for_status()
    return r.json()


def rows(e: dict) -> str:
    """'93', 'about 93' (a short count), or 'over 10,000' (the count didn't finish)."""
    n = e.get("rows") or 0
    if not e.get("rows_counted", True):
        return f"over {n:,}"
    return f"{'about ' if e.get('rows_approximate') else ''}{n:,}"


def cost(jobs_a_month: int, credits_left: int | None) -> str:
    """What jobs_a_month costs: how long the free plan's one-time credits last, then the paid plan."""
    paid = next((f"{n} ${p:g}/month ({c:,} credits)" for n, p, c in PLANS[1:] if jobs_a_month <= c),
                f"more than {PLANS[-1][0]}")
    left = credits_left if credits_left is not None else PLANS[0][2]
    return f"free credits ({left:,} left) last about {left / max(jobs_a_month, 1):.1f} months; then {paid}"


# job systems JobsPipe collects that Recon has no adapter for (recon/sources); its own names
OTHER_SYSTEMS = ["workable", "bamboohr", "paylocity", "adp", "dayforce", "jazzhr", "breezy", "recruitee", "teamtailor",
                 "personio", "pinpoint", "applicantpro", "hireology", "jobscore", "careerplug", "manatal", "hirehive",
                 "eploy", "occupop", "oleeo"]


async def company(names: list[str]) -> list[str]:
    """Free: one company's postings at JobsPipe, last 90 days: everything, US only, US engineering
    titles; each on its ADP source and on any source (job boards included)."""
    out = []
    async with httpx.AsyncClient(timeout=60) as client:
        for source in ("adp", None):
            counts = [rows(await estimate_one(client, names, 90, source, titles=t, us=u))
                      for t, u in ((False, False), (False, True), (True, True))]
            out.append(f"{' / '.join(names)} on {source or 'any source'}, last 90 days: {counts[0]} postings,"
                       f" {counts[1]} in the US, {counts[2]} US engineering titles")
    return out


async def companies(groups: list[list[str]]) -> list[str]:
    """Free: for several companies (each a list of names), US engineering-title Workday postings in the
    last 30 days, as the daily source would buy them; and the credits left."""
    out = []
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.get(f"{API}/account", headers={"Authorization": f"Bearer {key()}"})
        r.raise_for_status()
        out.append(f"Account: credits left {r.json().get('credits_remaining')}")
        for names in groups:
            out.append(f"  {' / '.join(names)}: {rows(await estimate_one(client, names))}")
    return out


async def estimate(coverage: bool = False) -> list[str]:
    """(a) the top Workday companies, (b) every Workday company in companies.csv: postings in the last
    30 days (about a month of new jobs) and what they cost. coverage: also each top company on its own,
    and each job system Recon can't read. Free: no credits used."""
    from recon.main import load_companies
    top = load_top()
    everyone = sorted({c["company"] for c in load_companies() if c["ats"] == "workday"} | {r["company"] for r in top})
    out = []
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.get(f"{API}/account", headers={"Authorization": f"Bearer {key()}"})
        r.raise_for_status()
        acct = r.json()
        left = acct.get("credits_remaining")
        out.append(f"Account: plan {acct.get('plan')}, credits left {left}")
        for label, names in [(f"(a) top {len(top)} Workday companies", [n for r in top for n in r["names"]]),
                             (f"(b) all {len(everyone)} Workday companies", everyone)]:
            total, parts = 0, []
            for i in range(0, len(names), 100):   # company_name_or takes 100 names at most
                e = await estimate_one(client, names[i:i + 100])
                total += e.get("rows") or 0
                parts.append(rows(e))
            out.append(f"{label}: {' + '.join(parts)} US engineering-title postings in the last 30 days -> {cost(total, left)}")
        if coverage:
            out.append("Per top company, last 30 days:")
            for row in top:
                out.append(f"  {row['company']}: {rows(await estimate_one(client, row['names']))}")
            out.append("Job systems Recon can't read, every company, US engineering titles, last 30 days:")
            for source in OTHER_SYSTEMS:
                out.append(f"  {source}: {rows(await estimate_one(client, None, source=source))}")
    return out


if __name__ == "__main__":
    from recon.env import load_env
    load_env()
    p = argparse.ArgumentParser()
    p.add_argument("--estimate", action="store_true")
    p.add_argument("--coverage", action="store_true", help="with --estimate: per top company and per job system")
    p.add_argument("--company", help="free counts for one company (names |-separated) instead")
    args = p.parse_args()
    if args.company:
        if not key():
            raise SystemExit("JOBSPIPE_API_KEY is not set")
        if ";" in args.company:   # several companies: "A|A alias;B" -> 30-day Workday counts each
            print("\n".join(asyncio.run(companies([c.split("|") for c in args.company.split(";") if c]))))
        else:
            print("\n".join(asyncio.run(company(args.company.split("|")))))
    elif args.estimate:
        if not key():
            raise SystemExit("JOBSPIPE_API_KEY is not set")
        print("\n".join(asyncio.run(estimate(args.coverage))))
