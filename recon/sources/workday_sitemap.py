"""Workday career sites' public sitemap (the list of job pages a site offers search engines) and each job
page's JobPosting data (schema.org JSON-LD, what Google for Jobs reads). A different way into Workday
while its job-search API shows Recon a Security Check page. Never a way around that check: robots.txt is
obeyed, any Security Check page stops it, and requests go one at a time, slowly.

    python -m recon.sources.workday_sitemap --test nvidia|wd5|NVIDIAExternalCareerSite
        one test from GitHub Actions: robots.txt, the sitemap, one job page. Prints status codes and
        counts only (logs are public)

Tested Dec 5, 2026 (two passes from GitHub, Nvidia): the first got robots.txt (names the sitemap), a
sitemap of 100 job URLs without lastmod, and a job page whose JobPosting had the title, date, location,
ID and full description (4,505 characters). Twenty minutes later the second pass got the Security
Check on robots.txt itself. The sitemap sits behind the same protection as the job-search API, and
whether a run gets through depends on the runner. Retrying until one does would be getting around the
block, so this is a test only, not a Recon source.
"""
import argparse
import asyncio
import json
import re
import urllib.robotparser
from xml.etree import ElementTree

import httpx

from recon.sources.workday import BASE, blocked, parse_slug
from recon.text import strip_html

UA = "recon-jobs/0.2"
GAP = 3   # seconds between test requests
LD_JSON = re.compile(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I)


def robots(text: str, base: str) -> tuple[urllib.robotparser.RobotFileParser, list[str]]:
    """robots.txt -> (its rules, the sitemaps it names)."""
    rp = urllib.robotparser.RobotFileParser(f"{base}/robots.txt")
    rp.parse(text.splitlines())
    return rp, rp.site_maps() or []


def sitemap_urls(xml: str) -> list[tuple[str, str | None]]:
    """(page URL, lastmod) for each <url> in a sitemap (namespaces ignored)."""
    out = []
    for el in ElementTree.fromstring(xml.encode()).iter():
        if el.tag.rsplit("}", 1)[-1] == "url":
            kids = {k.tag.rsplit("}", 1)[-1]: (k.text or "").strip() for k in el}
            if kids.get("loc"):
                out.append((kids["loc"], kids.get("lastmod") or None))
    return out


def job_posting(html: str) -> dict | None:
    """The schema.org JobPosting on a job page, or None."""
    for block in LD_JSON.findall(html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for item in data if isinstance(data, list) else data.get("@graph", [data]):
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


def describe(status: int, r: httpx.Response | None) -> str:
    if r is None:
        return str(status)
    kind = r.headers.get("content-type", "").split(";")[0]
    return f"{r.status_code} {kind}" + (" SECURITY CHECK" if blocked(r) else "")


REQ_ID = re.compile(r"_([A-Za-z]*-?\d[\w-]*)$")   # ".../Software-Engineer_JR2008123" -> JR2008123


async def test(slug: str, transport=None, gap: float = GAP, pages: int = 1) -> dict:
    """One polite pass: robots.txt, the sitemap it names (or the site's /siteMap.xml), one job page.
    Stops at the first Security Check page or robots.txt disallow. Returns what each step got."""
    tenant, wd, site = parse_slug(slug)
    base = BASE.format(tenant=tenant, wd=wd)
    out = {"robots": None, "sitemap": None, "urls": 0, "lastmod": 0, "job_page": None, "jobposting": None}
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": UA}, follow_redirects=True,
                                 transport=transport) as client:
        r = await client.get(f"{base}/robots.txt")
        out["robots"] = describe(r.status_code, r)
        if blocked(r):
            return out
        rp, maps = robots(r.text, base) if r.status_code == 200 else (None, [])
        mine = [m for m in maps if f"/{site}/".lower() in m.lower()] or [f"{base}/{site}/siteMap.xml"]
        if rp and not rp.can_fetch(UA, mine[0]):
            out["sitemap"] = "disallowed by robots.txt"
            return out
        await asyncio.sleep(gap)
        r = await client.get(mine[0])
        out["sitemap"] = describe(r.status_code, r) + ("" if mine[0] in maps else " (not named in robots.txt)")
        if r.status_code != 200 or blocked(r):
            return out
        try:
            urls = sitemap_urls(r.text)
        except ElementTree.ParseError:
            out["sitemap"] += " (not XML)"
            return out
        out["urls"], out["lastmod"] = len(urls), sum(1 for _, m in urls if m)
        out["root"] = ElementTree.fromstring(r.text.encode()).tag.rsplit("}", 1)[-1]   # urlset or sitemapindex
        out["crawl_delay"] = rp.crawl_delay(UA) if rp else None
        jobs = [u for u, _ in urls if "/job/" in u]
        out["job_urls"] = len(jobs)
        out["slug_with_req_id"] = sum(1 for u in jobs if REQ_ID.search(u))
        out["dates"] = []   # datePosted of the first and last job pages: is the list newest first?
        for i, url in enumerate(jobs[:1] + jobs[-1:] if pages > 1 else jobs[:1]):
            if rp and not rp.can_fetch(UA, url):
                out["job_page"] = "disallowed by robots.txt"
                return out
            await asyncio.sleep(gap)
            r = await client.get(url)
            out["job_page"] = describe(r.status_code, r)
            if r.status_code != 200 or blocked(r):
                return out
            if post := job_posting(r.text):
                out["dates"].append(post.get("datePosted"))
                if i == 0:
                    out["jobposting"] = sorted(k for k in post if not k.startswith("@"))
                    out["description_chars"] = len(strip_html(post.get("description")))
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--test", required=True, help="tenant|wdN|site")
    p.add_argument("--pages", type=int, default=1, help="job pages to open: 1, or 2 (first and last)")
    args = p.parse_args()
    result = asyncio.run(test(args.test, pages=args.pages))
    for k, v in result.items():
        print(f"{k}: {v}")
