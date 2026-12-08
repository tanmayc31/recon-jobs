"""Workday career sites. Config slug = tenant|wdN|site, e.g. nvidia|wd5|NVIDIAExternalCareerSite.

The search list has no descriptions, so we fetch the detail page only for new jobs
that pass the title + location filter (far fewer requests).
"""
import asyncio
import re

import httpx
from recon.filters import classify, place_unknown, title_passes, with_country
from recon.models import Job
from recon.text import strip_html

BASE = "https://{tenant}.{wd}.myworkdayjobs.com"
PAGE = 20          # Workday's max page size
DELAY = 0.2        # seconds between requests, be polite
MAX_OFFSET = 5000  # safety stop; "total" is 0 after page 1, so we don't trust it
CAP = 2000         # Workday returns at most this many results per search
# Tier 3 (hundreds of discovered tenants) and big boards: search instead of paging through every
# posting. The title filter needs "engineer"/"developer" (or SWE/SDE/SRE) anyway.
SEARCHES = ["engineer", "developer"]
# Big boards (RTX 4,600 postings, Nvidia 2,000+) ran past the 2-minute company timeout. Above
# BIG_BOARD, filter with the board's own facets: US, regular full-time, software/engineering family.
# Still above it after filtering: fetch PARALLEL_PAGES pages at a time.
BIG_BOARD = 1000
PARALLEL_PAGES = 3
RETRIES = 3        # 429s: wait 1s, 2s, 4s, then give up on the company this run
MAX_FACET_VALUES = 100   # RTX's 386 US sites in one request -> HTTP 500; 100 at a time works
US_COUNTRY = re.compile(r"^(united states( of america)?|usa|us)$", re.I)
# RTX: "US-IA-CEDAR RAPIDS-112 ~ ..."; Cisco: "Seattle, Washington, US" (92 of its US sites end that way)
US_SITE = re.compile(r"^US[-\s,]|[,\s]US$|\bUnited States\b|\bUSA\b")
NOT_REGULAR = re.compile(r"intern|co-?op|contract|temp|apprentice|fixed term|trainee|academic|part[- ]time", re.I)
FULL_TIME = re.compile(r"full", re.I)
SOFTWARE_FAMILY = re.compile(r"engineer|software|technolog|\bIT\b|digital|univ|graduate|campus|early career",
                             re.I)   # Nvidia's new-grad roles sit under "Univ Employment"
# "4 Locations" in search results -> real list only in the detail
MULTI = re.compile(r"^\d+\s+locations?$", re.I)


def search_id(posting: dict) -> str:
    """Requisition ID from a search result: the bullet the path ends with ("..._R1003192-1").
    Not simply bullets[0]: F5 lists ['0', 'RP1038981'], which gave every F5 job the ID "0"."""
    path = posting["externalPath"]
    for b in posting.get("bulletFields") or []:
        if b and re.search(rf"_{re.escape(b)}(-\d+)?$", path):
            return b
    return path


def parse_slug(slug: str) -> tuple[str, str, str]:
    tenant, wd, site = slug.split("|")
    return tenant, wd, site


async def fetch(client: httpx.AsyncClient, company: dict) -> list[Job]:
    tenant, wd, site = parse_slug(company["slug"])
    base = BASE.format(tenant=tenant, wd=wd)
    api = f"{base}/wday/cxs/{tenant}/{site}"

    postings, seen = [], set()
    for search in SEARCHES if int(company["tier"]) >= 3 else [""]:
        first = await search_page(client, api, search, 0)
        filters, firsts = [{}], [first]
        if (first.get("total") or 0) > BIG_BOARD:   # "total" is only right on page 1
            filters = big_board_facets(first.get("facets") or []) or [{}]
            if filters != [{}]:
                firsts = [await search_page(client, api, search, 0, f) for f in filters]
        parallel = sum(f.get("total") or 0 for f in firsts) > BIG_BOARD   # still big after filtering
        if filters != [{}] or any((f.get("total") or 0) >= CAP for f in firsts):
            # filtered or cut off: a job we don't see may still be open, so this listing closes nothing
            company["partial"] = True
        for facets, page1 in zip(filters, firsts):
            await page_through(client, api, search, postings, seen, page1, facets, parallel)

    jobs = []
    for p in postings:
        loc = p.get("locationsText", "") or ""
        job = Job(
            job_id=f"workday:{tenant}:{search_id(p)}",
            company=company["company"],
            title=p.get("title", ""),
            location="Multiple Locations" if MULTI.match(loc) else loc,
            url=f"{base}/{site}{p['externalPath']}",
            posted_at=p.get("postedOn"),   # relative text: "Posted 30+ Days Ago"
            source="workday",
            tier=int(company["tier"]),
            description="",
        )
        # known jobs keep their stored verdict, so skip the detail request
        # ...and a place we can't read ("Corporate Office Newport") gets the detail too: its country decides
        if job.job_id not in company.get("known", ()) and (
                classify(job)[0] or (place_unknown(job.location) and title_passes(job))):
            await add_detail(client, api, p["externalPath"], job, tenant)
        jobs.append(job)
    return jobs


def flat_facets(facets: list[dict]) -> dict[str, list[dict]]:
    """facetParameter -> values. Location facets nest inside a group (Nvidia's locationMainGroup)."""
    out = {}
    for f in facets:
        values = f.get("values") or []
        nested = [v for v in values if "facetParameter" in v]
        if nested:
            out |= flat_facets(nested)
        else:
            out[f["facetParameter"]] = values
    return out


def big_board_facets(facets: list[dict]) -> list[dict[str, list[str]]]:
    """appliedFacets for a big board: US, regular full-time, software/engineering family (where offered).
    One dict per request: a long list of US sites is split into chunks of MAX_FACET_VALUES."""
    applied, sites = {}, {}
    for param, values in flat_facets(facets).items():
        name = param.lower()
        pick = lambda rx, keep=True: [v["id"] for v in values if bool(rx.search(v.get("descriptor", ""))) == keep]
        if "location" in name or "country" in name:
            if ids := pick(US_COUNTRY):
                applied[param] = ids
            elif ids := pick(US_SITE):
                sites[param] = ids
        elif name.startswith("workersubtype") or name.startswith("workertype"):
            ids = pick(NOT_REGULAR, keep=False)
            if 0 < len(ids) < len(values):
                applied[param] = ids
        elif name.startswith("timetype"):
            if ids := pick(FULL_TIME):
                applied[param] = ids
        elif name.startswith("jobfamily"):
            if ids := pick(SOFTWARE_FAMILY):
                applied[param] = ids
    if not any("location" in k.lower() or "country" in k.lower() for k in applied) and sites:
        best = max(sites, key=lambda k: len(sites[k]))   # no country facet: every US site
        applied[best] = sites[best]
    if "jobFamilyGroup" in applied:
        applied.pop("jobFamily", None)   # the group is enough; both would AND together
    long = next((k for k, ids in applied.items() if len(ids) > MAX_FACET_VALUES), None)
    if not long:
        return [applied] if applied else []
    ids = applied[long]
    return [applied | {long: ids[i:i + MAX_FACET_VALUES]} for i in range(0, len(ids), MAX_FACET_VALUES)]


# A Workday job link: <tenant>.wdN.myworkdayjobs.com/[en-US/]<site>/job/<place>/<Title>_<ReqID>, or Snap's
# wdN.myworkdaysite.com/recruiting/<tenant>/<site>/job/... A repost adds one digit ("_R1003192-1"; Microchip's
# "_R3011-26" is the req itself);
# reqs may hold underscores ("_JR_2827", "_R26_0000036450"); title slugs never do.
JOB_LINK = re.compile(r"^/(?:recruiting/(?P<tenant>[^/]+)/)?(?:[a-z]{2}-[A-Z]{2}/)?(?P<site>[^/]+)/job/"
                      r"(?:(?P<place>[^/]+)/)?(?P<slug>[^/_]*)_(?P<req>[A-Za-z0-9_-]+?)(?:-\d)?/?$")


def link_id(url: str) -> tuple[str, re.Match] | None:
    """A Workday job link -> (the Workday scan's own job ID "workday:<tenant>:<req>", the path match), so a
    job from an alert email or a provider is the same job Recon's scan saves. Not a Workday job link: None."""
    from urllib.parse import urlparse
    u = urlparse(url or "")
    if not WORKDAY_HOST.search(u.hostname or ""):
        return None
    m = JOB_LINK.match(u.path)
    if not m or not re.search(r"\d", m["req"]):
        return None
    return f"workday:{(m['tenant'] or u.hostname.split('.')[0]).lower()}:{m['req']}", m


class Blocked(httpx.RequestError):
    """Workday's "Security Check: Enable JavaScript and cookies to continue" page (an HTML 429): it
    refuses automated clients. From Dec 1 ~23:00 UTC it turned away most of Recon's Workday requests,
    a day after Recon's Workday traffic doubled. We ask less; we never try to get around it.
    An httpx.HTTPError, so every caller treats it as a failed request (linkcheck: couldn't tell)."""


def blocked(r: httpx.Response) -> bool:
    return r.status_code == 429 and "html" in r.headers.get("content-type", "")


WORKDAY_HOST = re.compile(r"(^|\.)(myworkdayjobs|myworkdaysite)\.com$", re.I)
AT_ONCE = 2     # Workday requests in flight, across every tenant
PAUSE = 0.5     # seconds between the starts of two Workday requests: at most 2 a second


class Polite(httpx.AsyncBaseTransport):
    """Every Workday request in this process (one GitHub job = one run) goes through one gate:
    AT_ONCE at a time, PAUSE apart. After any tenant's Security Check page, no more Workday requests
    this run: each raises Blocked without being sent. While Workday is paused (load_pause), none at
    all. Other hosts pass straight through."""
    stopped = False                 # class-wide: the whole run, every client
    paused: str | None = None       # since when Workday is paused (from the database), or None
    _gates: dict = {}               # event loop -> (semaphore, lock, [last start])

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None):
        self.inner = inner or httpx.AsyncHTTPTransport()

    @classmethod
    def gate(cls):
        loop = asyncio.get_running_loop()
        if loop not in cls._gates:
            cls._gates = {loop: (asyncio.Semaphore(AT_ONCE), asyncio.Lock(), [0.0])}
        return cls._gates[loop]

    async def handle_async_request(self, request):
        if not WORKDAY_HOST.search(request.url.host):
            return await self.inner.handle_async_request(request)
        if Polite.stopped or Polite.paused:
            raise Blocked("Workday stopped for this run (security check)", request=request)
        sem, lock, last = self.gate()
        async with sem:
            async with lock:   # space the starts PAUSE apart
                loop = asyncio.get_running_loop()
                if (wait := last[0] + PAUSE - loop.time()) > 0:
                    await asyncio.sleep(wait)
                last[0] = loop.time()
            if Polite.stopped:
                raise Blocked("Workday stopped for this run (security check)", request=request)
            r = await self.inner.handle_async_request(request)
        if blocked(r):
            Polite.stopped = True
            await r.aclose()
            raise Blocked(f"security check at {request.url.host}", request=request)
        return r

    async def aclose(self):
        await self.inner.aclose()


# After a Security Check page Workday is paused: no Workday requests from any lane, open check or
# Add job, except ONE test request a day (recon.main, from GitHub's runners only). Real job data
# back: the pause ends and that run scans Workday as usual. Rows in the chores table:
PAUSED = "workday-paused"   # last_run_at: when the block was seen. No row: not paused
TEST = "workday-test"       # last_run_at: the last daily test request
TEST_HOUR = 14              # UTC (9-10 am US Eastern): the first lane run after it sends the test


def load_pause(store) -> str | None:
    """Since when Workday is paused, or None; also sets Polite.paused for this process."""
    row = store.execute("SELECT last_run_at FROM chores WHERE name = ?", (PAUSED,)).fetchone()
    Polite.paused = row[0] if row else None
    return Polite.paused


def pause_from_db():
    """load_pause for scripts without a store of their own (discover, sponsors). No database: not paused."""
    import os
    from recon.store import Store
    try:
        store = Store(url=os.environ.get("DATABASE_URL"))
        load_pause(store)
        store.close()
    except Exception:
        pass


def save_pause(store, since: str | None):
    """Pause Workday from `since`, or (None) end the pause."""
    store.execute("DELETE FROM chores WHERE name = ?", (PAUSED,))
    if since:
        store.execute("INSERT INTO chores (name, last_run_at) VALUES (?, ?)", (PAUSED, since))
    Polite.paused = since


def note_block(store, at: str):
    """A Security Check page this run (Polite.stopped) while not paused: pause Workday from now on."""
    if Polite.stopped and not Polite.paused:
        save_pause(store, at)


def test_target(companies: list[dict]) -> dict | None:
    """The company the daily test asks: the first Tier 1 Workday company in companies.csv."""
    return next((c for c in sorted(companies, key=lambda c: int(c["tier"])) if c["ats"] == "workday"), None)


async def test_request(client, company: dict) -> bool:
    """ONE request (no retries): page 1 of the company's job search, one posting. True only when it
    returns real job data. Goes through the client's Polite gate, so it must be called unpaused."""
    tenant, wd, site = parse_slug(company["slug"])
    try:
        r = await client.post(f"{BASE.format(tenant=tenant, wd=wd)}/wday/cxs/{tenant}/{site}/jobs",
                              json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
        return r.status_code == 200 and bool(r.json().get("jobPostings"))
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


async def search_page(client, api, search, offset, facets=None) -> dict:
    for attempt in range(RETRIES + 1):
        r = await client.post(f"{api}/jobs", json={"appliedFacets": facets or {}, "limit": PAGE,
                                                   "offset": offset, "searchText": search})
        if blocked(r):   # without the Polite transport (tests, scripts): still never retried
            raise Blocked("security check")
        if r.status_code != 429 or attempt == RETRIES:
            break
        await asyncio.sleep(2 ** attempt)   # back off: 1s, 2s, 4s
    r.raise_for_status()
    return r.json()


def add_fresh(page: list[dict], postings: list, seen: set) -> bool:
    fresh = [p for p in page if p.get("externalPath") and p["externalPath"] not in seen]
    for p in fresh:
        seen.add(p["externalPath"])
        postings.append(p)
    return bool(fresh)


async def page_through(client, api, search, postings, seen, first, facets=None, parallel=False):
    """Add every posting for this search to postings. first: page 1, already fetched.
    parallel: the board is still big after filtering, so fetch PARALLEL_PAGES pages at a time."""
    total = first.get("total") or 0
    if not add_fresh(first.get("jobPostings") or [], postings, seen):
        return
    if parallel:
        sem = asyncio.Semaphore(PARALLEL_PAGES)

        async def one(offset):
            async with sem:
                data = await search_page(client, api, search, offset, facets)
                await asyncio.sleep(DELAY)
                return data.get("jobPostings") or []
        pages = await asyncio.gather(*(one(o) for o in range(PAGE, min(total, MAX_OFFSET), PAGE)))
        for page in pages:
            add_fresh(page, postings, seen)
        return
    offset = PAGE
    while offset < MAX_OFFSET:
        await asyncio.sleep(DELAY)
        data = await search_page(client, api, search, offset, facets)
        if not add_fresh(data.get("jobPostings") or [], postings, seen):
            break   # out of results, or past Workday's 2000 cap (it wraps back to page 1)
        offset += PAGE


async def add_detail(client, api, path, job, tenant):
    r = await client.get(f"{api}{path}")
    await asyncio.sleep(DELAY)
    if r.status_code != 200:
        return   # keep the search-level job; main will judge it without a description
    info = r.json().get("jobPostingInfo") or {}
    if info.get("jobReqId"):
        job.job_id = f"workday:{tenant}:{info['jobReqId']}"   # same req across reposts
    places = [info.get("location")] + (info.get("additionalLocations") or [])
    job.location = with_country("; ".join(p for p in places if p) or job.location,
                                (info.get("country") or {}).get("descriptor"))
    job.url = info.get("externalUrl") or job.url
    job.posted_at = info.get("postedOn") or job.posted_at
    job.description = strip_html(info.get("jobDescription"))
