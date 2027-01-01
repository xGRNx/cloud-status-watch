#!/usr/bin/env python3
"""cloud-status-watch

เฝ้าสถานะ "สาธารณะ" ของ Microsoft 365 / Outlook.com / Azure / AWS / Claude
แล้วแจ้งเตือนเข้า Discord เมื่อมี incident ใหม่ สถานะเปลี่ยน หรือ incident ปิด
พร้อม remark เมื่อแหล่งข้อมูลเองมีปัญหา (โดน block, รูปแบบเปลี่ยน, ข้อมูลไม่ตรงกัน, ข้อมูลค้าง)

ใช้เฉพาะ Python standard library — ไม่ต้องติดตั้ง package เพิ่ม
"""
import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

# ---------------------------------------------------------------- ค่าตั้งต้น
ICT = timezone(timedelta(hours=7))
VERSION = "0.4.1"
UA = f"cloud-status-watch/{VERSION} (personal status monitor)"
TIMEOUT = 25
MAX_BYTES = 3_000_000

SOURCES = {
    "ms_json": ("Microsoft 365 (JSON)", "https://status.cloud.microsoft/api/posts/mac"),
    "ms_rss": ("Microsoft 365 (RSS)", "https://status.cloud.microsoft/api/feed/mac"),
    "ms_consumer": ("Microsoft 365 consumer / Outlook.com", "https://status.cloud.microsoft/api/posts/m365Consumer"),
    "azure": ("Azure Status", "https://rssfeed.azure.status.microsoft/en-us/status/feed/"),
    "aws": ("AWS Health", "https://status.aws.amazon.com/rss/all.rss"),
    "claude": ("Claude Status", "https://status.claude.com/history.rss"),
    # สำเนาประกาศจาก admin center ของ tenant อื่น (บุคคลที่สาม): ใช้เฝ้าเหตุที่ไม่ขึ้นหน้าสาธารณะ
    # เติม incident ID (EX…/MO…) และเติมข้อมูลตอนปิดเหตุ — ดึงทุก UPENN_EVERY_MINUTES นาที
    "upenn": ("Microsoft 365 admin center ผ่าน UPenn", "https://mailservices.isc.upenn.edu/computing/email/penno365/alerts/ms-incidents.html"),
}
PUBLIC_PAGE = {
    "ms365": "https://status.cloud.microsoft/",
    "ms_consumer": "https://status.cloud.microsoft/m365",
    "azure": "https://azure.status.microsoft/en-us/status/",
    "aws": "https://health.aws.amazon.com/health/status",
    "claude": "https://status.claude.com/",
}

OK_STATUSES = {
    "operational", "serviceoperational", "servicerestored", "available", "healthy",
    "normal", "falsepositive", "postincidentreviewpublished", "resolved", "ok", "good",
}
MISMATCH_MINUTES = 90      # JSON กับ RSS ลงเวลา update ต่างกันเกินนี้ = remark
STALE_HOURS = 6            # ยังขึ้นว่ามีเหตุ แต่ไม่มี update เกินนี้ = remark
OVERDUE_MINUTES = 60       # เลยเวลา "Next update by" ที่ต้นทางประกาศไว้เกินนี้ = remark
SUMMARY_LIMIT = 1200       # ความยาวเนื้อความประกาศ Microsoft ใน Discord (ตัดที่จบประโยค)
DISCORD_MAX_CHARS = 5500   # Discord จำกัดตัวอักษรรวมของ embeds ต่อข้อความไว้ที่ 6000
AWS_MAX_AGE_HOURS = 24     # รายการ AWS ที่เก่ากว่านี้ไม่แจ้งเตือน (บันทึก log อย่างเดียว)
AWS_MAX_ALERTS = 10        # กันข้อความท่วมในรอบเดียว
RUN_INTERVAL_MINUTES = 10  # ระยะห่างของรอบรัน (ใช้คำนวณว่ารอบใดถึงคิวดึงหน้า UPenn)
UPENN_EVERY_MINUTES = 30   # ดึงหน้า UPenn ทุกกี่นาที (ต้นทาง refresh ทุก 15 นาที และหน้ามีขนาดใหญ่)
UPENN_MAX_AGE_HOURS = 24   # รายการที่ update ล่าสุดเก่ากว่านี้ไม่แจ้งเตือน (บันทึก log อย่างเดียว)
UPENN_MAX_ALERTS = 10      # กันข้อความท่วมในรอบเดียว
# แจ้งเฉพาะ Classification = incident ของบริการเหล่านี้ (ตัวพิมพ์เล็ก) ที่เหลือบันทึก log อย่างเดียว
UPENN_SERVICES = {"exchange online", "microsoft teams", "sharepoint online", "microsoft onedrive",
                  "microsoft 365 suite"}
UPENN_NOTE = "ที่มา: admin center ของ tenant อื่น ผ่านหน้า UPenn (บุคคลที่สาม) — อาจไม่ตรงกับ tenant ของคุณ"
CLAUDE_MAX_AGE_HOURS = 24  # incident ของ Claude ที่ update ล่าสุดเก่ากว่านี้ไม่แจ้งเตือน (บันทึก log อย่างเดียว)
# ป้ายสถานะที่ถือว่าปิดเหตุ — ยืนยันจากข้อมูลจริงแล้วเฉพาะ Resolved ที่เหลือเป็นค่ามาตรฐานของ Statuspage
CLAUDE_CLOSED = {"resolved", "postmortem", "completed"}
ID_MAX_TRIES = 6           # จำนวนรอบที่ลองค้น incident ID ซ้ำต่อหนึ่งหัวข้อ (นอกเหนือจากตอนมี update)
FAIL_THRESHOLD = 2         # blocked/network/http error ต้องเกิดติดกันกี่รอบจึง remark

# ---- status.json (ข้อมูลสำหรับหน้าเว็บ)
STATUS_SCHEMA = 1          # เพิ่มเลขเมื่อเปลี่ยนรูปแบบจนหน้าเว็บเดิมอ่านไม่ได้ (เพิ่ม field ใหม่ไม่ต้องเปลี่ยน)
STATUS_HISTORY_DAYS = 7    # เก็บเหตุที่ปิดแล้วย้อนหลังกี่วัน
STATUS_HISTORY_MAX = 50    # จำนวนเหตุในประวัติสูงสุด
LONG_RUNNING_DAYS = 7      # เหตุที่ยังเปิดอยู่แต่ไม่มี update เกินกี่วันถือเป็นเหตุต่อเนื่อง
# ผู้ให้บริการแต่ละราย: (id, [(แหล่ง, เกินกี่นาทีไม่ได้อ่านถือว่าข้อมูลเก่า, หน้าทางการหรือหน้าที่มา)])
STATUS_PROVIDERS = [
    ("ms365", [("ms365", 30, PUBLIC_PAGE["ms365"]), ("upenn", 75, SOURCES["upenn"][1])]),
    ("ms_consumer", [("ms_consumer", 30, PUBLIC_PAGE["ms_consumer"])]),
    ("azure", [("azure", 30, PUBLIC_PAGE["azure"])]),
    ("aws", [("aws", 30, PUBLIC_PAGE["aws"])]),
    ("claude", [("claude", 30, PUBLIC_PAGE["claude"])]),
]

COLOR = {"new": 0xE74C3C, "update": 0xE67E22, "resolved": 0x2ECC71,
         "remark": 0x95A5A6, "info": 0x3498DB}

PROBLEM_TEXT = {
    "blocked": "ถูกปฏิเสธการเข้าถึง — อาจโดน block หรือจำกัดอัตราการเรียก",
    "http_error": "เซิร์ฟเวอร์ต้นทางตอบกลับด้วยข้อผิดพลาด",
    "network": "เชื่อมต่อไม่ได้หรือหมดเวลา",
    "parse": "อ่านข้อมูลไม่ได้ — รูปแบบอาจเปลี่ยน",
    "shape": "โครงสร้างข้อมูลไม่เป็นไปตามที่คาด — รูปแบบอาจเปลี่ยน",
    "mismatch_status": "ช่องทาง JSON กับ RSS รายงานสถานะไม่ตรงกัน",
    "mismatch_time": f"ช่องทาง JSON กับ RSS ลงเวลา update ต่างกันเกิน {MISMATCH_MINUTES} นาที",
    "stale": f"ยังแสดงว่ามีเหตุ แต่ไม่มี update เกิน {STALE_HOURS} ชั่วโมง — ข้อมูลอาจค้าง",
    "overdue": f"เลยเวลา update ถัดไปที่ต้นทางประกาศไว้เกิน {OVERDUE_MINUTES} นาที — ข้อมูลอาจค้าง",
    "format_changed": "รูปแบบข้อมูลเปลี่ยนจากที่เคยเห็น — ยังอ่านได้ แต่ควรตรวจสอบว่าเลือกข้อมูลถูกรายการ",
}
IMMEDIATE = {"parse", "shape", "mismatch_status", "mismatch_time", "stale", "overdue",
             "format_changed"}
TH_MONTH = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.",
            "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]


# ---------------------------------------------------------------- เครื่องมือย่อย
class Problem(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def fmt_ict(dt):
    if not dt:
        return "ไม่ระบุ"
    d = dt.astimezone(ICT)
    return f"{d.day} {TH_MONTH[d.month - 1]} {d.year + 543} {d:%H:%M} น. (UTC+7)"


def parse_dt(value):
    if not value:
        return None
    value = value.strip()
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else None


def read_state(path):
    """อ่าน state.json — คืน (state, เหตุผลที่อ่านไม่ได้)
    ไม่มีไฟล์ = ({}, None) / อ่านได้ = (dict, None) / ไฟล์เสีย = ({}, ข้อความอธิบาย)"""
    if not path.exists():
        return {}, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as e:
        return {}, f"{type(e).__name__}: {str(e)[:200]}"
    if not isinstance(data, dict):
        return {}, f"ข้อมูลระดับบนสุดเป็น {type(data).__name__} แทนที่จะเป็น object"
    return data, None


def write_json_atomic(path, data):
    """เขียนลงไฟล์ชั่วคราวในโฟลเดอร์เดียวกันก่อน แล้วค่อยแทนที่ไฟล์จริงในขั้นเดียว
    ถ้ารอบรันถูกตัดกลางคัน ไฟล์จริงจะยังเป็นฉบับเดิมที่สมบูรณ์"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def clean(text, limit=500):
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", html.unescape(text)).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def clip_sentence(text, limit):
    """ตัดข้อความให้ไม่เกิน limit โดยจบที่ท้ายประโยค (ถ้าหาไม่ได้จึงตัดที่ช่องว่าง)"""
    if len(text) <= limit:
        return text
    cut = text[: limit - 2]
    ends = [m.end() for m in re.finditer(r"[.!?][\"')\]]?(?=\s)", cut) if m.end() >= limit // 2]
    if ends:
        return cut[: ends[-1]] + " …"
    return cut.rsplit(" ", 1)[0].rstrip(",;: ") + "…"


LABELS = ["User impact", "More info", "Current status", "Final status", "Next update by",
          "Scope of impact", "Start time", "End time", "Root cause", "Title"]
PARTS = {"impact": "User impact", "current": "Current status", "final": "Final status",
         "next": "Next update by", "start": "Start time", "end": "End time"}


def split_message(raw):
    """แยกประกาศของ Microsoft ตามป้ายกำกับ คืน dict ตาม PARTS (ไม่พบ = ข้อความว่าง)"""
    text = clean(raw, limit=20000)

    def part(label):
        stops = "|".join(l for l in LABELS if l != label)
        m = re.search(label + r"\s*:\s*(.+?)(?=\s(?:" + stops + r")\s*:|$)", text, re.I)
        return m.group(1).strip() if m else ""
    return {key: part(label) for key, label in PARTS.items()}


def first_sentence(text):
    return re.split(r"(?<=[.!?])\s", text.strip(), maxsplit=1)[0].rstrip(". ") if text else ""


def parse_when(text):
    """'Friday, November 13, 2026, at 10:00 AM UTC' -> datetime (อ่านไม่ได้คืน None)"""
    m = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4}),? at (\d{1,2}:\d{2} [AP]M) UTC", text or "")
    if m:
        try:
            return datetime.strptime(f"{m.group(1)} {m.group(2)}", "%B %d, %Y %I:%M %p").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def fmt_next(text):
    """แปลงเวลาในประกาศเป็นเวลาไทย (ถ้าอ่านไม่ได้คืนข้อความเดิม)"""
    dt = parse_when(text)
    return fmt_ict(dt) if dt else (text or "ไม่ระบุ")


def post_fields(title, message):
    """คืน dict: title, summary, final, next, start, end
    ถ้า Title ว่าง ใช้ประโยคแรกของ User impact แทน ถ้าไม่มีอีกใช้ประโยคแรกของเนื้อความ
    (เจอจริง 13 พ.ย. 2569: แจ้ง incident ใหม่โดยไม่มีหัวข้อ)
    summary = Current status ถ้าไม่มีใช้ Final status ถ้าไม่มีอีกใช้ข้อความทั้งก้อน"""
    p = split_message(message)
    body = p["current"] or p["final"] or clean(message, 20000)
    headline = clean(title, 250) or clip_sentence(first_sentence(p["impact"]) or first_sentence(body), 250)
    return {"title": headline,
            "summary": clip_sentence(body, SUMMARY_LIMIT), "final": clip_sentence(p["final"], SUMMARY_LIMIT),
            "next": p["next"], "start": p["start"], "end": p["end"]}


def period_field(rec):
    """field ช่วงเวลาของเหตุ สำหรับประกาศปิดเหตุ (มีเฉพาะเมื่อต้นทางระบุ Start/End time)"""
    rows = [f"{n} {fmt_next(rec[k])}" for n, k in (("เริ่ม", "start"), ("สิ้นสุด", "end")) if rec.get(k)]
    return [("ช่วงเวลาของเหตุ (ตามประกาศ)", "\n".join(rows), False)] if rows else []


def freshness(now, updated, next_text, was_code):
    """ประกาศที่ยังเปิดอยู่ดูค้างหรือไม่ — คืน (code, detail) หรือ None
    overdue = เลยเวลานัด update เกิน OVERDUE_MINUTES / stale = ไม่มี update เกิน STALE_HOURS
    ถ้าเคยแจ้งด้วย code ใดไว้และเงื่อนไขนั้นยังจริง จะคง code เดิมเพื่อไม่แจ้งซ้ำ"""
    due = parse_when(next_text)
    codes = []
    if due and now - due > timedelta(minutes=OVERDUE_MINUTES):
        codes.append("overdue")
    if updated and now - updated > timedelta(hours=STALE_HOURS):
        codes.append("stale")
    if not codes:
        return None
    detail = f"update ล่าสุด {fmt_ict(updated)}" + (f" / นัด update ถัดไป {fmt_ict(due)}" if due else "")
    return (was_code if was_code in codes else codes[0]), detail


def norm_status(value):
    return re.sub(r"[^a-z]", "", (value or "").lower())


def is_ok(value):
    return norm_status(value) in OK_STATUSES


def fetch(name, fixtures=None):
    """คืนข้อความดิบ หรือ raise Problem"""
    if fixtures is not None:
        path = Path(fixtures) / f"{name}.txt"
        if not path.exists():
            raise Problem("network", "ไม่มีไฟล์ fixture")
        text = path.read_text(encoding="utf-8")
        m = re.match(r"HTTP (\d{3})", text)
        if m:
            code = int(m.group(1))
            raise Problem("blocked" if code in (401, 403, 429) else "http_error", f"HTTP {code}")
        return text
    req = urllib.request.Request(SOURCES[name][1], headers={
        "User-Agent": UA, "Accept": "application/json, application/rss+xml, text/xml, text/html;q=0.8, */*;q=0.5"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.read(MAX_BYTES).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raise Problem("blocked" if e.code in (401, 403, 429) else "http_error", f"HTTP {e.code}")
    except Exception as e:  # URLError, timeout, reset ฯลฯ
        raise Problem("network", type(e).__name__)


def rss_items(text):
    try:
        root = ET.fromstring(text.lstrip("﻿").strip())
    except ET.ParseError as e:
        raise Problem("parse", f"XML: {e}")
    if not root.tag.lower().endswith("rss") and root.find(".//channel") is None:
        raise Problem("shape", "ไม่พบ <channel>")
    out = []
    for item in root.iter("item"):
        get = lambda tag: (item.findtext(tag) or "").strip()
        out.append({"title": get("title"), "link": get("link"), "guid": get("guid") or get("link") + get("title"),
                    "pub": parse_dt(get("pubDate")), "desc": get("description"), "status": get("status")})
    return out


# ---------------------------------------------------------------- ตัวอ่านแต่ละแหล่ง
EMPTY_POST = {"ok": True, "status": "ไม่มีประกาศ", "title": "", "summary": "", "final": "",
              "next": "", "start": "", "end": "", "updated": None}


def read_ms_json(text):
    try:
        data = json.loads(text)
    except ValueError as e:
        raise Problem("parse", f"JSON: {e}")
    # ปกติต้นทางตอบเป็น object เดียว (ตรวจล่าสุด 9 ธ.ค. 2569) ถ้าตอบเป็น list จะใช้รายการแรกเหมือนเดิม
    # และบอกจำนวนรายการไว้ใน "list_items" ให้ main แจ้ง remark format_changed เมื่อมีมากกว่า 1 รายการ
    list_items = None
    if isinstance(data, list):
        if not data:
            return dict(EMPTY_POST)
        list_items = len(data)
        data = data[0]
    if not isinstance(data, dict) or "Status" not in data:
        raise Problem("shape", "ไม่พบ field Status")
    return {"ok": is_ok(data.get("Status")), "status": str(data.get("Status")), "list_items": list_items,
            "updated": parse_dt(data.get("LastUpdatedTime") or data.get("AuthoredDateTime")),
            **post_fields(data.get("Title"), data.get("Message"))}


def read_ms_rss(text):
    items = rss_items(text)
    if not items:
        return dict(EMPTY_POST)
    bad = [i for i in items if i["status"] and not is_ok(i["status"])]
    if not bad and not any(i["status"] for i in items):
        raise Problem("shape", "ไม่พบ <status> ใน item")
    it = (bad or items)[0]
    # <title> ของ RSS เป็นชื่อกลาง ๆ (Microsoft Admin Center) จึงดึงหัวข้อจากเนื้อความแทน
    f = post_fields("", it["desc"])
    f["title"] = f["title"] or clean(it["title"], 250)
    return {"ok": not bad, "status": it["status"], "updated": it["pub"], **f}


def read_consumer(text):
    try:
        data = json.loads(text)
    except ValueError as e:
        raise Problem("parse", f"JSON: {e}")
    if isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list)]
        data = lists[0] if lists else [data]
    rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    out = {}
    for r in rows:
        low = {k.lower(): v for k, v in r.items()}
        if "status" not in low:
            continue
        name = next((str(low[k]) for k in ("servicedisplayname", "serviceworkloadname", "servicename", "service",
                                            "workload", "name") if low.get(k)), "")
        if name:
            out[clean(name, 80)] = {"status": str(low["status"]),
                                    "updated": parse_dt(str(low.get("lastupdatedtime") or "")),
                                    **post_fields(low.get("title") or "", low.get("message") or "")}
    if not out:
        raise Problem("shape", "ไม่พบรายการบริการที่มี Status")
    return out


def read_claude(text):
    """Statuspage RSS: 1 item = 1 incident, pubDate = เวลา update ล่าสุด
    description เรียง update ใหม่สุดก่อน แต่ละก้อนคือ <p><small>เวลา</small><br><strong>สถานะ</strong> - ข้อความ</p>"""
    out, labelled = [], 0
    for i in rss_items(text):
        blocks = re.findall(r"<p>(.*?)</p>", i["desc"], re.S)
        m = re.search(r"<strong>(.*?)</strong>\s*-?\s*(.*)", blocks[0], re.S) if blocks else None
        label = clean(m.group(1), 40) if m else ""
        labelled += bool(label)
        body = clean(m.group(2) if m else i["desc"], 20000)
        out.append({"guid": i["guid"], "link": i["link"], "title": clean(i["title"], 250), "pub": i["pub"],
                    "label": label, "text": clip_sentence(body, SUMMARY_LIMIT),
                    "updates": len(blocks), "done": label.lower() in CLAUDE_CLOSED})
    if out and not labelled:
        raise Problem("shape", "ไม่พบป้ายสถานะ <strong> ใน description")
    return out


def aws_parts(guid):
    frag = guid.split("#", 1)[-1]
    m = re.match(r"^(?P<svc>.+?)(?:-(?P<region>[a-z]{2,3}(?:-gov|-iso[a-z]?)?-[a-z]+-\d+))?_(?P<ts>\d+)$", frag)
    if not m:
        return frag, "global"
    return m.group("svc"), m.group("region") or "global"


ID_RE = re.compile(r"\b([A-Z]{2}\d{5,8})\b")
UPENN_TS = r"\w{3} (\w{3}) +(\d{1,2}) (\d\d:\d\d:\d\d) (\d{4}) UTC"
UPENN_HEAD = re.compile(r"\b([A-Z]{2}\d{5,8}) - (.{3,400}?)\s+Status:\s*([A-Za-z]+)\s+Start Time:")


def upenn_dt(text):
    """'Sat Nov 14 04:17:52 2026 UTC (...)' -> datetime (อ่านไม่ได้คืน None)"""
    m = re.search(UPENN_TS, text or "")
    if m:
        try:
            return datetime.strptime(" ".join(m.groups()), "%b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def read_upenn(page):
    """แยกหน้า UPenn เป็น dict ราย incident ID — ทำงานบนข้อความที่ลอก tag แล้ว จึงไม่ผูกกับโครง HTML
    แต่ละรายการขึ้นต้นด้วย "ID - หัวข้อ" ตามด้วย Status, Start Time, End Time, Service, Feature Group,
    Classification, Last Updated, Root Cause, Next Update และ (ถ้ามี) Details เรียง update ใหม่สุดก่อน"""
    flat = clean(page, limit=len(page) + 1)
    heads = list(UPENN_HEAD.finditer(flat))
    if not heads:
        raise Problem("shape", "ไม่พบรายการ incident ในหน้า UPenn")
    out = {}
    for n, h in enumerate(heads):
        seg = flat[h.start(): heads[n + 1].start() if n + 1 < len(heads) else len(flat)]

        def field(label, stop):
            m = re.search(label + r":\s*(.*?)\s+" + stop + ":", seg)
            return m.group(1).strip() if m else ""
        nxt = re.search(r"Next Update:\s*(" + UPENN_TS + ")", seg)
        desc = re.search(r"Description:\s*(.+?)(?=\s+Time:\s+" + UPENN_TS + r"|$)", seg)
        out.setdefault(h.group(1), {
            "id": h.group(1), "title": h.group(2).strip()[:250], "status": h.group(3),
            "svc": field("Service", "Feature Group"), "cls": field("Classification", "Last Updated"),
            "start": upenn_dt(field("Start Time", "End Time")), "end": upenn_dt(field("End Time", "Service")),
            "upd": upenn_dt(field("Last Updated", "Root Cause")), "next": upenn_dt(nxt.group(1)) if nxt else None,
            "desc": desc.group(1) if desc else ""})
    return out


def upenn_view(e):
    """คืน (เนื้อความ, fields เฉพาะส่วนของ admin center) สำหรับรายการจากหน้า UPenn
    เวลาเริ่ม/สิ้นสุดใช้ค่าจากเนื้อความประกาศก่อน เพราะบรรทัดหัวของ UPenn เคยคลาดเคลื่อน"""
    f = post_fields("", e["desc"])
    if is_ok(e["status"]):
        body = f["final"] or f["summary"]
        rows = [f"{n} {fmt_ict(dt)}" for n, dt in (("เริ่ม", parse_when(f["start"]) or e["start"]),
                                                   ("สิ้นสุด", parse_when(f["end"]) or e["end"])) if dt]
        extra = [("ช่วงเวลาของเหตุ (ตามประกาศ)", "\n".join(rows), False)] if rows else []
    else:
        body = f["summary"]
        extra = [("Update ถัดไป (ตามประกาศ)", fmt_ict(e["next"]) if e["next"] else fmt_next(f["next"]), False)]
    return body, extra


def find_incident_id(page, title):
    """หา ID แบบ MO1234567 ที่อยู่ใกล้หัวข้อเดียวกันที่สุดในหน้า UPenn

    ไม่ผูกกับเครื่องหมายคั่น: รองรับ "ID - หัวข้อ", "ID: หัวข้อ" และแบบตาราง
    เลือก ID ที่อยู่ก่อนหัวข้อและใกล้ที่สุดก่อน ถ้าไม่มีจึงดู ID ที่ตามหลัง
    """
    want = re.sub(r"\s+", " ", title).strip().lower()[:70]
    if not want:
        return None
    flat = clean(page, limit=len(page) + 1)
    low, best = flat.lower(), None
    pos = low.find(want)
    while pos != -1:
        end = pos + len(want)
        before = list(ID_RE.finditer(flat, max(0, pos - 120), pos))
        if before:
            cand = (pos - before[-1].end(), before[-1].group(1))
        else:
            after = ID_RE.search(flat, end, end + 120)
            cand = (1000 + after.start() - end, after.group(1)) if after else None
        if cand and (best is None or cand < best):
            best = cand
        pos = low.find(want, pos + 1)
    return best[1] if best else None


# ---------------------------------------------------------------- Discord
def embed_size(e):
    return (len(e.get("title", "")) + len(e.get("description", "")) + len(e.get("footer", {}).get("text", ""))
            + sum(len(f["name"]) + len(f["value"]) for f in e.get("fields", [])))


def batches(embeds):
    """แบ่งเป็นข้อความละไม่เกิน 10 embeds และไม่เกิน DISCORD_MAX_CHARS ตัวอักษร"""
    batch, size = [], 0
    for e in embeds:
        n = embed_size(e)
        if batch and (len(batch) == 10 or size + n > DISCORD_MAX_CHARS):
            yield batch
            batch, size = [], 0
        batch.append(e)
        size += n
    if batch:
        yield batch


def send_discord(webhook, embeds, dry_run):
    for chunk in batches(embeds):
        if dry_run:
            for e in chunk:
                print(f"\n--- [{e['title']}]\n{e.get('description', '')}")
                for f in e.get("fields", []):
                    print(f"  {f['name']}: {f['value']}")
                if e.get("footer"):
                    print(f"  ({e['footer']['text']})")
            continue
        body = json.dumps({"username": "cloud-status-watch", "embeds": chunk}).encode("utf-8")
        for attempt in (1, 2, 3):
            req = urllib.request.Request(webhook, data=body, method="POST",
                                         headers={"Content-Type": "application/json", "User-Agent": UA})
            try:
                urllib.request.urlopen(req, timeout=TIMEOUT).read()
                break
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 3:
                    time.sleep(min(float(e.headers.get("Retry-After", "2")), 15))
                    continue
                raise
        time.sleep(0.6)


def embed(kind, title, desc="", fields=(), url=None, footer=None):
    e = {"title": title[:250], "description": desc[:3500], "color": COLOR[kind],
         "fields": [{"name": str(n)[:256] or "-", "value": str(v)[:1000] or "-", "inline": inline}
                    for n, v, inline in fields]}   # Discord จำกัดชื่อ field 256 / ค่า 1024 ตัวอักษร
    if url:
        e["url"] = url
    if footer:
        e["footer"] = {"text": footer[:1900]}
    return e


# ---------------------------------------------------------------- status.json (หน้าเว็บ)
def upenn_watched(service, classification):
    return (classification or "").lower() == "incident" and (service or "").lower() in UPENN_SERVICES


def aws_done(title):
    return "operating normally" in title.lower() or "[resolved]" in title.lower()


def aws_split(title):
    """"Service disruption: X" -> ("Service disruption", "X") และตัด [Resolved] หน้าชื่อเหตุออก"""
    m = re.match(r"^(service [a-z ]+|informational message)\s*:\s*(.*)$", title, flags=re.I | re.S)
    status, name = (m.group(1), m.group(2)) if m else ("", title)
    return status, re.sub(r"^\[resolved\]\s*", "", name, flags=re.I).strip() or title


def aws_events(items):
    """รวมประกาศ AWS เป็นเหตุ: บริการและ region เดียวกันต่อเนื่องกันจนกว่าจะมีประกาศปิด
    (ชื่อเหตุใช้แยกไม่ได้ เพราะ AWS เปลี่ยนชื่อระหว่างเหตุเดียวกัน)
    คืน dict: (svc, region) -> {"start": เวลาประกาศแรก, "last": ประกาศล่าสุด, "open": ยังไม่มีประกาศปิด}"""
    out = {}
    for i in sorted((i for i in items if i["pub"]), key=lambda i: i["pub"]):
        ev, done = out.get(aws_parts(i["guid"])), aws_done(i["title"])
        if ev is None or (not ev["open"] and not done):
            ev = out[aws_parts(i["guid"])] = {"start": i["pub"]}
        ev.update(last=i, open=not done)
    return out


def web_item(source, key, title, status, updated, **extra):
    """หนึ่งรายการใน status.json — updated คือเวลา update ล่าสุดที่ต้นทางระบุ"""
    return {"source": source, "id": key, "title": title or None, "status": status or None, "updated_at": updated,
            **{k: v for k, v in extra.items() if v}}


def web_aws(items):
    """เหตุของ AWS ที่ยังไม่มีประกาศปิด ทุก region (ไม่ใช้ AWS_ALERT_FILTER) ใหม่สุดก่อน"""
    out = []
    for (svc, region), ev in aws_events(items).items():
        if ev["open"]:
            status, name = aws_split(clean(ev["last"]["title"], 250))
            out.append(web_item("aws", ev["last"]["guid"].split("#", 1)[-1], name, status, iso(ev["last"]["pub"]),
                                started_at=iso(ev["start"]), service=svc, region=region, url=PUBLIC_PAGE["aws"]))
    return sorted(out, key=lambda x: x["updated_at"], reverse=True)


def web_history(rows, now):
    """รวมเหตุการณ์ใน log เป็นรายการเหตุที่ปิดแล้วในรอบ STATUS_HISTORY_DAYS วัน ใหม่สุดก่อน
    first_seen_at = เวลาที่ระบบเห็นครั้งแรก (ไม่ใช่เวลาเริ่มเหตุ) ไม่มีค่า = ไม่เห็นตอนเปิดเหตุ"""
    page = {src: url for _, sources in STATUS_PROVIDERS for src, _, url in sources}
    live, closed = {}, []
    for e in rows:
        src, kind = e.get("source"), e.get("type")
        if src not in page or kind not in ("new", "update", "resolved", "info", "aws"):
            continue
        title, ident, extra = e.get("title") or None, e.get("key"), {}
        if src == "aws":
            key, title = aws_parts(e.get("key") or ""), aws_split(title or "")[1]
            ident = (e.get("key") or "").split("#", 1)[-1]
            kind = "resolved" if aws_done(e.get("title") or "") else "update"
            extra = {"service": e.get("service"), "region": e.get("region")}
        elif src == "ms365":
            key, ident = "ms365", e.get("incident_id")     # หน้าสาธารณะแสดงได้ทีละเหตุ
        else:
            key = ident
            if src == "ms_consumer":
                extra = {"service": key}
            elif src == "upenn":
                extra = {"service": e.get("service"), "classification": e.get("classification")}
        slot, rec = (src, key), live.get((src, key))
        if rec is None or (rec["closed_at"] and kind in ("new", "update")):
            if kind == "info" or (kind == "resolved" and src == "ms_consumer"):
                continue        # ไม่เคยเห็นตอนเปิด หรือเป็นแค่การเปลี่ยนป้ายหลังปิดเหตุ
            # เห็นครั้งแรกตอนเหตุเริ่มไปนานแล้ว (หรือเริ่มก่อนช่วง log ที่อ่าน) = ไม่รู้ระยะเวลาจริง จึงไม่ใส่ค่า
            began = parse_dt(e.get("started"))
            late = began and parse_dt(e["ts_utc"]) - began > timedelta(hours=24)
            known = kind == "new" or (src == "aws" and kind == "update" and not late) or (rec and kind == "update")
            rec = {"source": src, "first_seen_at": e["ts_utc"] if known else None, "closed_at": None}
            live[slot] = rec
            closed.append(rec)
        rec.update({k: v for k, v in {"id": ident, "title": title, "status": e.get("status"), **extra}.items() if v})
        rec["url"] = key if src == "claude" else page[src]
        if kind == "resolved" and not rec["closed_at"]:
            rec["closed_at"] = e.get("updated") if src in ("claude", "aws", "upenn") and e.get("updated") else e["ts_utc"]
    since = now - timedelta(days=STATUS_HISTORY_DAYS)
    out = []
    for rec in closed:
        cls = rec.pop("classification", None)
        if not rec["closed_at"] or parse_dt(rec["closed_at"]) < since:
            continue
        if rec["source"] == "upenn" and not upenn_watched(rec.get("service"), cls):
            continue
        out.append(rec)
    # เหตุเดียวกันจากหน้าสาธารณะและ admin center แสดงครั้งเดียว
    public_ids = {x["id"] for x in out if x["source"] == "ms365" and x.get("id")}
    out = [x for x in out if not (x["source"] == "upenn" and x.get("id") in public_ids)]
    out.sort(key=lambda x: parse_dt(x["closed_at"]), reverse=True)
    return out[:STATUS_HISTORY_MAX]


def recent_log_rows(log_dir, now):
    """อ่าน log เดือนนี้และเดือนก่อน (พอสำหรับประวัติ 7 วันและหาเวลาที่เห็นครั้งแรก)"""
    this = now.astimezone(ICT)
    last = this.replace(day=1) - timedelta(days=1)
    rows = []
    for d in (last, this):
        path = Path(log_dir) / f"events-{d:%Y-%m}.jsonl"
        for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
            try:
                row = json.loads(line)
            except ValueError:
                continue            # บรรทัดเสียไม่ควรทำให้ทั้งหน้าเว็บหยุด
            if isinstance(row, dict) and row.get("ts_utc"):
                rows.append(row)
    return rows


def build_status(web, rows, now):
    """ประกอบ status.json จากข้อมูลที่อ่านได้ล่าสุดของแต่ละแหล่ง
    ไม่ใส่ผลของ AWS_ALERT_FILTER เพราะค่านั้นอยู่ใน secret"""
    read_at, items = web.get("read_at", {}), web.get("items", {})
    providers = []
    for pid, sources in STATUS_PROVIDERS:
        found = [i for src, _, _ in sources for i in items.get(src, [])]
        public_ids = {i["id"] for i in found if i["source"] == "ms365" and i["id"]}
        # เหตุเดียวกันจากหน้าสาธารณะและ admin center แสดงครั้งเดียว
        found = [i for i in found if not (i["source"] == "upenn" and i["id"] in public_ids)]
        old = now - timedelta(days=LONG_RUNNING_DAYS)
        found = [{**i, "long_running": True} if i["updated_at"] and parse_dt(i["updated_at"]) < old else i
                 for i in found]
        providers.append({
            "id": pid, "kind": "incidents", "items": found,
            "sources": [{"id": src, "checked_at": read_at.get(src), "stale_after_minutes": mins, "url": url}
                        for src, mins, url in sources]})
    return {"schema": STATUS_SCHEMA, "version": VERSION, "checked_at": iso(now),
            "providers": providers, "long_running_days": LONG_RUNNING_DAYS, "history_days": STATUS_HISTORY_DAYS, "history": web_history(rows, now)}


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="พิมพ์ข้อความแทนการส่ง Discord และไม่บันทึก state/log")
    ap.add_argument("--fixtures", help="อ่านข้อมูลจากโฟลเดอร์นี้แทนการเรียกเว็บ (ใช้ทดสอบ)")
    ap.add_argument("--state-dir", default="state")
    ap.add_argument("--log-dir", default="logs")
    ap.add_argument("--now", help="กำหนดเวลาปัจจุบัน (ISO 8601) สำหรับทดสอบ")
    ap.add_argument("--save", action="store_true", help="ใช้คู่กับ --dry-run เพื่อบันทึก state/log ด้วย")
    args = ap.parse_args()

    if args.now:
        now = parse_dt(args.now)
        if now is None:
            ap.error(f"อ่านค่า --now ไม่ได้: {args.now!r} — ใช้รูปแบบ ISO 8601 เช่น 2026-12-10T09:00:00Z")
    else:
        now = datetime.now(timezone.utc)
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook and not args.dry_run:
        sys.exit("ไม่พบ DISCORD_WEBHOOK_URL — ตั้งค่าใน GitHub Secrets หรือใช้ --dry-run")
    aws_filter = [t.strip().lower() for t in os.environ.get("AWS_ALERT_FILTER", "").split(",") if t.strip()]

    state_path = Path(args.state_dir) / "state.json"
    state, state_broken = read_state(state_path)
    # state เสีย = ทำเหมือนรอบแรก: บันทึกของที่มีอยู่โดยไม่แจ้งย้อนหลัง แล้วแจ้ง remark แทนข้อความเริ่มต้น
    # (ถ้าไม่ดักไว้ ทุกรอบจะ crash ตั้งแต่บรรทัดนี้ และระบบหยุดเฝ้าไปเงียบ ๆ)
    first_run = not state_path.exists() or state_broken is not None
    health = state.setdefault("health", {})

    embeds, logs, problems, readings = [], [], {}, {}
    web = state.setdefault("web", {})      # ข้อมูลล่าสุดต่อแหล่งสำหรับ status.json
    web.setdefault("read_at", {})
    web.setdefault("items", {})
    upenn_tried = False
    unchecked = set()   # remark ที่รอบนี้ตรวจไม่ได้ จึงยังไม่ถือว่าปิด

    def log(kind, source, **kw):
        logs.append({"ts_utc": iso(now), "ts_ict": now.astimezone(ICT).isoformat(timespec="seconds"),
                     "type": kind, "source": source, **kw})

    def web_put(source, items):
        """เก็บเฉพาะรอบที่อ่านแหล่งนั้นได้ ถ้าอ่านไม่ได้ให้คงค่าเดิมและเวลาเดิมไว้"""
        web["read_at"][source] = iso(now)
        web["items"][source] = items

    upenn_cache = {}

    def upenn_page():
        """ดึงหน้า UPenn ไม่เกินหนึ่งครั้งต่อรอบ คืนข้อความ หรือ None ถ้าดึงไม่ได้"""
        nonlocal upenn_tried
        if "page" not in upenn_cache:
            upenn_tried = True
            try:
                upenn_cache["page"] = fetch("upenn", args.fixtures)
            except Problem as p:
                problems["upenn"] = p
                upenn_cache["page"] = None
        return upenn_cache["page"]

    def upenn_entries():
        """รายการจากหน้า UPenn แยกตาม ID หรือ None ถ้าดึง/อ่านไม่ได้"""
        if "ents" not in upenn_cache:
            page = upenn_page()
            try:
                upenn_cache["ents"] = read_upenn(page) if page is not None else None
            except Problem as p:
                problems["upenn"] = p
                upenn_cache["ents"] = None
        return upenn_cache["ents"]

    def load(name, reader):
        try:
            return reader(fetch(name, args.fixtures))
        except Problem as p:
            problems[name] = p
            return None

    # ---- Microsoft 365 (enterprise): รวม JSON + RSS เป็นเหตุการณ์เดียว
    mj, mr = load("ms_json", read_ms_json), load("ms_rss", read_ms_rss)
    if mj and (mj.get("list_items") or 0) > 1:
        problems["ms_json"] = Problem("format_changed",
                                      f"ต้นทางตอบเป็นรายการ {mj['list_items']} รายการ (ปกติเป็น object เดียว) "
                                      "ระบบใช้รายการแรก — ควรเปิดดูต้นทางว่าเหตุที่ยังเปิดอยู่อยู่รายการไหน")
    recs = [(n, r) for n, r in (("JSON", mj), ("RSS", mr)) if r]
    prev = state.get("ms365", {"active": False})
    if recs:
        bad = [(n, r) for n, r in recs if not r["ok"]]
        active = bool(bad)
        src, rec = max(bad or recs, key=lambda x: x[1]["updated"] or datetime.min.replace(tzinfo=timezone.utc))
        # หัวข้อ: ใช้ของ JSON ก่อน เพราะเป็นชื่อ incident จริง (RSS ใช้ชื่อกลาง ๆ ว่า Microsoft Admin Center)
        title = mj["title"] if (mj and not mj["ok"] and mj["title"]) else rec["title"]
        cur = {"active": active, "status": rec["status"], "title": title,
               "updated": iso(rec["updated"]), "via": src, "incident_id": None}
        readings["Microsoft 365"] = f"{rec['status']} (จากช่องทาง {src})" if active else "ปกติ"
        if mj and mr:
            if mj["ok"] != mr["ok"]:
                problems["ms_crosscheck"] = Problem("mismatch_status", f"JSON={mj['status']} / RSS={mr['status']}")
            elif active and mj["updated"] and mr["updated"] and \
                    abs((mj["updated"] - mr["updated"]).total_seconds()) > MISMATCH_MINUTES * 60:
                problems["ms_crosscheck"] = Problem(
                    "mismatch_time", f"JSON {fmt_ict(mj['updated'])} / RSS {fmt_ict(mr['updated'])}")
        if active:
            late = freshness(now, rec["updated"], rec["next"], health.get("ms_stale", {}).get("code"))
            if late:
                problems["ms_stale"] = Problem(*late)

        kind = None
        if active and not prev.get("active"):
            kind = "new"
        elif active and any(prev.get(k) != cur[k] for k in ("status", "title", "updated")):
            kind = "update"
        elif not active and prev.get("active"):
            kind = "resolved"
        found_late = False
        if active:
            same = prev.get("title") == cur["title"]
            cur["incident_id"] = prev.get("incident_id") if same else None
            cur["id_tries"] = prev.get("id_tries", 0) if same else 0
            # ค้น ID เมื่อมี update และลองซ้ำอีกไม่เกิน ID_MAX_TRIES รอบถ้ายังไม่ได้
            if not cur["incident_id"] and cur["title"] and (kind or cur["id_tries"] < ID_MAX_TRIES):
                cur["id_tries"] = min(cur["id_tries"] + 1, ID_MAX_TRIES)
                page = upenn_page()
                if page is not None:
                    cur["incident_id"] = find_incident_id(page, cur["title"])
                    result = "found" if cur["incident_id"] else "no_match"
                else:
                    result = f"fetch_failed:{problems['upenn'].code}"
                log("id_lookup", "ms365", result=result, incident_id=cur["incident_id"],
                    title=cur["title"], attempt=cur["id_tries"])
                found_late = bool(cur["incident_id"]) and not kind
        if found_late:
            embeds.append(embed("info", f"🔵 Microsoft 365: พบ Incident ID {cur['incident_id']}",
                                f"**{cur['title']}**", url=PUBLIC_PAGE["ms365"]))
        if kind:
            head = {"new": "🔴 Microsoft 365: พบ incident ใหม่", "update": "🟠 Microsoft 365: มี update",
                    "resolved": "🟢 Microsoft 365: กลับสู่สถานะปกติ"}[kind]
            shown = cur if active else prev
            fields = [("สถานะ", cur["status"], True),
                      ("Incident ID", shown.get("incident_id") or "ไม่มีในแหล่งข้อมูลสาธารณะ", True)]
            footer = None
            if active:
                body = rec["summary"]
                fields += [("Update ล่าสุดของต้นทาง", fmt_ict(parse_dt(cur["updated"])), False),
                           ("Update ถัดไป (ตามประกาศ)", fmt_next(rec.get("next")), False)]
            else:
                # หน้าสาธารณะกลับเป็นสถานะเปล่าเมื่อปิดเหตุ เวลา update ของต้นทางจึงเป็นแค่เวลาที่เรียก
                body = rec["final"]
                fields.append(("ตรวจพบเมื่อ", fmt_ict(now), False))
                fields += period_field(rec)
                closing = (upenn_entries() or {}).get(shown.get("incident_id")) if shown.get("incident_id") else None
                if closing:
                    text, extra = upenn_view(closing)
                    body = body or text
                    fields += [("สถานะใน admin center", closing["status"], True),
                               ("Update ล่าสุดใน admin center", fmt_ict(closing["upd"]), True)]
                    fields += [] if period_field(rec) else extra
                    footer = UPENN_NOTE
                if shown.get("incident_id"):
                    log("close_lookup", "ms365", incident_id=shown.get("incident_id"),
                        result="found" if closing else "not_found")
            fields.append(("ช่องทางที่ update ล่าสุด", src, True))
            embeds.append(embed(kind, head, f"**{shown.get('title') or '(ต้นทางไม่ระบุหัวข้อ)'}**\n{body}",
                                fields, PUBLIC_PAGE["ms365"], footer))
            log(kind, "ms365", status=cur["status"], title=shown.get("title"), updated=cur["updated"],
                incident_id=shown.get("incident_id"), via=src, notified=True)
        state["ms365"] = cur
        web_put("ms365", [web_item("ms365", cur["incident_id"], cur["title"], cur["status"], cur["updated"],
                                   started_at=iso(parse_when(rec.get("start"))), url=PUBLIC_PAGE["ms365"])]
                if active else [])
    else:
        readings["Microsoft 365"] = "อ่านไม่ได้ทั้งสองช่องทาง"

    # ---- Microsoft 365 consumer / Outlook.com
    cons = load("ms_consumer", read_consumer)
    if cons is not None:
        prev_c = state.get("ms_consumer", {})
        down = [n for n, v in cons.items() if not is_ok(v["status"])]
        readings["Microsoft 365 consumer"] = f"มีปัญหา {len(down)} จาก {len(cons)} บริการ" if down else f"ปกติ ({len(cons)} บริการ)"
        for name, v in sorted(cons.items()):
            was = prev_c.get(name)
            if was == v["status"] or (was is None and is_ok(v["status"])):
                continue
            kind = "resolved" if is_ok(v["status"]) else ("update" if was and not is_ok(was) else "new")
            head = {"new": "🔴", "update": "🟠", "resolved": "🟢"}[kind] + f" Microsoft consumer: {name}"
            fields = [("สถานะ", v["status"], True), ("สถานะก่อนหน้า", was or "-", True)]
            if not is_ok(v["status"]):
                fields += [("Update ล่าสุดของต้นทาง", fmt_ict(v["updated"]), False),
                           ("Update ถัดไป (ตามประกาศ)", fmt_next(v["next"]), False)]
                body = v["summary"]
            else:
                fields += period_field(v)
                body = v["final"] or v["summary"]
            desc = f"**{v['title']}**\n{body}" if v["title"] else body
            embeds.append(embed(kind, head, desc, fields, PUBLIC_PAGE["ms_consumer"]))
            log(kind, "ms_consumer", key=name, status=v["status"], previous=was, title=v["title"], notified=True)
        state["ms_consumer"] = {n: v["status"] for n, v in cons.items()}
        web_put("ms_consumer", [web_item("ms_consumer", n, cons[n]["title"], cons[n]["status"], iso(cons[n]["updated"]),
                                         service=n, started_at=iso(parse_when(cons[n]["start"])),
                                         url=PUBLIC_PAGE["ms_consumer"]) for n in sorted(down)])
        was_code = health.get("consumer_stale", {}).get("code")
        late = {n: f for n in down for f in [freshness(now, cons[n]["updated"], cons[n]["next"], was_code)] if f}
        if late:
            codes = {c for c, _ in late.values()}
            code = was_code if was_code in codes else ("overdue" if "overdue" in codes else "stale")
            problems["consumer_stale"] = Problem(code, " | ".join(f"{n}: {d}" for n, (_, d) in sorted(late.items())))
    else:
        unchecked.add("consumer_stale")

    # ---- Azure (feed ว่าง = ไม่มีเหตุ)
    az = load("azure", rss_items)
    if az is not None:
        prev_a = state.get("azure", {})
        cur_a = {i["guid"]: {"title": clean(i["title"], 250), "pub": iso(i["pub"])} for i in az}
        readings["Azure"] = f"มีประกาศ {len(cur_a)} รายการ" if cur_a else "ปกติ (feed ว่าง)"
        for i in az:
            was, me = prev_a.get(i["guid"]), cur_a[i["guid"]]
            if was == me:
                continue
            kind = "update" if was else "new"
            embeds.append(embed(kind, ("🟠 Azure: มี update" if was else "🔴 Azure: พบประกาศใหม่"),
                                f"**{me['title']}**\n{clean(i['desc'])}",
                                [("เวลาประกาศ", fmt_ict(i["pub"]), False)], i["link"] or PUBLIC_PAGE["azure"]))
            log(kind, "azure", key=i["guid"], title=me["title"], updated=me["pub"], notified=True)
        for guid, was in prev_a.items():
            if guid not in cur_a:
                embeds.append(embed("resolved", "🟢 Azure: ประกาศถูกถอดออกจาก feed", f"**{was['title']}**",
                                    url=PUBLIC_PAGE["azure"]))
                log("resolved", "azure", key=guid, title=was["title"], notified=True)
        state["azure"] = cur_a
        web_put("azure", [web_item("azure", i["guid"], clean(i["title"], 250), None, iso(i["pub"]),
                                   url=PUBLIC_PAGE["azure"]) for i in az])

    # ---- AWS (feed เป็นประวัติ update — แจ้งเฉพาะรายการที่ยังไม่เคยเห็น)
    aws = load("aws", rss_items)
    if aws is not None:
        seeded = "aws" in state
        seen = set(state.get("aws", {}).get("seen", []))
        fresh = sorted((i for i in aws if i["guid"] not in seen),
                       key=lambda i: i["pub"] or datetime.min.replace(tzinfo=timezone.utc))
        sent = skipped = 0
        events = aws_events(aws)
        for i in fresh if seeded else []:
            svc, region = aws_parts(i["guid"])
            hay = " ".join((i["guid"], i["title"], i["desc"])).lower()
            too_old = bool(i["pub"]) and (now - i["pub"]) > timedelta(hours=AWS_MAX_AGE_HOURS)
            passes = region == "global" or not aws_filter or any(t in hay for t in aws_filter)
            notify = passes and not too_old and sent < AWS_MAX_ALERTS
            reason = None if notify else ("old" if too_old else "filtered" if not passes else "cap")
            if notify:
                done = aws_done(i["title"])
                kind = "resolved" if done else "new"
                embeds.append(embed(kind, ("🟢" if done else "🔴") + f" AWS: {svc} ({region})",
                                    f"**{clean(i['title'], 250)}**\n{clean(i['desc'])}",
                                    [("Region", region, True), ("Service", svc, True),
                                     ("เวลาประกาศ", fmt_ict(i["pub"]), False)], PUBLIC_PAGE["aws"]))
                sent += 1
            else:
                skipped += reason == "cap"
            log("aws", "aws", key=i["guid"], region=region, service=svc, title=clean(i["title"], 250),
                updated=iso(i["pub"]), started=iso(events[(svc, region)]["start"]) if i["pub"] else None,
                notified=notify, skip_reason=reason)
        if skipped:
            embeds.append(embed("info", f"AWS: มีอีก {skipped} รายการที่ไม่ได้แสดง", "ดูรายละเอียดในไฟล์ log หรือหน้า AWS Health",
                                url=PUBLIC_PAGE["aws"]))
        readings["AWS"] = f"feed มี {len(aws)} รายการ, ใหม่รอบนี้ {len(fresh) if seeded else 0}"
        state["aws"] = {"seen": sorted(i["guid"] for i in aws)}
        web_put("aws", web_aws(aws))

    # ---- Microsoft 365 ผ่าน admin center ของ tenant อื่น (หน้า UPenn)
    # ดึงเมื่อถึงคิว (ทุก UPENN_EVERY_MINUTES) / ยังไม่เคยบันทึก / รอบก่อนดึงไม่สำเร็จ / รอบนี้ดึงมาแล้วด้วยเหตุอื่น
    seeded = "upenn_feed" in state
    due = (now.hour * 60 + now.minute) % UPENN_EVERY_MINUTES < RUN_INTERVAL_MINUTES
    ents = upenn_entries() if (due or not seeded or "upenn" in health or upenn_tried
                               or "upenn" not in web["read_at"]) else None
    if ents is not None:
        prev_u, cur_u, sent, open_n = state.get("upenn_feed", {}), {}, 0, 0
        for e in sorted(ents.values(), key=lambda e: e["upd"] or datetime.min.replace(tzinfo=timezone.utc)):
            me = {"s": e["status"], "u": iso(e["upd"])}
            cur_u[e["id"]] = me
            watched = upenn_watched(e["svc"], e["cls"])
            done = is_ok(e["status"])
            open_n += watched and not done
            was = prev_u.get(e["id"])
            if not seeded or was == me:
                continue
            was_done = bool(was) and is_ok(was.get("s"))
            if done and was_done:
                if was.get("s") == me["s"]:
                    continue    # ปิดแล้วและสถานะเดิม แค่เวลาเปลี่ยน ไม่ถือเป็นเหตุการณ์
                kind, head = "info", "🔵 Microsoft 365 (admin center): สถานะหลังปิดเหตุเปลี่ยน"
            elif done:
                kind, head = "resolved", ("🟢 Microsoft 365 (admin center): ปิดเหตุแล้ว" if was
                                          else "🟢 Microsoft 365 (admin center): พบ incident ที่ปิดไปแล้ว")
            elif was:
                kind, head = "update", "🟠 Microsoft 365 (admin center): มี update"
            else:
                kind, head = "new", "🔴 Microsoft 365 (admin center): พบ incident ใหม่"
            too_old = bool(e["upd"]) and (now - e["upd"]) > timedelta(hours=UPENN_MAX_AGE_HOURS)
            reason = ("filtered" if not watched else "old" if too_old
                      else "cap" if sent >= UPENN_MAX_ALERTS else None)
            if reason is None:
                body, extra = upenn_view(e)
                embeds.append(embed(kind, head, f"**{e['id']} - {e['title']}**\n{body}",
                                    [("สถานะ", e["status"], True), ("บริการ", e["svc"], True),
                                     ("Update ล่าสุดของต้นทาง", fmt_ict(e["upd"]), False)] + extra,
                                    SOURCES["upenn"][1], UPENN_NOTE))
                sent += 1
            log(kind, "upenn", key=e["id"], status=e["status"], previous=(was or {}).get("s"), service=e["svc"],
                classification=e["cls"], title=e["title"], updated=me["u"],
                notified=reason is None, skip_reason=reason)
        readings["Microsoft 365 (admin center ผ่าน UPenn)"] = (
            f"มี incident ที่เข้าตัวกรองเปิดอยู่ {open_n} รายการ (ทั้งหน้า {len(ents)} รายการ)" if open_n
            else f"ไม่มี incident ที่เข้าตัวกรองเปิดอยู่ (ทั้งหน้า {len(ents)} รายการ)")
        if not seeded and not first_run:
            embeds.append(embed("info", "🔵 เริ่มเฝ้า Microsoft 365 admin center ผ่าน UPenn",
                                f"บันทึกรายการที่มีอยู่ {len(ents)} รายการโดยไม่แจ้งย้อนหลัง\n"
                                f"สถานะตอนนี้: {readings['Microsoft 365 (admin center ผ่าน UPenn)']}\n"
                                f"แจ้งเฉพาะ incident ของ: {', '.join(sorted(UPENN_SERVICES))}",
                                url=SOURCES["upenn"][1], footer=UPENN_NOTE))
            log("source_added", "upenn", reading=readings["Microsoft 365 (admin center ผ่าน UPenn)"])
        state["upenn_feed"] = cur_u
        web_put("upenn", [web_item("upenn", e["id"], e["title"], e["status"], iso(e["upd"]), service=e["svc"],
                                   started_at=iso(parse_when(post_fields("", e["desc"])["start"]) or e["start"]),
                                   url=SOURCES["upenn"][1])
                          for e in sorted(ents.values(), key=lambda e: iso(e["upd"]) or "", reverse=True)
                          if upenn_watched(e["svc"], e["cls"]) and not is_ok(e["status"])])

    # ---- Claude (feed เป็นประวัติ incident — ติดตามราย incident ด้วย guid, รอบแรกบันทึกโดยไม่แจ้ง)
    cl = load("claude", read_claude)
    if cl is not None:
        seeded = "claude" in state
        prev_cl = state.get("claude", {})
        cur_cl = {i["guid"]: {"label": i["label"], "pub": iso(i["pub"]), "title": i["title"]} for i in cl}
        open_n = sum(not i["done"] for i in cl)
        readings["Claude"] = (f"มี incident เปิดอยู่ {open_n} รายการ" if open_n
                              else f"ปกติ (ไม่มี incident เปิดอยู่, feed มี {len(cl)} รายการ)")
        order = sorted(cl, key=lambda i: i["pub"] or datetime.min.replace(tzinfo=timezone.utc))
        for i in order if seeded else []:
            was, me = prev_cl.get(i["guid"]), cur_cl[i["guid"]]
            if was and (was.get("label"), was.get("pub")) == (me["label"], me["pub"]):
                continue
            was_done = bool(was) and str(was.get("label", "")).lower() in CLAUDE_CLOSED
            if i["done"] and was_done:
                kind, head = "info", "🔵 Claude: มี update หลังปิดเหตุ"
            elif i["done"]:
                kind, head = "resolved", ("🟢 Claude: incident ปิดแล้ว" if was else "🟢 Claude: พบ incident ที่ปิดไปแล้ว")
            elif was:
                kind, head = "update", "🟠 Claude: มี update"
            else:
                kind, head = "new", "🔴 Claude: พบ incident ใหม่"
            too_old = bool(i["pub"]) and (now - i["pub"]) > timedelta(hours=CLAUDE_MAX_AGE_HOURS)
            if not too_old:
                embeds.append(embed(kind, head, f"**{i['title']}**\n{i['text']}",
                                    [("สถานะ", i["label"] or "ไม่ระบุ", True),
                                     ("จำนวน update ในประกาศ", i["updates"], True),
                                     ("Update ล่าสุดของต้นทาง", fmt_ict(i["pub"]), False)],
                                    i["link"] or PUBLIC_PAGE["claude"]))
            log(kind, "claude", key=i["guid"], status=i["label"], previous=(was or {}).get("label"),
                title=i["title"], updated=me["pub"], notified=not too_old, skip_reason="old" if too_old else None)
        if not seeded and not first_run:
            embeds.append(embed("info", "🔵 เริ่มเฝ้า Claude Status",
                                f"บันทึกรายการที่มีอยู่ {len(cl)} รายการโดยไม่แจ้งย้อนหลัง\nสถานะตอนนี้: {readings['Claude']}",
                                url=PUBLIC_PAGE["claude"]))
            log("source_added", "claude", reading=readings["Claude"])
        state["claude"] = cur_cl
        web_put("claude", [web_item("claude", i["guid"], i["title"], i["label"], iso(i["pub"]),
                                    url=i["link"] or PUBLIC_PAGE["claude"]) for i in reversed(order) if not i["done"]])

    # ---- Remark เรื่องสุขภาพของแหล่งข้อมูล
    label = {**{k: v[0] for k, v in SOURCES.items()},
             "ms_crosscheck": "Microsoft 365 (เทียบ JSON กับ RSS)", "ms_stale": "Microsoft 365 (ความสดของข้อมูล)",
             "consumer_stale": "Microsoft 365 consumer (ความสดของข้อมูล)"}
    for name in label:
        p, was = problems.get(name), health.get(name, {})
        if p is None:
            # upenn ถูกเรียกเฉพาะบางรอบ จึงไม่ถือว่า "หาย" จนกว่าจะเรียกสำเร็จจริง
            if (name == "upenn" and not upenn_tried) or name in unchecked:
                continue
            if was.get("alerted"):
                note = ("ต้นทางมี update ใหม่ หรือปิดเหตุแล้ว" if was.get("code") in ("stale", "overdue")
                        else "แหล่งข้อมูลกลับมาอ่านได้ตามปกติ")
                embeds.append(embed("resolved", f"🟢 Remark ปิด: {label[name]}", note))
                log("remark_cleared", name, code=was.get("code"))
            health.pop(name, None)
            continue
        n = min(was.get("n", 0) + 1 if was.get("code") == p.code else 1, FAIL_THRESHOLD)
        alerted = was.get("alerted", False) and was.get("code") == p.code
        if not alerted and n >= (1 if p.code in IMMEDIATE else FAIL_THRESHOLD):
            embeds.append(embed("remark", f"⚠️ Remark: {label[name]}", PROBLEM_TEXT[p.code],
                                [("รายละเอียด", p.detail or "-", False)],
                                footer="การแจ้งเตือนจากแหล่งนี้อาจไม่ครบหรือล่าช้า จนกว่า remark นี้จะปิด"))
            log("remark", name, code=p.code, detail=p.detail)
            alerted = True
        health[name] = {"code": p.code, "n": n, "alerted": alerted}

    open_remarks = [f"{label[k]}: {PROBLEM_TEXT[v['code']]}" for k, v in health.items() if v.get("alerted")]
    if open_remarks:
        for e in embeds:
            if e["color"] in (COLOR["new"], COLOR["update"]) and "footer" not in e:
                e["footer"] = {"text": ("Remark ที่ยังเปิดอยู่ — " + " | ".join(open_remarks))[:1900]}

    if state_broken:
        lines = "\n".join(f"• **{k}**: {v}" for k, v in readings.items())
        embeds.insert(0, embed("remark", "⚠️ Remark: อ่านไฟล์ state ไม่ได้ — เริ่มนับใหม่",
                               f"รอบนี้บันทึกรายการที่มีอยู่โดยไม่แจ้งย้อนหลัง จึงอาจพลาดเหตุที่เกิดระหว่างที่ state เสีย\n"
                               f"ค่าที่อ่านได้รอบนี้ ({fmt_ict(now)})\n{lines}",
                               [("สาเหตุ", state_broken, False)],
                               footer="ไฟล์เดิมเก็บไว้ที่ state/state.json.corrupt เพื่อตรวจสอบภายหลัง"))
        log("state_reset", "system", detail=state_broken, readings=readings)
    elif first_run:
        lines = "\n".join(f"• **{k}**: {v}" for k, v in readings.items())
        embeds.insert(0, embed("info", "🔵 cloud-status-watch เริ่มเฝ้าระวัง",
                               f"ค่าที่อ่านได้ในรอบแรก ({fmt_ict(now)})\n{lines}"))
        log("startup", "system", readings=readings)

    # ---- ส่งก่อน แล้วค่อยบันทึก (ถ้าส่งไม่สำเร็จ รอบหน้าจะลองใหม่)
    if embeds:
        send_discord(webhook, embeds, args.dry_run)
    if args.dry_run and not args.save:
        print(f"\n[dry-run] {len(embeds)} ข้อความ, {len(logs)} บรรทัด log, ไม่บันทึก state")
        return
    state["last_run_date"] = now.astimezone(ICT).date().isoformat()
    if state_broken:
        # เก็บไฟล์ที่เสียไว้ดู (workflow จะ commit ไปพร้อม state) แล้วค่อยเขียน state ใหม่
        try:
            state_path.replace(state_path.with_name("state.json.corrupt"))
        except OSError as e:
            print(f"เก็บไฟล์ state ที่เสียไว้ไม่ได้ ({e}) — เขียน state ใหม่ทับแทน")
    write_json_atomic(state_path, state)
    if logs:
        log_path = Path(args.log_dir) / f"events-{now.astimezone(ICT):%Y-%m}.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            for row in logs:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    try:
        write_json_atomic(Path(args.state_dir) / "status.json",
                          build_status(web, recent_log_rows(args.log_dir, now), now))
    except Exception as e:      # หน้าเว็บมีปัญหาต้องไม่ทำให้การเฝ้าและการบันทึก state หยุด
        print(f"::warning::สร้าง status.json ไม่สำเร็จ ({type(e).__name__}: {e}) หน้าเว็บจะแสดงข้อมูลเดิมจนกว่าจะเก่าเกินเกณฑ์")
    print(f"ส่ง {len(embeds)} ข้อความ, บันทึก log {len(logs)} บรรทัด")


if __name__ == "__main__":
    main()
