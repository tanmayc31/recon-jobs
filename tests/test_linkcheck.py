import asyncio
import json

import httpx

from recon import linkcheck
from recon.linkcheck import check_open as real_check_open   # conftest replaces the module's copy
from recon.models import Job
from recon.store import Store

AUTODESK = "https://autodesk.wd1.myworkdayjobs.com/Ext/job/Novi-MI-USA/Software-Engineer_26WD102129-1"
FIDELITY = ("https://wd1.myworkdaysite.com/recruiting/fmr/FidelityCareers/job/Durham-NC/"
            "Senior-Front-End-Developer--Angular--TypeScript--NodeJS--REST-APIs-_2132735")


def job(job_id, source, url, source_ids=None, title="Software Engineer"):
    return {"job_id": job_id, "source": source, "url": url, "source_ids": source_ids, "company": "Co", "title": title}


def test_workday_api_from_public_urls():
    assert linkcheck.workday_api(AUTODESK) == \
        "https://autodesk.wd1.myworkdayjobs.com/wday/cxs/autodesk/Ext/job/Novi-MI-USA/Software-Engineer_26WD102129-1"
    assert linkcheck.workday_api(FIDELITY).startswith(
        "https://fmr.wd1.myworkdayjobs.com/wday/cxs/fmr/FidelityCareers/job/Durham-NC/")
    assert linkcheck.workday_api("https://cox.wd1.myworkdayjobs.com/en-US/Cox_External_Career_Site_1/job/"
                                 "Burlington-VT/Software-Engineer-II_R202684945").endswith(
        "/wday/cxs/cox/Cox_External_Career_Site_1/job/Burlington-VT/Software-Engineer-II_R202684945")


def handler(req):
    url = str(req.url)
    if "/wday/cxs/autodesk/" in url:       # real: taken down -> 403 "permission denied"
        return httpx.Response(403, json={"errorCode": "S22", "message": "permission denied"})
    if "/wday/cxs/" in url:
        return httpx.Response(200, json={"jobPostingInfo": {"title": "Software Engineer"}})
    if "boards-api.greenhouse.io" in url:
        return httpx.Response(200 if url.endswith("/8304038") else 404, json={})
    if "api.lever.co" in url:
        return httpx.Response(404 if "gone" in url else 200, json={})
    if "api.ashbyhq.com" in url:             # listed on both boards
        return httpx.Response(200, json={"jobs": [{"id": "a1"}, {"id": "a2", "isListed": False}]})
    if url == "https://jobs.ashbyhq.com/maple":
        return httpx.Response(404)           # real: Maple's Ashby job pages are switched off
    if "jobs.ashbyhq.com" in url:
        return httpx.Response(200)
    if "amazon.jobs/en/jobs/10601870" in url:
        return httpx.Response(404)
    return httpx.Response(200)


def run(jobs, monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)
    return {j["job_id"]: ok for j, ok in asyncio.run(real_check_open(jobs, httpx.MockTransport(handler)))}


def test_open_and_gone_per_source(monkeypatch):
    assert run([
        job("workday:autodesk:26WD102129", "workday", AUTODESK),
        job("workday:fmr:2132735", "workday", FIDELITY),
        job("greenhouse:coinbase:8304038", "greenhouse", "https://www.coinbase.com/careers/positions/8304038"),
        job("greenhouse:coinbase:1", "greenhouse", "https://www.coinbase.com/careers/positions/1"),
        job("lever:co:gone", "lever", "https://jobs.lever.co/co/gone"),
        job("ashby:co:a1", "ashby", "https://jobs.ashbyhq.com/co/a1"),
        job("ashby:co:a2", "ashby", "https://jobs.ashbyhq.com/co/a2"),
        job("ashby:maple:a1", "ashby", "https://jobs.ashbyhq.com/maple/a1"),
        job("ashby:cursor:a1", "ashby", "https://cursor.com/careers/software-engineer"),
        job("amazon:abc", "amazon", "https://www.amazon.jobs/en/jobs/10601990/sde", "10601870,10601990"),
    ], monkeypatch) == {
        "workday:autodesk:26WD102129": False, "workday:fmr:2132735": True,
        "greenhouse:coinbase:8304038": True, "greenhouse:coinbase:1": False,
        "lever:co:gone": False,
        "ashby:co:a1": True, "ashby:co:a2": False,          # a2: unlisted
        "ashby:maple:a1": False,                            # listed, but no job page opens
        "ashby:cursor:a1": True,                            # switched off too, but cursor.com has the page
        "amazon:abc": True,                                 # one of its requisitions is still up
    }


def test_daily_recheck_closes_gone_jobs_in_new_backlog_and_later(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(linkcheck, "DELAY", 0)
    monkeypatch.setattr(linkcheck, "check_open", real_check_open)
    monkeypatch.setattr(linkcheck, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    s = Store(tmp_path / "t.db")
    rows = {  # job_id: (url, status)
        "workday:autodesk:26WD102129": (AUTODESK, "new"),
        "workday:autodesk:R2": (AUTODESK.replace("26WD102129-1", "R2"), "later"),
        "workday:autodesk:R3": (AUTODESK.replace("26WD102129-1", "R3"), "applied"),   # not checked
        "lever:co:gone": ("https://jobs.lever.co/co/gone", "backlog"),
        "lever:co:ok": ("https://jobs.lever.co/co/ok", "new"),
    }
    for job_id, (url, status) in rows.items():
        s.upsert_many([(Job(job_id, "Co", "Software Engineer", "Austin, TX", url, None, job_id.split(":")[0], 1, "x"),
                        "match", None, None, status)])
    s.commit()
    assert asyncio.run(linkcheck.recheck_open(httpx.MockTransport(handler))) == (4, 3)
    closed = dict(Store(tmp_path / "t.db").execute("SELECT job_id, closed_at IS NOT NULL FROM jobs").fetchall())
    assert closed == {"workday:autodesk:26WD102129": 1, "workday:autodesk:R2": 1, "workday:autodesk:R3": 0,
                      "lever:co:gone": 1, "lever:co:ok": 0}
    assert "4 jobs in New/Backlog/Later, 3 gone and closed" in capsys.readouterr().out


def test_rendered_page_verdicts():
    # real rendered text (Nov 2026) from the four links that looked fine by HTTP status
    for text in ["Skip to main content Sign In Search for Jobs The page you are looking for doesn't exist. "
                 "Search for Jobs Follow Us © 2026 Workday, Inc.",
                 "Page not found The page you requested was not found Powered by Privacy Policy"]:
        assert linkcheck.verdict("Cloud Platform Engineer I", text) == "dead"
    cursor = ("Skip to content Cursor Models Product Careers Software Engineer, New Grad 2027 Engineering · "
              "Full-time · San Francisco, CA; New York, NY; Palo Alto, CA Apply")
    assert linkcheck.verdict("Software Engineer, New Grad 2027", cursor) == "ok"
    # a redirect to the careers home page: no dead message, but not the job either
    assert linkcheck.verdict("Site Reliability Engineer (US - Pacific time)",
                             "Products Pricing Docs Community Company Careers at PostHog Open roles") == "no title"


def test_list_jobs_are_open_while_listed_and_the_page_loads(monkeypatch):
    from recon.sources import listings
    monkeypatch.setattr(linkcheck, "DELAY", 0)
    monkeypatch.setenv("RECON_PERSONAL_LISTS", "1")   # every list on: membership counts

    def lists(req):
        url = str(req.url)
        lists = {u: kind for kind, u, _ in listings.LISTS.values()}
        if lists.get(url) == "json":
            return httpx.Response(200, json=[{"id": "id-3", "active": True, "url": "https://www.google.com/x"},
                                             {"id": "id-4", "active": False, "url": "https://www.google.com/y"}])
        if lists.get(url) == "markdown":
            return httpx.Response(200, text="")
        return httpx.Response(404 if "gone" in url else 200)
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("list:id-3", "list", "https://www.google.com/about/careers/x", "id-3"),
        job("list:id-4", "list", "https://www.google.com/about/careers/y", "id-4"),         # off the list
        job("list:id-5", "list", "https://www.google.com/about/careers/gone", "id-5"),       # not listed
    ], httpx.MockTransport(lists)))}
    assert got == {"list:id-3": True, "list:id-4": False, "list:id-5": False}


def test_rendered_list_pages_open_gone_or_blocked(monkeypatch):
    # real rendered text (Nov 2026): Microsoft's page loads but the job is closed; Tesla and
    # Citadel Securities put bot protection in front of a headless browser: can't tell, keep it
    pages = {
        "list:ms": "Careers Single Position View All Jobs Software Engineering IC2 United States, Washington, Redmond "
                   "No longer accepting applications. Job number 200064642",
        "list:tesla": "Access Denied You don't have permission to access \"http://www.tesla.com/careers/search/job/240332\"",
        "list:citadel": "www.citadelsecurities.com Performing security verification This website uses a security service",
        "list:apple": "Graphics Software Content Engineer Orlando, Florida, United States Software and Services",
    }

    async def render(jobs, wait=6):
        return [dict(j, page=linkcheck.verdict(j["title"], pages[j["job_id"]]), text=pages[j["job_id"]]) for j in jobs]
    monkeypatch.setattr(linkcheck, "render", render)
    jobs = [job("list:ms", "list", "u", title="Software Engineering IC2"), job("list:tesla", "list", "u", title="Software Engineer, Traction Control"),
            job("list:citadel", "list", "u", title="Software Engineer"), job("list:apple", "list", "u", title="Graphics Software Content Engineer")]
    assert asyncio.run(linkcheck.render_open(jobs)) == {"list:ms": False, "list:tesla": None, "list:citadel": None,
                                                       "list:apple": True}


def test_eightfold_open_and_closed(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)

    def h(req):   # real: a closed Microsoft job answers 404 "Position not found"
        if req.url.params.get("position_id") == "1970393557050639":
            return httpx.Response(404, json={"status": 404, "error": {"message": "Position not found"}, "data": {}})
        return httpx.Response(200, json={"status": 200, "data": {"id": 1, "jobDescription": "x"}})
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("eightfold:microsoft.com:1970393557050639", "eightfold", "https://apply.careers.microsoft.com/careers/job/1970393557050639"),
        job("eightfold:qualcomm.com:446721162271", "eightfold", "https://careers.qualcomm.com/careers/job/446721162271"),
    ], httpx.MockTransport(h)))}
    assert got == {"eightfold:microsoft.com:1970393557050639": False, "eightfold:qualcomm.com:446721162271": True}


def test_oracle_open_and_closed(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)

    def h(req):   # real: a closed requisition answers 200 with no items
        assert req.url.host == "jpmc.fa.oraclecloud.com" and req.url.params["finder"].endswith("siteNumber=CX_1001")
        gone = 'Id="999999999"' in req.url.params["finder"]
        return httpx.Response(200, json={"items": [] if gone else [{"Id": "210808784", "Title": "x"}], "count": 0})
    url = "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/"
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("oracle:jpmc.fa.oraclecloud.com:999999999", "oracle", url + "999999999"),
        job("oracle:jpmc.fa.oraclecloud.com:210808784", "oracle", url + "210808784"),
    ], httpx.MockTransport(h)))}
    assert got == {"oracle:jpmc.fa.oraclecloud.com:999999999": False, "oracle:jpmc.fa.oraclecloud.com:210808784": True}


def test_meta_open_gone_and_blocked(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)

    def h(req):   # real: a taken-down job redirects to /jobs/position-not-available/ (404)
        path = req.url.path
        if path == "/jobs/1000000000000001/":
            return httpx.Response(302, headers={"location": "https://www.metacareers.com/jobs/position-not-available/"})
        if path == "/jobs/position-not-available/":
            return httpx.Response(404)
        if path == "/jobs/222/":
            return httpx.Response(302, headers={"location": "https://www.metacareers.com/checkpoint/block/"})
        if path.startswith("/checkpoint"):
            return httpx.Response(200, text="Security check")
        return httpx.Response(200, text='<script type="application/ld+json">{"@type": "JobPosting", "title": "x"}</script>')
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("meta:meta:1000000000000001", "meta", "https://www.metacareers.com/jobs/1000000000000001/"),
        job("meta:meta:1982695235662578", "meta", "https://www.metacareers.com/jobs/1982695235662578/"),
        job("meta:meta:222", "meta", "https://www.metacareers.com/jobs/222/"),
    ], httpx.MockTransport(h)))}
    assert got == {"meta:meta:1000000000000001": False, "meta:meta:1982695235662578": True, "meta:meta:222": None}


def test_google_open_gone_and_blocked(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)

    def h(req):   # real: a taken-down job's page is the search page, its job data (ds:0) empty
        jid = req.url.path.rstrip("/").split("/")[-1]
        if jid == "222":
            return httpx.Response(302, headers={"location": "https://www.google.com/sorry/index"})
        if req.url.path.startswith("/sorry"):
            return httpx.Response(429)
        data = "[]" if jid == "100000000000000001" else f'[["{jid}","Software Engineer"]]'
        return httpx.Response(200, text=f"<script>AF_initDataCallback({{key: 'ds:0', hash: '1', data:{data}, sideChannel: {{}}}});</script>")
    base = "https://www.google.com/about/careers/applications/jobs/results/"
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("google:google:100000000000000001", "google", base + "100000000000000001-x"),
        job("google:google:137359440260014790", "google", base + "137359440260014790-software-engineer"),
        job("google:google:222", "google", base + "222-x"),
    ], httpx.MockTransport(h)))}
    assert got == {"google:google:100000000000000001": False, "google:google:137359440260014790": True,
                   "google:google:222": None}


def test_smartrecruiters_open_and_closed(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)

    def h(req):   # real: a gone posting answers 404 RESOURCE_NOT_FOUND
        pid = req.url.path.rsplit("/", 1)[-1]
        assert req.url.path.startswith("/v1/companies/ServiceNow/postings/")
        if pid == "1":
            return httpx.Response(404, json={"httpCode": 404, "code": "RESOURCE_NOT_FOUND"})
        return httpx.Response(200, json={"id": pid, "active": pid != "2"})
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("smartrecruiters:ServiceNow:1", "smartrecruiters", "https://jobs.smartrecruiters.com/ServiceNow/1"),
        job("smartrecruiters:ServiceNow:2", "smartrecruiters", "https://jobs.smartrecruiters.com/ServiceNow/2"),
        job("smartrecruiters:ServiceNow:744000162409639", "smartrecruiters", "https://jobs.smartrecruiters.com/ServiceNow/744000162409639"),
    ], httpx.MockTransport(h)))}
    assert got == {"smartrecruiters:ServiceNow:1": False, "smartrecruiters:ServiceNow:2": False,
                   "smartrecruiters:ServiceNow:744000162409639": True}


def test_apple_open_gone_and_blocked(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)

    def h(req):   # real: a job Apple took down answers 404 jobsite.general.serviceError
        pid = req.url.path.rsplit("/", 1)[-1]
        if pid == "100000001":
            return httpx.Response(404, json={"error": "jobsite.general.serviceError"})
        if pid == "222":
            return httpx.Response(403, text="Access denied")
        return httpx.Response(200, json={"res": {"id": f"REQ-{pid}"}})
    url = "https://jobs.apple.com/en-us/details/"
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("apple:apple:100000001", "apple", url + "100000001/x"),
        job("apple:apple:200694596", "apple", url + "200694596/engineering-project-manager"),
        job("apple:apple:222", "apple", url + "222/x"),
    ], httpx.MockTransport(h)))}
    assert got == {"apple:apple:100000001": False, "apple:apple:200694596": True, "apple:apple:222": None}


def test_icims_open_and_closed(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)

    def h(req):   # real: a closed iCIMS job's page answers 410 "This job is no longer open"
        assert req.url.host == "career-schwab.icims.com"
        if "/jobs/999999/" in req.url.path:
            return httpx.Response(410, text="no longer open")
        return httpx.Response(200, text='<script type="application/ld+json">{"@type": "JobPosting", "title": "x"}</script>')
    base = "https://career-schwab.icims.com/jobs/"
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("icims:career-schwab.icims.com:999999", "icims", base + "999999/x/job"),
        job("icims:career-schwab.icims.com:130760", "icims", base + "130760/sr-dr-engineer/job"),
    ], httpx.MockTransport(h)))}
    assert got == {"icims:career-schwab.icims.com:999999": False, "icims:career-schwab.icims.com:130760": True}


def test_bytedance_open_and_gone(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)
    gone, a77480 = "1000000000000000001", "7668569995571726597"

    def h(req):   # real: a gone job has an empty <title> on lifeattiktok.com / joinbytedance.com ...
        if "/api/" in req.url.path:   # ...but so did 64 open TikTok jobs on Dec 3: the site's own search decides
            body = json.loads(req.content)
            listed = [{"id": a77480}] if "Ads Interface" in body["keyword"] else []
            return httpx.Response(200, json={"code": 0, "data": {"job_post_list": listed}})
        title = "" if req.url.path.endswith((gone, a77480)) else "Software Engineer"
        return httpx.Response(200, text=f"<title>{title}</title>")
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        dict(job(f"bytedance:jobs:{gone}", "bytedance", f"https://joinbytedance.com/search/{gone}"), title="Recruiter"),
        job("bytedance:jobs:7594626946647492917", "bytedance", "https://lifeattiktok.com/search/7594626946647492917"),
        # TikTok "Frontend Software Engineer Graduate (Ads Interface) - 2027 Start" (A77480), closed by mistake Dec 3
        dict(job(f"bytedance:jobs:{a77480}", "bytedance", f"https://lifeattiktok.com/search/{a77480}"),
             title="Frontend Software Engineer Graduate (Ads Interface) - 2027 Start"),
    ], httpx.MockTransport(h)))}
    assert got == {f"bytedance:jobs:{gone}": False, "bytedance:jobs:7594626946647492917": True,
                   f"bytedance:jobs:{a77480}": True}


def test_avature_open_gone_and_challenged(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)

    def h(req):   # real: a gone Bloomberg job redirects to /careers/Error (403); Delta answers a WAF challenge
        if req.url.host == "delta.avature.net":
            return httpx.Response(202, headers={"x-amzn-waf-action": "challenge"})
        if req.url.path.endswith("/1"):
            return httpx.Response(302, headers={"location": "https://bloomberg.avature.net/careers/Error"})
        if req.url.path.endswith("/Error"):
            return httpx.Response(403)
        return httpx.Response(200, text="<h3>Senior Software Engineer</h3>")
    base = "https://bloomberg.avature.net/careers/JobDetail/"
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("avature:bloomberg.avature.net:1", "avature", base + "x/1"),
        job("avature:bloomberg.avature.net:20217", "avature", base + "Senior-Software-Engineer/20217"),
        job("avature:delta.avature.net:5", "avature", "https://delta.avature.net/careers/JobDetail/x/5"),
    ], httpx.MockTransport(h)))}
    assert got == {"avature:bloomberg.avature.net:1": False, "avature:bloomberg.avature.net:20217": True,
                   "avature:delta.avature.net:5": None}


def test_successfactors_open_and_gone(monkeypatch):
    monkeypatch.setattr(linkcheck, "DELAY", 0)

    def h(req):   # real: a gone EY job redirects to /errorpage/?errortype=Exception
        if req.url.path.startswith("/errorpage"):
            return httpx.Response(200, text="Error")
        if "/1000000001/" in req.url.path:
            return httpx.Response(302, headers={"location": "https://careers.ey.com/errorpage/?errortype=Exception"})
        return httpx.Response(200, text='<span class="jobdescription"><p>x</p></span> </div>')
    base = "https://careers.ey.com/ey/job/x/"
    got = {j["job_id"]: ok for j, ok in asyncio.run(real_check_open([
        job("successfactors:careers.ey.com:1000000001", "successfactors", base + "1000000001/"),
        job("successfactors:careers.ey.com:1450048533", "successfactors", base + "1450048533/"),
    ], httpx.MockTransport(h)))}
    assert got == {"successfactors:careers.ey.com:1000000001": False, "successfactors:careers.ey.com:1450048533": True}


def test_with_personal_lists_off_only_the_page_load_counts(monkeypatch):
    # a fork (or a run without the setting) never closes a job because a list it can't read lacks it
    monkeypatch.delenv("RECON_PERSONAL_LISTS", raising=False)
    calls = []
    assert asyncio.run(linkcheck.list_rows(httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: calls.append(r) or httpx.Response(500))))) is None
    assert calls == []


def test_best_bets_open_check_reads_only_best_bets_and_new(tmp_path, monkeypatch):
    from recon.store import Store
    from recon.models import Job
    s = Store(tmp_path / "t.db")
    s.execute("INSERT INTO sponsors (company, filings, employers) VALUES ('Co', 100, 'Co Inc')")
    for n, status, level, fit in [(1, "backlog", "entry", 80), (2, "backlog", "entry", 50), (3, "new", "unknown", None), (4, "later", "entry", 90)]:
        s.upsert_many([(Job(f"greenhouse:co:{n}", "Co", "Software Engineer", "Austin, TX", "u", None, "greenhouse", 1, "x"), "match", None, None, status)])
        s.execute("UPDATE jobs SET level = ?, fit_score = ?, status = ? WHERE job_id = ?", (level, fit, status, f"greenhouse:co:{n}"))
    s.commit()
    monkeypatch.setattr(linkcheck, "Store", lambda url=None: Store(tmp_path / "t.db"))
    seen = []

    async def check_open(jobs, transport=None):
        seen.extend(j["job_id"] for j in jobs)
        return [(j, True) for j in jobs]
    monkeypatch.setattr(linkcheck, "check_open", check_open)
    asyncio.run(linkcheck.recheck_open(best=True))
    assert sorted(seen) == ["greenhouse:co:1", "greenhouse:co:3"]   # the Best bet and the New job


def test_browser_that_cannot_launch_is_skipped_not_fatal(monkeypatch, capsys):
    # Dec 1, 15:00 UTC: Ubuntu's mirrors timed out installing Chromium's fonts. With Playwright installed
    # but no browser, launch() raises; the run must go on with the page check skipped ("couldn't tell")
    import sys
    import types
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))

    async def no_browser(jobs, wait=6):
        raise RuntimeError("Executable doesn't exist at /home/runner/.cache/ms-playwright/chromium")
    monkeypatch.setattr(linkcheck, "render", no_browser)
    job = {"job_id": "list:1", "source": "list", "url": "https://careers.qualcomm.com/careers/job/446721162271",
           "title": "Backend Software Engineer"}
    assert asyncio.run(linkcheck.render_open([job])) == {}
    assert "Browser check skipped: RuntimeError" in capsys.readouterr().out


def test_evergreen_postings_are_not_best_bets(tmp_path):
    from datetime import date, timedelta
    from recon.linkcheck import best_bets
    from recon.models import Job
    from recon.store import Store
    s = Store(tmp_path / "t.db")
    s.replace_sponsors([("Otter Ai", 50, "Otter.ai")])
    recent = (date.today() - timedelta(days=30)).isoformat()
    for jid, posted in [("old", "2023-07-25T15:56:09-04:00"), ("new", recent), ("undated", None)]:
        # Otter AI "Software Engineer, Backend (Product)", first published Jul 25, 2023
        s.upsert_many([(Job(jid, "Otter Ai", "Software Engineer, Backend (Product)", "Mountain View, CA", jid,
                            posted, "greenhouse", 2, "2+ years."), "match", None, 2, "new")])
    s.execute("UPDATE jobs SET fit_score = 94, level = 'entry'")
    where, params = best_bets()
    best = lambda: {r[0] for r in s.execute(
        f"SELECT j.job_id FROM jobs j LEFT JOIN sponsors sp ON sp.company = j.company WHERE {where}", params).fetchall()}
    assert best() == {"new", "undated"}   # kept as a match, just never a Best bet
    # class hiring stays a Best bet for the season: Stripe "Software Engineer, New Grad", first published Aug 31
    for jid, title, days in [("ng", "Software Engineer, New Grad", 96), ("ng27", "Software Engineer, Agent (New Grad 2027)", 96),
                             ("ec", "Software Engineer - Early Career", 200), ("ug", "Software Engineer, University Grad", 260),
                             ("ng-old", "Software Engineer, New Grad", 300), ("plain", "Software Engineer", 96)]:
        s.upsert_many([(Job(jid, "Otter Ai", title, "Mountain View, CA", jid, (date.today() - timedelta(days=days)).isoformat(),
                            "greenhouse", 2, "2+ years."), "match", None, 2, "new")])
    s.execute("UPDATE jobs SET fit_score = 94, level = 'entry'")
    assert best() == {"new", "undated", "ng", "ng27", "ec", "ug"}   # over 9 months, or no season word: out
