"""Workday job-alert emails in your Gmail (read-only, the same sign-in as recon/sources/gmail.py).

A company's Workday career site emails a saved search's new jobs from its own address,
<tenant>@myworkday.com (e.g. nvidia@myworkday.com). Recon reads those emails and takes each job
link (…myworkdayjobs.com/<site>/job/<place>/<Title>_<ReqID>) with the title shown in the email.
No Workday page is requested: while Workday's Security Check blocks Recon, the email is the source.
So there is no description to judge: these are matches flagged "from Workday alert", title and
location filters only. Companies that send from their own domain: add it to WORKDAY_ALERT_SENDERS
(comma-separated, e.g. careers@boeing.com).
companies.csv row: "Workday alerts,workday_alerts,workday,2". Without the GMAIL_* settings it does nothing.
"""
import html
import os
import re
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from recon.filters import classify
from recon.models import Job
from recon.sources import gmail
from recon.sources.workday import WORKDAY_HOST

FLAG = "from Workday alert"
# <a href="...">Title</a>; the title may sit in nested tags
ANCHOR = re.compile(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.I | re.S)
TAGS = re.compile(r"<[^>]+>")
# /en-US/NVIDIAExternalCareerSite/job/US-CA-Santa-Clara/Software-Engineer_JR2008123
JOB_PATH = re.compile(r"^/(?:[a-z]{2}-[A-Z]{2}/)?(?P<site>[^/]+)/job/(?:(?P<place>[^/]+)/)?(?P<slug>[^/]+?)_(?P<req>[A-Za-z0-9-]+)/?$")
GENERIC = re.compile(r"^(view|apply|see|more|view job|apply now|learn more|details)\b", re.I)


def query() -> str:
    senders = ["myworkday.com"] + [s.strip() for s in os.environ.get("WORKDAY_ALERT_SENDERS", "").split(",") if s.strip()]
    return f"from:({' OR '.join(senders)}) {gmail.WINDOW}"


def unwrap(url: str) -> str:
    """A click-tracking link that carries the real one in its query (?url=https%3A...): that one."""
    for values in parse_qs(urlparse(url).query).values():
        for v in values:
            if v.startswith("http") and WORKDAY_HOST.search(urlparse(v).hostname or ""):
                return v
    return url


def humanize(slug: str) -> str:
    """'Software-Engineer---New-College-Grad-2026' -> 'Software Engineer - New College Grad 2026'."""
    return " - ".join(" ".join(part.replace("-", " ").split()) for part in unquote(slug).split("---")).strip()


def alert_jobs(message: dict, tenants: dict[str, dict]) -> tuple[list[Job], int]:
    """Workday job links in one email -> (jobs, links that weren't Workday jobs). tenants: tenant ->
    its companies.csv row (name, tier)."""
    jobs, other = {}, 0
    for body in gmail.bodies(message.get("payload", {})):
        for href, text in ANCHOR.findall(body):
            url = unwrap(html.unescape(href))
            u = urlparse(url)
            m = JOB_PATH.match(u.path) if WORKDAY_HOST.search(u.hostname or "") else None
            if not m:
                other += not gmail.NOT_JOBS.search(url)
                continue
            tenant = u.hostname.split(".")[0].lower()
            title = " ".join(html.unescape(TAGS.sub(" ", text)).split())
            key = f"workday:{tenant}:{m['req']}"   # the Workday source's ID: the same job when it scans again
            if key in jobs and not GENERIC.match(title) and title:
                jobs[key].title = title   # a later anchor with the real title (the first was "View job")
            if key in jobs:
                continue
            row = tenants.get(tenant, {})
            jobs[key] = Job(
                job_id=key, company=row.get("company") or tenant.title(),
                title=title if title and not GENERIC.match(title) else humanize(m["slug"]),
                location=humanize(m["place"] or ""), url=f"{u.scheme}://{u.hostname}{u.path}",
                posted_at=None, source="workday", tier=int(row.get("tier") or 2), description="", via="alert")
    return list(jobs.values()), other


async def fetch(client: httpx.AsyncClient, company: dict) -> list[Job]:
    """company: its companies.csv row plus, from main, known (job IDs already saved)."""
    company["partial"] = True   # alerts aren't a board: never used to auto-close
    if not gmail.signed_in():
        return []
    from recon.main import load_companies   # imports this
    tenants = {c["slug"].split("|")[0].lower(): c for c in load_companies() if c["ats"] == "workday"}
    msgs = await gmail.messages(client, await gmail.access_token(client), query())
    found, other = {}, 0
    for m in msgs:
        jobs, n = alert_jobs(m, tenants)
        other += n
        for j in jobs:
            found.setdefault(j.job_id, j)
    jobs = [j for j in found.values() if j.job_id not in company.get("known", ()) and classify(j)[0]]
    print(f"Workday alerts: {len(msgs)} emails, {len(found)} job links ({other} other links),"
          f" {len(jobs)} new postings")
    return jobs
