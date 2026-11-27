"""
app/modules/countries/reader.py
===============================
The reading engine (v3.1).

For each programme's apply/portal link the reader:
  1. checks the link works (and writes "link stopped working" / "works again"
     into the history),
  2. extracts the admission CRITERIA from the page (AI when a key is configured,
     regex otherwise) — status, opening date, deadline, fee, CGPA, English,
  3. SAVES what changed (or, when automatic saving is switched off, leaves it for
     approval). Every change is kept in the history (LinkChange): what it was,
     what it became, the page it was read from — and can be undone,
  4. finds a link by itself for programmes that have none, and a new page when an
     old link is gone — only on the university's own website.

Pages are fetched politely (polite.py) so universities don't block the reader.
Reads run in the background so the HTTP request never blocks on the network.
"""
from __future__ import annotations

import asyncio
import hashlib
import html as _html
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.countries import ai_extract, keystore
from app.modules.countries.polite import PoliteFetcher, root_domain
from app.modules.countries.ai_extract import CRITERIA_KEYS
from app.modules.countries.models import (
    Country, LinkChange, LinkSnapshot, Program, ProgramLink, ReaderRun, University,
)

_logger = logging.getLogger("requirement_reader")

# A realistic browser signature — some university sites reject obvious bots.
_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "en-US,en;q=0.9",
}
_WS_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]{24,}")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_META_DESC_RE = re.compile(
    r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', re.I | re.S)
# anchors that likely lead to admission / entry-requirement / fee pages
_SUBLINK_RE = re.compile(r'<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', re.I | re.S)
_SUB_HINT = re.compile(
    r"admission|entry\s*requirement|requirement|how\s*to\s*apply|apply|tuition|fees?|"
    r"deadline|eligibilit|english", re.I)


def _title_of(body: str) -> str:
    m = _TITLE_RE.search(body)
    if m:
        return _WS_RE.sub(" ", _html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()[:200]
    return ""


def _clean_text(body: str) -> str:
    body = re.sub(r"<script\b[^>]*>.*?</script>", " ", body, flags=re.I | re.S)
    body = re.sub(r"<style\b[^>]*>.*?</style>", " ", body, flags=re.I | re.S)
    body = re.sub(r"<[^>]+>", " ", body)
    body = _html.unescape(body)
    body = _TOKEN_RE.sub(" ", body)
    return _WS_RE.sub(" ", body).strip()


def _excerpt(body_html: str, text: str) -> str:
    """A short human-readable summary of the page (meta description, else first text)."""
    m = _META_DESC_RE.search(body_html)
    if m:
        desc = _WS_RE.sub(" ", _html.unescape(m.group(1))).strip()
        if desc:
            return desc[:300]
    return text[:300]


def _same_host(a: str, b: str) -> bool:
    try:
        return urlsplit(a).netloc.split(":")[0].lstrip("www.") == \
               urlsplit(b).netloc.split(":")[0].lstrip("www.")
    except Exception:
        return False


def _candidate_sublinks(body_html: str, base_url: str, limit: int = 4) -> list[str]:
    """Find a few on-site links that look like admission/requirement/fee pages."""
    seen, out = set(), []
    for href, label in _SUBLINK_RE.findall(body_html):
        anchor = _html.unescape(re.sub(r"<[^>]+>", " ", label))
        if not (_SUB_HINT.search(href) or _SUB_HINT.search(anchor)):
            continue
        full = urljoin(base_url, _html.unescape(href.strip()))
        if not full.lower().startswith("http") or not _same_host(full, base_url):
            continue
        if full.rstrip("/") == base_url.rstrip("/") or full in seen:
            continue
        seen.add(full)
        out.append(full)
        if len(out) >= limit:
            break
    return out


async def _fetch(fetcher: PoliteFetcher, url: str, referer: str | None = None):
    """Return (http_status, is_alive, content_hash, content_length, text, title, raw_html, result)."""
    r = await fetcher.get(url, referer=referer)
    if not r.alive:
        return r.status, False, None, None, "", "", "", r
    text = _clean_text(r.html)
    chash = hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest() if text else None
    return r.status, True, chash, len(text), text, _title_of(r.html), r.html, r


def _has_any_criteria(crit: dict | None) -> bool:
    if not crit:
        return False
    return any(v and str(v).strip() and not (k == "status" and str(v).upper() == "UNKNOWN")
               for k, v in crit.items() if not k.startswith("_"))


async def _read_page(fetcher: PoliteFetcher, cfg, url: str,
                     program_name: str = "", university: str = "", deep: bool = True):
    """Fetch a URL, extract criteria, and (when `deep`) follow admissions / fees sub-pages
    of the same site if the landing page yielded nothing. Returns (fetch_tuple, criteria)."""
    status, ok, chash, clen, text, title, raw, res = await _fetch(fetcher, url)
    criteria = None
    if ok and text:
        criteria = (await ai_extract.extract_criteria_ai(fetcher.client, cfg, text, program_name, university)
                    if cfg else None)
        if criteria is None:
            criteria = ai_extract.extract_criteria_regex(text)
        else:
            criteria["_ai"] = True
        criteria["_page_title"] = title
        criteria["_excerpt"] = _excerpt(raw, text)
        criteria["_source"] = res.url or url
        if deep and not _has_any_criteria(criteria):
            for sub in _candidate_sublinks(raw, res.url or url):
                s2, ok2, _h2, _l2, text2, _t2, _r2, _res2 = await _fetch(fetcher, sub, referer=res.url or url)
                if not (ok2 and text2):
                    continue
                more = (await ai_extract.extract_criteria_ai(fetcher.client, cfg, text2, program_name, university)
                        if cfg else None) or ai_extract.extract_criteria_regex(text2)
                for k in ai_extract.CRITERIA_KEYS:
                    if more.get(k) and not criteria.get(k):
                        criteria[k] = more[k]
                criteria["_followed"] = sub
                if _has_any_criteria(criteria):
                    criteria["_source"] = sub
                    break
    return (status, ok, chash, clen, text, title, raw, res), criteria


def _norm(v) -> str:
    return _WS_RE.sub(" ", str(v or "").strip()).lower()


def _criteria_changes(stored: Program, read: dict):
    """Yield (field, old, new) for every criterion the reader read that differs."""
    for field in CRITERIA_KEYS:
        new = read.get(field)
        if new is None or not str(new).strip():
            continue
        if field == "status" and str(new).upper() == "UNKNOWN":
            continue
        old = getattr(stored, field, None)
        if _norm(old).rstrip(" .;,") == _norm(new).rstrip(" .;,"):
            continue
        yield field, (old or ""), str(new).strip().rstrip(" .;,")


def _set_field(program: Program, field: str, value) -> None:
    setattr(program, field, value)
    if field == "apply_fee":
        from app.modules.countries.excel_import import _parse_fee
        program.fee_amount, program.fee_currency = _parse_fee(value or "")
    if field == "status" and value:
        program.status = str(value).upper()


# ── finding links by itself ──────────────────────────────────────────
from urllib.parse import parse_qs, unquote, urlparse  # noqa: E402

_DDG_ENDPOINTS = ("https://html.duckduckgo.com/html/", "https://lite.duckduckgo.com/lite/")
_AGGREGATORS = re.compile(
    r"mastersportal|bachelorsportal|studyportals|findamasters|topuniversities|timeshighereducation|"
    r"wikipedia|linkedin|facebook|instagram|youtube|twitter|x\.com|reddit|quora|shiksha|leverage|"
    r"yocket|universityliving|educations\.com|studyin", re.I)


async def _web_search(fetcher: PoliteFetcher, query: str, limit: int = 8) -> list[str]:
    """Keyless web search (DuckDuckGo), politely. Returns result URLs."""
    out: list[str] = []
    for base in _DDG_ENDPOINTS:
        r = await fetcher.get(base, data={"q": query}, max_wait=30)
        if not r.alive:
            continue
        for h in re.findall(r'href="([^"]+)"', r.html):
            u = _html.unescape(h)
            if "uddg=" in u:
                full = ("https:" + u) if u.startswith("//") else \
                       ("https://duckduckgo.com" + u) if u.startswith("/") else u
                qs = parse_qs(urlparse(full).query)
                u = unquote(qs["uddg"][0]) if "uddg" in qs else ""
            if u.startswith("http") and not any(x in u for x in ("duckduckgo", "google.", "bing.", "w3.org")) \
                    and u not in out:
                out.append(u)
                if len(out) >= limit:
                    return out
        if out:
            break
    return out


def _uni_domain(uni: University | None, known_urls: list[str]) -> str:
    """The university's own domain: its website, else the most common domain of its links."""
    if uni is not None and uni.website and urlsplit(uni.website.strip()).hostname:
        return root_domain(urlsplit(uni.website.strip()).hostname)
    counts: dict[str, int] = {}
    for u in known_urls:
        h = urlsplit(u).hostname
        if h:
            d = root_domain(h)
            counts[d] = counts.get(d, 0) + 1
    return max(counts, key=counts.get) if counts else ""


async def _discover_link(fetcher: PoliteFetcher, cfg, program: str, university: str, country: str,
                         degree: str = "", domain: str = "", avoid: str = "") -> str | None:
    """Find the official admissions / apply page of a programme: AI first (when a key is set),
    then a web search limited to the university's own website. Ranking / agency sites are
    skipped and only a page on the university's domain that really opens is accepted."""
    candidates: list[str] = []
    if cfg:
        u = await ai_extract.discover_url_ai(fetcher.client, cfg, program, university, country)
        if u:
            candidates.append(u)
    level = "Bachelor" if (degree or "").upper() == "BACHELOR" else "Master"
    q = " ".join(x for x in (university, program, level, "admission requirements apply") if x)
    q += f" site:{domain}" if domain else f" {country}"
    candidates += await _web_search(fetcher, q)
    seen = set()
    for c in candidates:
        c = c.strip().rstrip(".,);]")
        if c in seen or not c.lower().startswith("http") or _AGGREGATORS.search(c):
            continue
        seen.add(c)
        if avoid and c.rstrip("/") == avoid.rstrip("/"):
            continue
        if domain and root_domain(urlsplit(c).hostname or "") != domain:
            continue
        r = await fetcher.get(c, max_wait=60)
        if r.alive:
            return r.url or c
        if len(seen) >= 6:
            break
    return None


# ── one history entry ────────────────────────────────────────────────
def _history(db, run_id, program: Program | None, uni_id, change_type: str, field: str,
             old, new, status: str, link_id=None, source=None, note=None, read=None, by=None):
    ch = LinkChange(run_id=run_id, link_id=link_id, university_id=uni_id,
                    program_id=program.id if program is not None else None,
                    country_id=program.country_id if program is not None else None,
                    change_type=change_type, field=field,
                    old_value=None if old is None else str(old), new_value=None if new is None else str(new),
                    read_value=read if read is not None else (None if new is None else str(new)),
                    source_url=source, note=note, status=status, changed_by=by)
    if status in ("AUTO_APPLIED", "NOTED"):
        ch.reviewed_at = datetime.now(timezone.utc)
    db.add(ch)
    return ch


async def run_reader(db: AsyncSession, countries: list[str] | None = None,
                     concurrency: int = 6, timeout: float = 25.0,
                     run_id: str | None = None, use_ai: bool | None = None,
                     max_pages: int | None = None, discover: bool | None = None,
                     university_ids: list[str] | None = None, deep: bool = True,
                     auto_apply: bool | None = None) -> dict:
    """Read the links, keep the details up to date and write the history.

    * every programme's link is checked (works / not working); going down or coming back
      is written to the history
    * the criteria on the page are read; what differs is SAVED (auto_apply, default) or
      left for approval — either way the history keeps before → after and the source page
    * programmes with no link, or whose link is gone (404/410 or failed twice), get their
      page found automatically on the university's own website (discover, default on)
    * sites are read politely (see polite.py); a page whose site asked us to slow down is
      skipped this run, not marked broken
    """
    from app.modules.countries.models import ReaderSchedule
    codes = [c.strip().upper() for c in (countries or []) if c.strip()]
    label = ",".join(codes) if codes else "ALL"

    if run_id:
        run = (await db.execute(select(ReaderRun).where(ReaderRun.id == run_id))).scalar_one()
    else:
        run = ReaderRun(countries=label, status="RUNNING")
        db.add(run)
        await db.flush()

    sched = (await db.execute(select(ReaderSchedule).limit(1))).scalar_one_or_none()
    if auto_apply is None:
        auto_apply = sched is None or sched.auto_apply is not False
    if discover is None:
        discover = sched is None or sched.discover is not False

    cfg = await keystore.get_active_config(db)
    if use_ai is False:
        cfg = None
    run.used_ai = bool(cfg)
    now = datetime.now(timezone.utc)
    counters = {"alive": 0, "broken": 0, "read": 0, "changes": 0, "pages": 0, "found": 0,
                "blocked": 0, "needed": 0}

    def _scoped(stmt, uni_col, country_join=True):
        if codes and country_join:
            stmt = stmt.join(Country, Country.id == University.country_id).where(Country.code.in_(codes))
        if university_ids:
            stmt = stmt.where(uni_col.in_(university_ids))
        return stmt

    # what the history already knows: (programme, field, page text) — a value is only
    # changed again when the page says something NEW (so undone / corrected values stay)
    known: set[tuple[str, str, str]] = set()
    for pid, fld, rv, nv, ov, ctype in (await db.execute(
            select(LinkChange.program_id, LinkChange.field, LinkChange.read_value, LinkChange.new_value,
                   LinkChange.old_value, LinkChange.change_type)
            .where(LinkChange.change_type.in_(("CRITERIA_CHANGED", "MANUAL"))))).all():
        if pid and fld:
            known.add((pid, fld, _norm(rv if rv is not None else nv).rstrip(" .;,")))
            if ctype == "MANUAL":
                # a person replaced this value by hand: the page text it replaced is "handled",
                # so the hand edit stays until the university's page says something new
                known.add((pid, fld, _norm(ov).rstrip(" .;,")))

    async with PoliteFetcher(timeout=timeout, concurrency=concurrency) as fetcher:
        # ── 1. programmes without any link: find one ─────────────────
        if discover:
            nlstmt = (select(Program, University, Country)
                      .join(University, University.id == Program.university_id)
                      .join(Country, Country.id == Program.country_id)
                      .outerjoin(ProgramLink, ProgramLink.program_id == Program.id)
                      .where(ProgramLink.id.is_(None)))
            if codes:
                nlstmt = nlstmt.where(Country.code.in_(codes))
            if university_ids:
                nlstmt = nlstmt.where(Program.university_id.in_(university_ids))
            nolink = (await db.execute(nlstmt)).all()
            if max_pages:
                nolink = nolink[:max_pages]
            asked_recently = {pid for (pid,) in (await db.execute(
                select(LinkChange.program_id).where(
                    LinkChange.change_type == "LINK_NEEDED",
                    LinkChange.detected_at > now - timedelta(days=30)))).all()}
            uni_links: dict[str, list[str]] = {}
            for uid, url in (await db.execute(select(ProgramLink.university_id, ProgramLink.url))).all():
                uni_links.setdefault(uid, []).append(url)

            async def find_for(prog, uni, ctry):
                existing = (prog.apply_link or "").strip()
                if existing.lower().startswith("http"):
                    return prog, uni, existing, False          # it has an apply link, just no link row
                dom = _uni_domain(uni, uni_links.get(uni.id, []))
                return prog, uni, await _discover_link(fetcher, cfg, prog.name, uni.name, ctry.name,
                                                       prog.degree_level, dom), True

            for prog, uni, url, was_found in await asyncio.gather(*(find_for(p, u, c) for p, u, c in nolink)):
                if url:
                    lk = ProgramLink(program_id=prog.id, university_id=uni.id, url=url, link_type="APPLY",
                                     label="Found automatically" if was_found else "Apply link",
                                     is_auto_discovered=was_found)
                    db.add(lk)
                    await db.flush()
                    if was_found:
                        old = prog.apply_link or ""
                        if auto_apply:
                            prog.apply_link = url
                        _history(db, run.id, prog, uni.id, "LINK_FOUND", "apply_link", old, url,
                                 "AUTO_APPLIED" if auto_apply else "PENDING", link_id=lk.id, source=url,
                                 note="Found automatically")
                        counters["found"] += 1
                        counters["changes"] += 1
                elif prog.id not in asked_recently:
                    _history(db, run.id, prog, uni.id, "LINK_NEEDED", "apply_link", prog.apply_link or "",
                             None, "NOTED", note="No link saved and none could be found automatically — please add one.")
                    counters["needed"] += 1
            await db.flush()

        # ── 2. read every link ───────────────────────────────────────
        stmt = (select(ProgramLink, Program, University)
                .join(University, University.id == ProgramLink.university_id)
                .outerjoin(Program, Program.id == ProgramLink.program_id))
        rows = (await db.execute(_scoped(stmt, ProgramLink.university_id))).all()
        if max_pages:
            rows = rows[:max_pages]
        run.links_checked = len(rows)
        await db.flush()

        # one fetch per distinct URL (many programmes share a page); different
        # universities are read in parallel, one page at a time per site
        unique: dict[str, tuple] = {}
        for lk, p, u in rows:
            unique.setdefault(lk.url, (p, u))
        cache: dict[str, tuple] = {}

        async def fetch_one(url, program, uni):
            cache[url] = await _read_page(fetcher, cfg, url, program_name=program.name if program else "",
                                          university=uni.name, deep=deep)
        await asyncio.gather(*(fetch_one(url, p, u) for url, (p, u) in unique.items()))
        counters["pages"] = sum(1 for v in cache.values() if v[0][1] and v[0][4])

        replace: list[tuple] = []                # (link, program, uni) whose page is gone for good
        for link, program, uni in rows:
            (status, ok, chash, clen, text, _title, _raw, res), criteria = cache[link.url]
            if res.blocked:
                link.last_error = res.error
                counters["blocked"] += 1
                continue                          # not broken — the site only asked us to wait
            was = link.is_alive
            link.http_status = status
            link.is_alive = ok
            link.last_checked_at = now
            link.fail_count = 0 if ok else (link.fail_count or 0) + 1
            link.last_error = None if ok else (res.error or "no answer")
            if ok:
                link.broken_since = None
                counters["alive"] += 1
            else:
                if link.broken_since is None:
                    link.broken_since = now
                counters["broken"] += 1
            if ok and text:
                counters["read"] += 1
            db.add(LinkSnapshot(link_id=link.id, run_id=run.id, program_id=program.id if program else None,
                                http_status=status, is_alive=ok, content_hash=chash, content_length=clen,
                                criteria_found={k: v for k, v in (criteria or {}).items()} or None))
            if was is True and not ok:
                _history(db, run.id, program, uni.id, "LINK_DOWN", "reachable", "Working",
                         f"Not opening ({res.error or 'no answer'})", "NOTED", link_id=link.id, source=link.url)
            elif was is False and ok:
                _history(db, run.id, program, uni.id, "LINK_RESTORED", "reachable", "Not opening",
                         "Working again", "NOTED", link_id=link.id, source=link.url)
            if not ok and discover and program is not None and (status in (404, 410) or link.fail_count >= 2):
                replace.append((link, program, uni))
            if ok and program is not None and criteria:
                counters["changes"] += _apply_criteria(db, run.id, link, program, uni, criteria, known, auto_apply)

        # ── 3. links that are gone for good: find the programme's new page ──
        if replace:
            uni_links2: dict[str, list[str]] = {}
            for uid, url, alive in (await db.execute(
                    select(ProgramLink.university_id, ProgramLink.url, ProgramLink.is_alive))).all():
                if alive is not False:
                    uni_links2.setdefault(uid, []).append(url)
            ctry_names = dict((await db.execute(select(Country.id, Country.name))).all())

            async def renew(link, program, uni):
                dom = _uni_domain(uni, uni_links2.get(uni.id, []) or [link.url])
                url = await _discover_link(fetcher, cfg, program.name, uni.name, ctry_names.get(uni.country_id, ""),
                                           program.degree_level, dom, avoid=link.url)
                if not url:
                    return link, program, uni, None, None
                return link, program, uni, url, await _read_page(fetcher, cfg, url, program.name, uni.name, deep)

            for link, program, uni, url, page in await asyncio.gather(*(renew(*x) for x in replace)):
                if not url:
                    continue
                old = link.url
                link.url, link.is_auto_discovered, link.label = url, True, "Found automatically"
                link.is_alive, link.fail_count, link.broken_since, link.last_error = True, 0, None, None
                link.last_checked_at = now
                if auto_apply and (not program.apply_link or _norm(program.apply_link) == _norm(old)):
                    program.apply_link = url
                _history(db, run.id, program, uni.id, "LINK_FOUND", "apply_link", old, url,
                         "AUTO_APPLIED" if auto_apply else "PENDING", link_id=link.id, source=url,
                         note="Old link stopped working; new page found automatically")
                counters["found"] += 1
                counters["changes"] += 1
                (_s, ok2, *_rest), crit2 = page
                if ok2 and crit2:
                    counters["changes"] += _apply_criteria(db, run.id, link, program, uni, crit2, known, auto_apply)

    run.links_alive = counters["alive"]
    run.links_broken = counters["broken"]
    run.programs_read = counters["read"]
    run.changes_found = counters["changes"]
    run.links_found = counters["found"]
    run.links_blocked = counters["blocked"]
    run.status = "DONE"
    run.finished_at = datetime.now(timezone.utc)
    engine = "AI" if cfg else "regex"
    run.message = (
        f"Read {len(rows)} link(s) for {label} from {len(unique)} page(s): "
        f"{counters['alive']} working, {counters['broken']} not opening, "
        f"{counters['pages']} page(s) read ({engine}); "
        + (f"{counters['found']} link(s) found automatically; " if counters["found"] else "")
        + (f"{counters['needed']} programme(s) still need a link; " if counters["needed"] else "")
        + (f"{counters['blocked']} skipped because the site asked us to slow down (read next time); "
           if counters["blocked"] else "")
        + f"{counters['changes']} change(s) " + ("saved — see History." if auto_apply else "waiting for approval."))
    await db.commit()
    return {"run_id": run.id, "countries": label, "checked": len(rows),
            "alive": counters["alive"], "broken": counters["broken"],
            "programs_read": counters["read"], "changes": counters["changes"],
            "used_ai": bool(cfg), "discovered": counters["found"], "message": run.message}


def _apply_criteria(db, run_id, link, program: Program, uni: University, criteria: dict,
                    known: set, auto_apply: bool) -> int:
    """Save (or queue) what differs; every change goes into the history. Returns the count."""
    n = 0
    source = criteria.get("_source") or link.url
    engine_note = "Read with AI" if criteria.get("_ai") else None
    for field, old, new in _criteria_changes(program, criteria):
        key = (program.id, field, _norm(new).rstrip(" .;,"))
        if key in known:
            continue                      # the page still says what we already handled
        known.add(key)
        if auto_apply:
            _set_field(program, field, new)
        _history(db, run_id, program, uni.id, "CRITERIA_CHANGED", field, old, new,
                 "AUTO_APPLIED" if auto_apply else "PENDING", link_id=link.id, source=source, note=engine_note)
        n += 1
    return n


async def discover_and_read(db: AsyncSession, university: str, program: str = "",
                            country: str = "", url: str | None = None,
                            timeout: float = 30.0) -> dict:
    """Read a university/programme that may not be in the database yet.

    When no URL is given, the official page is located from the university name
    (AI first, then a web search), then its admission criteria are read.
    """
    cfg = await keystore.get_active_config(db)
    async with PoliteFetcher(timeout=timeout) as fetcher:
        used = (url or "").strip()
        discovered = False
        if not used:
            used = await _discover_link(fetcher, cfg, program, university, country) or ""
            discovered = bool(used)
        if not used:
            return {"ok": False, "url": "", "discovered": False, "criteria": {},
                    "page_title": "", "used_ai": bool(cfg), "http_status": None,
                    "text_chars": 0, "followed_url": None,
                    "message": "Could not find a web page for that university. "
                               "Please paste the university/programme link and try again."}
        (status, ok, _ch, clen, text, title, _raw, res), criteria = await _read_page(
            fetcher, cfg, used, program_name=program, university=university, deep=True)

    if not ok:
        why = res.error or f"status {status or 'unreachable'}"
        return {"ok": False, "url": used, "discovered": discovered, "criteria": {},
                "page_title": "", "used_ai": bool(cfg), "http_status": status,
                "text_chars": 0, "followed_url": None,
                "message": f"Could not open {used} ({why})."}
    criteria = {k: v for k, v in (criteria or {}).items() if not k.startswith("_") or k in ("_followed", "_page_title")}
    followed = criteria.pop("_followed", None)
    page_title = criteria.pop("_page_title", title)
    found = sum(1 for k in ai_extract.CRITERIA_KEYS if criteria.get(k))
    engine = "AI" if cfg else "regex"
    return {"ok": True, "url": used, "discovered": discovered, "criteria": criteria,
            "page_title": page_title, "used_ai": bool(cfg), "http_status": status,
            "text_chars": clen or len(text), "followed_url": followed,
            "message": (f"Read '{page_title or used}' ({engine})"
                        + (" — link found automatically" if discovered else "")
                        + f"; {found} criterion/criteria found.")}


async def read_criteria_from_url(db: AsyncSession, url: str, program_name: str = "",
                                 university: str = "", timeout: float = 25.0) -> dict:
    """Read one URL now and return the criteria found (used by manual verify)."""
    cfg = await keystore.get_active_config(db)
    async with PoliteFetcher(timeout=timeout) as fetcher:
        (status, ok, _chash, clen, text, title, _raw, res), criteria = await _read_page(
            fetcher, cfg, url, program_name, university, deep=True)
    if not ok:
        why = res.error or f"status {status or 'unreachable'}"
        return {"ok": False, "http_status": status, "criteria": {}, "used_ai": False,
                "text_chars": 0, "page_title": "", "followed_url": None,
                "message": f"Could not read {url} ({why})."}
    criteria = {k: v for k, v in (criteria or {}).items() if not k.startswith("_") or k in ("_followed", "_page_title")}
    followed = criteria.pop("_followed", None)
    page_title = criteria.pop("_page_title", title)
    engine = "AI" if cfg else "regex"
    note = f" (followed {followed})" if followed else ""
    return {"ok": True, "http_status": status, "criteria": criteria, "used_ai": bool(cfg),
            "text_chars": clen or len(text), "page_title": page_title, "followed_url": followed,
            "message": f"Read '{page_title or url}' ({engine}){note}; "
                       f"{sum(1 for k in ai_extract.CRITERIA_KEYS if criteria.get(k))} criterion/criteria found."}


# =====================================================================
#  BACKGROUND READING
# =====================================================================
_run_active = False


async def _execute_run(run_id: str, countries: list[str] | None, use_ai: bool | None,
                       max_pages: int | None, discover: bool | None = None) -> None:
    global _run_active
    from app.core.database import AsyncSessionLocal
    try:
        async with AsyncSessionLocal() as db:
            await run_reader(db, countries=countries, run_id=run_id,
                             use_ai=use_ai, max_pages=max_pages, discover=discover)
    except Exception as exc:
        _logger.error("Background read failed: %s", exc, exc_info=True)
        try:
            async with AsyncSessionLocal() as db2:
                run = (await db2.execute(
                    select(ReaderRun).where(ReaderRun.id == run_id))).scalar_one_or_none()
                if run is not None:
                    run.status = "FAILED"
                    run.message = f"Read failed: {exc}"
                    run.finished_at = datetime.now(timezone.utc)
                    await db2.commit()
        except Exception:
            pass
    finally:
        _run_active = False


async def fail_stale_runs(db: AsyncSession, older_than_minutes: int = 15) -> int:
    """Mark RUNNING runs that never finished (e.g. the server restarted mid-read)
    as FAILED, so they stop showing 'running' forever and stop blocking new reads."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)
    stale = (await db.execute(select(ReaderRun).where(
        ReaderRun.status == "RUNNING", ReaderRun.started_at < cutoff))).scalars().all()
    for r in stale:
        r.status = "FAILED"
        r.finished_at = datetime.now(timezone.utc)
        r.message = (r.message or "") + " (stopped: interrupted or timed out)"
    if stale:
        await db.commit()
    return len(stale)


async def start_background_read(db: AsyncSession, countries: list[str] | None = None,
                                use_ai: bool | None = None, max_pages: int | None = None,
                                discover: bool | None = None) -> dict:
    """Create the run row, launch the read in the background, and return at once."""
    global _run_active
    label = ",".join(c.strip().upper() for c in countries if c.strip()) if countries else "ALL"
    # clear out orphaned runs from earlier crashes/restarts first
    await fail_stale_runs(db)
    # a genuinely-active run started recently still blocks a second one
    recent = (await db.execute(select(func.count(ReaderRun.id)).where(
        ReaderRun.status == "RUNNING"))).scalar()
    if _run_active and recent:
        return {"run_id": "", "countries": label, "checked": 0, "alive": 0, "broken": 0,
                "programs_read": 0, "changes": 0, "used_ai": False,
                "message": "A read is already running — please wait for it to finish."}
    # guard stuck on but nothing actually running (e.g. after a restart) -> clear it
    if _run_active and not recent:
        _run_active = False
    run = ReaderRun(countries=label, status="RUNNING")
    db.add(run)
    await db.commit()
    run_id = run.id
    _run_active = True
    asyncio.create_task(_execute_run(run_id, countries, use_ai, max_pages, discover))
    return {"run_id": run_id, "countries": label, "checked": 0, "alive": 0, "broken": 0,
            "programs_read": 0, "changes": 0, "used_ai": False,
            "message": f"Reading started for {label} in the background. "
                       "The page stays responsive and will update when it finishes."}
