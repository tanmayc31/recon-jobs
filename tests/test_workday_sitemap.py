import asyncio

import httpx
from recon.sources import workday_sitemap as ws

SLUG = "nvidia|wd5|NVIDIAExternalCareerSite"
ROBOTS = """User-agent: *
Disallow: /*/apply
Sitemap: https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/siteMap.xml
"""
SITEMAP = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/US-CA-Santa-Clara/Software-Engineer_JR2008123</loc><lastmod>2026-12-03</lastmod></url>
<url><loc>https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite</loc></url>
</urlset>"""
PAGE = """<html><head><script type="application/ld+json">{"@context":"http://schema.org","@type":"JobPosting",
"title":"Software Engineer","datePosted":"2026-12-03","identifier":{"value":"JR2008123"},
"description":"<p>Build CUDA tools. 0-2 years.</p>","employmentType":"FULL_TIME",
"jobLocation":{"@type":"Place","address":{"addressLocality":"Santa Clara","addressCountry":"United States of America"}}}
</script></head><body></body></html>"""


def run(handler):
    return asyncio.run(ws.test(SLUG, httpx.MockTransport(handler), gap=0))


def test_sitemap_test_reads_robots_sitemap_and_one_job_page():
    asked = []

    def handler(req):
        asked.append(req.url.path)
        body = {"/robots.txt": ROBOTS, "/NVIDIAExternalCareerSite/siteMap.xml": SITEMAP}.get(req.url.path, PAGE)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"})
    out = run(handler)
    assert asked == ["/robots.txt", "/NVIDIAExternalCareerSite/siteMap.xml",
                     "/en-US/NVIDIAExternalCareerSite/job/US-CA-Santa-Clara/Software-Engineer_JR2008123"]
    assert out["urls"] == 2 and out["lastmod"] == 1
    assert out["jobposting"] == ["datePosted", "description", "employmentType", "identifier", "jobLocation", "title"]
    assert out["description_chars"] > 10


def test_sitemap_test_stops_at_the_security_check():
    asked = []

    def handler(req):
        asked.append(req.url.path)
        return httpx.Response(429, text="Security Check", headers={"content-type": "text/html"})
    out = run(handler)
    assert asked == ["/robots.txt"] and "SECURITY CHECK" in out["robots"] and out["sitemap"] is None


def test_sitemap_test_obeys_robots_txt():
    asked = []

    def handler(req):
        asked.append(req.url.path)
        return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
    assert run(handler)["sitemap"] == "disallowed by robots.txt" and asked == ["/robots.txt"]
