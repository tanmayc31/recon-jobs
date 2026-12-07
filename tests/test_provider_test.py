from recon import provider_test


def test_provider_runs_are_databases_capped_under_a_dollar():
    top = [{"company": "Visa", "names": ["Visa"]}, {"company": "Home Depot", "names": ["Home Depot", "The Home Depot"]}]
    runs = provider_test.runs(top)
    # only these two database actors; never a live Workday scraper (gooyer.co, memo23)
    assert set(runs) == {"fantastic-jobs~workday-jobs-api", "jobo.world~workday-jobs-scraper-api"}
    assert sum(dollars for _, _, dollars in runs.values()) < 1
    fantastic, jobo = runs["fantastic-jobs~workday-jobs-api"][0], runs["jobo.world~workday-jobs-scraper-api"][0]
    assert fantastic["organizationSearch"] == ["Visa:*", "Home Depot:*", "The Home Depot:*"]
    assert jobo["companies_include"] == ["Visa", "Home Depot", "The Home Depot"] and jobo["locations"] == ["United States"]
