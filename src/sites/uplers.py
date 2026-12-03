"""Uplers (platform.uplers.com) adapter — product-company jobs.

Auth    : Bearer token in localStorage['token'] after you log in on platform.uplers.com.
          Guest tokens are ignored. Sessions are short; re-login is often daily.
Search  : GET /api/talent/hr/opportunities  (the All Jobs feed the SPA itself uses)
          Query string copied from their all-opportunities page: pagination, page, is_count,
          search, experience (range "2,4"), engagements (JSON [{type: Remote|Hybrid|Onsite}]),
          roles/skills/locations (comma-joined master ids), partner_companies=1 always.
Detail  : GET /api/talent/hr/single-hr?hr_number=HR…  (falls back to public /api/single-hr-public)
Apply   : the old one-click POST /api/talent/hr/intrested is DEAD (404 on every HR as of Dec 2026 —
          Uplers moved apply behind an "Apply to <job>" modal that resubmits your talent profile).
          Captured from the real modal (DevTools, clicking APPLY NOW):
            1. POST {API}/new-signup/touchpoint-done-and-associate-in-hr  JSON {"HR_Number": hr}
               — this is the actual "I'm interested" register call.
            2. POST https://lrr-platform.uplers.com/api/new-signup/save-screening-questions
               multipart, no auth headers needed (cross-subdomain, CORS allows it bare):
                 HR_Number, question[4]=years exp, question[6]=expected_ctc (INR, not lacs),
                 question[7]=current_ctc (INR), question[11][i]=preferred city ids,
                 question[21]=notice text, question[51]=current city id,
                 question[52]=resume filename (as stored on Uplers, informational),
                 question[53]=willing to relocate Yes/No, question[57]="0", question[58]=last
                 working day (YYYY-MM-DD), preferred_modes[i]=work-mode ids, linkedin_id,
                 job_function. These are generic *profile* fields reused on every apply, not
                 job-specific screening — same payload every time bar HR_Number.
          Aggregated jobs with an external apply_url are opened on the company site instead.
"""
from __future__ import annotations

import html
import json
import re
from typing import Iterator
from urllib.parse import parse_qs, quote, urlsplit

from playwright.sync_api import Error as PlaywrightError

from src.config import _load_yaml
from src.core.browser import dump_debug
from src.core.models import Job, JobDetail
from src.core.review import console
from src.core.session import ApplySession
from src.sites.base import SiteAdapter
from src.sites.naukri import within_days
from src.sites.randstad import jd_min_years

BASE = "https://platform.uplers.com"
API = f"{BASE}/api"
LRR_API = "https://lrr-platform.uplers.com/api"
BOARD = f"{BASE}/talent/all-opportunities"
LOGIN = f"{BASE}/login"
HR_RE = re.compile(r"(HR\d{12,16})", re.I)
EXP_BANDS = ("0,2", "2,4", "4,6", "6,8", "8,10", "10,12", "12,14")
MODES = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "Onsite", "office": "Onsite"}

# Same headers axios sends from the All Jobs page (Authorization + X-XSRF-TOKEN from the cookie).
API_JS = r"""async ({method, url, form, json}) => {
  const token = localStorage.getItem('token');
  const headers = {Accept: 'application/json, text/plain, */*'};
  if (token) headers.Authorization = 'Bearer ' + token;
  const m = document.cookie.split('; ').find(c => c.startsWith('XSRF-TOKEN='));
  if (m) {
    try { headers['X-XSRF-TOKEN'] = decodeURIComponent(m.slice('XSRF-TOKEN='.length)); }
    catch (e) { headers['X-XSRF-TOKEN'] = m.slice('XSRF-TOKEN='.length); }
  }
  const opts = {method: method || 'GET', headers, credentials: 'include'};
  if (json) {
    headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(json);
  } else if (form) {
    const fd = new FormData();
    for (const [k, v] of Object.entries(form)) fd.append(k, String(v));
    opts.body = fd;
  }
  const res = await fetch(url, opts);
  const text = await res.text();
  let data = null;
  try { data = JSON.parse(text); } catch (e) { data = {raw: text.slice(0, 400)}; }
  return {status: res.status, data};
}"""

# save-screening-questions lives on a different subdomain. The real client sends it with
# no Authorization/XSRF header and no cookies at all (plain cross-site fetch, default
# credentials mode) — replicate that exactly rather than our usual authed request.
SCREENING_JS = r"""async ({url, form}) => {
  const fd = new FormData();
  for (const [k, v] of Object.entries(form)) fd.append(k, String(v));
  const res = await fetch(url, {method: 'POST', body: fd});
  const text = await res.text();
  let data = null;
  try { data = JSON.parse(text); } catch (e) { data = {raw: text.slice(0, 400)}; }
  return {status: res.status, data};
}"""


def html_plain(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def exp_band(years) -> str:
    """Map years of experience onto Uplers' filter bands (2 -> '2,4')."""
    try:
        n = float(years)
    except (TypeError, ValueError):
        return "2,4"
    lo = max(0, int(n) // 2 * 2)
    if lo >= 14:
        return "12,14"
    band = f"{lo},{lo + 2}"
    return band if band in EXP_BANDS else "2,4"


def _num(value) -> float | None:
    if value in (None, "", False):
        return None
    try:
        n = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n


def years_min(record: dict) -> float | None:
    for key in ("YearOfExp", "hr_yoe"):
        n = _num(record.get(key))
        if n is not None:
            return n
    return None


def years_max(record: dict) -> float | None:
    """Uplers writes max_yoe = 0 to mean no upper bound."""
    n = _num(record.get("max_yoe"))
    if n is None or n == 0:
        return None
    return n


def skill_names(record: dict, kind: str | None = None) -> list[str]:
    out = []
    for row in record.get("skills") or []:
        skill = row.get("skill") if isinstance(row, dict) else None
        if not isinstance(skill, dict):
            continue
        if kind and (skill.get("type") or "").lower() != kind:
            continue
        name = (skill.get("name") or "").strip()
        if name and name not in out:
            out.append(name)
    if not out:
        for raw in (record.get("ld_json") or {}).get("skills") or []:
            if isinstance(raw, str):
                out += [s.strip() for s in raw.split(",") if s.strip()]
            elif isinstance(raw, list):
                out += [str(s).strip() for s in raw if str(s).strip()]
    return out


def apply_url_of(record: dict) -> str:
    detail = record.get("detail") if isinstance(record.get("detail"), dict) else {}
    for key in ("apply_url", "aggregator_application_link"):
        url = (detail.get(key) or record.get(key) or "").strip()
        if url.startswith("http") and "platform.uplers.com" not in url:
            return url
    return ""


def feed_rows(payload) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    hrs = payload.get("hrs") or payload.get("data") or payload
    if isinstance(hrs, dict):
        rows = hrs.get("data") or hrs.get("hrs") or []
    else:
        rows = hrs
    return [r for r in rows if isinstance(r, dict)]


def feed_query(page_no: int, filters: dict | None = None, count: bool = False) -> str:
    """Query string the All Jobs page sends to GET /api/talent/hr/opportunities.

    Captured live (Experience 2–4 yrs, no other filters):
      ?pagination=10&page=1&is_count=0&experience=2%2C4&partner_companies=1
    """
    filters = dict(filters or {})
    q = f"?pagination=10&page={int(page_no)}&is_count={1 if count else 0}"
    if filters.get("saved"):
        q += "&is_saved_filter=1"
        if filters.get("search"):
            q += "&search=" + quote(str(filters["search"]), safe="")
        return q + "&partner_companies=1"
    if filters.get("search"):
        q += "&search=" + quote(str(filters["search"]), safe="")
    if filters.get("experience"):
        q += "&experience=" + quote(str(filters["experience"]), safe="")
    modes = [MODES.get(str(m).lower(), str(m)) for m in (filters.get("modes") or []) if m]
    if modes:
        q += "&engagements=" + quote(json.dumps([{"type": m} for m in modes], separators=(",", ":")), safe="")
    for key in ("roles", "skills", "locations"):
        ids = filters.get(key) or []
        if ids:
            q += f"&{key}=" + quote(",".join(str(i) for i in ids), safe="")
    if filters.get("sort_field"):
        q += "&sort_field=" + quote(str(filters["sort_field"]), safe="")
    return q + "&partner_companies=1"


def board_url(filters: dict | None = None) -> str:
    """All Jobs URL the SPA uses as Referer (experience=2%2C4, optional activeJob)."""
    filters = dict(filters or {})
    parts = []
    if filters.get("active_job"):
        parts.append("activeJob=" + quote(str(filters["active_job"]), safe=""))
    if filters.get("experience"):
        parts.append("experience=" + quote(str(filters["experience"]), safe=""))
    if filters.get("search"):
        parts.append("search=" + quote(str(filters["search"]), safe=""))
    if filters.get("saved"):
        parts.append("is_saved_filter=1")
    return BOARD + (("?" + "&".join(parts)) if parts else "")


def job_from_record(record: dict) -> Job | None:
    hr = str(record.get("HR_Number") or "").strip()
    if not hr:
        return None
    title = (record.get("RequestForTalent") or record.get("HR_Role") or "").strip()
    company = (record.get("CompanyName") or (record.get("company") or {}).get("company_name") or "").strip()
    cities = [c.get("city_name") for c in (record.get("job_location") or []) if isinstance(c, dict) and c.get("city_name")]
    loc = record.get("ModeOfWork") or ""
    if cities:
        loc = f"{loc} · {', '.join(cities)}".strip(" ·")
    elif record.get("city"):
        loc = f"{loc} · {record['city']}".strip(" ·")
    ymin, ymax = years_min(record), years_max(record)
    if ymin is not None and ymax is not None:
        exp = f"{ymin:g}–{ymax:g} yrs"
    elif ymin is not None:
        exp = f"{ymin:g}+ yrs"
    else:
        exp = ""
    salary = (record.get("cost_string") or record.get("cost") or "").strip()
    if salary.lower() == "confidential":
        salary = ""
    tags = skill_names(record, "must_have") or skill_names(record)
    snippet = " · ".join(x for x in (
        record.get("joining_period") or record.get("HowSoon") or "",
        record.get("Availability") or "",
        record.get("job_nature") or "",
        ", ".join(tags[:6]),
    ) if x)
    return Job(
        site="uplers", id=hr, url=f"{BOARD}?activeJob={hr}",
        title=title or hr, company=company or "Uplers client",
        location=loc, experience=exp, tags=tags, snippet=snippet, salary=salary,
    )


class UplersAdapter(SiteAdapter):
    name = "uplers"

    def __init__(self, search_cfg: dict, human):
        super().__init__(search_cfg, human)
        self._ids: dict[str, int] = {}
        self._records: dict[str, dict] = {}
        self._external_url = ""

    def ensure_logged_in(self, page):
        page.goto(BOARD, wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        while not self._authed(page):
            console.print("  Log in to Uplers in the browser window (Google / email). Guest tokens do not count.")
            input("  then press Enter here...")
            page.goto(BOARD, wait_until="domcontentloaded")
            page.wait_for_timeout(4000)
        print("Logged in to Uplers.")

    def _authed(self, page) -> bool:
        if any(k in page.url for k in ("/login", "/joinus", "/talent/joinus", "/signup")):
            return False
        try:
            token, guest = page.evaluate(
                "() => [localStorage.getItem('token'), localStorage.getItem('guest_token')]")
        except PlaywrightError:
            return False
        if not token or token == guest:
            return False
        me = self._api(page, "GET", f"{API}/user/me")
        if me.get("status") == 401:
            return False
        data = me.get("data") if isinstance(me.get("data"), dict) else {}
        if data.get("message") == "Unauthenticated.":
            return False
        return me.get("status") == 200

    def _api(self, page, method: str, url: str, form: dict | None = None, json: dict | None = None) -> dict:
        try:
            return page.evaluate(API_JS, {"method": method, "url": url, "form": form, "json": json}) or {}
        except PlaywrightError as e:
            return {"status": 0, "data": {"message": str(e)}}

    def _screening_post(self, page, form: dict) -> dict:
        try:
            return page.evaluate(SCREENING_JS, {"url": f"{LRR_API}/new-signup/save-screening-questions",
                                                 "form": form}) or {}
        except PlaywrightError as e:
            return {"status": 0, "data": {"message": str(e)}}

    def _require_auth(self, page, res: dict, what: str) -> dict | None:
        if res.get("status") == 401:
            console.print(f"  [yellow]Uplers session expired while {what} — run: "
                          "python -m src.main login --site uplers[/]")
            return None
        return res

    # --- search ----------------------------------------------------------------

    def queries(self) -> Iterator[dict]:
        for url in self.cfg.get("search_urls") or []:
            yield {"url": url, "keywords": self._keywords_from_url(url)}
        for q in self.cfg.get("queries") or []:
            yield {"keywords": q.get("keywords") or "", "location": (q.get("locations") or [""])[0],
                   "experience": q.get("experience", self.cfg.get("experience", 2))}
        if not self.cfg.get("search_urls") and not self.cfg.get("queries"):
            yield {"keywords": "", "location": "", "experience": self.cfg.get("experience", 2)}

    @staticmethod
    def _keywords_from_url(url: str) -> str:
        return parse_qs(urlsplit(url).query).get("search", [""])[0]

    def _filters(self, query: dict) -> dict:
        params = parse_qs(urlsplit(query.get("url") or "").query) if query.get("url") else {}
        hr = (params.get("activeJob") or [None])[0]
        if not hr and query.get("url"):
            found = HR_RE.search(query["url"])
            hr = found.group(1) if found else None
        modes = [MODES.get(str(m).lower(), str(m)) for m in (self.cfg.get("work_mode") or []) if m]
        exp = query.get("experience", self.cfg.get("experience", 2))
        return {
            "search": (query.get("keywords") or (params.get("search") or [""])[0] or "").strip(),
            "experience": (params.get("experience") or [exp_band(exp)])[0],
            "modes": modes,
            "active_job": hr,
            "saved": self.cfg.get("saved_only") or (params.get("is_saved_filter") or [""])[0] in ("1", "true"),
        }

    def search(self, page, query: dict) -> Iterator[Job]:
        want = int(query.get("experience") or self.cfg.get("experience") or 2)
        days = self.cfg.get("date_posted_days")
        if days is None:
            days = self.cfg.get("job_age_days") or 0
        native_only = bool(self.cfg.get("native_only", False))
        filters = self._filters(query)
        loc = (query.get("location") or "").strip().lower()
        pages = int(self.cfg.get("pages_per_query", 8))

        # Same Referer the SPA sends: /talent/all-opportunities?experience=2%2C4
        try:
            page.goto(board_url(filters), wait_until="domcontentloaded")
            page.wait_for_timeout(1500)
        except PlaywrightError:
            pass

        for page_no in range(1, pages + 1):
            qs = feed_query(page_no, filters)
            print(f"\nSearching: {API}/talent/hr/opportunities{qs}")
            res = self._require_auth(page, self._api(page, "GET", f"{API}/talent/hr/opportunities{qs}"), "searching")
            if res is None:
                return
            if res.get("status") != 200:
                console.print(f"  [yellow]Uplers feed HTTP {res.get('status')}: "
                              f"{str((res.get('data') or {}).get('message') or '')[:120]}[/]")
                dump_debug(page, "uplers-search")
                return
            rows = feed_rows(res.get("data") or {})
            if not rows:
                print("  no more jobs")
                return
            jobs, skipped = [], {"old": 0, "senior": 0, "applied": 0, "aggregated": 0, "location": 0}
            for rec in rows:
                job = self._keep(rec, want=want, days=days, native_only=native_only, location=loc, skipped=skipped)
                if job:
                    jobs.append(job)
            why = ", ".join(f"{n} {k}" for k, n in skipped.items() if n)
            print(f"  page {page_no}: {len(rows)} jobs" + (f" (skipped {why})" if why else ""))
            yield from jobs
            hrs = (res.get("data") or {}).get("hrs") or {}
            last = hrs.get("last_page") or hrs.get("current_page") or page_no
            if page_no >= int(last or page_no) or len(rows) < 10:
                return
            self.human.pause()

    def _keep(self, rec: dict, want: int, days, native_only: bool, location: str, skipped: dict) -> Job | None:
        job = job_from_record(rec)
        if not job:
            return None
        self._remember(rec)
        if rec.get("is_applied") or rec.get("already_applied"):
            skipped["applied"] += 1
            return None
        if native_only and rec.get("is_aggregator_job"):
            skipped["aggregated"] += 1
            return None
        posted = (rec.get("updated_at") or rec.get("publish_datetime_uplers")
                  or rec.get("publish_datetime_ats") or rec.get("created_at"))
        if not within_days(posted, days):
            skipped["old"] += 1
            return None
        ymin = years_min(rec)
        if ymin is not None and ymin > want + 2:
            skipped["senior"] += 1
            return None
        if location:
            blob = f"{job.location} {job.title} {job.company}".lower()
            if location not in blob:
                skipped["location"] += 1
                return None
        return job

    def _remember(self, rec: dict):
        hr = str(rec.get("HR_Number") or "")
        if not hr:
            return
        self._records[hr] = rec
        nid = rec.get("id")
        if nid not in (None, ""):
            try:
                self._ids[hr] = int(nid)
            except (TypeError, ValueError):
                pass

    # --- job page --------------------------------------------------------------

    def _load(self, page, hr: str, fresh: bool = False) -> dict:
        cached = {} if fresh else (self._records.get(hr) or {})
        if cached.get("JobDescription") or cached.get("ld_json"):
            return cached
        rec = {}
        for url in (f"{API}/talent/hr/single-hr?hr_number={hr}", f"{API}/single-hr-public?hr_number={hr}"):
            res = self._api(page, "GET", url)
            data = res.get("data") if res.get("status") == 200 and isinstance(res.get("data"), dict) else {}
            inner = data.get("data") if isinstance(data.get("data"), dict) else None
            if inner and (inner.get("HR_Number") or inner.get("id")):
                data = inner
            if data.get("HR_Number") or data.get("id"):
                rec = data
                break
        if rec:
            self._remember(rec)
            return rec
        return cached

    def open_job(self, page, job: Job) -> JobDetail:
        rec = self._load(page, job.id)
        if not rec:
            page.goto(job.url, wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
            rec = self._load(page, job.id)
        desc = html_plain(rec.get("JobDescription") or (rec.get("ld_json") or {}).get("description") or "")
        tags = skill_names(rec)
        if tags:
            job.tags = tags
        must = skill_names(rec, "must_have")
        good = skill_names(rec, "good_to_have")
        extra = []
        if must:
            extra.append("Must have: " + ", ".join(must))
        if good:
            extra.append("Good to have: " + ", ".join(good))
        notice = rec.get("joining_period") or rec.get("HowSoon") or ""
        if notice:
            extra.append("Notice they will accept: " + str(notice))
        if extra:
            desc = (desc + "\n" + "\n".join(extra)).strip()
        if not desc:
            desc = job.snippet
        want = int(self.cfg.get("experience", 2))
        ymin = years_min(rec)
        if ymin is None:
            ymin = jd_min_years(desc)
        ext = apply_url_of(rec)
        self._external_url = ext
        company = rec.get("company") if isinstance(rec.get("company"), dict) else {}
        skip = "too_senior" if ymin is not None and ymin > want + 2 else ""
        return JobDetail(
            job=job, description=desc, external=bool(ext),
            already_applied=bool(rec.get("is_applied") or rec.get("already_applied")),
            closed=str(rec.get("HR_Status") or "").lower() in ("closed", "won", "lost", "fulfilled"),
            company_url=(company.get("linkedin_url") or company.get("website_url") or ""),
            skip_reason=skip,
        )

    def open_external(self, page):
        url = self._external_url
        if not url:
            return None
        self.human.pause()
        tab = page.context.new_page()
        tab.goto(url, wait_until="domcontentloaded")
        return tab

    # --- apply -----------------------------------------------------------------

    def _profile_defaults(self) -> dict:
        """Values to resubmit on every apply. CTC/years/notice/linkedin come from
        profile.yaml so they track your real profile; the Uplers master-data ids
        (locations, job function, work modes) and resume label were captured once
        from a live apply and can be overridden under uplers.screening in search.yaml."""
        try:
            profile = _load_yaml("profile.yaml")
        except SystemExit:
            profile = {}
        personal = profile.get("personal") or {}
        exp = profile.get("experience") or {}
        cfg = self.cfg.get("screening") or {}
        return {
            "years_experience": cfg.get("years_experience", exp.get("total_years", 2)),
            "current_ctc": int(cfg.get("current_ctc") or (exp.get("current_ctc_lpa", 9) * 100000)),
            "expected_ctc": int(cfg.get("expected_ctc") or (exp.get("expected_ctc_lpa", 15) * 100000)),
            "preferred_city_ids": cfg.get("preferred_city_ids") or [604, 394, 203, 762, 277],
            "current_location_id": cfg.get("current_location_id", 394),
            "notice": cfg.get("notice", "Immediately"),
            "resume_name": cfg.get("resume_name", "PRATYUSH SARASWAT CV 21482e.pdf"),
            "willing_to_relocate": "Yes" if cfg.get("willing_to_relocate", exp.get("willing_to_relocate", True)) else "No",
            "last_working_day": str(cfg.get("last_working_day") or exp.get("last_working_day") or ""),
            "linkedin": cfg.get("linkedin") or personal.get("linkedin_url", ""),
            "job_function_id": cfg.get("job_function_id", 1),
            "preferred_mode_ids": cfg.get("preferred_mode_ids") or [1, 3],
        }

    def apply(self, page, session: ApplySession) -> str:
        hr = session.detail.job.id
        rec = self._records.get(hr) or self._load(page, hr)
        if rec.get("is_applied") or rec.get("already_applied"):
            return "applied"
        ext = apply_url_of(rec)
        if ext:
            session.detail.external = True
            return "failed"
        self.human.pause()

        res = self._require_auth(
            page, self._api(page, "POST", f"{API}/new-signup/touchpoint-done-and-associate-in-hr",
                             json={"HR_Number": hr}),
            "applying")
        if res is None:
            return "failed"
        status, data = res.get("status"), res.get("data") if isinstance(res.get("data"), dict) else {}
        if status not in (200, 201):
            console.print(f"  [yellow]Uplers touchpoint HTTP {status}: {str(data)[:200]}[/]")
            dump_debug(page, "uplers-touchpoint")
            return "failed"

        d = self._profile_defaults()
        form = {
            "HR_Number": hr,
            "question[4]": d["years_experience"],
            "question[6]": d["expected_ctc"],
            "question[7]": d["current_ctc"],
            "question[21]": d["notice"],
            "question[51]": d["current_location_id"],
            "question[52]": d["resume_name"],
            "question[53]": d["willing_to_relocate"],
            "question[54]": "",
            "question[57]": "0",
            "question[58]": d["last_working_day"],
            "linkedin_id": d["linkedin"],
            "job_function": d["job_function_id"],
        }
        for i, city_id in enumerate(d["preferred_city_ids"]):
            form[f"question[11][{i}]"] = city_id
        for i, mode_id in enumerate(d["preferred_mode_ids"]):
            form[f"preferred_modes[{i}]"] = mode_id

        sres = self._screening_post(page, form)
        status, data = sres.get("status"), sres.get("data") if isinstance(sres.get("data"), dict) else {}
        if status not in (200, 201):
            console.print(f"  [yellow]Uplers screening-answers HTTP {status}: {str(data)[:200]}[/]")
            dump_debug(page, "uplers-screening")
            return "failed"

        check = self._load(page, hr, fresh=True)
        if bool(check.get("is_applied")):
            rec["is_applied"] = True
            if rec.get("ai_mandatory") in (1, 2) or rec.get("is_custome_screening"):
                console.print("  [dim]applied — Uplers may still want a screening / AI interview on the portal[/]")
            return "applied"
        console.print("  [yellow]Uplers: touchpoint + screening answers posted but is_applied still false"
                       " — check the portal[/]")
        dump_debug(page, "uplers-apply-unconfirmed")
        return "failed"
