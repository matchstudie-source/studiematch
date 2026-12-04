"""Henter job fra de kildetyper, Studiematch må bruge.

Hver kilde har en ren parse-funktion (tekst ind, job ud), så den kan testes uden netværk,
og en fetch-funktion, der henter teksten. Alle job returneres i samme råformat:

    {"title", "company", "location", "description", "url", "posted_at", "deadline_at", "source"}
"""
from __future__ import annotations

import html
import json
import os
import re
import time
import unicodedata
import urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

USER_AGENT = "StudiematchBot/0.1 (studiejob-anbefalinger; +https://studiematch.dk)"
TIMEOUT = 20
PAUSE_SECONDS = 1.0  # høflig pause mellem kald til samme side

_session = requests.Session()
_session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "da,en;q=0.8"})


def _get(url: str, **kw) -> requests.Response:
    resp = _session.get(url, timeout=TIMEOUT, **kw)
    resp.raise_for_status()
    time.sleep(PAUSE_SECONDS)
    return resp


def _post(url: str, **kw) -> requests.Response:
    resp = _session.post(url, timeout=TIMEOUT, **kw)
    resp.raise_for_status()
    time.sleep(PAUSE_SECONDS)
    return resp


# Ord der viser, at et job er i Danmark. Bruges til store, internationale virksomheder,
# hvis jobsystem også indeholder job i andre lande.
DK_PLACE = re.compile(
    r"denmark|danmark|\bdk\b|københavn|copenhagen|kobenhavn|aarhus|århus|odense|aalborg|esbjerg|kolding|vejle|"
    r"horsens|randers|roskilde|herning|silkeborg|næstved|lyngby|ballerup|søborg|bagsværd|måløv|kalundborg|"
    r"hillerød|helsingør|frederiksberg|glostrup|taastrup|brøndby|hvidovre|hellerup|ørestad|billund|sønderborg|"
    r"fredericia|viborg|holstebro|skive|hørsholm|birkerød|nordborg|bjerringbro|hedehusene|køge|slagelse|frederikshavn|"
    r"hjørring|svendborg|nyborg|middelfart|haderslev|aabenraa|tønder|ribe|varde|grenaa|hobro|thisted|nakskov|holbæk|ringsted|"
    r"helsingor|ishøj|albertslund|rødovre|gentofte|lyngby|valby|kastrup|tårnby|remote",
    re.I)


def in_denmark(location: str) -> bool:
    return not location or bool(DK_PLACE.search(location))


ABROAD = re.compile(
    r"\b(norway|norge|oslo|bergen|sweden|sverige|stockholm|göteborg|gothenburg|malmö|malmo|finland|helsinki|germany|"
    r"deutschland|berlin|hamburg|munich|münchen|united kingdom|london|poland|warsaw|kraków|krakow|india|bangalore|"
    r"united states|usa|new york|chicago|china|shanghai|singapore|netherlands|amsterdam|spain|madrid|barcelona|"
    r"france|paris|lithuania|vilnius|portugal|lisbon|ireland|dublin|switzerland|schweiz|zürich|zurich|basel|bern|geneva|genève|"
    r"winterthur|austria|österreich|wien|vienna|augsburg|frankfurt|stuttgart|köln|cologne|düsseldorf|bremen|kiel|flensburg)\b", re.I)


def clearly_abroad(location: str) -> bool:
    """Sand, når et job tydeligvis ligger i et andet land og ikke også i Danmark."""
    return bool(location) and bool(ABROAD.search(location)) and not DK_PLACE.search(location)


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = BeautifulSoup(html.unescape(raw), "html.parser").get_text(" ")
    return re.sub(r"\s+", " ", text).strip()


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _parse_any_date(value) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):  # millisekunder (Lever)
        return _iso(datetime.fromtimestamp(value / 1000, tz=timezone.utc))
    s = str(value).strip()
    try:
        return _iso(parsedate_to_datetime(s))  # RSS-format
    except (TypeError, ValueError):
        pass
    try:
        return _iso(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except ValueError:
        pass
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return _iso(datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=timezone.utc))
    return None


# ---------- Teamtailor (offentligt RSS-feed: <karriereside>/jobs.rss) ----------
TT_NS = "{https://teamtailor.com/locations}"


def parse_teamtailor_rss(xml_text: str, company: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    jobs = []
    for item in root.iter("item"):
        cities = [c.text for c in item.iter(f"{TT_NS}city") if c.text]
        names = [n.text for n in item.iter(f"{TT_NS}name") if n.text]
        remote = (item.findtext("remoteStatus") or "").lower()
        location = ", ".join(cities or names)
        if remote in ("fully", "remote", "fully_remote") and not location:
            location = "Remote"
        jobs.append({
            "title": (item.findtext("title") or "").strip(),
            "company": company,
            "location": location,
            "description": html_to_text(item.findtext("description")),
            "url": (item.findtext("link") or "").strip(),
            "posted_at": _parse_any_date(item.findtext("pubDate")),
            "deadline_at": None,
            "source": "Virksomhedens rekrutteringssystem",
        })
    return jobs


def fetch_teamtailor(base_url: str, company: str) -> list[dict]:
    base = base_url.rstrip("/")
    jobs, offset = [], 0
    while True:
        resp = _get(f"{base}/jobs.rss", params={"offset": offset, "per_page": 100})
        page = parse_teamtailor_rss(resp.text, company)
        jobs += page
        if len(page) < 100:
            return jobs
        offset += 100


# ---------- Greenhouse (åbent API uden login) ----------
def parse_greenhouse_json(data: dict, company: str) -> list[dict]:
    jobs = []
    for j in data.get("jobs", []):
        jobs.append({
            "title": (j.get("title") or "").strip(),
            "company": j.get("company_name") or company,
            "location": (j.get("location") or {}).get("name", ""),
            "description": html_to_text(j.get("content")),
            "url": j.get("absolute_url", ""),
            "posted_at": _parse_any_date(j.get("first_published") or j.get("updated_at")),
            "deadline_at": _parse_any_date(j.get("application_deadline")),
            "source": "Virksomhedens rekrutteringssystem",
        })
    return jobs


def fetch_greenhouse(board_token: str, company: str) -> list[dict]:
    last_err = None
    for host in ("boards-api.greenhouse.io", "boards-api.eu.greenhouse.io"):
        try:
            resp = _get(f"https://{host}/v1/boards/{board_token}/jobs", params={"content": "true"})
            return parse_greenhouse_json(resp.json(), company)
        except requests.RequestException as err:  # prøv EU-serveren, hvis den amerikanske ikke kender boardet
            last_err = err
    raise last_err


# ---------- Lever (offentligt postings-API) ----------
def parse_lever_json(data: list, company: str) -> list[dict]:
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        jobs.append({
            "title": (j.get("text") or "").strip(),
            "company": company,
            "location": cats.get("location") or ", ".join(cats.get("allLocations") or []),
            "description": (j.get("descriptionPlain") or html_to_text(j.get("description")) or "").strip(),
            "url": j.get("hostedUrl", ""),
            "posted_at": _parse_any_date(j.get("createdAt")),
            "deadline_at": None,
            "source": "Virksomhedens rekrutteringssystem",
            "commitment": cats.get("commitment", ""),
        })
    return jobs


def fetch_lever(slug: str, company: str) -> list[dict]:
    last_err = None
    for host in ("api.lever.co", "api.eu.lever.co"):
        try:
            resp = _get(f"https://{host}/v0/postings/{slug}", params={"mode": "json"})
            return parse_lever_json(resp.json(), company)
        except requests.RequestException as err:
            last_err = err
    raise last_err


# ---------- SmartRecruiters (offentligt postings-API) ----------
def parse_smartrecruiters_json(data: dict, company: str) -> list[dict]:
    jobs = []
    for j in data.get("content", []):
        loc = j.get("location") or {}
        jobs.append({
            "title": (j.get("name") or "").strip(),
            "company": (j.get("company") or {}).get("name") or company,
            "location": loc.get("city") or ("Remote" if loc.get("remote") else ""),
            "description": "",
            "url": f"https://jobs.smartrecruiters.com/{(j.get('company') or {}).get('identifier', '')}/{j.get('id', '')}",
            "posted_at": _parse_any_date(j.get("releasedDate")),
            "deadline_at": None,
            "source": "Virksomhedens rekrutteringssystem",
        })
    return jobs


def fetch_smartrecruiters(company_id: str, company: str) -> list[dict]:
    resp = _get(f"https://api.smartrecruiters.com/v1/companies/{company_id}/postings", params={"limit": 100})
    return parse_smartrecruiters_json(resp.json(), company)


# ---------- Karrieresider med strukturerede data (schema.org JobPosting) ----------
def parse_jobposting_jsonld(page_html: str, page_url: str, company: str, source_label: str) -> list[dict]:
    soup = BeautifulSoup(page_html, "html.parser")
    found = []
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except json.JSONDecodeError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            if "@graph" in node:
                stack.extend(node["@graph"] if isinstance(node["@graph"], list) else [node["@graph"]])
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "JobPosting" not in types:
                continue
            org = node.get("hiringOrganization") or {}
            locs = node.get("jobLocation") or []
            locs = locs if isinstance(locs, list) else [locs]
            cities = []
            for loc in locs:
                addr = (loc or {}).get("address") or {}
                if isinstance(addr, dict) and addr.get("addressLocality"):
                    cities.append(addr["addressLocality"])
            if not cities and node.get("jobLocationType") == "TELECOMMUTE":
                cities = ["Remote"]
            found.append({
                "title": html_to_text(node.get("title")),
                "company": (org.get("name") if isinstance(org, dict) else None) or company,
                "location": ", ".join(cities),
                "description": html_to_text(node.get("description")),
                "url": node.get("url") or page_url,
                "posted_at": _parse_any_date(node.get("datePosted")),
                "deadline_at": _parse_any_date(node.get("validThrough")),
                "source": source_label,
            })
    if not found:
        found = parse_jobposting_microdata(soup, page_url, company, source_label)
    return found


def parse_jobposting_microdata(soup, page_url: str, company: str, source_label: str) -> list[dict]:
    """Samme standard som JSON-LD, men skrevet som itemprop-attributter (fx SAP SuccessFactors-sider)."""
    if isinstance(soup, str):
        soup = BeautifulSoup(soup, "html.parser")
    found = []
    for scope in soup.find_all(attrs={"itemtype": re.compile(r"schema\.org/JobPosting", re.I)}):
        def prop(name, root=scope):
            el = root.find(attrs={"itemprop": name})
            if el is None:
                return ""
            return (el.get("content") or el.get("datetime") or el.get_text(" ")).strip()
        org = scope.find(attrs={"itemprop": "hiringOrganization"})
        loc = scope.find(attrs={"itemprop": "jobLocation"})
        found.append({
            "title": re.sub(r"\s+", " ", prop("title")),
            "company": (prop("name", org) if org else "") or company,
            "location": (prop("addressLocality", loc) if loc else "") or "",
            "description": re.sub(r"\s+", " ", prop("description")),
            "url": page_url,
            "posted_at": _parse_any_date(prop("datePosted")),
            "deadline_at": _parse_any_date(prop("validThrough")),
            "source": source_label,
        })
    return [j for j in found if j["title"]]


JOB_LINK_HINT = re.compile(r"job|stilling|vacanc|career|karriere|position|opslag|/ad/", re.I)
_robots: dict[str, urllib.robotparser.RobotFileParser] = {}


def allowed_by_robots(url: str) -> bool:
    host = "{0.scheme}://{0.netloc}".format(urlparse(url))
    if host not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            resp = _session.get(host + "/robots.txt", timeout=TIMEOUT)
            rp.parse(resp.text.splitlines() if resp.ok else [])
        except requests.RequestException:
            rp.parse([])
        _robots[host] = rp
    return _robots[host].can_fetch(USER_AGENT, url)


def find_job_links(listing_html: str, listing_url: str, limit: int = 30) -> list[str]:
    soup = BeautifulSoup(listing_html, "html.parser")
    host = urlparse(listing_url).netloc
    links = []
    for a in soup.find_all("a", href=True):
        url = urljoin(listing_url, a["href"]).split("#")[0]
        if urlparse(url).netloc != host or url == listing_url or url in links:
            continue
        if JOB_LINK_HINT.search(urlparse(url).path):
            links.append(url)
        if len(links) >= limit:
            break
    return links


def fetch_careerpage(listing_url: str, company: str, source_label: str) -> list[dict]:
    """Læser en jobliste-side og de jobsider, den linker til. Respekterer robots.txt."""
    if not allowed_by_robots(listing_url):
        return []
    listing = _get(listing_url).text
    jobs = parse_jobposting_jsonld(listing, listing_url, company, source_label)
    for url in find_job_links(listing, listing_url):
        if not allowed_by_robots(url):
            continue
        try:
            jobs += parse_jobposting_jsonld(_get(url).text, url, company, source_label)
        except requests.RequestException:
            continue
    return jobs


# ---------- HR-Manager (offentlig jobliste: jobportal.svc/<kunde>/positionlist) ----------
HRM_NS = "{http://schemas.hr-manager.net/jobportal/1.0/}"


def _real_date(value: str | None) -> str | None:
    d = _parse_any_date(value)
    return d if d and not d.startswith("0001") else None


# Fælles jobportaler, hvor mange arbejdsgivere slår op (fx alle statslige institutioner).
# Her bruges afdelingens navn som arbejdsgiver i stedet for portalens navn.
HRM_SHARED = {"statensrekrutteringsloesning_tr", "statens_erekruttering"}


HRM_GENERIC = re.compile(r"rekruttering|^staten\b|^statens\b", re.I)


def hrm_institution(pos) -> str:
    """Øverste niveau i afdelingstræet er institutionen (fx 'Det Kgl. Bibliotek'); afdelingen er ofte bare 'Indkøb'."""
    names = []
    for tag in ("DepartmentTree", "Department"):
        el = pos.find(f"{HRM_NS}{tag}")
        if el is not None:
            name = el.find(f"{HRM_NS}Name")
            if name is not None and name.text and name.text.strip():
                names.append(name.text.strip())
    for n in names:
        if not HRM_GENERIC.search(n):
            return n
    return ""


def parse_hrmanager_xml(xml_text: str, company: str, shared: bool = False) -> list[dict]:
    """Bemærk: listen indeholder også kontaktpersoner. Dem læser vi bevidst ikke."""
    root = ET.fromstring(xml_text)
    jobs = []
    for pos in root.iter(f"{HRM_NS}JobPortalPosition"):
        def text(name, node=pos):
            el = node.find(f"{HRM_NS}{name}") if node is not None else None
            return (el.text or "").strip() if el is not None and el.text else ""
        loc = pos.find(f"{HRM_NS}PositionLocation")
        dept = pos.find(f"{HRM_NS}Department")
        location = text("Name", loc) or text("WorkPlace") or text("City", dept)
        ads = pos.find(f"{HRM_NS}Advertisements")
        ad_text = " ".join(html_to_text(el.text) for el in ads.iter() if el.text and el.text.strip()) if ads is not None else ""
        jobs.append({
            "title": text("Name"),
            "company": hrm_institution(pos) or company if shared else company,
            "location": location,
            "description": " ".join(x for x in (html_to_text(text("ShortDescription")), ad_text) if x),
            "url": text("AdvertisementUrlSecure") or text("AdvertisementUrl"),
            "posted_at": _real_date(text("Published") or text("Created")),
            "deadline_at": _real_date(text("ApplicationDue")),
            "source": "Virksomhedens rekrutteringssystem",
        })
    return [j for j in jobs if j["title"]]


def fetch_hrmanager(customer: str, company: str) -> list[dict]:
    last_err = None
    for host in ("https://recruiter-api.hr-manager.net", "http://api.hr-manager.net"):
        try:
            # Listen viser som standard kun 25 stillinger. Vi beder om flere; ukendte parametre ignoreres.
            resp = _get(f"{host}/jobportal.svc/{customer}/positionlist/",
                        params={"incads": 1, "pageSize": 500, "take": 500, "count": 500})
            return parse_hrmanager_xml(resp.text, company, shared=customer.lower() in HRM_SHARED)
        except (requests.RequestException, ET.ParseError) as err:
            last_err = err
    raise last_err


# ---------- Workday (det JSON-API, som virksomhedens egen karriereside bruger) ----------
WORKDAY_URL = re.compile(r"https?://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)")
WORKDAY_TERMS = ("student", "studentermedhjælper", "studiejob", "working student")


def parse_workday_job(data: dict, public_url: str, company: str) -> dict:
    info = data.get("jobPostingInfo") or {}
    country = (info.get("country") or {}).get("descriptor", "")
    location = ", ".join(x for x in (info.get("location") or "", country) if x)
    return {
        "title": (info.get("title") or "").strip(),
        "company": re.sub(r"^\d+\s+", "", (data.get("hiringOrganization") or {}).get("name") or "") or company,
        "location": location,
        "description": html_to_text(info.get("jobDescription")),
        "url": info.get("externalUrl") or public_url,
        "posted_at": _parse_any_date(info.get("startDate")),
        "deadline_at": _parse_any_date(info.get("endDate")),
        "source": "Virksomhedens rekrutteringssystem",
        "commitment": info.get("timeType") or "",
    }


def fetch_workday(career_url: str, company: str, max_jobs: int = 60) -> list[dict]:
    m = WORKDAY_URL.match(career_url.strip())
    if not m:
        raise ValueError("ikke en myworkdayjobs-adresse")
    tenant, shard, site = m.groups()
    base = f"https://{tenant}.{shard}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{tenant}/{site}"
    seen, jobs = set(), []
    for term in WORKDAY_TERMS:
        offset = 0
        while offset < 100 and len(seen) < max_jobs:
            data = _post(f"{api}/jobs", json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": term}).json()
            postings = data.get("jobPostings") or []
            for p in postings:
                path = p.get("externalPath")
                if not path or path in seen:
                    continue
                seen.add(path)
                if not in_denmark(p.get("locationsText", "")) and "location" not in (p.get("locationsText") or "").lower():
                    continue  # job i et andet land; "2 Locations" tjekkes på selve opslaget
                job = parse_workday_job(_get(f"{api}{path}").json(), f"{base}/{site}{path}", company)
                if in_denmark(job["location"]):
                    jobs.append(job)
            if len(postings) < 20:
                break
            offset += 20
    return jobs


# ---------- Karrieresider via sitemap (fx SAP SuccessFactors og mange egne løsninger) ----------
STUDENT_URL = re.compile(r"student|studie|studiejob|working-student|werkstudent", re.I)


def parse_sitemap(xml_text: str) -> tuple[list[str], list[str]]:
    """Returnerer (side-adresser, under-sitemaps)."""
    root = ET.fromstring(xml_text.encode() if isinstance(xml_text, str) else xml_text)
    pages, subs = [], []
    for el in root.iter():
        if el.tag.endswith("loc") and el.text:
            parent_is_index = root.tag.endswith("sitemapindex")
            (subs if parent_is_index else pages).append(el.text.strip())
    return pages, subs


def fetch_sitemap(site_url: str, company: str, source_label: str, limit: int = 40) -> list[dict]:
    parsed = urlparse(site_url if "://" in site_url else "https://" + site_url)
    host = f"{parsed.scheme}://{parsed.netloc}"
    maps = []
    try:
        robots = _session.get(host + "/robots.txt", timeout=TIMEOUT)
        if robots.ok:
            maps = [l.split(":", 1)[1].strip() for l in robots.text.splitlines() if l.lower().startswith("sitemap:")]
    except requests.RequestException:
        pass
    maps = maps or [host + "/sitemap.xml"]
    pages, checked = [], 0
    while maps and checked < 15:
        sm = maps.pop(0)
        checked += 1
        try:
            p, subs = parse_sitemap(_get(sm).text)
        except (requests.RequestException, ET.ParseError):
            continue
        pages += p
        maps += [s for s in subs if re.search(r"job|career|karriere|stilling", s, re.I)] or subs[:5]
    candidates = [u for u in dict.fromkeys(pages) if STUDENT_URL.search(urlparse(u).path)][:limit]
    jobs = []
    for url in candidates:
        if not allowed_by_robots(url):
            continue
        try:
            jobs += parse_jobposting_jsonld(_get(url).text, url, company, source_label)
        except requests.RequestException:
            continue
    return [j for j in jobs if in_denmark(j["location"])]


# ---------- Emply (karrieresider på <kunde>.career.emply.com eller eget domæne) ----------
# Emply sætter jobbene ind med JavaScript, så siderne åbnes i en rigtig browser (Playwright),
# når den er installeret. Ellers bruges almindelige kald som reserve.
EMPLY_LISTINGS = ("", "/ledige-jobs", "/ledige-stillinger", "/da/ledige-stillinger", "/jobs", "/en/vacancies", "/da/hjem")
EMPLY_AD = re.compile(r"/ad/[^/?#]+/[^/?#]+")
EMPLY_EXPIRED = re.compile(r"ansøgningsfristen på det pågældende job kan være udløbet|linket kan være i stykker", re.I)
STUDENT_SLUG = re.compile(r"student|studie|studerende|praktik|intern|ph-?d-?studerende", re.I)
_browser = None
LAST_NOTE = {}  # kildens ref -> kort note til rapporten (fx "40 opslag, 2 ligner studiejob")


LOAD_MORE = re.compile(r"vis flere|se flere|indlæs flere|hent flere|flere job|flere stillinger|load more|show more|see more|view more", re.I)


def _render(url: str, wait_ms: int = 2500, load_more: bool = False) -> str | None:
    """Returnerer sidens HTML, efter JavaScript har kørt. None, hvis Playwright ikke er installeret."""
    global _browser
    try:
        if _browser is None:
            from playwright.sync_api import sync_playwright
            import atexit
            pw = sync_playwright().start()
            _browser = pw.chromium.launch()
            atexit.register(lambda: (_browser.close(), pw.stop()))
        page = _browser.new_page(user_agent=USER_AGENT)
        try:
            page.goto(url, wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(wait_ms)
            if load_more:
                # Joblister viser ofte kun de første opslag; tryk "Vis flere" og rul, til der ikke kommer flere
                last = -1
                for _ in range(25):
                    count = page.locator("a[href*='/ad/']").count()
                    if count == last:
                        break
                    last = count
                    page.mouse.wheel(0, 20000)
                    button = page.get_by_role("button", name=LOAD_MORE)
                    link = page.get_by_role("link", name=LOAD_MORE)
                    for target in (button, link):
                        if target.count():
                            try:
                                target.first.click(timeout=3000)
                            except Exception:
                                pass
                    page.wait_for_timeout(1500)
            return page.content()
        finally:
            page.close()
    except Exception:
        return None


def _page_html(url: str, load_more: bool = False) -> str:
    html_text = _render(url, load_more=load_more)
    if html_text is None:
        html_text = _get(url).text
    else:
        time.sleep(PAUSE_SECONDS)
    return html_text


def emply_ad_links(listing_html: str, listing_url: str) -> list[str]:
    host = urlparse(listing_url).netloc
    links = []
    for a in BeautifulSoup(listing_html, "html.parser").find_all("a", href=True):
        url = urljoin(listing_url, a["href"]).split("#")[0].split("?")[0]
        if urlparse(url).netloc == host and EMPLY_AD.search(urlparse(url).path) and url not in links:
            links.append(url)
    return links


def parse_emply_ad(page_html: str, url: str, company: str, source_label: str) -> list[dict]:
    """Strukturerede data hvis de findes, ellers sidens titel og tekst."""
    jobs = parse_jobposting_jsonld(page_html, url, company, source_label)
    if jobs:
        return jobs
    soup = BeautifulSoup(page_html, "html.parser")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", (soup.find("main") or soup.body or soup).get_text(" ")).strip()
    if EMPLY_EXPIRED.search(text):
        return []
    og = soup.find("meta", attrs={"property": "og:title"}) or soup.find("meta", attrs={"name": "og:title"})
    title = (soup.h1.get_text(" ", strip=True) if soup.h1 else "") or (og.get("content") if og else "")
    title = re.sub(r"\s*[|I]\s*Career Site\s*$", "", title).strip()
    if not title or title.lower() in ("career site", "ledige stillinger", "ledige jobs"):
        return []
    return [{"title": title, "company": company, "location": "", "description": text[:5000], "url": url,
             "posted_at": None, "deadline_at": None, "source": source_label}]


def fetch_emply(listing_url: str, company: str, source_label: str, limit: int = 25) -> list[dict]:
    """Finder /ad/-links på Emplys jobliste og læser de opslag, hvis adresse ligner et studiejob."""
    url = listing_url if "://" in listing_url else f"https://{listing_url}.career.emply.com"
    base = "{0.scheme}://{0.netloc}".format(urlparse(url))
    pages = [url] + [base + p for p in EMPLY_LISTINGS if base + p not in (url, url.rstrip("/"))]
    links = []
    for page in pages:
        if not allowed_by_robots(page):
            continue
        try:
            found = emply_ad_links(_page_html(page, load_more=True), page)
        except requests.RequestException:
            continue
        links += [l for l in found if l not in links]
        if found:
            break  # første jobliste med opslag er nok
    student_links = [l for l in links if STUDENT_SLUG.search(urlparse(l).path)][:limit]
    LAST_NOTE[listing_url] = (f"{len(links)} opslag på joblisten, {len(student_links)} ligner studiejob"
                              if links else "ingen jobliste fundet")
    jobs = []
    for link in student_links:
        try:
            jobs += parse_emply_ad(_page_html(link), link, company, source_label)
        except requests.RequestException:
            continue
    return jobs


# ---------- Ashby (offentligt job board-API) ----------
ASHBY_URL = re.compile(r"jobs\.ashbyhq\.com/([\w.-]+)")


def parse_ashby_json(data: dict, company: str) -> list[dict]:
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        addr = ((j.get("address") or {}).get("postalAddress") or {})
        location = ", ".join(x for x in (j.get("location") or addr.get("addressLocality"), addr.get("addressCountry")) if x)
        if not location and j.get("isRemote"):
            location = "Remote"
        jobs.append({
            "title": (j.get("title") or "").strip(),
            "company": company,
            "location": location,
            "description": (j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")) or "").strip(),
            "url": j.get("jobUrl") or j.get("applyUrl") or "",
            "posted_at": _parse_any_date(j.get("publishedAt")),
            "deadline_at": None,
            "source": "Virksomhedens rekrutteringssystem",
            "commitment": j.get("employmentType") or "",
        })
    return jobs


def fetch_ashby(ref: str, company: str) -> list[dict]:
    m = ASHBY_URL.search(ref)
    org = m.group(1) if m else ref.strip("/")
    resp = _get(f"https://api.ashbyhq.com/posting-api/job-board/{org}", params={"includeCompensation": "false"})
    return parse_ashby_json(resp.json(), company)


# ---------- SAP SuccessFactors-karrieresider (fx careers.novonordisk.com, jobs.dsv.com) ----------
RMK_TERMS = ("student", "studerende", "studentermedhjælper")


def parse_rmk_rss(xml_text: str, company: str, source_label: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    jobs = []
    for item in root.iter("item"):
        title = html_to_text(item.findtext("title") or "")
        m = re.search(r"\(([^()]*)\)\s*$", title)  # "Student Assistant (Bagsværd, DK, 2880)"
        location = m.group(1) if m else ""
        if m:
            title = title[:m.start()].strip()
        jobs.append({
            "title": title, "company": company, "location": location,
            "description": html_to_text(item.findtext("description")),
            "url": (item.findtext("link") or "").strip(),
            "posted_at": _parse_any_date(item.findtext("pubDate")),
            "deadline_at": None, "source": source_label,
        })
    return [j for j in jobs if j["title"]]


RMK_JOB_PATH = re.compile(r"/job/([^/]+)/\d+/?$")
GERMAN_TITLE = re.compile(r"\(\s*[mwfd]\s*/\s*[mwfd]\s*/\s*[mwfdx]\s*\)|\bwerkstudent", re.I)


def rmk_url_in_denmark(url: str) -> bool:
    """SuccessFactors-links ser ud som /job/<By>-<Titel>-<postnr>/<id>/. Danske postnumre har fire cifre,
    tyske fem. Sitemap-opslag mangler tit land, så linket afgør det."""
    m = RMK_JOB_PATH.search(urlparse(url).path)
    if not m:
        return True
    slug = unquote(m.group(1))
    if re.search(r"-\d{5}$", slug) or GERMAN_TITLE.search(slug):
        return False
    city = slug.split("-")[0]
    return not clearly_abroad(city)


def fetch_rmk(site_url: str, company: str, source_label: str) -> list[dict]:
    """Søger i karrierestedets RSS-feed efter studiejob. Virker feedet ikke, læses sitemap."""
    base = "{0.scheme}://{0.netloc}".format(urlparse(site_url if "://" in site_url else "https://" + site_url))
    jobs, seen = [], set()
    for locale in ("da_DK", "en_US"):
        for term in RMK_TERMS:
            for kw in (f"({term})", term):
                try:
                    resp = _get(f"{base}/services/rss/job/", params={"locale": locale, "keywords": kw})
                    found = parse_rmk_rss(resp.text, company, source_label)
                except (requests.RequestException, ET.ParseError):
                    found = []
                for j in found:
                    key = j["url"].split("?")[0]
                    if key not in seen and in_denmark(j["location"]) and rmk_url_in_denmark(j["url"]):
                        seen.add(key)
                        jobs.append(j)
    # Feedet viser ofte kun de nyeste opslag, så sitemap læses også
    for j in fetch_sitemap(base, company, source_label):
        key = j["url"].split("?")[0]
        if key not in seen and rmk_url_in_denmark(j["url"]):
            seen.add(key)
            jobs.append(j)
    return jobs


# ---------- Workable (offentligt widget-API) ----------
WORKABLE_URL = re.compile(r"apply\.workable\.com/([\w-]+)")


def parse_workable_json(data: dict, company: str) -> list[dict]:
    jobs = []
    for j in data.get("jobs", []):
        locs = j.get("locations") or []
        city = j.get("city") or (locs[0].get("city") if locs else "") or ""
        country = j.get("country") or (locs[0].get("country") if locs else "") or ""
        location = ", ".join(x for x in (city, country) if x) or ("Remote" if j.get("telecommuting") else "")
        jobs.append({
            "title": (j.get("title") or "").strip(),
            "company": company,
            "location": location,
            "description": html_to_text(j.get("description")),
            "url": j.get("url") or j.get("shortlink") or j.get("application_url") or "",
            "posted_at": _parse_any_date(j.get("published_on") or j.get("created_at")),
            "deadline_at": None,
            "source": "Virksomhedens rekrutteringssystem",
            "commitment": j.get("employment_type") or "",
        })
    return [j for j in jobs if j["title"]]


def fetch_workable(ref: str, company: str) -> list[dict]:
    m = WORKABLE_URL.search(ref)
    account = m.group(1) if m else ref.strip("/")
    resp = _get(f"https://apply.workable.com/api/v1/widget/accounts/{account}", params={"details": "true"})
    return [j for j in parse_workable_json(resp.json(), company) if in_denmark(j["location"])]


# ---------- StuderendeOnline / Jobbank.dk (Move On Career) ----------
# Adgang efter aftale med Move On Career. API-adressen og nøglen ligger som hemmeligheder i GitHub:
#   STUDERENDEONLINE_API_KEY  nøglen fra Move On Career (sendes som x-api-key)
#   STUDERENDEONLINE_API_URL  valgfri: anden søgeadresse end standarden herunder
#   STUDERENDEONLINE_JOB_URL  (valgfri: andet linkformat med {id}; standard er studerendeonline.dk/job/{id}/?utm_source=studiematch.dk)

# Kategorier fra Move On Careers kategoriark (kategorityper: 54 opslagstype, 33 geografi, 66 arbejdsområde,
# 99 uddannelse, 125 relevant for, 132 diverse). Hvert job har par som "33/2" = geografi/Storkøbenhavn.
SO_JOBTYPE = {"54/4": "Studiejob", "54/9": "Praktikplads for studerende"}  # deltidsjob (13) kræver ofte færdig uddannelse
# network=53990 = kun job, der ligger på StuderendeOnline.dk; cvtype 4 = studiejob, 9 = praktikplads; max=9999 = alle på én gang
SO_API_URL = "https://services.moveon.dk/delivery/api/jobserve/?network=53990&max=9999&cvtype=4,9"
SO_GEO = {"33/2": "kbh", "33/21": "kbh", "33/3": "nsj", "33/14": "sj", "33/4": "sj", "33/5": "ssj", "33/13": "fyn",
          "33/12": "sjy", "33/11": "svj", "33/9": "mvj", "33/10": "tre", "33/7": "mvj", "33/8": "oj", "33/6": "nj", "33/20": "bh"}
SO_ABROAD = {"33/22", "33/23", "33/24", "33/19"}
SO_REMOTE = {"132/5"}
SO_WORK = {  # arbejdsområde -> Studiematchs felter
    "66/20": "operations", "66/38": "product", "66/22": "finance", "66/37": "marketing", "66/47": "salesops",
    "66/41": "research", "66/28": "hr", "66/49": "procurement", "66/34": "marketing", "66/32": "engineering",
    "66/33": "software", "66/31": "software", "66/24": "legal", "66/35": "marketing", "66/46": "engineering",
    "66/43": "bi", "66/26": "pmo", "66/29": "marketing", "66/45": "research", "66/23": "public", "66/52": "public",
    "66/44": "operations", "66/27": "pmo", "66/50": "customer", "66/30": "salesops", "66/39": "social",
    "66/40": "health", "66/42": "engineering", "66/25": "strategy", "66/48": "logistics", "66/36": "education",
    "66/21": "finance",
}
SO_STUDY = {  # uddannelse -> (navn, ord der matcher uddannelsesnavne på Studiematch)
    "99/20": ("administration", ["administration", "administrationsøkonom", "offentlig administration"]),
    "99/43": ("byggeri og konstruktion", ["byggeri", "bygning", "anlæg", "konstruktør", "byggeteknologi"]),
    "99/29": ("arkitektur, kunst og design", ["arkitekt", "design", "kunst"]),
    "99/47": ("elektro", ["elektro", "elektronik", "elektroteknologi", "telekommunikation"]),
    "99/32": ("fødevarer og veterinær", ["fødevare", "veterinær", "ernæring"]),
    "99/38": ("HR", ["hr", "human resource"]),
    "99/28": ("humaniora", ["humanistisk", "humaniora", "historie", "filosofi", "kultur", "dansk"]),
    "99/24": ("IT", ["it", "datalogi", "software", "datamatiker", "computer", "data science", "informatik"]),
    "99/23": ("jura", ["jura", "erhvervsjura", "law"]),
    "99/44": ("kemi og biotek", ["kemi", "bioteknologi", "biokemi", "farmaci", "materiale"]),
    "99/45": ("klima, miljø og energi", ["miljø", "energi", "klima", "bæredygtig"]),
    "99/37": ("landbrug og natur", ["landbrug", "jordbrug", "skov", "biologi"]),
    "99/22": ("marketing og business", ["ha", "erhvervsøkonomi", "business", "marketing", "markedsføring", "cand.merc", "handel", "global business"]),
    "99/48": ("maskin og design", ["maskin", "mekanik", "produktudvikling"]),
    "99/46": ("matematik og fysik", ["matematik", "fysik", "nano", "statistik"]),
    "99/31": ("medicin og sundhed", ["medicin", "sygepleje", "farmaci", "sundhed", "folkesundhed", "fysioterapeut", "ergoterapeut", "bioanalytiker", "jordemoder", "radiograf", "tandpleje", "odontologi"]),
    "99/30": ("naturvidenskab", ["naturvidenskab", "biologi", "kemi", "fysik", "geografi", "geologi", "molekylær"]),
    "99/41": ("organisation og ledelse", ["ledelse", "organisation", "management", "erhvervsøkonomi", "cand.merc"]),
    "99/35": ("produktion og logistik", ["logistik", "produktion", "supply chain", "transport", "global business", "operations"]),
    "99/34": ("samfundsvidenskab", ["statskundskab", "samfundsvidenskab", "sociologi", "økonomi", "politik", "antropologi", "samfundsfag", "socialvidenskab"]),
    "99/25": ("sprog og kommunikation", ["kommunikation", "journalistik", "medie", "sprog", "engelsk", "tysk", "fransk", "spansk"]),
    "99/33": ("teknik og teknologi", ["ingeniør", "teknologi", "teknik", "engineering"]),
    "99/26": ("pædagogik og undervisning", ["pædagog", "lærer", "pædagogik", "undervisning"]),
    "99/21": ("økonomi og revision", ["økonomi", "revision", "regnskab", "finans", "finansøkonom", "erhvervsøkonomi", "ha", "cand.merc"]),
}
SO_DEFAULT_URL = "https://studerendeonline.dk/job/{id}/?utm_source=studiematch.dk"  # aftalt med Move On Career
_WORKPLACE = re.compile(r"arbejdssted\s*:?\s*(.{0,200})", re.I | re.S)


def _slug(text: str) -> str:
    t = (text or "").lower().replace("æ", "ae").replace("ø", "oe").replace("å", "aa")
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


def _so_location(text: str) -> str:
    """Byen fra afsnittet 'Arbejdssted', ellers den første by, der nævnes i opslaget."""
    from enrich import _TOWN_RE  # undgår cirkulær import
    m = _WORKPLACE.search(text)
    if m and (t := _TOWN_RE.search(m.group(1).lower())):
        return t.group(1).title()
    # ellers kun en by efter "i", "på" eller "ved", så personnavne som "Ærø-Larsen" ikke tæller
    for t in _TOWN_RE.finditer(text.lower()):
        if re.search(r"(?:^|\s)(?:i|på|ved)\s+$", text.lower()[max(0, t.start() - 5):t.start()]) and \
                not re.match(r"-\w", text[t.end():t.end() + 2]):
            return t.group(1).title()
    return ""


def parse_studerendeonline_json(data: dict, url_template: str | None = None) -> list[dict]:
    tmpl = url_template or SO_DEFAULT_URL
    jobs = []
    for h in data.get("hits", []):
        cats = [str(c).replace("\\/", "/") for c in h.get("Categories", [])]
        types = [SO_JOBTYPE[c] for c in cats if c in SO_JOBTYPE]
        if not types:
            continue  # fuldtid, graduate, speciale osv. er ikke studiejob
        geos = [c for c in cats if c.startswith("33/")]
        if geos and all(c in SO_ABROAD for c in geos):
            continue
        areas = list(dict.fromkeys(SO_GEO[c] for c in geos if c in SO_GEO))
        region = "remote" if any(c in SO_REMOTE for c in cats) else ("dk" if len(areas) >= 3 else (areas[0] if areas else None))
        fams = list(dict.fromkeys(SO_WORK[c] for c in cats if c in SO_WORK))
        study = [SO_STUDY[c] for c in cats if c in SO_STUDY]
        text = html_to_text(h.get("Content"))
        company = (h.get("CompanyName") or "").strip()
        title = (h.get("Title") or "").strip()
        jobs.append({
            "title": title,
            "company": company,
            "location": _so_location(text),
            "description": text,
            "url": h.get("Url") or h.get("Link") or tmpl.format(id=h.get("Id"), company=_slug(company), title=_slug(title)),
            "posted_at": _parse_any_date(h.get("PublishDate") or h.get("Published")),
            "deadline_at": _parse_any_date(h.get("ApplicationDate")),
            "source": "StuderendeOnline.dk",
            "commitment": " ".join(types),
            "categories": cats,
            # arbejdsgiverens egne kategorier vægter over vores gæt
            "region_hint": region,
            "fam_hint": fams,
            # krydser arbejdsgiveren 5 eller flere uddannelsesområder af, er jobbet reelt åbent for alle
            "studies": list(dict.fromkeys(w for _, ws in study for w in ws)) if 0 < len(study) < 5 else None,
            "why": f"Arbejdsgiveren søger studerende inden for {', '.join(n for n, _ in study[:3])}." if 0 < len(study) < 5 else None,
            "openToAll": len(study) >= 5,
        })
    return [j for j in jobs if j["title"]]


def fetch_studerendeonline(ref: str, company: str) -> list[dict]:
    key = os.environ.get("STUDERENDEONLINE_API_KEY", "").strip()
    if not key:
        LAST_NOTE[ref] = "mangler STUDERENDEONLINE_API_KEY i GitHub"
        return []
    api = os.environ.get("STUDERENDEONLINE_API_URL", "").strip() or SO_API_URL
    data = _get(api, headers={"x-api-key": key, "Accept": "application/json"}).json()
    jobs = parse_studerendeonline_json(data, os.environ.get("STUDERENDEONLINE_JOB_URL", "").strip() or None)
    total = data.get("total")
    LAST_NOTE[ref] = f"{len(data.get('hits', []))} af {total} opslag hentet, {len(jobs)} er studiejob eller praktik i Danmark" if total is not None else ""
    return jobs
