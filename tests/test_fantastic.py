import asyncio
import json

import httpx

from recon import main
from recon.sources import fantastic
from recon.store import Store

TOP = [{"company": "Morgan Stanley", "names": ["Morgan Stanley"]}, {"company": "Snap", "names": ["Snap", "Snap Inc."]}]
# a real result from the Dec 7 test run (description shortened)
MS = {"id": 2506804779, "title": "Associate, Software Engineer", "organization": "Morgan Stanley",
      "url": "https://ms.wd5.myworkdayjobs.com/External/job/Alpharetta-Georgia-United-States-of-America/Associate--Software-Engineer_JR037440",
      "date_posted": "2026-12-07T00:00:00", "locations_derived": ["Alpharetta, Georgia, United States"], "source": "workday",
      "ai_experience_level": "0-2",
      "description_text": "Morgan Stanley is a leading global financial services firm. Build Java and Python services. "
                          "Bachelor's degree. 0-2 years of experience."}
SNAP = dict(MS, id=1, title="Software Engineer, Audio, Level 4", organization="Snap Inc.",
            url="https://wd1.myworkdaysite.com/recruiting/snapchat/snap/job/Los-Angeles-California/Software-Engineer--Audio--Level-4_R0043211",
            locations_derived=["Los Angeles, California, United States"])


def test_postings_keep_the_workday_scans_own_id():
    ms = fantastic.to_job(MS, TOP, {"Morgan Stanley": 3})
    assert (ms.job_id, ms.company, ms.tier, ms.source, ms.via) == (
        "workday:ms:JR037440", "Morgan Stanley", 2, "workday", "provider")
    assert ms.location == "Alpharetta, Georgia, United States" and ms.description.startswith("Morgan Stanley")
    assert fantastic.to_job(SNAP, TOP, {}).job_id == "workday:snapchat:R0043211"   # Snap's myworkdaysite.com link


def test_the_query_asks_only_new_workday_jobs_at_the_top_companies():
    q = fantastic.query(["Morgan Stanley", "Snap"])
    assert q["timeRange"] == "24h" and q["ats"] == ["workday"] and q["locationSearch"] == ["United States"]
    assert q["aiExperienceLevelFilter"] == ["0-2", "2-5"] and q["organizationSearch"] == ["Morgan Stanley:*", "Snap:*"]
    assert fantastic.ACTOR == "fantastic-jobs~career-site-job-listing-api"   # a database, never a live Workday scraper


def test_budget_caps_each_run_and_stops_at_four_fifty():
    assert fantastic.cap(0.80) == 0.49      # a full run: 40 jobs x $0.012 + $0.01 start
    assert fantastic.cap(4.20) == 0.30      # only what's left of the month
    assert fantastic.cap(4.49) == 0         # not even one job: don't run
    assert fantastic.cap(4.60) == 0


def run_once(tmp_path, monkeypatch, used, at_hour=13):
    from datetime import datetime, timezone
    monkeypatch.setenv("APIFY_TOKEN", "apify_api_test")
    monkeypatch.setattr(fantastic, "load_top", lambda provider=None: TOP)
    monkeypatch.setattr(main, "load_companies", lambda: [{"company": "Morgan Stanley", "ats": "workday", "tier": "3"}])
    monkeypatch.setattr(main, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(fantastic, "datetime", type("D", (datetime,), {
        "now": classmethod(lambda c, tz=None: datetime(2026, 12, 8, at_hour, tzinfo=timezone.utc))}))
    calls = []

    def handler(req):
        calls.append(req)
        assert req.headers["authorization"] == "Bearer apify_api_test"
        if req.url.path == "/v2/users/me/limits":
            return httpx.Response(200, json={"data": {"current": {"monthlyUsageUsd": used}}})
        assert req.url.path == f"/v2/acts/{fantastic.ACTOR}/run-sync-get-dataset-items"
        assert float(req.url.params["maxTotalChargeUsd"]) <= 0.49 and req.url.params["memory"] == "1024"
        return httpx.Response(200, json=[MS, SNAP])
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return asyncio.run(fantastic.fetch(client, {"company": "Fantastic.jobs (Workday)", "tier": "2"})), calls


def test_one_run_a_day_within_budget(tmp_path, monkeypatch, capsys):
    jobs, calls = run_once(tmp_path, monkeypatch, used=0.80)
    assert [j.job_id for j in jobs] == ["workday:ms:JR037440", "workday:snapchat:R0043211"] and len(calls) == 2
    assert "Fantastic.jobs: 2 postings, 2 not seen before" in capsys.readouterr().out
    assert run_once(tmp_path, monkeypatch, used=0.80, at_hour=20) == ([], [])   # same day: no second run


def test_over_budget_month_does_not_run(tmp_path, monkeypatch, capsys):
    jobs, calls = run_once(tmp_path, monkeypatch, used=4.55)
    assert jobs == [] and [c.url.path for c in calls] == ["/v2/users/me/limits"]   # no actor run
    assert "reached the $4.50 budget" in capsys.readouterr().out


def test_without_a_token_nothing_happens(monkeypatch):
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    assert asyncio.run(fantastic.fetch(None, {"company": "Fantastic.jobs (Workday)", "tier": "2"})) == []


def test_catch_up_window_covers_the_missed_days():
    from datetime import datetime, timedelta, timezone
    t = datetime(2027, 1, 7, 12, 5, tzinfo=timezone.utc)
    assert fantastic.window(None, t) == ({"timeRange": "24h"}, 40)                      # first run
    assert fantastic.window(t - timedelta(hours=25), t) == ({"timeRange": "24h"}, 40)   # lanes drift a little
    # two days skipped (an outage): 7d from the day before the last run, 3 days' worth of jobs
    assert fantastic.window(t - timedelta(days=3), t) == ({"timeRange": "7d", "datePostedAfter": "2027-01-03"}, 120)
    # the budget stopped Dec 29 and the period reset Jan 7: 9 days, past the 7d window
    assert fantastic.window(datetime(2026, 12, 29, 12, 2, tzinfo=timezone.utc), t) == (
        {"timeRange": "6m", "datePostedAfter": "2026-12-28"}, 360)


def test_skipped_and_cut_short_days_are_caught_up_not_lost(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    s = Store(tmp_path / "t.db")
    s.set_state(fantastic.LAST, "2026-12-26T12:01:00+00:00")   # then 2 days missed
    s.commit()
    sent = []

    def handler(req):
        if req.url.path == "/v2/users/me/limits":
            return httpx.Response(200, json={"data": {"current": {"monthlyUsageUsd": 2.00}}})
        sent.append((req.url.params, json.loads(req.content)))
        return httpx.Response(200, json=[MS])
    monkeypatch.setenv("APIFY_TOKEN", "apify_api_test")
    monkeypatch.setattr(fantastic, "load_top", lambda provider=None: TOP)
    monkeypatch.setattr(main, "load_companies", lambda: [])
    monkeypatch.setattr(main, "Store", lambda url=None: Store(tmp_path / "t.db", url))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(fantastic, "datetime", type("D", (datetime,), {
        "now": classmethod(lambda c, tz=None: datetime(2026, 12, 29, 12, 30, tzinfo=timezone.utc))}))
    asyncio.run(fantastic.fetch(httpx.AsyncClient(transport=httpx.MockTransport(handler)), {"company": "F", "tier": "2"}))
    params, body = sent[0]
    assert body["timeRange"] == "7d" and body["datePostedAfter"] == "2026-12-25" and body["limit"] == 120
    assert params["maxItems"] == "120" and float(params["maxTotalChargeUsd"]) == 1.45
    assert Store(tmp_path / "t.db").get_state(fantastic.LAST) == "2026-12-29T12:30:00+00:00"   # done: next window starts here


def test_a_run_cut_short_does_not_move_the_window(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(fantastic, "LIMIT", 1)   # one job fills the run
    run_once(tmp_path, monkeypatch, used=0.80)
    assert Store(tmp_path / "t.db").get_state(fantastic.LAST) is None   # the next run covers this window again
