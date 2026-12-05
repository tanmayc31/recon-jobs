import asyncio
import base64

import httpx

from recon import main
from recon.sources import gmail, workday_alerts as wa

# shaped like a Workday "Job Alert" email: each job's title links to its posting, then "View Job"
EMAIL = """<html><body><p>Hi Tanmay, here are new jobs matching your saved search:</p>
<a href="https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/US-CA-Santa-Clara/Software-Engineer---New-College-Grad-2026_JR2008123?source=jobalert"><span>Software Engineer - New College Grad 2026</span></a>
<p>US, CA, Santa Clara</p>
<a href="https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/US-CA-Santa-Clara/Software-Engineer---New-College-Grad-2026_JR2008123">View Job</a>
<a href="https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/Israel-Yokneam/Software-Engineer_JR2008200">Software Engineer</a>
<a href="https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/US-TX-Austin/Senior-Principal-Architect_JR2008300">Senior Principal Architect</a>
<a href="https://boeing.wd1.myworkdayjobs.com/EXTERNAL_CAREERS/job/USA---Seattle-WA/Software-Engineer-Developer_JR2026001">View job</a>
<a href="https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/jobAlerts/unsubscribe">Unsubscribe</a>
<a href="https://www.workday.com/en-us/privacy.html">Privacy</a>
</body></html>"""
TENANTS = {"nvidia": {"company": "Nvidia", "tier": "1"}}


def message(text):
    data = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
    return {"id": "m1", "payload": {"mimeType": "text/html", "body": {"data": data}}}


def test_alert_email_becomes_jobs_with_titles_from_the_email():
    jobs, other = wa.alert_jobs(message(EMAIL), TENANTS)
    by_id = {j.job_id: j for j in jobs}
    assert list(by_id) == ["workday:nvidia:JR2008123", "workday:nvidia:JR2008200", "workday:nvidia:JR2008300",
                           "workday:boeing:JR2026001"]   # the "View Job" duplicate is the same job
    ncg = by_id["workday:nvidia:JR2008123"]
    assert (ncg.company, ncg.tier, ncg.title, ncg.location, ncg.via, ncg.source) == (
        "Nvidia", 1, "Software Engineer - New College Grad 2026", "US CA Santa Clara", "alert", "workday")
    assert ncg.url == ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/US-CA-Santa-Clara/"
                       "Software-Engineer---New-College-Grad-2026_JR2008123")   # no tracking query
    boeing = by_id["workday:boeing:JR2026001"]   # "View job" only: the title comes from the link
    assert (boeing.company, boeing.title, boeing.location) == ("Boeing", "Software Engineer Developer", "USA - Seattle WA")
    assert other == 0   # unsubscribe and privacy links aren't counted as missed jobs


def test_alert_query_matches_workday_senders():
    assert wa.query() == "from:(myworkday.com) newer_than:3d"


def test_alert_jobs_are_flagged_matches_in_new(tmp_path, monkeypatch, capsys):
    from recon.store import Store
    for k in gmail.SIGN_IN:
        monkeypatch.setenv(k, "x")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(main, "load_companies", lambda: [
        {"company": "Nvidia", "ats": "workday", "slug": "nvidia|wd5|NVIDIAExternalCareerSite", "tier": "1", "referral": ""},
        {"company": "Workday alerts", "ats": "workday_alerts", "slug": "workday", "tier": "2", "referral": ""}])
    monkeypatch.setattr(main, "Store", lambda url=None: Store(tmp_path / "t.db", url))

    async def token(client):
        return "t"

    async def messages(client, token, q=None):
        assert q == "from:(myworkday.com) newer_than:3d"
        return [message(EMAIL)]

    async def nvidia(client, company):   # Workday's API itself: blocked
        from recon.sources import workday
        raise workday.Blocked("security check")
    monkeypatch.setattr(gmail, "access_token", token)
    monkeypatch.setattr(gmail, "messages", messages)
    monkeypatch.setattr(main.SOURCES["workday"], "fetch", nvidia)
    asyncio.run(main.run({1, 2}))
    rows = Store(tmp_path / "t.db").execute(
        "SELECT job_id, decision, status, reason, via FROM jobs ORDER BY job_id").fetchall()
    # Israel and the senior architect fail the title/location rules; the rest are flagged matches in New
    assert rows == [("workday:boeing:JR2026001", "match", "new", "from Workday alert", "alert"),
                    ("workday:nvidia:JR2008123", "match", "new", "from Workday alert", "alert")]
    assert "Workday alerts: 1 emails, 4 job links (0 other links), 2 new postings" in capsys.readouterr().out
