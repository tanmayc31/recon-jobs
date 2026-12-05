"""Find more company boards and append the working ones to companies.csv as Tier 3.

Sources (licenses allow reuse):
  list      job links in vanshb03/New-Grad-2027 (MIT; recon/sources/listings.py), go links resolved
  jobseek   apps/crawler/data/boards.csv from Job Seek (github.com/colophon-group/jobseek, MIT)
Only Greenhouse, Lever, Ashby and Workday boards are kept.

  python -m recon.discover              # verify + append
  python -m recon.discover --dry-run    # verify + report, don't write
  python -m recon.discover --jobright   # company names from Jobright's new-grad list (names only,
                                        # never its jobs or jobright.ai links): which job system each
                                        # untracked company uses; Greenhouse/Lever/Ashby/Workday added
"""
import asyncio
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from urllib.parse import unquote

import httpx

from recon.main import COMPANIES, HEADERS
from recon.sources import workday

JOBRIGHT = "https://raw.githubusercontent.com/jobright-ai/2026-Software-Engineer-New-Grad/master/README.md"
JOBSEEK = "https://raw.githubusercontent.com/colophon-group/jobseek/main/apps/crawler/data/boards.csv"
TIER = 3
PARALLEL = 20
LIST_PARALLEL = 8   # go-link lookups
# boards a source names wrongly (checked by hand): Job Seek calls these Capgemini and Kroger
NOT_BOARDS = {("greenhouse", "cambridgeconsultantslimited"), ("greenhouse", "homechef")}

# US boards only: job-boards.eu.greenhouse.io / jobs.eu.lever.co are skipped
BOARD_URL = [
    ("greenhouse", re.compile(r"^https?://(?:job-)?boards\.greenhouse\.io/(?!embed/)([\w-]+)", re.I)),
    ("lever", re.compile(r"^https?://jobs\.lever\.co/([\w.-]+)", re.I)),
    ("ashby", re.compile(r"^https?://jobs\.ashbyhq\.com/([^/?#]+)", re.I)),
    ("workday", re.compile(
        r"^https?://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)", re.I)),
    # same boards on Workday's other domain: wd1.myworkdaysite.com/recruiting/<tenant>/<site>
    ("workday-site", re.compile(
        r"^https?://(wd\d+)\.myworkdaysite\.com/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/([\w-]+)/([\w-]+)", re.I)),
]


def parse_board(url: str) -> tuple[str, str] | None:
    """Board URL or job URL -> (ats, slug) in companies.csv format, or None."""
    for ats, rx in BOARD_URL:
        m = rx.match(url)
        if not m:
            continue
        if ats == "workday-site":
            wd, tenant, site = m.groups()
            return "workday", f"{tenant}|{wd}|{site}"
        if ats == "workday":
            tenant, wd, site = m.groups()
            if site.lower() in ("wday", "job"):
                return None
            return ats, f"{tenant}|{wd}|{site}"
        return ats, unquote(m.group(1))
    return None


# boards not open to everyone ("Careers_Restricted", "JCI_Confidential", "referral_sands_careers"),
# and job aggregators that post on a board of their own
RESTRICTED = re.compile(r"referral|confidential|private|internal|sourced|sourcing|targeted|restricted|subsidiary", re.I)
AGGREGATORS = {"jobgether"}
MAX_FOUND = 10      # new boards checked per run; the rest wait for the next


MAX_WORKDAY_T2 = 20   # Workday asks for less: Tier 2 (every 30 min) only for a new-grad role in the last
WORKDAY_T2_DAYS = 14  # 14 days, at most 20 boards (Workday's security check from Dec 1)


def found_in(jobs: list, existing: list[dict], today: str) -> list[dict]:
    """Supported boards behind job-list jobs that Recon doesn't scan yet: Tier 2 when the job was
    posted in the last 30 days (or the list gives no date; it just surfaced), else Tier 3. Workday
    boards: Tier 2 only for a job dated in the last WORKDAY_T2_DAYS, while fewer than MAX_WORKDAY_T2."""
    day = datetime.fromisoformat(today)
    since = (day - timedelta(days=30)).date().isoformat()
    wd_since = (day - timedelta(days=WORKDAY_T2_DAYS)).date().isoformat()
    wd2 = sum(1 for c in existing if c["ats"] == "workday" and str(c["tier"]) == "2")
    out = []
    for j in jobs:
        b = parse_board(j.url or "")
        if not b:
            continue
        ats, slug = b
        if (ats == "workday" and RESTRICTED.search(slug.split("|")[2])) or slug.lower() in AGGREGATORS:
            continue
        tier = 2 if not j.posted_at or j.posted_at[:10] >= since else 3
        if ats == "workday" and tier == 2:
            tier = 2 if j.posted_at and j.posted_at[:10] >= wd_since and wd2 < MAX_WORKDAY_T2 else 3
        out.append({"company": j.company.strip(), "ats": ats, "slug": slug, "tier": tier})
    out = dedupe(out, existing)
    for b in out:   # the cap counts boards actually added in this batch
        if b["ats"] == "workday" and b["tier"] == 2:
            b["tier"] = 2 if wd2 < MAX_WORKDAY_T2 else 3
            wd2 += b["tier"] == 2
    return out


async def add_found(jobs: list, existing: list[dict], today: str) -> list[dict]:
    """found_in, checked against each board's public API (a few per run). The working ones."""
    fresh = found_in(jobs, existing, today)[:MAX_FOUND]
    if not fresh:
        return []
    async with httpx.AsyncClient(timeout=20, headers=HEADERS, follow_redirects=True,
                                 transport=workday.Polite()) as client:
        sem = asyncio.Semaphore(5)
        ok = await asyncio.gather(*(verify(client, sem, c) for c in fresh))
    return [c for c, good in zip(fresh, ok) if good]


KEEP_DAYS = 30   # an auto-added Tier 2 board without a US entry-level match this long drops to Tier 3


def board_url(ats: str, slug: str) -> str:
    if ats == "workday":
        tenant, wd, site = slug.split("|")
        return f"https://{tenant}.{wd}.myworkdayjobs.com/{site}"
    return {"greenhouse": "https://job-boards.greenhouse.io/{}", "lever": "https://jobs.lever.co/{}",
            "ashby": "https://jobs.ashbyhq.com/{}"}.get(ats, ats + ":{}").format(slug)


def weekly(store, t: datetime) -> list[str]:
    """Once a week (main.run claims it): the boards job lists added in the last 7 days, and the
    Tier 2 ones that earned nothing in KEEP_DAYS dropped to Tier 3. Lines for the run summary;
    company names and board links only (CI logs are public, and these are public boards)."""
    added = store.found_since((t - timedelta(days=7)).isoformat(timespec="seconds"))
    dropped = store.demote_found((t - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds"))
    lines = [f"\n📋 Boards added from job lists this week: {len(added) or 'none'}"]
    lines += [f"   {b['company']} | {board_url(b['ats'], b['slug'])} | Tier {b['tier']}" for b in added]
    lines.append(f"   Dropped to Tier 3 (no US entry-level match in {KEEP_DAYS} days): {', '.join(dropped) or 'none'}")
    return lines


def key(ats: str, slug: str) -> tuple[str, str]:
    """Dedupe key. Workday's wdN number doesn't identify the board, tenant + site do."""
    if ats == "workday":
        tenant, _, site = slug.split("|")
        slug = f"{tenant}|{site}"
    return ats, slug.lower()


async def list_links(client: httpx.AsyncClient) -> list[dict]:
    """Every active job-list row: {company, url}, with its go link resolved (one request each)."""
    from recon.sources import listings
    sem = asyncio.Semaphore(LIST_PARALLEL)

    async def one(row):
        async with sem:
            try:
                return {"company": row["company_name"].strip(), "url": await listings.resolve(client, row["url"])}
            except httpx.HTTPError:
                return None
    links = []
    for repo in listings.REUSABLE:   # companies.csv is committed: personal-use lists never feed it
        links += [x for x in await asyncio.gather(*(one(r) for r in await listings.rows(client, repo))) if x]
    return links


def from_list(links: list[dict]) -> list[dict]:
    # "Cincinnati Children’s" -> straight quotes: names stay plain text (test_config)
    return [{"company": x["company"].replace("’", "'").replace("‘", "'"), "ats": b[0], "slug": b[1]}
            for x in links if (b := parse_board(x["url"]))]


JOBRIGHT_ROW = re.compile(r"^\|\s*\*\*\[([^\]]+)\]\((https?://[^)\s]+)\)\*\*\s*\|", re.M)


def jobright_companies(md: str) -> dict[str, str]:
    """Company name -> its homepage, from the company column only. The job links (jobright.ai)
    are never read; "↳" rows repeat the company above."""
    return {name.strip(): home for name, home in JOBRIGHT_ROW.findall(md) if "jobright.ai" not in home}


def name_from_slug(slug: str) -> str:
    return " ".join(w.capitalize() for w in re.split(r"[-_]+", slug) if w)


def from_jobseek(text: str) -> list[dict]:
    found = []
    for r in csv.DictReader(text.splitlines()):
        if r["monitor_type"] not in ("greenhouse", "lever", "ashby", "workday"):
            continue
        board = parse_board(r["board_url"])
        if not board and r["monitor_type"] != "workday":
            token = json.loads(r["monitor_config"] or "{}").get("token")
            board = (r["monitor_type"], token) if token else None
        if board:
            found.append({"company": name_from_slug(r["company_slug"]), "ats": board[0], "slug": board[1]})
    return found


def dedupe(candidates: list[dict], existing: list[dict]) -> list[dict]:
    """Drop boards (or company names) already in companies.csv, and repeats.
    Names must be unique: main.py keys referrals and first-run backlog by company name."""
    boards = {key(c["ats"], c["slug"]) for c in existing}
    names = {c["company"].lower() for c in existing}
    out = []
    for c in candidates:
        k, n = key(c["ats"], c["slug"]), c["company"].lower()
        if k in boards or n in names or k in NOT_BOARDS:
            continue
        boards.add(k)
        names.add(n)
        out.append(c)
    return out


async def responds(client: httpx.AsyncClient, ats: str, slug: str) -> bool:
    """True if the board's public API answers with at least one job."""
    if ats == "greenhouse":
        r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        return r.status_code == 200 and bool(r.json().get("jobs"))
    if ats == "lever":
        r = await client.get(f"https://api.lever.co/v0/postings/{slug}?mode=json&limit=1")
        return r.status_code == 200 and isinstance(r.json(), list) and bool(r.json())
    if ats == "ashby":
        r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        return r.status_code == 200 and bool(r.json().get("jobs"))
    tenant, wd, site = slug.split("|")
    r = await client.post(f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs",
                          json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
    return r.status_code == 200 and bool(r.json().get("jobPostings"))


async def verify(client, sem, c) -> bool:
    async with sem:
        try:
            return await responds(client, c["ats"], c["slug"])
        except (httpx.HTTPError, ValueError):
            return False


async def run(dry_run: bool = False):
    workday.pause_from_db()   # Workday paused (security check): no Workday lookups
    with open(COMPANIES) as f:
        existing = list(csv.DictReader(f))
    async with httpx.AsyncClient(timeout=20, headers=HEADERS, follow_redirects=True,
                                 transport=workday.Polite()) as client:
        listed = from_list(await list_links(client))
        r = await client.get(JOBSEEK)
        r.raise_for_status()
        jobseek = from_jobseek(r.text)

        # the list first: its names are real company names, Job Seek's come from slugs
        tagged = [dict(c, source="list") for c in listed] + [dict(c, source="jobseek") for c in jobseek]
        fresh = dedupe(tagged, existing)
        sem = asyncio.Semaphore(PARALLEL)
        ok = await asyncio.gather(*(verify(client, sem, c) for c in fresh))
    working = [c for c, good in zip(fresh, ok) if good]

    print(f"{'source':<10}{'links':>8}{'boards':>8}{'new':>8}{'working':>9}")
    for src, found in (("list", listed), ("jobseek", jobseek)):
        boards = {key(c["ats"], c["slug"]) for c in found}
        new = [c for c in fresh if c["source"] == src]
        print(f"{src:<10}{len(found):>8}{len(boards):>8}{len(new):>8}"
              f"{sum(1 for c in working if c['source'] == src):>9}")
    print("working by ATS: " + ", ".join(f"{a}: {n}" for a, n in Counter(c["ats"] for c in working).most_common()))
    print(f"failed verification: {len(fresh) - len(working)}")

    if dry_run:
        print("dry run: companies.csv unchanged")
        return working
    append(working)
    print(f"appended {len(working)} companies as Tier {TIER} -> {len(existing) + len(working)} total")
    return working


def append(boards: list[dict]):
    with open(COMPANIES, "a", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        for c in boards:
            w.writerow([c["company"], c["ats"], c["slug"], TIER])


async def jobright(dry_run: bool = False) -> list[dict]:
    """Untracked companies on Jobright's list: find each one's job system (recon.sponsors' lookup:
    Job Seek, the job lists, slug checks, its own careers page). Boards we can scan are added as
    Tier 3; the rest are tabled by system with their H-1B software filings."""
    from recon import sponsors   # imports this module
    with open(COMPANIES) as f:
        existing = list(csv.DictReader(f))
    tracked = {k for c in existing for k in sponsors.keys(c["company"])}
    workday.pause_from_db()   # Workday paused (security check): no Workday lookups
    async with httpx.AsyncClient(timeout=20, headers=HEADERS, follow_redirects=True,
                                 transport=workday.Polite()) as client:
        r = await client.get(JOBRIGHT)
        r.raise_for_status()
        homes = jobright_companies(r.text)
    names = [n for n in homes if not sponsors.keys(n) & tracked]
    entries = [{"employer": n, "key": sponsors.canon(n), "home": homes[n]} for n in names]
    await sponsors.find_ats(entries)
    filings = sponsors.filings_by_key()
    for e in entries:
        e["filings"] = max((filings.get(k, 0) for k in sponsors.keys(e["employer"]) | {e["key"]}), default=0)
    boards = dedupe([{"company": e["employer"], "ats": e["ats"], "slug": e["slug"]}
                     for e in entries if e["ats"] in sponsors.SUPPORTED and e.get("verified")], existing)

    print(f"Jobright list: {len(homes)} companies, {len(homes) - len(names)} already tracked, {len(names)} checked")
    groups = defaultdict(list)
    for e in entries:
        groups["added (" + e["ats"] + ")" if any(b["company"] == e["employer"] for b in boards) else e["ats"]].append(e)
    print(f"\n{'system':<26}{'companies':>10}{'H-1B SWE filings':>18}  examples")
    for g, es in sorted(groups.items(), key=lambda kv: (-sum(e["filings"] for e in kv[1]), -len(kv[1]))):
        es.sort(key=lambda e: -e["filings"])
        print(f"{g:<26}{len(es):>10}{sum(e['filings'] for e in es):>18}  "
              + ", ".join(f"{e['employer']} ({e['filings']})" for e in es[:5]))
    if not dry_run and boards:
        append(boards)
    print(f"\n{'would add' if dry_run else 'added'} {len(boards)} boards as Tier {TIER}")
    return entries


if __name__ == "__main__":
    if "--jobright" in sys.argv:
        asyncio.run(jobright(dry_run="--dry-run" in sys.argv))
    else:
        asyncio.run(run(dry_run="--dry-run" in sys.argv))
