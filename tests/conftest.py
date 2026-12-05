import pytest

from recon import discover, linkcheck


@pytest.fixture(autouse=True)
def every_job_is_open(monkeypatch):
    """main.run checks new matches through each site's API: no network in tests. A test that
    needs a gone job patches linkcheck.check_open itself."""
    async def check_open(jobs, transport=None):
        return [(j, True) for j in jobs]

    async def gone_now(jobs, transport=None):   # a job a board just missed: its site can't tell
        return []
    monkeypatch.setattr(linkcheck, "check_open", check_open)
    monkeypatch.setattr(linkcheck, "gone_now", gone_now)

    async def verify(client, sem, c):   # a board found in a job list: no network, it "works"
        return True
    monkeypatch.setattr(discover, "verify", verify)


@pytest.fixture(autouse=True)
def workday_gate_open(monkeypatch):
    """Each test starts with Workday not stopped, and without the pause between requests."""
    from recon.sources import workday
    monkeypatch.setattr(workday, "PAUSE", 0)
    monkeypatch.setattr(workday.Polite, "stopped", False)
    monkeypatch.setattr(workday.Polite, "paused", None)
    monkeypatch.setattr(workday.Polite, "_gates", {})
