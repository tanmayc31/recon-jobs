import asyncio
import json

import httpx

from recon import main
from recon.sources import jobspipe
from recon.store import Store

TOP = [{"company": "Salesforce", "names": ["Salesforce"]}, {"company": "Home Depot", "names": ["Home Depot", "The Home Depot"]}]
# shaped like JobsPipe's /v1/jobs/search data[] (jobspipe.dev/openapi.json)
SF = {"id": "JR312345", "job_title": "Software Engineer, AMTS", "company": "Salesforce, Inc.",
      "location": "San Francisco, California", "country": "United States", "country_code": "US",
      "date_posted": "2026-12-04 17:00:00",
      "url": "https://salesforce.wd12.myworkdayjobs.com/en-US/External_Career_Site/job/California---San-Francisco/Software-Engineer--AMTS_JR312345",
      "description": "<p>Build Agentforce services in Java and Python. 0-2 years of experience.</p>"}
HD = {"id": 99, "job_title": "Software Engineer I", "company": "The Home Depot", "location": "Atlanta, GA",
      "country": "United States", "date_posted": "2026-12-04", "url": "https://careers.homedepot.com/job/99",
      "description": "Build store systems. Bachelor's degree. 0+ years."}


def test_postings_become_jobs_with_workday_ids():
    sf = jobspipe.to_job(SF, TOP, {"Salesforce": 1})
    assert (sf.job_id, sf.company, sf.tier, sf.source, sf.via) == (
        "workday:salesforce:JR312345", "Salesforce", 1, "workday", "provider")   # the Workday scan's own ID
    assert sf.description == "Build Agentforce services in Java and Python. 0-2 years of experience."
    hd = jobspipe.to_job(HD, TOP, {"Home Depot": 3})
    assert (hd.job_id, hd.company, hd.tier, hd.source) == ("jobspipe:99", "Home Depot", 2, "jobspipe")


def pages(answers, sent):
    def handler(req):
        sent.append(json.loads(req.content))
        assert req.headers["authorization"] == "Bearer jp_live_test"
        return answers.pop(0)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_poll_pages_through_and_keeps_the_delta_cursor(monkeypatch):
    monkeypatch.setenv("JOBSPIPE_API_KEY", "jp_live_test")
    sent = []
    answers = [httpx.Response(200, json={"data": [SF], "metadata": {"next_cursor": "p2", "credits_charged": 1}}),
               httpx.Response(200, json={"data": [HD], "metadata": {"next_cursor": None, "credits_charged": 1,
                                                                    "next_delta_cursor": "d1", "credits_remaining": 998}})]
    items, cursor, meta = asyncio.run(jobspipe.poll(pages(answers, sent), ["Salesforce"], None))
    assert [i["id"] for i in items] == ["JR312345", 99] and cursor == "d1" and meta["credits_remaining"] == 998
    first, second = sent
    assert first["source_or"] == ["workday"] and first["job_country_code_or"] == ["US"]
    assert first["posted_at_max_age_days"] == 7 and first["limit"] == 25 and "delta_cursor" not in first
    assert second["cursor"] == "p2"
    # next poll: only what's new since d1
    sent.clear()
    answers = [httpx.Response(200, json={"data": [], "metadata": {"next_delta_cursor": "d2"}})]
    assert asyncio.run(jobspipe.poll(pages(answers, sent), ["Salesforce"], "d1"))[1] == "d2"
    assert sent[0]["delta_cursor"] == "d1" and "posted_at_max_age_days" not in sent[0]


def test_poll_stops_at_the_credit_cap_and_asks_again_from_the_same_cursor(monkeypatch):
    monkeypatch.setenv("JOBSPIPE_API_KEY", "jp_live_test")
    monkeypatch.setattr(jobspipe, "MAX_CREDITS", 2)
    full = httpx.Response(200, json={"data": [SF, HD], "metadata": {"next_cursor": "p2", "credits_charged": 2}})
    items, cursor, _ = asyncio.run(jobspipe.poll(pages([full], []), ["Salesforce"], "d1"))
    assert len(items) == 2 and cursor == "d1"


def test_out_of_credits_buys_nothing_and_does_not_fail_the_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOBSPIPE_API_KEY", "jp_live_test")
    monkeypatch.setattr(jobspipe, "load_top", lambda provider=None: TOP)
    monkeypatch.setattr(main, "load_companies", lambda: [])
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(main, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    client = pages([httpx.Response(402, json={"error": "Monthly request quota exceeded."})], [])
    assert asyncio.run(jobspipe.fetch(client, {"company": "JobsPipe (Workday)", "tier": "2"})) == []
    assert "out of credits" in capsys.readouterr().out


def test_unset_key_does_nothing(monkeypatch):
    monkeypatch.delenv("JOBSPIPE_API_KEY", raising=False)
    assert asyncio.run(jobspipe.fetch(None, {"company": "JobsPipe (Workday)", "tier": "2"})) == []


def test_provider_jobs_are_judged_like_any_other(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBSPIPE_API_KEY", "jp_live_test")
    monkeypatch.setattr(jobspipe, "load_top", lambda provider=None: TOP)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(main, "load_companies", lambda: [
        {"company": "Salesforce", "ats": "workday", "slug": "salesforce|wd12|External_Career_Site", "tier": "1", "referral": ""},
        {"company": "JobsPipe (Workday)", "ats": "jobspipe", "slug": "top", "tier": "2", "referral": ""}])
    monkeypatch.setattr(main, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    from recon.sources import workday
    citizens = dict(HD, id=100, job_title="Software Engineer", url="https://careers.homedepot.com/job/100",
                    description="Must be a U.S. citizen. 0+ years.")
    real = httpx.AsyncClient.post

    async def post(self, url, **kw):
        if "jobspipe" in str(url):
            return httpx.Response(200, json={"data": [SF, HD, citizens], "metadata": {"next_delta_cursor": "d1"}},
                                  request=httpx.Request("POST", url))
        return await real(self, url, **kw)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    async def blocked(client, company):
        raise workday.Blocked("security check")
    monkeypatch.setattr(main.SOURCES["workday"], "fetch", blocked)
    asyncio.run(main.run({1, 2}))
    s = Store(tmp_path / "t.db")
    rows = dict((r[0], r[1:]) for r in s.execute("SELECT job_id, decision, via, company FROM jobs").fetchall())
    assert rows["workday:salesforce:JR312345"] == ("match", "provider", "Salesforce")
    assert rows["jobspipe:99"][0] == "match"
    assert rows["jobspipe:100"][0] == "skip"           # the eligibility gates still apply
    assert s.get_state(f"{jobspipe.CURSOR}:Salesforce|Home Depot|The Home Depot") == "d1"   # per company list


def test_estimate_is_free_and_prices_the_free_credits_first(monkeypatch):
    monkeypatch.setenv("JOBSPIPE_API_KEY", "jp_live_test")
    monkeypatch.setattr(jobspipe, "load_top", lambda provider=None: TOP)
    monkeypatch.setattr(main, "load_companies", lambda: [{"company": "Nvidia", "ats": "workday"}])
    monkeypatch.setattr(jobspipe.asyncio, "sleep", _no_wait)
    sent = []

    def handler(req):
        assert req.url.path in ("/v1/account", "/v1/jobs/export/estimate")   # never /jobs/search: no credits
        if req.url.path == "/v1/account":
            return httpx.Response(200, json={"plan": "free", "credits_remaining": 925})
        body = json.loads(req.content)
        sent.append(body)
        return httpx.Response(200, json={"rows": 93, "rows_counted": True, "rows_approximate": True})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    out = asyncio.run(jobspipe.estimate(coverage=True))
    assert out[1] == ("(a) top 2 Workday companies: about 93 US engineering-title postings in the last 30 days -> "
                      "free credits (925 left) last about 9.9 months; then Seeker $19.6/month (10,000 credits)")
    assert any(b["source_or"] == ["bamboohr"] and "company_name_or" not in b for b in sent)
    assert "  Salesforce: about 93" in out


async def _no_wait(seconds):
    return None


def test_one_company_counts_are_free(monkeypatch):
    monkeypatch.setenv("JOBSPIPE_API_KEY", "jp_live_test")
    monkeypatch.setattr(jobspipe.asyncio, "sleep", _no_wait)
    sent = []

    def handler(req):
        assert req.url.path == "/v1/jobs/export/estimate"   # free; never /jobs/search
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"rows": 4, "rows_counted": True})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    out = asyncio.run(jobspipe.company(["Granite Telecommunications"]))
    assert out[0] == ("Granite Telecommunications on adp, last 90 days: 4 postings, 4 in the US, 4 US engineering titles")
    assert sent[0] == {"company_name_or": ["Granite Telecommunications"], "source_or": ["adp"], "posted_at_max_age_days": 90}
    assert "source_or" not in sent[3] and sent[5]["job_country_code_or"] == ["US"]


def test_several_companies_counts_are_free(monkeypatch):
    monkeypatch.setenv("JOBSPIPE_API_KEY", "jp_live_test")
    monkeypatch.setattr(jobspipe.asyncio, "sleep", _no_wait)
    sent = []

    def handler(req):
        assert req.url.path in ("/v1/account", "/v1/jobs/export/estimate")   # free; never /jobs/search
        if req.url.path == "/v1/account":
            return httpx.Response(200, json={"credits_remaining": 880})
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"rows": 12, "rows_counted": True})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    out = asyncio.run(jobspipe.companies([["KLA", "KLA Corporation"], ["Workday"]]))
    assert out == ["Account: credits left 880", "  KLA / KLA Corporation: 12", "  Workday: 12"]
    assert sent[0]["company_name_or"] == ["KLA", "KLA Corporation"] and sent[0]["source_or"] == ["workday"]


def test_a_company_can_be_watched_on_any_source(tmp_path, monkeypatch, capsys):
    # Granite Telecommunications: its ADP site turns Recon away; its postings reach JobsPipe via job boards
    monkeypatch.setenv("JOBSPIPE_API_KEY", "jp_live_test")
    top = [{"company": "Cisco", "names": ["Cisco"], "source": ""},
           {"company": "Granite Telecommunications", "names": ["Granite Telecommunications"], "source": "any"}]
    monkeypatch.setattr(jobspipe, "load_top", lambda provider=None: top)
    monkeypatch.setattr(main, "load_companies", lambda: [])
    monkeypatch.setattr(main, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    granite = {"id": "g1", "job_title": "Software Engineer I", "company": "Granite Telecommunications",
               "location": "Quincy, MA", "country_code": "US", "url": "https://www.linkedin.com/jobs/view/1",
               "description": "Build telecom billing services in Python."}
    sent = []

    def handler(req):
        body = json.loads(req.content)
        sent.append(body)
        data = [granite] if body["company_name_or"] == ["Granite Telecommunications"] else []
        return httpx.Response(200, json={"data": data, "metadata": {"next_delta_cursor": "d", "credits_remaining": 880}})
    jobs = asyncio.run(jobspipe.fetch(httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                                      {"company": "JobsPipe (Workday)", "tier": "2"}))
    assert [b.get("source_or") for b in sent] == [["workday"], None]   # one search each; Granite on any source
    assert [(j.job_id, j.company, j.source) for j in jobs] == [("jobspipe:g1", "Granite Telecommunications", "jobspipe")]
    s = Store(tmp_path / "t.db")
    assert s.get_state("jobspipe-cursor:Cisco") == "d" and s.get_state("jobspipe-cursor:any:Granite Telecommunications") == "d"
