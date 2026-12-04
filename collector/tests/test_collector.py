"""Test af jobindsamleren uden netværk. Kør: python -m unittest discover -s collector/tests -v"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import collect  # noqa: E402
import enrich  # noqa: E402
import sources  # noqa: E402

FIX = HERE / "fixtures"


def fixture(name):
    return (FIX / name).read_text(encoding="utf-8")


class ParseTests(unittest.TestCase):
    def test_teamtailor(self):
        jobs = sources.parse_teamtailor_rss(fixture("teamtailor.rss"), "Eksempel A/S")
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0]["title"], "Studentermedhjælper til regnskab")
        self.assertEqual(jobs[0]["location"], "København")
        self.assertIn("bogføre bilag", jobs[0]["description"])
        self.assertTrue(jobs[0]["posted_at"].startswith("2026-10-14"))

    def test_greenhouse(self):
        jobs = sources.parse_greenhouse_json(json.loads(fixture("greenhouse.json")), "Eksempel")
        self.assertEqual(jobs[0]["company"], "Eksempel ApS")
        self.assertEqual(jobs[0]["deadline_at"][:10], "2099-11-30")
        self.assertIn("social media", jobs[0]["description"])

    def test_lever(self):
        jobs = sources.parse_lever_json(json.loads(fixture("lever.json")), "Eksempel")
        self.assertEqual(jobs[0]["commitment"], "Student Assistant")
        self.assertEqual(jobs[0]["location"], "Copenhagen")

    def test_jsonld(self):
        page = fixture("jobposting.html")
        jobs = sources.parse_jobposting_jsonld(page, "https://eksempel.dk/job/123", "Fallback", "Kommunens jobportal")
        self.assertEqual(jobs[0]["company"], "Børnehuset Eksempel")
        self.assertEqual(jobs[0]["location"], "Valby")
        self.assertEqual(sources.find_job_links(page, "https://eksempel.dk/ledige"), ["https://eksempel.dk/job/123-paedagogmedhjaelper"])


class EnrichTests(unittest.TestCase):
    def test_student_filter(self):
        self.assertTrue(enrich.is_student_job("Studentermedhjælper til regnskab", ""))
        self.assertTrue(enrich.is_student_job("Data Analyst", "", "Student Assistant"))
        self.assertFalse(enrich.is_student_job("Senior Controller", "We need a student mentor"))
        self.assertFalse(enrich.is_student_job("PhD fellowship in climate epidemiology", "studerende"))
        self.assertFalse(enrich.is_student_job("2 introduktionsstillinger i Intern Medicin", "studerende"))
        self.assertFalse(enrich.is_student_job("AV Tekniker", "Stillingen er på 37 timer om ugen. Studerende er velkomne."))
        self.assertFalse(enrich.is_student_job("Medarbejder til tværgående opgaver", "Vi samarbejder med mange studerende."))
        self.assertTrue(enrich.is_student_job("Medarbejder til kundeservice", "Et studiejob på 10-15 timer om ugen."))
        self.assertFalse(enrich.is_student_job("HR-studentmedarbetare, deltid", ""))
        self.assertTrue(enrich.is_student_job("Studenterundervisere til psykomotorikuddannelsen", ""))
        self.assertFalse(enrich.is_student_job("Bæredygtighedskonsulent til klimaanalyse", "et studiejob for dig"))
        self.assertFalse(enrich.is_student_job("Fast weekend medarbejder søges", "studiejob ved siden af dit studie"))
        self.assertTrue(enrich.is_student_job("Studentermedarbejdere med viden om EU", ""))
        self.assertTrue(enrich.is_student_job("Arkitektpraktikanter", "Praktik på fuld tid, 37 timer om ugen."))

    def test_danish(self):
        self.assertEqual(enrich.detect_danish("Du taler og skriver dansk flydende"), "required")
        self.assertEqual(enrich.detect_danish("Danish is a plus but not required"), "plus")
        self.assertEqual(enrich.detect_danish("English is our working language."), "no")

    def test_hours_region_family(self):
        self.assertEqual(enrich.detect_hours("Jobbet er 15-20 timer om ugen"), (15, 20))
        self.assertEqual(enrich.detect_hours("15 hours per week"), (15, 15))
        self.assertEqual(enrich.detect_region("Copenhagen, Denmark", "aar")[0], "kbh")
        fam, _ = enrich.classify_families("Studentermedhjælper til regnskab", "bogføre bilag og månedsafslutning")
        self.assertEqual(fam, "finance")
        fam, _ = enrich.classify_families("Pædagogmedhjælper (studerende)", "faste vagter i vores børnehave")
        self.assertEqual(fam, "education")


class EndToEndTest(unittest.TestCase):
    def test_collect_writes_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            emp = tmp / "employers.csv"
            emp.write_text(
                "name,source,ref,city,region,industry,title,fam,sec,danish,hours,blurb,src_label\n"
                "Eksempel A/S,teamtailor,https://eksempel.teamtailor.com,,cph,Finans,,,,,,,\n"
                "Eksempel ApS,greenhouse,x,,cph,Tech,,,,,,,\n"
                "Eksempel Lever,lever,x,,cph,Tech,,,,,,,\n"
                "Børnehuset Eksempel,careerpage,x,,cph,Børn og unge,,,,,,,Kommunens jobportal\n"
                "Region Test,evergreen,https://eksempel.dk/vikar,,ode,Sundhed,Vikar for studerende,health,,required,,Tag vagter.,Regionens vikarordning\n"
                "Ødelagt kilde,teamtailor,https://oedelagt.teamtailor.com,,cph,Andet,,,,,,,\n",
                encoding="utf-8")
            originals = dict(collect.FETCHERS)

            def broken(_e):
                raise RuntimeError("nede")

            collect.FETCHERS.update({
                "teamtailor": lambda e: broken(e) if e["name"] == "Ødelagt kilde" else sources.parse_teamtailor_rss(fixture("teamtailor.rss"), e["name"]),
                "greenhouse": lambda e: sources.parse_greenhouse_json(json.loads(fixture("greenhouse.json")), e["name"]),
                "lever": lambda e: sources.parse_lever_json(json.loads(fixture("lever.json")), e["name"]),
                "careerpage": lambda e: sources.parse_jobposting_jsonld(fixture("jobposting.html"), "https://eksempel.dk/job/1", e["name"], e["src_label"]),
            })
            paths = {k: getattr(collect, k) for k in ("EMPLOYERS", "MANUAL", "CACHE", "REPORT", "OUT", "REJECTED")}
            collect.EMPLOYERS, collect.MANUAL = emp, tmp / "none.csv"
            collect.CACHE, collect.REPORT, collect.OUT = tmp / "cache.json", tmp / "report.md", tmp / "jobs.json"
            collect.REJECTED = tmp / "rejected.md"
            try:
                collect.main()
            finally:
                collect.FETCHERS.clear()
                collect.FETCHERS.update(originals)
                for k, v in paths.items():
                    setattr(collect, k, v)
            jobs = json.loads((tmp / "jobs.json").read_text(encoding="utf-8"))
            titles = {j["title"]: j for j in jobs}
            self.assertEqual(set(titles), {"Studentermedhjælper til regnskab", "Marketing Student Assistant",
                                           "Data Analyst", "Pædagogmedhjælper (studerende)", "Vikar for studerende"})
            self.assertEqual(titles["Studentermedhjælper til regnskab"]["fam"], "finance")
            self.assertEqual(titles["Studentermedhjælper til regnskab"]["danish"], "required")
            self.assertEqual(titles["Marketing Student Assistant"]["danish"], "plus")
            self.assertEqual(titles["Data Analyst"]["danish"], "no")
            self.assertEqual(titles["Pædagogmedhjælper (studerende)"]["fam"], "education")
            self.assertTrue(titles["Vikar for studerende"]["rolling"])
            self.assertTrue(all(j["id"] and j["live"] for j in jobs))
            self.assertIn("fejl: RuntimeError", (tmp / "report.md").read_text(encoding="utf-8"))

    def test_collect_ai_in_parallel(self):
        """AI-laget kører bagefter og parallelt; et job, AI'en afviser, forsvinder, og svarene gemmes i cachen."""
        import os
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            emp = tmp / "employers.csv"
            emp.write_text("name,source,ref,city,region,industry,title,fam,sec,danish,hours,blurb,src_label\n"
                           "Eksempel ApS,greenhouse,x,,cph,Tech,,,,,,,\n", encoding="utf-8")
            originals, real_ai = dict(collect.FETCHERS), enrich.enrich_ai
            collect.FETCHERS["greenhouse"] = lambda e: sources.parse_greenhouse_json(json.loads(fixture("greenhouse.json")), e["name"])
            enrich.enrich_ai = lambda raw, base, key: {**base, "skip": True} if raw["title"] == "Data Analyst" else {**base, "fam": "bi", "enrichedBy": "ai"}
            paths = {k: getattr(collect, k) for k in ("EMPLOYERS", "MANUAL", "CACHE", "REPORT", "OUT", "REJECTED")}
            collect.EMPLOYERS, collect.MANUAL, collect.CACHE = emp, tmp / "none.csv", tmp / "cache.json"
            collect.REPORT, collect.OUT, collect.REJECTED = tmp / "report.md", tmp / "jobs.json", tmp / "rejected.md"
            os.environ["ANTHROPIC_API_KEY"] = "test"
            try:
                collect.main()
            finally:
                os.environ.pop("ANTHROPIC_API_KEY", None)
                enrich.enrich_ai = real_ai
                collect.FETCHERS.clear(); collect.FETCHERS.update(originals)
                for k, v in paths.items():
                    setattr(collect, k, v)
            jobs = json.loads((tmp / "jobs.json").read_text(encoding="utf-8"))
            self.assertNotIn("Data Analyst", {j["title"] for j in jobs})
            self.assertTrue(jobs and all(j["enrichedBy"] == "ai" and j["fam"] == "bi" for j in jobs))
            self.assertTrue(json.loads((tmp / "cache.json").read_text(encoding="utf-8")))



class AiTest(unittest.TestCase):
    def test_ai_overrides_rules(self):
        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"content": [{"type": "text", "text": '{"is_student_job": true, "fam": "finance", "sec": ["bi", "nope"], '
                                     '"danish": "plus", "h_min": 10, "h_max": 15, "skills": ["Excel"], "deadline": "2099-12-01", '
                                     '"blurb_da": "Du hjælper med regnskab."}'}]}

        original = enrich.requests.post
        enrich.requests.post = lambda *a, **k: FakeResp()
        try:
            raw = {"title": "Student", "description": "tekst", "location": "København"}
            base = enrich.enrich_rules(raw, {"name": "X", "region": "cph"})
            out = enrich.enrich_ai(raw, base, "test-key")
        finally:
            enrich.requests.post = original
        self.assertEqual((out["fam"], out["sec"], out["danish"], out["hMin"], out["hMax"]), ("finance", ["bi"], "plus", 10, 15))
        self.assertEqual(out["blurb"], "Du hjælper med regnskab.")
        self.assertEqual(out["enrichedBy"], "ai")


class FakeResp:
    def __init__(self, text="", data=None):
        self.text, self._data, self.ok = text, data, True

    def json(self):
        return self._data if self._data is not None else json.loads(self.text)


class NewSourceTests(unittest.TestCase):
    def test_hrmanager(self):
        jobs = sources.parse_hrmanager_xml(fixture("hrmanager.xml"), "Eksempel Region")
        self.assertEqual(len(jobs), 2)
        a, b = jobs
        self.assertEqual(a["title"], "Studentermedhjælper til økonomi")
        self.assertEqual(a["location"], "Vejle")
        self.assertIn("lønkørsel", a["description"])
        self.assertTrue(a["url"].startswith("https://"))
        self.assertTrue(a["deadline_at"].startswith("2026-12-01"))
        self.assertNotIn("kontakt@eksempel.dk", json.dumps(a))  # kontaktpersoner gemmes ikke
        self.assertIsNone(b["deadline_at"])
        self.assertEqual(b["location"], "Kolding")

    def test_workday(self):
        detail = json.loads(fixture("workday_job.json"))
        calls = []

        def fake_post(url, json=None):
            calls.append(url)
            data = __import__("json").loads(fixture("workday_list.json")) if json["searchText"] == "student" else {"jobPostings": []}
            return FakeResp(data=data)

        def fake_get(url, **kw):
            calls.append(url)
            d = __import__("json").loads(__import__("json").dumps(detail))
            if url.endswith("R3"):
                d["jobPostingInfo"]["location"], d["jobPostingInfo"]["country"] = "London", {"descriptor": "United Kingdom"}
            return FakeResp(data=d)

        orig = sources._post, sources._get
        sources._post, sources._get = fake_post, fake_get
        try:
            jobs = sources.fetch_workday("https://eksempel.wd3.myworkdayjobs.com/da-DK/Careers", "Eksempel")
        finally:
            sources._post, sources._get = orig
        self.assertEqual(calls[0], "https://eksempel.wd3.myworkdayjobs.com/wday/cxs/eksempel/Careers/jobs")
        self.assertEqual([j["title"] for j in jobs], ["Student Assistant, Finance"])  # München og London sorteres fra
        self.assertEqual(jobs[0]["company"], "Eksempel Pharma A/S")
        self.assertEqual(jobs[0]["location"], "Bagsværd, Denmark")
        self.assertFalse(any("Munich" in c for c in calls))  # ingen grund til at hente udenlandske opslag

    def test_microdata_and_sitemap(self):
        jobs = sources.parse_jobposting_jsonld(fixture("microdata.html"), "https://jobs.eksempel.com/job/1001", "X", "Karriereside")
        self.assertEqual(jobs[0]["title"], "Student Assistant to HR")
        self.assertEqual(jobs[0]["company"], "Eksempel A/S")
        self.assertEqual(jobs[0]["location"], "København")
        pages = {"https://jobs.eksempel.com/robots.txt": "Sitemap: https://jobs.eksempel.com/sitemap_index.xml",
                 "https://jobs.eksempel.com/sitemap_index.xml": fixture("sitemap_index.xml"),
                 "https://jobs.eksempel.com/sitemap_jobs.xml": fixture("sitemap_jobs.xml"),
                 "https://jobs.eksempel.com/sitemap_pages.xml": "<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'/>",
                 "https://jobs.eksempel.com/job/Kobenhavn-Student-Assistant-to-HR/1001/": fixture("microdata.html")}
        fetched = []

        def fake_get(url, **kw):
            fetched.append(url)
            return FakeResp(text=pages[url])

        orig = sources._get, sources._session.get, dict(sources._robots)
        sources._get = fake_get
        sources._session.get = lambda url, **kw: FakeResp(text=pages.get(url, ""))
        try:
            jobs = sources.fetch_sitemap("https://jobs.eksempel.com/", "Eksempel", "Karriereside")
        finally:
            sources._get, sources._session.get = orig[0], orig[1]
            sources._robots.clear(); sources._robots.update(orig[2])
        self.assertEqual(len(jobs), 1)
        self.assertNotIn("https://jobs.eksempel.com/job/Kobenhavn-Senior-Engineer/1002/", fetched)

    def test_in_denmark(self):
        self.assertTrue(sources.in_denmark("Kongens Lyngby, Denmark"))
        self.assertTrue(sources.in_denmark(""))
        self.assertFalse(sources.in_denmark("Munich, Germany"))


class DiscoverTests(unittest.TestCase):
    def test_detect_systems(self):
        import discover
        cases = {
            '<a href="https://eksempel.wd3.myworkdayjobs.com/da-DK/Careers/job/x">Job</a>': ("workday", "https://eksempel.wd3.myworkdayjobs.com/da-DK/Careers"),
            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=eksempelaps"></script>': ("greenhouse", "eksempelaps"),
            '<a href="https://jobs.eu.lever.co/eksempel">Se job</a>': ("lever", "eksempel"),
            '<iframe src="https://candidate.hr-manager.net/Vacancies/List.aspx?customer=eksempelregion"></iframe>': ("hrmanager", "eksempelregion"),
            '<a href="https://eksempelkommune.career.emply.com/ledige-stillinger">Ledige</a>': ("emply", "https://eksempelkommune.career.emply.com"),
            '<a href="https://eksempel.teamtailor.com/jobs">Job</a>': ("teamtailor", "https://eksempel.teamtailor.com"),
            '<link href="https://rmkcdn.successfactors.com/abc/style.css">': ("sitemap", "https://jobs.eksempel.com"),
            '<script type="application/ld+json">{"@type": "JobPosting"}</script>': ("careerpage", "https://jobs.eksempel.com/ledige"),
        }
        for html, expected in cases.items():
            self.assertEqual(discover.detect(html, "https://jobs.eksempel.com/ledige")[0], expected, html)
        self.assertEqual(discover.detect('<script src="https://scripts.teamtailor-cdn.com/x.js"></script>', "https://career.eksempel.dk/jobs")[0],
                         ("teamtailor", "https://career.eksempel.dk"))
        self.assertEqual(discover.detect("<p>Ingen job her</p>", "https://eksempel.dk"), [])

    def test_discover_and_merge(self):
        import discover
        pages = {
            "https://www.eksempel.dk": '<a href="/om-os">Om os</a><a href="/karriere">Karriere</a>',
            "https://www.eksempel.dk/karriere": '<a href="https://jobs.lever.co/eksempel">Se ledige stillinger</a>',
            "https://www.ingenting.dk": "<p>Velkommen</p>",
        }
        orig = discover.fetch_html
        discover.fetch_html = lambda url: (pages[url], url) if url in pages else None
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "companies.csv").write_text("name,website,city,region,industry\nEksempel,https://www.eksempel.dk,København,cph,Tech\n"
                                               "Ingenting,https://www.ingenting.dk,Aarhus,aar,Andet\n", encoding="utf-8")
            (tmp / "employers.csv").write_text(",".join(discover.EMPLOYER_COLS) + "\n", encoding="utf-8")
            paths = {k: getattr(discover, k) for k in ("COMPANIES", "EMPLOYERS", "DISCOVERED", "REPORT")}
            discover.COMPANIES, discover.EMPLOYERS = tmp / "companies.csv", tmp / "employers.csv"
            discover.DISCOVERED, discover.REPORT = tmp / "discovered.csv", tmp / "report.md"
            try:
                discover.main(["--merge"])
                discover.main(["--merge"])  # anden kørsel må ikke give dubletter
            finally:
                discover.fetch_html = orig
                for k, v in paths.items():
                    setattr(discover, k, v)
            rows = collect.read_csv(tmp / "employers.csv")
            self.assertEqual([(r["name"], r["source"], r["ref"]) for r in rows], [("Eksempel", "lever", "eksempel")])
            self.assertIn("intet jobsystem fundet", (tmp / "report.md").read_text(encoding="utf-8"))


class FixTests(unittest.TestCase):
    def test_ashby(self):
        data = {"jobs": [
            {"title": "Finance Student Assistant", "location": "Copenhagen", "isListed": True, "employmentType": "PartTime",
             "descriptionPlain": "Help our finance team 15 hours a week.", "jobUrl": "https://jobs.ashbyhq.com/eksempel/1",
             "publishedAt": "2026-10-20T08:00:00.000+00:00"},
            {"title": "Hidden", "isListed": False}]}
        jobs = sources.parse_ashby_json(data, "Eksempel")
        self.assertEqual([j["title"] for j in jobs], ["Finance Student Assistant"])
        self.assertEqual(jobs[0]["commitment"], "PartTime")
        self.assertTrue(jobs[0]["posted_at"].startswith("2026-10-20"))

    def test_shared_hrmanager_uses_department(self):
        xml = fixture("hrmanager.xml")
        self.assertEqual(sources.parse_hrmanager_xml(xml, "Portal", shared=True)[0]["company"], "Økonomi")
        tree = xml.replace("<Department>", "<DepartmentTree><Name>Det Kgl. Bibliotek</Name></DepartmentTree><Department>", 1)
        self.assertEqual(sources.parse_hrmanager_xml(tree, "Portal", shared=True)[0]["company"], "Det Kgl. Bibliotek")
        self.assertEqual(sources.parse_hrmanager_xml(xml, "Portal")[0]["company"], "Portal")

    def test_normalize_sources(self):
        rows = [
            {"name": "Skatteforvaltningen", "source": "hrmanager", "ref": "statensrekrutteringsloesning_tr"},
            {"name": "Finansministeriet", "source": "hrmanager", "ref": "statensrekrutteringsloesning_tr"},
            {"name": "Pleo", "source": "careerpage", "ref": "https://jobs.ashbyhq.com/pleo/abc"},
            {"name": "Telenor", "source": "teamtailor", "ref": "https://www.telenor.dk"},
            {"name": "ALK", "source": "teamtailor", "ref": "https://careers.alk.net"},
        ]
        out = collect.normalize_sources(rows)
        self.assertEqual([(r["name"], r["source"]) for r in out],
                         [("Statslige arbejdsgivere", "hrmanager"), ("Pleo", "ashby"), ("ALK", "teamtailor")])


class EmplyTests(unittest.TestCase):
    def test_links_and_ad(self):
        listing = ('<a href="/ad/studentermedhjaelper-til-kommunikation/wwi4fe/da">Job</a>'
                   '<a href="/da/jobagent">Jobagent</a><a href="https://andet.dk/ad/x/y">Ude</a>')
        self.assertEqual(sources.emply_ad_links(listing, "https://fh.career.emply.com/da/ledige-stillinger"),
                         ["https://fh.career.emply.com/ad/studentermedhjaelper-til-kommunikation/wwi4fe/da"])
        ad = ('<html><head><meta property="og:title" content="Studentermedhjælper til kommunikation I Career Site"></head>'
              '<body><main><h1>Studentermedhjælper til kommunikation</h1><p>10-15 timer om ugen ved siden af dit studie.</p></main></body></html>')
        jobs = sources.parse_emply_ad(ad, "https://fh.career.emply.com/ad/x/y/da", "Forsyning Helsingør", "Karriereside")
        self.assertEqual(jobs[0]["title"], "Studentermedhjælper til kommunikation")
        self.assertIn("10-15 timer", jobs[0]["description"])
        self.assertTrue(sources.STUDENT_SLUG.search("/ad/studentermedhjaelper-til-center-for-okonomi/w9w3ey"))
        self.assertFalse(sources.STUDENT_SLUG.search("/ad/bliv-dagplejer-verdens-vigtigste-job/hzb3qx"))
        expired = '<html><body><main>Ansøgningsfristen på det pågældende job kan være udløbet eller linket kan være i stykker..</main></body></html>'
        self.assertEqual(sources.parse_emply_ad(expired, "u", "c", "l"), [])


class RmkTests(unittest.TestCase):
    def test_rss(self):
        rss = ('<rss><channel><item><title>Supply Chain Student (Bagsværd, DK, 2880)</title>'
               '<description>&lt;p&gt;10-15 hours per week&lt;/p&gt;</description>'
               '<link>https://careers.novonordisk.com/job/Bagsvaerd-Supply-Chain-Student/1/</link>'
               '<pubDate>Mon, 20 Oct 2026 08:00:00 GMT</pubDate></item></channel></rss>')
        jobs = sources.parse_rmk_rss(rss, "Novo Nordisk", "Karriereside")
        self.assertEqual((jobs[0]["title"], jobs[0]["location"]), ("Supply Chain Student", "Bagsværd, DK, 2880"))
        self.assertIn("10-15 hours", jobs[0]["description"])

    def test_route_career_sitemaps(self):
        out = collect.normalize_sources([{"name": "Vestas", "source": "sitemap", "ref": "https://careers.vestas.com"},
                                         {"name": "DSB", "source": "sitemap", "ref": "https://www.dsb.dk"}])
        self.assertEqual([r["source"] for r in out], ["rmk", "sitemap"])
        fam, _ = enrich.classify_families("Skibsofficersstuderende - Åben ansøgning", "shipping og logistik om bord")
        self.assertEqual(fam, "engineering")


class MatchQualityTests(unittest.TestCase):
    def test_law_job_is_legal_and_requires_law(self):
        title = "Vil du supplere dit jurastudie med et job hos Gjensidige Forsikring?"
        text = "Gjensidige har sine rødder i Norge og en historie, der går tilbage til 1816. Du skal hjælpe vores juridiske afdeling med kontrakter og forskning i retspraksis."
        fam, _ = enrich.classify_families(title, text)
        self.assertEqual(fam, "legal")
        self.assertEqual(enrich.detect_required_study(title), "jura")
        self.assertTrue(enrich.make_blurb(text).startswith("Du skal hjælpe"))

    def test_required_study_keys(self):
        self.assertEqual(enrich.detect_required_study("Studerende til juridiske opgaver"), "jura")
        self.assertEqual(enrich.detect_required_study("Stud.jur. til Retten i Esbjerg"), "jura")
        self.assertEqual(enrich.detect_required_study("Fagligt relevant studiejob til sygeplejestuderende"), "sygepleje")
        self.assertEqual(enrich.detect_required_study("Ingeniørpraktikant til geoteknik"), "ingenioer")
        self.assertIsNone(enrich.detect_required_study("Studentermedhjælper til indkøbsanalyse"))


class WorkableTests(unittest.TestCase):
    def test_parse(self):
        data = {"name": "Ascendis Pharma", "jobs": [
            {"title": "Student Assistant in Drug Substance Manufacturing", "shortcode": "AB1", "employment_type": "Part-time",
             "url": "https://apply.workable.com/j/AB1", "published_on": "2026-10-20", "country": "Denmark", "city": "Hellerup",
             "description": "<p>You will support our QA team 15 hours a week.</p>"},
            {"title": "Senior Scientist", "country": "United States", "city": "Palo Alto", "description": ""}]}
        jobs = sources.parse_workable_json(data, "Ascendis Pharma")
        self.assertEqual(jobs[0]["location"], "Hellerup, Denmark")
        self.assertEqual(jobs[0]["commitment"], "Part-time")
        self.assertIn("QA team", jobs[0]["description"])
        import discover
        self.assertEqual(discover.detect('<a href="https://apply.workable.com/ascendis-pharma/">Jobs</a>', "https://ascendispharma.com/careers")[0],
                         ("workable", "ascendis-pharma"))


if __name__ == "__main__":
    unittest.main()


class StuderendeOnlineTest(unittest.TestCase):
    SAMPLE = {"total": 4, "hits": [
        {"Id": 101, "Title": "Studentermedhjælper til Marketing", "CompanyName": "Eksempel A/S",
         "Content": "<p>Du bliver en del af teamet.</p><p><strong>Arbejdssted</strong><br />Kontoret i Albertslund.</p><p>8-15 timer om ugen.</p>",
         "Categories": ["33\\/2", "33\\/21", "54\\/4", "66\\/29", "66\\/35", "99\\/22", "99\\/25"], "ApplicationDate": "2099-11-20"},
        {"Id": 102, "Title": "Politisk student", "CompanyName": "Forening", "Content": "<p>15 timer om ugen i Aarhus.</p>",
         "Categories": ["54/4", "33/8", "66/52", "99/34"], "ApplicationDate": "2099-11-30"},
        {"Id": 103, "Title": "Senior controller", "CompanyName": "Firma", "Content": "<p>Fuldtid.</p>", "Categories": ["54/3", "33/2"]},
        {"Id": 104, "Title": "Studiejob i Malmö", "CompanyName": "Firma", "Content": "<p>Studiejob.</p>", "Categories": ["54/4", "33/23"]}]}

    def test_parse(self):
        jobs = sources.parse_studerendeonline_json(self.SAMPLE)
        self.assertEqual(len(jobs), 2)  # fuldtid og udlandet sorteres fra
        a = jobs[0]
        self.assertEqual(a["company"], "Eksempel A/S")
        self.assertEqual(a["commitment"], "Studiejob")
        self.assertEqual(a["url"], "https://studerendeonline.dk/job/101/?utm_source=studiematch.dk")
        self.assertEqual(a["region_hint"], "kbh")
        self.assertEqual(a["fam_hint"], ["marketing"])
        self.assertIn("ha", a["studies"])
        self.assertIn("marketing og business", a["why"])
        self.assertTrue(a["deadline_at"].startswith("2099-11-20"))

    def test_enrich_uses_categories(self):
        raw = sources.parse_studerendeonline_json(self.SAMPLE)[1]
        job = enrich.enrich_rules(raw, {"name": "StuderendeOnline", "region": "cph", "city": "København"})
        self.assertEqual(job["co"], "Forening")
        self.assertEqual(job["region"], "oj")
        self.assertEqual(job["fam"], "public")
        self.assertEqual(job["famConf"], "title")
        self.assertIn("statskundskab", job["studies"])
        self.assertEqual(job["src"], "StuderendeOnline.dk")

    def test_template_from_env(self):
        jobs = sources.parse_studerendeonline_json(self.SAMPLE, "https://www.studerendeonline.dk/job/{id}")
        self.assertEqual(jobs[0]["url"], "https://www.studerendeonline.dk/job/101")

    def test_without_access_returns_nothing(self):
        import os
        os.environ.pop("STUDERENDEONLINE_API_KEY", None)
        self.assertEqual(sources.fetch_studerendeonline("studerendeonline", "StuderendeOnline"), [])


class JobKindTest(unittest.TestCase):
    def test_kinds(self):
        k = enrich.job_kind
        self.assertEqual(k("Praktikant til Customer Relations"), "praktik")
        self.assertEqual(k("Internship: Direct Procurement"), "praktik")
        self.assertEqual(k("Data & Digitalisation Intern, Logistics"), "praktik")
        self.assertEqual(k("Interns for 3XN - Copenhagen"), "praktik")
        self.assertEqual(k("MECHANICAL ENGINEERING INTERN"), "praktik")
        self.assertEqual(k("Studentermedhjælper til intern kommunikation"), "studiejob")
        self.assertEqual(k("Student Worker, Internal Communications & Events"), "studiejob")
        self.assertEqual(k("Praktik og studiejob som finansøkonom"), "begge")
        self.assertEqual(k("Kommunikationsassistent", "Praktikplads for studerende"), "praktik")
        self.assertEqual(k("Kommunikationsassistent", "Studiejob Praktikplads for studerende"), "studiejob")


class SchoolOnlyTest(unittest.TestCase):
    def test_school_only(self):
        f = enrich.detect_school_only
        self.assertEqual(f("Currently enrolled as a student at Copenhagen Business School (CBS)."), ["cbs"])
        self.assertEqual(f("Du skal være indskrevet på en kandidatuddannelse ved Københavns Universitet."), ["ku"])
        self.assertEqual(f("You must be a CBS student."), ["cbs"])
        self.assertEqual(f("Vi søger studerende fra DTU, KU eller CBS."), [])
        self.assertEqual(f("You must be enrolled at DTU or another Danish university."), [])
        self.assertEqual(f("We collaborate with CBS and DTU. You are currently enrolled in a relevant programme."), [])

    def test_required_studies(self):
        f = enrich.detect_required_studies
        self.assertEqual(f("Er du studerende på installatør- eller maskinmesteruddannelsen, og har du lyst"), ["installatør", "maskinmester"])
        self.assertEqual(f("Vi søger studerende på en videregående uddannelse"), [])
        self.assertEqual(f("Vi søger studerende på pædagoguddannelsen, socialrådgiveruddannelsen eller lignende uddannelse"), [])


class RmkAbroadTest(unittest.TestCase):
    def test_url_decides_country(self):
        from sources import rmk_url_in_denmark
        self.assertFalse(rmk_url_in_denmark("https://jobs.everllence.com/job/Augsburg-Werkstudent-im-Bereich-Sales-%28mwd%29-86153/1408319633/"))
        self.assertFalse(rmk_url_in_denmark("https://jobs.everllence.com/job/Hamburg-Working-Student-in-Drive-Systems-20457/1426903033/"))
        self.assertTrue(rmk_url_in_denmark("https://jobs.everllence.com/job/Copenhagen-SV-Student-Worker-2450/1400000000/"))
        self.assertTrue(rmk_url_in_denmark("https://jobs.everllence.com/job/Frederikshavn-Student-Worker-9900/1400000001/"))
        self.assertFalse(rmk_url_in_denmark("https://jobs.everllence.com/job/Z%C3%BCrich-Working-Student-in-Drive-Systems-&-AI-8005/1460147833/"))
        self.assertTrue(rmk_url_in_denmark("https://jobs.everllence.com/job/K%C3%B8benhavn-SV-Student-Worker-Dani-2450/1463301833/?feedId=null"))

    def test_german_title_rejected(self):
        from enrich import enrich_rules
        raw = {"title": "Werkstudent im Bereich Sales (m/w/d)", "description": "Studierende", "url": "x"}
        self.assertIsNone(enrich_rules(raw, {"name": "Everllence"}))

