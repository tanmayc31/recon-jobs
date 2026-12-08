import argparse
import asyncio
import csv
import os
import random
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx

from recon import chores, eligibility
from recon.env import load_env
from recon.filters import classify
from recon.sources import (amazon, apple, ashby, avature, bytedance, eightfold, fantastic, gmail, google, greenhouse,
                           icims, lever, jobspipe, listings, meta, oracle, smartrecruiters, successfactors, workday,
                           workday_alerts)
from recon.store import MISSES_TO_CLOSE, Store, fresh, now

SOURCES = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workday": workday, "amazon": amazon,
           "listings": listings, "gmail": gmail, "eightfold": eightfold, "oracle": oracle, "meta": meta, "google": google,
           "smartrecruiters": smartrecruiters, "apple": apple, "icims": icims,
           "bytedance": bytedance, "avature": avature, "successfactors": successfactors,
           "workday_alerts": workday_alerts, "jobspipe": jobspipe, "fantastic": fantastic}
COMPANIES = Path(__file__).parent.parent / "config" / "companies.csv"
REFERRALS = Path(__file__).parent.parent / "config" / "referrals.csv"   # private, gitignored
HEADERS = {"User-Agent": "recon-jobs/0.2"}
# Separate lanes: slow Workday tenants (~20s each) can't starve the fast ATSes (~0.1s each)
PARALLEL = {"workday": workday.AT_ONCE, "other": 20}   # Workday: also gated per request (workday.Polite)
# GitHub kills the job at 15 min (incl. setup). Stop starting companies after DEADLINE,
# and give any one company at most COMPANY_TIMEOUT, so fetching ends by ~12 min.
DEADLINE = 10 * 60
COMPANY_TIMEOUT = 2 * 60
LIST_TIMEOUT = 6 * 60   # a job list resolves every new row's link; the first run has hundreds
# sources that read a company's whole board: job lists add nothing for these companies
COMPLETE = {"greenhouse", "lever", "ashby", "google", "meta", "apple", "bytedance", "oracle", "smartrecruiters", "icims",
            "successfactors"}
SLOW = {"listings", "gmail", "eightfold", "oracle", "meta", "google", "apple", "avature", "successfactors",
        "fantastic"}   # fantastic: Apify runs the search while Recon waits (up to 5 min)   # LIST_TIMEOUT: Eightfold pages 10 jobs at a time,
                                                    # Oracle reads every US posting (Safeway ~8,600),
                                                    # Meta's first run opens ~100 job pages,
                                                    # Google and Apple page 20 jobs at a time (~80-90 pages)


class Patient(httpx.AsyncBaseTransport):
    """Greenhouse, Lever and Ashby answer a burst with 429 (from GitHub's runners, 300-1,270 of the
    3-other lane's ~3,300 boards a run failed that way, each one unscanned for 3 h). Wait and ask
    again: Retry-After when given, else 2s, 4s, 8s, ... with jitter. A 429 pauses every request to
    that host, not just the one that got it (20 at once kept tripping the limit). The lane takes
    ~1 min of its 10. Workday retries on its own (workday.search_page)."""
    HOSTS = {"boards-api.greenhouse.io", "api.lever.co", "api.ashbyhq.com"}
    RETRIES = 5

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None, sleep=asyncio.sleep, clock=time.monotonic):
        self.inner, self.sleep, self.clock = inner or httpx.AsyncHTTPTransport(), sleep, clock
        self.cool_until: dict[str, float] = {}   # host -> no requests before this

    async def handle_async_request(self, request):
        host = request.url.host
        for attempt in range(self.RETRIES + 1):
            if (wait := self.cool_until.get(host, 0) - self.clock()) > 0:
                await self.sleep(wait)
            r = await self.inner.handle_async_request(request)
            if r.status_code != 429 or host not in self.HOSTS or attempt == self.RETRIES:
                return r
            await r.aclose()
            after = r.headers.get("retry-after", "")
            pause = min(int(after), 30) if after.isdigit() else min(2 ** (attempt + 1), 30) + random.random()
            self.cool_until[host] = max(self.cool_until.get(host, 0), self.clock() + pause)
        return r

    async def aclose(self):
        await self.inner.aclose()


def quiet() -> bool:
    """In CI (GitHub sets CI=true) logs are public: print counts only, never jobs or contacts."""
    return bool(os.environ.get("CI"))


def load_referrals(path: Path = REFERRALS) -> dict[str, str]:
    """company (lowercase) -> contact. Missing file means no referrals."""
    if not path.exists():
        return {}
    with open(path) as f:
        return {r["company"].strip().lower(): r["contact"].strip()
                for r in csv.DictReader(f) if (r.get("contact") or "").strip()}


def load_companies(path: Path = COMPANIES, referrals: Path = REFERRALS) -> list[dict]:
    with open(path) as f:
        companies = list(csv.DictReader(f))
    contacts = load_referrals(referrals)
    for c in companies:
        c["referral"] = contacts.get(c["company"].lower(), "")
    return companies


def with_found(companies: list[dict], found: list[dict]) -> list[dict]:
    """companies.csv plus the boards job lists surfaced (recon/discover.py), minus any already listed."""
    names = {c["company"].lower() for c in companies}
    return companies + [dict(b, referral="") for b in found if b["company"].lower() not in names]


def rotate(companies: list[dict], last: dict[str, str]) -> list[dict]:
    """Companies waited on longest first (never started: first of all), random among equals. When
    the time budget runs out, the ones left wait less than a run cycle: the Tier 3 Workday lane
    reaches ~350 of 635 companies a run, so each is scanned every second run (every ~6 h)."""
    random.shuffle(companies)
    return sorted(companies, key=lambda c: last.get(c["company"]) or "")


async def fetch_company(client, sems, company, deadline, outcome):
    """Jobs, or None if the company failed or wasn't reached in time (not its first run then).
    company["result"]: ok / failed / blocked / not reached (the run summary's Workday line)."""
    if company["ats"] == "workday" and workday.Polite.paused:
        outcome["paused"] += 1   # Workday's block: not asked, and first in line when it lifts
        company["result"] = "paused"
        return None
    async with sems["workday" if company["ats"] == "workday" else "other"]:
        if time.monotonic() > deadline:
            outcome["not reached"] += 1
            company["result"] = "not reached"
            return None
        company["reached"] = True   # started this run: back of the queue next time (rotate)
        try:
            limit = LIST_TIMEOUT if company["ats"] in SLOW else COMPANY_TIMEOUT
            jobs = await asyncio.wait_for(SOURCES[company["ats"]].fetch(client, company), limit)
            outcome["ok"] += 1
            company["result"] = "ok"
            return jobs
        except workday.Blocked:
            # Workday's security check: not scanned, so it stays at the front of the queue
            outcome["blocked"] += 1
            company["result"], company["reached"] = "blocked", False
            return None
        except Exception as e:
            outcome["failed"] += 1
            company["result"] = "failed"
            detail = "" if quiet() else f" {e}"   # error text can contain URLs
            print(f"⚠️  {company['company']}: {type(e).__name__}{detail}")
            return None


def workday_line(companies: list[dict]) -> str | None:
    """'Workday: ok 41 of 200, blocked 159 (security check at ...)': is Workday's block lifting?"""
    wd = [c for c in companies if c["ats"] == "workday"]
    if not wd:
        return None
    if all(c.get("result") == "paused" for c in wd):   # not asked this run (asked and blocked: counts below)
        return (f"Workday: paused since {workday.Polite.paused[:16].replace('T', ' ')} UTC (security check),"
                f" {len(wd)} companies not asked; one test request a day from {workday.TEST_HOUR}:00 UTC")
    n = Counter(c.get("result", "not reached") for c in wd)
    rest = ", ".join(f"{k} {v}" for k, v in n.most_common() if k != "ok")
    return (f"Workday: ok {n['ok']} of {len(wd)}" + (f", {rest}" if rest else "")
            + (" (security check: Workday stopped for the rest of this run)" if workday.Polite.stopped else ""))


def one_copy(all_jobs: list) -> list:
    """The same posting from two job lists in one run (same job ID, link, or company + title +
    location): keep the first."""
    seen, out = set(), []
    for board, j in all_jobs:
        if j.via == "list":
            keys = {j.job_id, j.url, (j.company.lower(), j.title.lower(), j.location.lower())}
            if keys & seen:
                continue
            seen |= keys
        out.append((board, j))
    return out


def weekly_found(t: datetime | None = None):
    """Once a week, from Monday 04:00 UTC, whichever lane gets there first: the boards job lists
    added that week, and the auto-added Tier 2 ones demoted (recon/discover.py weekly)."""
    from recon import chores, discover   # discover imports main
    t = t or datetime.now(timezone.utc)
    store = Store(url=os.environ.get("DATABASE_URL"))
    try:
        if store.claim("found-report", chores.week_start(t, 4).isoformat(timespec="seconds"),
                       t.isoformat(timespec="seconds")):
            print("\n".join(discover.weekly(store, t)) + "\n")
            store.commit()
    except Exception as e:   # a report never fails the scan
        print(f"Weekly board report: {type(e).__name__}")
    finally:
        store.close()


async def daily_test(client, target: dict | None, testing: bool) -> str | None:
    """While Workday is paused: the run that claimed today's test sends ONE request. Real job data:
    the pause ends and this run scans Workday as usual. Returns the summary line about it."""
    if not testing or not target:
        return None
    paused, workday.Polite.paused = workday.Polite.paused, None   # let this one request through
    if await workday.test_request(client, target):
        store = Store(url=os.environ.get("DATABASE_URL"))
        workday.save_pause(store, None)
        store.commit()
        store.close()
        return ("Workday: block lifted: today's test request returned real job data, so normal Workday"
                " scanning resumed this run")
    workday.Polite.paused = paused
    return "Workday: still blocked: today's one test request got the security check; next test tomorrow"


async def run(tiers: set[int] | None = None, recheck: bool = False, ats: set[str] | None = None):
    """recheck=True re-fetches descriptions and re-judges every job (after a filter change)."""
    started = time.monotonic()
    run_start = now()   # closures stamped later than this were made by this run
    # Read what we need, then close: fetching takes up to ~10 min and Supabase's pooler drops
    # idle connections (a Workday lane crashed at save time). A fresh connection does the writes.
    store = Store(url=os.environ.get("DATABASE_URL"))   # blank/unset -> local SQLite
    stored = store.known_jobs()
    known = {} if recheck else stored
    seen = store.seen_companies()
    from recon import referrals   # imports main
    if referrals.sync(store) is not None:   # a local run: the private file is the truth, copy it for CI and the dashboard
        store.commit()
    contacts = store.referrals()            # CI has no file: the database's copy
    everyone = with_found(load_companies(), store.found_boards())
    for c in everyone:
        c["referral"] = c.get("referral") or contacts.get(c["company"].lower(), "")
    companies = [c for c in everyone
                 if (not tiers or int(c["tier"]) in tiers) and (not ats or c["ats"] in ats)]
    for c in companies:
        c["known"] = known   # adapters skip description requests for these job IDs
    if any(c["ats"] == "listings" for c in companies):
        list_ids, covered, urls = store.list_ids(), store.covered_keys(), store.job_urls()
        direct = {c["company"].lower() for c in everyone if c["ats"] in COMPLETE}
        for c in companies:
            if c["ats"] == "listings":
                c["list_ids"], c["covered"], c["urls"], c["direct"] = list_ids, covered, urls, direct
    last = store.last_runs()
    # Workday paused after its security check: due a daily test? (claimed, so one lane run a day sends it)
    t = datetime.now(timezone.utc)
    testing = (any(c["ats"] == "workday" for c in companies) and workday.load_pause(store) is not None
               and store.claim(workday.TEST, chores.day_start(t, workday.TEST_HOUR).isoformat(timespec="seconds"),
                               t.isoformat(timespec="seconds")))
    store.close()
    companies = rotate(companies, last)   # if the time budget runs out, the most recently scanned wait
    sems = {lane: asyncio.Semaphore(n) for lane, n in PARALLEL.items()}
    outcome = Counter()
    async with httpx.AsyncClient(timeout=30, headers=HEADERS, transport=Patient(workday.Polite())) as client:
        test_line = await daily_test(client, workday.test_target(everyone), testing)
        results = await asyncio.gather(*(
            fetch_company(client, sems, c, started + DEADLINE, outcome) for c in companies))
    # (board, job): a job list's jobs belong to many companies, but its first run is the list's
    all_jobs = [(c["company"], j) for c, jobs in zip(companies, results) if jobs for j in jobs]
    all_jobs = one_copy(all_jobs)

    store = Store(url=os.environ.get("DATABASE_URL"))
    new_matches, backlog, unverified, skipped, rows, kept, still_listed = [], 0, 0, Counter(), [], {}, []

    for board, j in all_jobs:
        if j.job_id in known:   # judged before: keep the stored verdict, just note it's still listed
            decision, reason, _ = known[j.job_id]
            if decision == "skip":
                skipped["too many years" if "years" in (reason or "") else reason] += 1
            still_listed.append(j)
            continue
        keep, flags = classify(j)                 # stage 1: title + location
        if not keep:
            # a recheck moves old matches that fail a new title/location rule to Skipped
            if recheck and stored.get(j.job_id, ("",))[0] == "match":
                rows.append((j, "skip", flags[0], None, "new"))   # status only applies to new rows
                skipped[flags[0]] += 1
            continue
        # a company's first run is its existing backlog, not news, unless the site says it was
        # posted in the last few days
        status = "new" if board in seen or fresh(j.posted_at, now()) or j.via == "alert" else "backlog"
        if j.via == "alert":
            # a Workday alert email: Workday's block leaves no description to judge, so a match on
            # title and location alone, flagged (an alert is days old at most: always New)
            flags = flags + [workday_alerts.FLAG]
            rows.append((j, "match", ", ".join(flags), None, status))
            kept[j.job_id] = (j, flags, None, status)
            continue
        if not j.description.strip():
            # the description request failed: can't judge it, so not a match. Hidden from every
            # tab and retried next run (known_jobs skips unverified rows)
            rows.append((j, "unverified", "no description", None, status))
            unverified += 1
            continue
        ok, reason, yrs, desc_flags = eligibility.check(j.description, j.title)   # stage 2: description
        if not ok:
            skipped["too many years" if "years" in reason else reason] += 1
            rows.append((j, "skip", reason, yrs, status))
            continue
        flags = flags + desc_flags
        rows.append((j, "match", ", ".join(flags) or None, yrs, status))
        kept[j.job_id] = (j, flags, yrs, status)
    for job_id in store.upsert_many(rows):   # one batch: thousands of round trips to Supabase are slow
        if job_id not in kept:
            continue
        j, flags, yrs, status = kept[job_id]
        if status == "backlog":
            backlog += 1
        else:
            new_matches.append((j, flags, yrs))
    # only open jobs enter New: each is checked through its site's API (a listed job can still be
    # unopenable, e.g. an Ashby board whose job pages are switched off). Gone ones close at once.
    if new_matches:
        from recon import linkcheck   # imports main
        checked = await linkcheck.check_open([{"job_id": j.job_id, "source": j.source, "url": j.url,
                                               "source_ids": j.source_ids, "company": j.company, "title": j.title}
                                              for j, _, _ in new_matches])
        gone = {job["job_id"] for job, ok in checked if ok is False}
        store.close_jobs(sorted(gone))
        new_matches = [m for m in new_matches if m[0].job_id not in gone]
        if gone:
            print(f"Not shown in New (gone when checked): {len(gone)}")
    # dates only, never the verdict: an overlapping --recheck run may have just updated it
    store.touch_many(still_listed)
    # only complete listings: a failed or cut-off fetch (company["partial"]) or an empty board
    # (more often a glitch than a hiring freeze) says nothing about which jobs closed
    listed = {c["company"]: {j.job_id for j in jobs} for c, jobs in zip(companies, results) if jobs and not c.get("partial")}
    closed, reopened = store.track_listings(listed)
    # missed once by a complete listing: ask the site now rather than wait a run (6 h for Tier 3)
    missing = store.just_missed(list(listed))
    # closed by the open check but still listed: ask again (closures from this run excluded)
    relisted = store.listed_but_closed(listed, run_start)
    store.mark_seen([c["company"] for c, jobs in zip(companies, results) if jobs is not None])
    store.mark_runs([c["company"] for c in companies if c.get("reached")])
    workday.note_block(store, now())   # a security check this run: pause Workday until a test passes
    store.commit()
    store.close()
    # a job list surfaced a supported board Recon doesn't scan: scan it from now on
    listed_jobs = [j for _, j in all_jobs if j.via == "list"]
    if listed_jobs:
        from recon import discover   # imports main
        found = await discover.add_found(listed_jobs, everyone, now()[:10])
        if found:
            store = Store(url=os.environ.get("DATABASE_URL"))
            store.add_found_boards(found)
            store.commit()
            store.close()
            print(f"New boards from job lists: {len(found)} (Tier 2: {sum(1 for b in found if b['tier'] == 2)})")
    reopened_now = []
    if relisted:
        from recon import linkcheck   # imports main
        reopened_now = [job["job_id"] for job, ok in await linkcheck.check_open(relisted) if ok is True]
        if reopened_now:
            store = Store(url=os.environ.get("DATABASE_URL"))
            store.reopen(reopened_now)
            store.commit()
            store.close()
    gone_now = []
    if missing:
        from recon import linkcheck   # imports main
        gone_now = await linkcheck.gone_now(missing)
        if gone_now:
            store = Store(url=os.environ.get("DATABASE_URL"))
            store.close_jobs(gone_now)
            store.commit()
            store.close()

    total = sum(1 for _ in all_jobs)
    label = f"tiers {','.join(map(str, sorted(tiers)))}" if tiers else "all tiers"
    label += f", {','.join(sorted(ats))}" if ats else ""
    label += ", recheck" if recheck else ""
    print(f"\nChecked {len(companies)} companies ({label}), {total} jobs in {time.monotonic() - started:.0f}s")
    print("Companies: " + ", ".join(f"{k}: {v}" for k, v in outcome.most_common()))
    for line in (test_line, workday_line(companies)):
        if line:
            print(line)
    print("Skipped by description: " + (", ".join(f"{k}: {v}" for k, v in skipped.most_common()) or "none"))

    if unverified:
        print(f"Unverified (no description, retried next run): {unverified}")
    if closed or reopened:
        print(f"Closed (gone from the board {MISSES_TO_CLOSE} runs in a row): {closed}, reopened: {reopened}")
    if gone_now:
        print(f"Closed (missing from the board, and its site says gone): {len(gone_now)}")
    if relisted:
        print(f"Reopened (closed by the open check, still listed, open when asked again): {len(reopened_now)}"
              f" of {len(relisted)}")
    if backlog:
        print(f"\n📦 {backlog} backlog matches saved from first-time companies (not shown as new)")
    print(f"\n🆕 {len(new_matches)} new matches since last run\n")
    if ref := sum(1 for j, _, _ in new_matches if j.company.lower() in contacts):
        print(f"🤝 {ref} of them at a company where you have a referral\n")   # counts only: no names in CI logs
    weekly_found()
    show = new_matches

    if quiet():
        return new_matches

    referral = {c["company"]: c["referral"] for c in companies}
    show.sort(key=lambda m: (m[0].tier, m[0].company))
    for j, flags, yrs in show:
        tags = flags + ([f"{yrs}+ yrs"] if yrs else [])
        tag = f"  [{', '.join(tags)}]" if tags else ""
        print(f"[T{j.tier}] {j.company} | {j.title} | {j.location}{tag}\n      {j.url}")
        if referral.get(j.company):
            print(f"      referral: {referral[j.company]}")
    return new_matches


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tiers", help="comma-separated, e.g. 1,2 (default: all)")
    parser.add_argument("--ats", help="comma-separated, e.g. workday or greenhouse,lever,ashby (default: all)")
    parser.add_argument("--recheck", action="store_true",
                        help="re-fetch descriptions and re-judge known jobs (after changing filters)")
    args = parser.parse_args()
    load_env()
    asyncio.run(run({int(t) for t in args.tiers.split(",")} if args.tiers else None, args.recheck,
                    set(args.ats.split(",")) if args.ats else None))
