"""
app/modules/countries/backup.py
===============================
Monthly backup of the whole catalogue.

Once a month (and whenever a super-admin presses "Make a backup now") an Excel
workbook is built with:
  * Programmes   — every programme with all its criteria and apply link
  * Links        — every link, whether it works, HTTP status, since when it is broken,
                   whether it was found automatically
  * Universities — name, city, type, website, contact
  * Changes      — the history of the last two months (before → after, how, result)

The workbook is stored in the database (table reader_backups), so it survives
redeploys; the last 24 are kept (two years of monthly backups).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from openpyxl import Workbook
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.countries.excel_export import _degree_label, _meta, _save, _stamp, _style_sheet
from app.modules.countries.models import (
    Country, LinkChange, Program, ProgramLink, ReaderBackup, ReaderSchedule, University,
)

logger = logging.getLogger("requirement_reader")
KEEP = 24

_FIELD = {"status": "Status", "application_opening_date": "Application opens", "deadline": "Deadline",
          "apply_fee": "Application fee", "cgpa_required": "CGPA required",
          "english_required": "English required", "apply_link": "Apply link", "reachable": "Link"}
_TYPE = {"CRITERIA_CHANGED": "", "LINK_FOUND": "Link found automatically", "LINK_NEEDED": "Link missing",
         "LINK_DOWN": "Link stopped working", "LINK_RESTORED": "Link works again", "MANUAL": "Edited by hand"}
_STATUS = {"AUTO_APPLIED": "Saved automatically", "PENDING": "Waiting for approval", "APPROVED": "Approved",
           "DECLINED": "Declined", "UNDONE": "Undone", "SUPERSEDED": "Replaced by a newer change",
           "NOTED": "Noted", "MANUAL": "Saved by hand"}


def _sheet(wb, title, heading, headers, rows, first=False):
    ws = wb.active if first else wb.create_sheet(title)
    ws.title = title
    _meta(ws, heading, f"{len(rows)} row(s) · backup made {_stamp()}")
    start = 4
    for r, vals in enumerate(rows, start=start + 1):
        for c, v in enumerate(vals, start=1):
            ws.cell(row=r, column=c, value=v)
    _style_sheet(ws, headers, len(rows), start_row=start)
    return ws


def _dt(v):
    return v.strftime("%Y-%m-%d %H:%M") if isinstance(v, datetime) else v


async def build_workbook(db: AsyncSession) -> tuple[bytes, dict]:
    countries = dict((await db.execute(select(Country.id, Country.name))).all())
    unis = (await db.execute(select(University).order_by(University.name))).scalars().all()
    uni_by = {u.id: u for u in unis}
    progs = (await db.execute(select(Program).order_by(Program.name))).scalars().all()
    prog_by = {p.id: p for p in progs}
    links = (await db.execute(select(ProgramLink))).scalars().all()
    since = datetime.now(timezone.utc) - timedelta(days=62)
    hist = (await db.execute(select(LinkChange).where(LinkChange.detected_at >= since)
                             .order_by(LinkChange.detected_at))).scalars().all()

    def uname(uid):
        u = uni_by.get(uid)
        return u.name if u else ""

    def cname(uid):
        u = uni_by.get(uid)
        return countries.get(u.country_id, "") if u else ""

    wb = Workbook()
    prow = sorted(([countries.get(p.country_id, ""), uname(p.university_id), p.name, _degree_label(p.degree_level),
                    p.field, p.language, p.status or "Not known", p.application_opening_date, p.deadline,
                    p.apply_fee, p.cgpa_required, p.english_required, p.apply_link, p.portal_name,
                    p.requirements_text, p.notes, _dt(p.updated_at)] for p in progs),
                  key=lambda r: (r[0] or "", r[1] or "", r[2] or ""))
    _sheet(wb, "Programmes", "Programmes — admission criteria",
           ["Country", "University", "Programme", "Degree", "Field", "Language", "Status", "Application opens",
            "Deadline", "Application fee", "CGPA required", "English required", "Apply link", "Portal",
            "Requirements", "Notes", "Last updated"], prow, first=True)
    lrow = sorted(([cname(l.university_id), uname(l.university_id),
                    prog_by[l.program_id].name if l.program_id in prog_by else "", l.link_type, l.url,
                    "Not checked yet" if l.is_alive is None else ("Yes" if l.is_alive else "No"),
                    l.http_status, _dt(l.last_checked_at), _dt(l.broken_since),
                    "Yes" if l.is_auto_discovered else "", l.last_error] for l in links),
                  key=lambda r: (r[0] or "", r[1] or "", r[2] or ""))
    _sheet(wb, "Links", "Links — do they work?",
           ["Country", "University", "Programme", "Type", "Link", "Works?", "HTTP", "Last checked",
            "Not working since", "Found automatically", "Last problem"], lrow)
    urow = sorted(([countries.get(u.country_id, ""), u.name, u.city, u.type, u.website, u.contact] for u in unis),
                  key=lambda r: (r[0] or "", r[1] or ""))
    _sheet(wb, "Universities", "Universities", ["Country", "University", "City", "Type", "Website", "Contact"], urow)
    hrow = [[_dt(h.detected_at), cname(h.university_id), uname(h.university_id),
             prog_by[h.program_id].name if h.program_id in prog_by else "",
             _TYPE.get(h.change_type) or _FIELD.get(h.field or "", h.field), h.old_value, h.new_value,
             h.changed_by or ("By hand" if h.change_type == "MANUAL" else "Reader"),
             _STATUS.get(h.status, h.status), h.source_url] for h in hist]
    _sheet(wb, "Changes", "Changes — last two months",
           ["When", "Country", "University", "Programme", "What", "Before", "After", "By", "Result", "Page"], hrow)
    return _save(wb), {"universities": len(unis), "programs": len(progs), "links": len(links)}


async def make_backup(db: AsyncSession, created_by: str | None = None) -> ReaderBackup:
    data, counts = await build_workbook(db)
    now = datetime.now(timezone.utc)
    b = ReaderBackup(file_name=f"reader-backup-{now:%Y-%m-%d-%H%M}.xlsx", month=f"{now:%Y-%m}",
                     size_bytes=len(data), data=data, created_by=created_by, **counts)
    db.add(b)
    sched = (await db.execute(select(ReaderSchedule).limit(1))).scalar_one_or_none()
    if sched is not None:
        sched.last_backup_at = now
    await db.flush()
    old_ids = [i for (i,) in (await db.execute(
        select(ReaderBackup.id).order_by(ReaderBackup.created_at.desc()).offset(KEEP))).all()]
    if old_ids:
        await db.execute(delete(ReaderBackup).where(ReaderBackup.id.in_(old_ids)))
    await db.commit()
    logger.info("Backup made: %s (%s programmes, %s links)", b.file_name, counts["programs"], counts["links"])
    return b


async def backup_due(db: AsyncSession) -> bool:
    """True when backups are on and none was made this month."""
    sched = (await db.execute(select(ReaderSchedule).limit(1))).scalar_one_or_none()
    if sched is not None and sched.backup_enabled is False:
        return False
    month = f"{datetime.now(timezone.utc):%Y-%m}"
    n = (await db.execute(select(func.count(ReaderBackup.id)).where(ReaderBackup.month == month))).scalar()
    return not n


async def list_backups(db: AsyncSession) -> list[dict]:
    rows = (await db.execute(select(
        ReaderBackup.id, ReaderBackup.file_name, ReaderBackup.month, ReaderBackup.universities,
        ReaderBackup.programs, ReaderBackup.links, ReaderBackup.size_bytes, ReaderBackup.created_by,
        ReaderBackup.created_at).order_by(ReaderBackup.created_at.desc()))).all()
    return [dict(r._mapping) for r in rows]


async def get_backup(db: AsyncSession, backup_id: str) -> tuple[str, bytes] | None:
    row = (await db.execute(select(ReaderBackup.file_name, ReaderBackup.data)
                            .where(ReaderBackup.id == backup_id))).first()
    return (row[0], row[1]) if row and row[1] else None


async def monthly_backup_job() -> None:
    """Scheduler job: make this month's backup if it isn't there yet."""
    from app.core.database import AsyncSessionLocal
    try:
        async with AsyncSessionLocal() as db:
            if await backup_due(db):
                await make_backup(db)
    except Exception as exc:                 # never crash the scheduler
        logger.error("Monthly backup failed: %s", exc, exc_info=True)
