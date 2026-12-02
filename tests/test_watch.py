#!/usr/bin/env python3
"""ชุดทดสอบของ cloud-status-watch — Python standard library ล้วน ไม่ต้องติดตั้งอะไรเพิ่ม

รันจาก root ของ repo:
    python3 -m unittest discover -s tests -v

ไฟล์ตัวอย่างจริง (ตัดมาแล้ว) อยู่ใน tests/fixtures/ จึงใช้เป็นชุดข้อมูลสำหรับรันมือได้ด้วย:
    python3 watch.py --dry-run --fixtures tests/fixtures
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watch  # noqa: E402

UTC = timezone.utc
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def fixture(name):
    return (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")


# ------------------------------------------------------------------ ตัวช่วยสร้างข้อมูลตัวอย่าง
def ms_message(title="", impact="", current="", final="", next_by="", start="", end="", extra=""):
    """ประกอบประกาศของ Microsoft ในรูปแบบ "Label : ข้อความ" ตามที่หน้าสถานะใช้จริง"""
    rows = [("Title", title), ("User impact", impact), ("Current status", current), ("Final status", final),
            ("Next update by", next_by), ("Start time", start), ("End time", end), ("More info", extra)]
    return " ".join(f"{label} : {value}" for label, value in rows if value)


def ms_json(status="Available", updated="2026-12-03T00:00:00Z", title="", message="", raw_id="MO1"):
    return json.dumps({"Id": raw_id, "Status": status, "LastUpdatedTime": updated,
                       "AuthoredDateTime": updated, "Title": title, "Message": message}, ensure_ascii=False)


def rss_item(title="", link="https://example.invalid/i", guid="", pub="Wed, 02 Dec 2026 23:00:00 +0000",
             desc="", status=None):
    parts = [f"<title>{title}</title>", f"<link>{link}</link>"]
    if guid:
        parts.append(f"<guid>{guid}</guid>")
    if pub:
        parts.append(f"<pubDate>{pub}</pubDate>")
    if desc:
        parts.append(f"<description><![CDATA[{desc}]]></description>")
    if status is not None:
        parts.append(f"<status>{status}</status>")
    return "<item>" + "".join(parts) + "</item>"


def rss(*items, channel_extra=""):
    return ('<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
            f"<title>feed</title><link>https://example.invalid</link>{channel_extra}"
            + "".join(items) + "</channel></rss>")


def consumer_json(services):
    rows = [{"ServiceDisplayName": name, "Status": status, "LastUpdatedTime": "2026-12-03T00:00:00Z",
             "Title": "", "Message": ""} for name, status in services]
    return json.dumps({"Services": rows}, ensure_ascii=False)


def claude_item(guid, title, label, pub, text="Something happened.", updates=1):
    blocks = f"<p><small>{pub}</small><br><strong>{label}</strong> - {text}</p>"
    for n in range(updates - 1):   # ประกาศจริงเรียง update ใหม่สุดก่อน
        blocks += f"<p><small>{pub}</small><br><strong>Update</strong> - earlier update {n + 1}</p>"
    return rss_item(title=title, link=f"https://status.claude.com/incidents/{guid}", guid=f"https://status.claude.com/incidents/{guid}",
                    pub=pub, desc=blocks)


def upenn_entry(id="MO1000001", title="Users may be unable to send email", status="serviceDegradation",
                svc="Exchange Online", feature="E-Mail", cls="incident",
                start="Wed Dec 2 20:12:32 2026 UTC (Wed Dec 2 15:12:32 2026 EST)",
                end="", updated="Wed Dec 2 20:59:20 2026 UTC (Wed Dec 2 15:59:20 2026 EST)",
                next_update="Mon Dec 7 19:00:00 2026 UTC (Mon Dec 7 14:00:00 2026 EST)",
                impact="Users may be unable to send email.",
                current="We are reviewing the affected infrastructure.",
                final="", next_by="Monday, December 7, 2026, at 7:00 PM UTC", root="A change was deployed."):
    """หนึ่งรายการในหน้า UPenn ตามลำดับเดียวกับหน้าจริง (Status, Start/End, Service, ... Description)"""
    return (f"{id} - {title} Status: {status} Start Time: {start} "
            f"End Time: {end or 'Not ended yet'} "
            f"Service: {svc} Feature Group: {feature} Components Classification: {cls} "
            f"Last Updated: {updated} Root Cause: {root} Next Update: {next_update} Details "
            f"Time: {updated} Description: Title : {title} User impact : {impact} "
            f"Current status : {current} Final status : {final} Next update by : {next_by} "
            f"Time: {updated} More info : none")


def upenn_page(*entries):
    return "<html><body>" + "".join(f"<p>{e}</p>" for e in entries) + "</body></html>"


# ------------------------------------------------------------------ เวลาและข้อความ
class TimeTest(unittest.TestCase):
    def test_parse_dt_accepts_iso_with_z(self):
        self.assertEqual(watch.parse_dt("2026-12-03T04:05:06Z"), datetime(2026, 12, 3, 4, 5, 6, tzinfo=UTC))

    def test_parse_dt_accepts_offset_and_naive(self):
        self.assertEqual(watch.parse_dt("2026-12-03T06:05:06+02:00"), datetime(2026, 12, 3, 4, 5, 6, tzinfo=UTC))
        naive = watch.parse_dt("2026-12-03T04:05:06")
        self.assertEqual(naive, datetime(2026, 12, 3, 4, 5, 6, tzinfo=UTC))
        self.assertEqual(watch.iso(naive), "2026-12-03T04:05:06+00:00")   # เวลาที่ไม่มีโซนถือเป็น UTC

    def test_parse_dt_accepts_rfc2822(self):
        self.assertEqual(watch.parse_dt("Wed, 02 Dec 2026 23:04:00 +0000"),
                         datetime(2026, 12, 2, 23, 4, tzinfo=UTC))

    def test_parse_dt_returns_none_for_garbage(self):
        for value in ("", None, "yesterday", "2026-13-45T99:99:99Z", "not a date"):
            with self.subTest(value=value):
                self.assertIsNone(watch.parse_dt(value))

    def test_iso_is_utc_seconds(self):
        dt = datetime(2026, 12, 3, 6, 5, 6, 999999, tzinfo=timezone(timedelta(hours=2)))
        self.assertEqual(watch.iso(dt), "2026-12-03T04:05:06+00:00")
        self.assertIsNone(watch.iso(None))

    def test_fmt_ict_uses_thai_month_and_buddhist_year(self):
        self.assertEqual(watch.fmt_ict(datetime(2026, 12, 3, 0, 5, tzinfo=UTC)),
                         "3 ธ.ค. 2569 07:05 น. (UTC+7)")
        self.assertEqual(watch.fmt_ict(None), "ไม่ระบุ")


class TextTest(unittest.TestCase):
    def test_clean_strips_tags_and_entities(self):
        self.assertEqual(watch.clean("<p>Hello&nbsp;<b>world</b> &amp; friends</p>"), "Hello world & friends")

    def test_clean_collapses_whitespace(self):
        self.assertEqual(watch.clean("a\n\t  b\r\n c"), "a b c")

    def test_clean_truncates_within_limit(self):
        for limit in (10, 25, 500):
            with self.subTest(limit=limit):
                out = watch.clean("x" * 1000, limit)
                self.assertLessEqual(len(out), limit)
                self.assertTrue(out.endswith("…"))

    def test_clean_handles_none(self):
        self.assertEqual(watch.clean(None), "")

    def test_clip_sentence_keeps_short_text(self):
        self.assertEqual(watch.clip_sentence("short text.", 50), "short text.")

    def test_clip_sentence_ends_at_sentence_boundary(self):
        text = "First sentence is here. Second sentence is much longer than the limit allows."
        out = watch.clip_sentence(text, 40)
        self.assertLessEqual(len(out), 40)
        self.assertTrue(out.startswith("First sentence is here."))

    def test_clip_sentence_falls_back_to_word_boundary(self):
        text = "aaaa bbbb cccc dddd eeee ffff gggg hhhh iiii jjjj"
        out = watch.clip_sentence(text, 20)
        self.assertLessEqual(len(out), 20)
        self.assertTrue(out.endswith("…"))
        self.assertNotIn("  ", out)

    def test_clip_sentence_never_exceeds_limit(self):
        text = ("We are investigating an issue. " * 40) + "no punctuation tail at all here"
        for limit in range(30, 260, 7):
            with self.subTest(limit=limit):
                self.assertLessEqual(len(watch.clip_sentence(text, limit)), limit)

    def test_first_sentence(self):
        self.assertEqual(watch.first_sentence("One. Two."), "One")
        self.assertEqual(watch.first_sentence("No terminator here"), "No terminator here")
        self.assertEqual(watch.first_sentence(""), "")


class MessageTest(unittest.TestCase):
    def test_split_message_reads_every_label(self):
        text = ms_message(title="T", impact="I", current="C", final="F", next_by="N", start="S", end="E")
        parts = watch.split_message(text)
        self.assertEqual(parts, {"impact": "I", "current": "C", "final": "F", "next": "N", "start": "S", "end": "E"})

    def test_post_fields_prefers_explicit_title(self):
        self.assertEqual(watch.post_fields("Real title", ms_message(impact="Impact text."))["title"], "Real title")

    def test_post_fields_falls_back_to_user_impact(self):
        self.assertEqual(watch.post_fields("", ms_message(impact="Users are affected. More."))["title"],
                         "Users are affected")

    def test_post_fields_falls_back_to_body_sentence(self):
        # ไม่มีทั้ง Title และ User impact: เดิมหัวข้อว่างเปล่า (เห็นจริงใน log 2026-11-13)
        body = "We are investigating an issue affecting Exchange Online. Next update soon."
        self.assertEqual(watch.post_fields("", body)["title"],
                         "We are investigating an issue affecting Exchange Online")

    def test_post_fields_empty_message_has_empty_title(self):
        self.assertEqual(watch.post_fields("", "")["title"], "")

    def test_post_fields_summary_prefers_current_then_final(self):
        self.assertEqual(watch.post_fields("", ms_message(current="C", final="F"))["summary"], "C")
        self.assertEqual(watch.post_fields("", ms_message(final="F"))["summary"], "F")
        # ไม่มีทั้ง Current และ Final จึงใช้เนื้อความทั้งก้อน (ตาม docstring ของ post_fields)
        self.assertEqual(watch.post_fields("", ms_message(impact="I"))["summary"], "User impact : I")

    def test_post_fields_clips_long_summary(self):
        out = watch.post_fields("", ms_message(current="word " * 900))
        self.assertLessEqual(len(out["summary"]), watch.SUMMARY_LIMIT)

    def test_period_field_only_when_times_present(self):
        rec = {"start": "Friday, November 13, 2026, at 10:00 AM UTC",
               "end": "Friday, November 13, 2026, at 12:00 PM UTC"}
        fields = watch.period_field(rec)
        self.assertEqual(len(fields), 1)
        name, value, inline = fields[0]
        self.assertEqual(name, "ช่วงเวลาของเหตุ (ตามประกาศ)")
        self.assertIn("เริ่ม", value)
        self.assertIn("สิ้นสุด", value)
        self.assertFalse(inline)
        self.assertEqual(watch.period_field({}), [])

    def test_parse_when_handles_microsoft_format(self):
        self.assertEqual(watch.parse_when("Next update by : Monday, December 7, 2026, at 7:00 PM UTC"),
                         datetime(2026, 12, 7, 19, 0, tzinfo=UTC))
        self.assertIsNone(watch.parse_when("soon"))
        self.assertIsNone(watch.parse_when(None))

    def test_fmt_next_falls_back_to_source_text(self):
        self.assertEqual(watch.fmt_next("tomorrow-ish"), "tomorrow-ish")
        self.assertEqual(watch.fmt_next(""), "ไม่ระบุ")
        self.assertTrue(watch.fmt_next("Monday, December 7, 2026, at 7:00 PM UTC").endswith("(UTC+7)"))


class StatusTest(unittest.TestCase):
    def test_is_ok_normalises_spelling(self):
        for value in ("Operational", "Service Restored", "serviceRestored", "Resolved", "OK", "Post Incident Review Published"):
            with self.subTest(value=value):
                self.assertTrue(watch.is_ok(value))
        for value in ("Investigating", "Service degradation", "ServiceDegradation", "", None):
            with self.subTest(value=value):
                self.assertFalse(watch.is_ok(value))

    def test_freshness_silent_when_data_is_current(self):
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
        self.assertIsNone(watch.freshness(now, now - timedelta(hours=1), "", None))
        self.assertIsNone(watch.freshness(now, now - timedelta(hours=1),
                                         "Monday, December 7, 2026, at 7:00 PM UTC", None))

    def test_freshness_reports_overdue_and_stale(self):
        now = datetime(2026, 12, 7, 20, 30, tzinfo=UTC)
        code, detail = watch.freshness(now, now - timedelta(hours=7),
                                      "Monday, December 7, 2026, at 7:00 PM UTC", None)
        self.assertEqual(code, "overdue")
        self.assertIn("update ล่าสุด", detail)
        self.assertIn("นัด update ถัดไป", detail)
        code, _ = watch.freshness(now, now - timedelta(hours=7), "", None)
        self.assertEqual(code, "stale")

    def test_freshness_keeps_previous_code_when_still_true(self):
        now = datetime(2026, 12, 7, 20, 30, tzinfo=UTC)
        code, _ = watch.freshness(now, now - timedelta(hours=7),
                                 "Monday, December 7, 2026, at 7:00 PM UTC", "stale")
        self.assertEqual(code, "stale")


class RssTest(unittest.TestCase):
    def test_reads_items(self):
        items = watch.rss_items(rss(rss_item(title="A", guid="g1", desc="<p>x &amp; y</p>"),
                                    rss_item(title="B")))
        self.assertEqual([i["title"] for i in items], ["A", "B"])
        self.assertEqual(items[0]["guid"], "g1")
        self.assertEqual(items[1]["guid"], "https://example.invalid/iB")  # link + title เมื่อไม่มี guid
        self.assertIn("x &amp; y", items[0]["desc"])

    def test_tolerates_bom(self):
        text = "\ufeff\n" + rss(rss_item(title="A", guid="g1"))
        self.assertEqual(len(watch.rss_items(text)), 1)

    def test_malformed_xml_is_a_parse_problem(self):
        with self.assertRaises(watch.Problem) as ctx:
            watch.rss_items("<rss><channel>")
        self.assertEqual(ctx.exception.code, "parse")

    def test_non_rss_document_is_a_shape_problem(self):
        with self.assertRaises(watch.Problem) as ctx:
            watch.rss_items('<feed xmlns="http://www.w3.org/2005/Atom"><entry/></feed>')
        self.assertEqual(ctx.exception.code, "shape")


class ReaderTest(unittest.TestCase):
    def test_read_ms_json_from_fixture_dir(self):
        out = watch.read_ms_json(fixture("ms_json"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "Service degradation")
        self.assertTrue(out["title"].startswith("Sample:"))
        self.assertIn("Next update", out["summary"])

    def test_read_ms_json_accepts_a_single_object(self):
        out = watch.read_ms_json(ms_json(status="Service degradation", title="Mail is down",
                                         message=ms_message(current="Working on it.")))
        self.assertFalse(out["ok"])
        self.assertEqual(out["title"], "Mail is down")
        self.assertEqual(out["summary"], "Working on it.")

    def test_read_ms_json_empty_list_is_quiet(self):
        out = watch.read_ms_json("[]")
        self.assertTrue(out["ok"])
        self.assertEqual(out["title"], "")

    def test_read_ms_json_list_prefers_the_active_post(self):
        # รายการแรกปิดแล้ว รายการที่สองยังเปิดอยู่: เดิมหยิบรายการแรกแล้วสรุปว่า "ปกติ"
        payload = json.dumps([
            {"Status": "Available", "LastUpdatedTime": "2026-12-03T00:00:00Z", "Title": "Old", "Message": ""},
            {"Status": "Service degradation", "LastUpdatedTime": "2026-12-03T00:30:00Z", "Title": "New", "Message": ""},
        ])
        out = watch.read_ms_json(payload)
        self.assertFalse(out["ok"])
        self.assertEqual(out["title"], "New")

    def test_read_ms_json_list_picks_newest_active(self):
        payload = json.dumps([
            {"Status": "Service degradation", "LastUpdatedTime": "2026-12-03T00:00:00Z", "Title": "Older"},
            {"Status": "Service degradation", "LastUpdatedTime": "2026-12-03T01:00:00Z", "Title": "Newer"},
        ])
        self.assertEqual(watch.read_ms_json(payload)["title"], "Newer")

    def test_read_ms_json_requires_status(self):
        with self.assertRaises(watch.Problem) as ctx:
            watch.read_ms_json('{"Title": "no status"}')
        self.assertEqual(ctx.exception.code, "shape")
        with self.assertRaises(watch.Problem) as ctx:
            watch.read_ms_json('[{"Title": "no status"}]')
        self.assertEqual(ctx.exception.code, "shape")

    def test_read_ms_json_broken_json_is_a_parse_problem(self):
        with self.assertRaises(watch.Problem) as ctx:
            watch.read_ms_json("{not json")
        self.assertEqual(ctx.exception.code, "parse")

    def test_read_ms_rss_reads_active_item(self):
        payload = rss(rss_item(title="Microsoft Admin Center", status="Service degradation",
                              desc=ms_message(impact="Mail is slow.", current="Engineers are on it.")))
        out = watch.read_ms_rss(payload)
        self.assertFalse(out["ok"])
        self.assertEqual(out["title"], "Mail is slow")
        self.assertEqual(out["summary"], "Engineers are on it.")

    def test_read_ms_rss_from_fixture_dir(self):
        out = watch.read_ms_rss(fixture("ms_rss"))
        self.assertFalse(out["ok"])
        self.assertTrue(out["title"].startswith("Sample:"))

    def test_read_ms_rss_needs_status_or_it_is_a_shape_problem(self):
        with self.assertRaises(watch.Problem) as ctx:
            watch.read_ms_rss(rss(rss_item(title="A", desc="no labels")))
        self.assertEqual(ctx.exception.code, "shape")

    def test_read_ms_rss_empty_channel_is_quiet(self):
        self.assertTrue(watch.read_ms_rss(rss())["ok"])

    def test_read_consumer_fixture_simulates_a_server_error(self):
        # ธรรมเนียมของชุดตัวอย่าง: ไฟล์ที่มีข้อความ HTTP xxx คือจำลองว่าดึงข้อมูลไม่สำเร็จ
        with self.assertRaises(watch.Problem) as ctx:
            watch.read_consumer(fixture("ms_consumer"))
        self.assertEqual(ctx.exception.code, "parse")

    def test_read_consumer_skips_rows_without_status(self):
        payload = json.dumps([{"ServiceDisplayName": "A", "Status": "Operational"},
                              {"ServiceDisplayName": "B", "Title": "no status"}])
        self.assertEqual(list(watch.read_consumer(payload)), ["A"])

    def test_read_consumer_without_services_is_a_shape_problem(self):
        with self.assertRaises(watch.Problem) as ctx:
            watch.read_consumer("[]")
        self.assertEqual(ctx.exception.code, "shape")

    def test_read_claude_marks_open_and_closed(self):
        payload = rss(claude_item("abc", "Something is broken", "Investigating",
                                  "Wed, 02 Dec 2026 10:00:00 +0000"),
                      claude_item("def", "Something was broken", "Resolved",
                                  "Wed, 02 Dec 2026 09:00:00 +0000", updates=3))
        out = {i["title"]: i for i in watch.read_claude(payload)}
        self.assertFalse(out["Something is broken"]["done"])
        self.assertTrue(out["Something was broken"]["done"])
        self.assertEqual(out["Something was broken"]["updates"], 3)
        self.assertEqual(out["Something is broken"]["label"], "Investigating")

    def test_read_claude_without_status_label_is_a_shape_problem(self):
        with self.assertRaises(watch.Problem) as ctx:
            watch.read_claude(rss(rss_item(title="A", desc="<p>plain text</p>")))
        self.assertEqual(ctx.exception.code, "shape")

    def test_aws_parts_splits_service_and_region(self):
        cases = {
            "https://status.aws.amazon.com/#EC2-us-east-1_1700000000": ("EC2", "us-east-1"),
            "https://status.aws.amazon.com/#multipleservices-ap-southeast-2_1700000000": ("multipleservices", "ap-southeast-2"),
            "https://status.aws.amazon.com/#S3-us-gov-west-1_1700000000": ("S3", "us-gov-west-1"),
            "https://status.aws.amazon.com/#RDS-cn-north-1_1700000000": ("RDS", "cn-north-1"),
            "https://status.aws.amazon.com/#Route53_1700000000": ("Route53", "global"),
            "https://status.aws.amazon.com/#weird-guid": ("weird-guid", "global"),
        }
        for guid, expected in cases.items():
            with self.subTest(guid=guid):
                self.assertEqual(watch.aws_parts(guid), expected)

    def test_read_upenn_from_fixture_dir(self):
        entries = watch.read_upenn(fixture("upenn"))
        self.assertGreater(len(entries), 50)
        entry = entries["MO1550821"]
        self.assertEqual(entry["svc"], "Microsoft 365 suite")
        self.assertEqual(entry["cls"], "incident")
        self.assertTrue(watch.is_ok(entry["status"]))
        self.assertTrue(entry["title"].startswith("Users may be unable to connect"))
        self.assertIsNotNone(entry["upd"])
        self.assertEqual(watch.find_incident_id(fixture("upenn"), entry["title"]), "MO1550821")

    def test_read_upenn_without_incidents_is_a_shape_problem(self):
        with self.assertRaises(watch.Problem) as ctx:
            watch.read_upenn("<html><body>no incidents here</body></html>")
        self.assertEqual(ctx.exception.code, "shape")

    def test_upenn_dt_parses_and_rejects(self):
        self.assertEqual(watch.upenn_dt("Sat Nov 14 04:17:52 2026 UTC (Sat Nov 14 13:17:52 2026 EST)"),
                         datetime(2026, 11, 14, 4, 17, 52, tzinfo=UTC))
        self.assertIsNone(watch.upenn_dt("Not ended yet"))
        self.assertIsNone(watch.upenn_dt(None))

    def test_find_incident_id_matches_title(self):
        page = upenn_page(
            upenn_entry(id="EX1234567", title="Somebody else's incident"),
            upenn_entry(id="MO7654321", title="Users may be unable to send email"),
        )
        self.assertEqual(watch.find_incident_id(page, "Users may be unable to send email"), "MO7654321")
        self.assertIsNone(watch.find_incident_id(page, "a title that is not on the page"))
        self.assertIsNone(watch.find_incident_id(page, ""))

    def test_upenn_view_shows_next_update_for_open_incident(self):
        entry = watch.read_upenn(upenn_page(upenn_entry()))["MO1000001"]
        body, extra = watch.upenn_view(entry)
        self.assertIn("reviewing", body)
        self.assertEqual(len(extra), 1)
        self.assertEqual(extra[0][0], "Update ถัดไป (ตามประกาศ)")
        self.assertIn("(UTC+7)", extra[0][1])

    def test_upenn_view_shows_period_for_closed_incident(self):
        entry = watch.read_upenn(upenn_page(upenn_entry(
            status="serviceRestored", final="The issue is fixed.",
            end="Wed Dec 2 21:00:00 2026 UTC (Wed Dec 2 16:00:00 2026 EST)")))["MO1000001"]
        body, extra = watch.upenn_view(entry)
        self.assertEqual(body, "The issue is fixed.")
        self.assertEqual(len(extra), 1)
        self.assertEqual(extra[0][0], "ช่วงเวลาของเหตุ (ตามประกาศ)")


class DiscordTest(unittest.TestCase):
    def test_embed_caps_long_values(self):
        e = watch.embed("new", "t" * 400, "d" * 9000, [("n" * 300, "v" * 5000, True)], footer="f" * 5000)
        self.assertEqual(len(e["title"]), 250)
        self.assertEqual(len(e["description"]), 3500)
        self.assertEqual(len(e["fields"][0]["name"]), 256)    # Discord จำกัดชื่อ field ไว้ 256
        self.assertEqual(len(e["fields"][0]["value"]), 1000)
        self.assertEqual(len(e["footer"]["text"]), 1900)

    def test_embed_uses_dash_for_empty_field(self):
        self.assertEqual(watch.embed("info", "t", fields=[("a", "", False)])["fields"][0]["value"], "-")

    def test_embed_size_counts_every_part(self):
        e = watch.embed("info", "abc", "defg", [("h", "ij", False)], footer="klm")
        self.assertEqual(watch.embed_size(e), 3 + 4 + 1 + 2 + 3)

    def test_batches_caps_embeds_per_message(self):
        embeds = [watch.embed("info", f"t{i}", "x") for i in range(23)]
        sizes = [len(batch) for batch in watch.batches(embeds)]
        self.assertEqual(sizes, [10, 10, 3])

    def test_batches_splits_by_size(self):
        embeds = [watch.embed("info", "t", "d" * 3400) for _ in range(3)]
        batches = list(watch.batches(embeds))
        self.assertGreater(len(batches), 1)
        for batch in batches:
            self.assertLessEqual(sum(watch.embed_size(e) for e in batch), watch.DISCORD_MAX_CHARS)

    def test_batches_keeps_an_oversized_embed_alone(self):
        big = watch.embed("info", "t", "d" * 3500, [("n", "v" * 1000, False)] * 4)
        batches = list(watch.batches([big, watch.embed("info", "small")]))
        self.assertEqual(len(batches[0]), 1)
        self.assertIs(batches[0][0], big)


class StateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="csw-state-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / "state.json"

    def test_missing_file_is_an_empty_state(self):
        self.assertEqual(watch.load_state(self.path), ({}, None))

    def test_broken_file_is_reported_and_does_not_raise(self):
        for text in ('{"aws": {"seen": [', "[]", "null", '"text"', ""):
            with self.subTest(text=text):
                self.path.write_text(text, encoding="utf-8")
                state, problem = watch.load_state(self.path)
                self.assertEqual(state, {})
                self.assertIsNotNone(problem, msg=f"{text!r} should be reported")

    def test_valid_state_round_trips(self):
        watch.save_state(self.path, {"b": 1, "a": "ไทย"})
        self.assertEqual(watch.load_state(self.path), ({"b": 1, "a": "ไทย"}, None))

    def test_save_state_leaves_no_temp_file(self):
        watch.save_state(self.path, {"a": 1})
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["state.json"])

    def test_save_state_creates_parent_directories(self):
        nested = self.tmp / "a" / "b" / "state.json"
        watch.save_state(nested, {"a": 1})
        self.assertTrue(nested.exists())

    def test_save_state_keeps_the_previous_file_when_writing_fails(self):
        watch.save_state(self.path, {"good": True})
        with mock.patch("watch.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                watch.save_state(self.path, {"good": False})
        self.assertEqual(watch.load_state(self.path)[0], {"good": True})


class StatusCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="csw-status-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / "state.json"
        self.now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    def capture(self, path=None, now=None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = watch.print_status(path or self.path, now or self.now)
        return code, buf.getvalue()

    def test_missing_state_exits_non_zero(self):
        code, out = self.capture()
        self.assertEqual(code, 1)
        self.assertIn("ไม่พบไฟล์ state", out)

    def test_corrupt_state_exits_non_zero(self):
        self.path.write_text("{broken", encoding="utf-8")
        code, out = self.capture()
        self.assertEqual(code, 1)
        self.assertIn("อ่านไฟล์ state ไม่ได้", out)

    def test_prints_last_run_and_readings(self):
        watch.save_state(self.path, {
            "last_run": {"at": "2026-12-03T11:30:00+00:00",
                         "readings": {"Microsoft 365": "ปกติ"}},
            "health": {"azure": {"code": "http_error", "n": 2, "alerted": True}},
        })
        code, out = self.capture()
        self.assertEqual(code, 0)
        self.assertIn("รอบล่าสุด: 3 ธ.ค. 2569 18:30 น. (UTC+7) — 30 นาทีที่แล้ว", out)
        self.assertIn("• Microsoft 365: ปกติ", out)
        self.assertIn("Remark ที่เปิดอยู่", out)
        self.assertIn("Azure Status", out)

    def test_state_without_last_run_says_so(self):
        watch.save_state(self.path, {"ms365": {"active": False}})
        code, out = self.capture()
        self.assertEqual(code, 0)
        self.assertIn("ไม่มีข้อมูล", out)

    def test_main_status_flag_needs_no_webhook(self):
        watch.save_state(self.path, {"last_run": {"at": "2026-12-03T11:30:00+00:00", "readings": {}}})
        env = {k: v for k, v in os.environ.items() if k != "DISCORD_WEBHOOK_URL"}
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "argv", ["watch.py", "--status", "--state-dir", str(self.tmp)]), \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                watch.main()
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("รอบล่าสุด", buf.getvalue())


# ------------------------------------------------------------------ เดินระบบจริงด้วย fixture
class PipelineTest(unittest.TestCase):
    """รัน watch.main() จริงกับไฟล์ตัวอย่างในโฟลเดอร์ชั่วคราว (ไม่แตะเน็ตและไม่ส่ง Discord)"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="csw-run-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fx = self.tmp / "fixtures"
        self.sd = self.tmp / "state"
        self.ld = self.tmp / "logs"
        self.files = {
            "ms_json": ms_json("Available"),
            "ms_rss": rss(rss_item(title="Microsoft Admin Center", status="Available",
                                   desc="This site is updated when service issues are preventing administrators.")),
            "ms_consumer": consumer_json([("Exchange Online", "Operational"), ("Microsoft Teams", "Operational")]),
            "azure": rss(),
            "aws": rss(),
            "claude": rss(),
            "upenn": upenn_page(upenn_entry(id="MO1000001", title="An incident from last week",
                                            status="serviceRestored", final="Fixed last week.")),
        }

    # -- helpers
    def write_fixtures(self):
        self.fx.mkdir(parents=True, exist_ok=True)
        for name, text in self.files.items():
            (self.fx / f"{name}.txt").write_text(text, encoding="utf-8")

    def run_watch(self, when="2026-12-03T00:01:00Z", save=True, env=None):
        self.write_fixtures()
        argv = ["watch.py", "--dry-run", "--fixtures", str(self.fx), "--state-dir", str(self.sd),
                "--log-dir", str(self.ld), "--now", when]
        if save:
            argv.append("--save")
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, env or {}, clear=False):
            with contextlib.redirect_stdout(buf):
                watch.main()
        return buf.getvalue()

    def state(self):
        return json.loads((self.sd / "state.json").read_text(encoding="utf-8"))

    def log_rows(self):
        rows = []
        for path in sorted(self.ld.glob("*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rows.append(json.loads(line))
        return rows

    # -- ระบบเริ่มต้น
    def test_first_run_seeds_without_alerting_history(self):
        out = self.run_watch()
        self.assertIn("cloud-status-watch เริ่มเฝ้าระวัง", out)
        self.assertNotIn("พบ incident ใหม่", out)
        self.assertNotIn("พบประกาศใหม่", out)
        state = self.state()
        for key in ("aws", "azure", "claude", "upenn_feed", "ms365", "ms_consumer", "last_run"):
            self.assertIn(key, state)
        self.assertIn("Microsoft 365", state["last_run"]["readings"])
        self.assertEqual(self.log_rows()[0]["type"], "startup")

    def test_dry_run_without_save_writes_nothing(self):
        out = self.run_watch(save=False)
        self.assertIn("[dry-run]", out)
        self.assertFalse((self.sd / "state.json").exists())

    def test_second_quiet_run_prints_nothing(self):
        self.run_watch()
        out = self.run_watch(when="2026-12-03T00:02:00Z")
        self.assertNotIn("--- [", out)
        self.assertIn("ส่ง 0 ข้อความ", out)

    def test_state_file_is_valid_json_with_newline(self):
        self.run_watch()
        raw = (self.sd / "state.json").read_text(encoding="utf-8")
        self.assertTrue(raw.endswith("\n"))
        self.assertIsInstance(json.loads(raw), dict)

    def test_shipped_fixtures_run_end_to_end(self):
        # คำสั่งที่ README แนะนำต้องรันได้จริงกับชุดตัวอย่างที่ commit ไว้
        buf = io.StringIO()
        argv = ["watch.py", "--dry-run", "--fixtures", str(FIXTURES), "--state-dir", str(self.sd),
                "--log-dir", str(self.ld), "--now", "2026-12-03T00:01:00Z"]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
            watch.main()
        out = buf.getvalue()
        self.assertIn("cloud-status-watch เริ่มเฝ้าระวัง", out)
        self.assertIn("Microsoft 365", out)
        self.assertFalse((self.sd / "state.json").exists())     # ไม่ได้ส่ง --save

    # -- Microsoft 365 (JSON + RSS รวมเป็นเหตุการณ์เดียว)
    def test_new_incident_alerts_with_title_and_incident_id(self):
        self.run_watch()
        self.files["ms_json"] = ms_json("Service degradation", "2026-12-03T00:05:00Z",
                                        "Users may be unable to send email",
                                        ms_message(current="We are deploying a fix."))
        self.files["ms_rss"] = rss(rss_item(title="Microsoft Admin Center", status="Service degradation",
                                            pub="Thu, 03 Dec 2026 00:05:00 +0000",
                                            desc=ms_message(current="We are deploying a fix.")))
        self.files["upenn"] = upenn_page(upenn_entry(id="MO7654321",
                                                     title="Users may be unable to send email"))
        out = self.run_watch(when="2026-12-03T00:05:30Z")
        self.assertIn("🔴 Microsoft 365: พบ incident ใหม่", out)
        self.assertIn("Users may be unable to send email", out)
        self.assertIn("Incident ID: MO7654321", out)
        self.assertNotIn("เทียบ JSON กับ RSS", out)   # สองช่องทางลงเวลาใกล้กัน จึงไม่ควรมี remark
        self.assertTrue(self.state()["ms365"]["active"])
        self.assertEqual(self.state()["ms365"]["incident_id"], "MO7654321")

    def test_new_incident_without_title_uses_first_body_sentence(self):
        self.run_watch()
        self.files["ms_json"] = ms_json("Service degradation", "2026-12-03T00:05:00Z", "",
                                        "We are investigating an issue affecting Exchange Online.")
        out = self.run_watch(when="2026-12-03T00:05:30Z")
        self.assertIn("We are investigating an issue affecting Exchange Online", out)
        self.assertNotIn("(ต้นทางไม่ระบุหัวข้อ)", out)

    def test_update_and_then_resolved(self):
        self.run_watch()
        self.files["ms_json"] = ms_json("Service degradation", "2026-12-03T00:05:00Z", "Mail is slow",
                                        ms_message(current="Investigating."))
        self.run_watch(when="2026-12-03T00:05:30Z")
        self.files["ms_json"] = ms_json("Service degradation", "2026-12-03T00:20:00Z", "Mail is slow",
                                        ms_message(current="Fix is rolling out."))
        out = self.run_watch(when="2026-12-03T00:20:30Z")
        self.assertIn("🟠 Microsoft 365: มี update", out)
        self.assertIn("Fix is rolling out", out)

        self.files["ms_json"] = ms_json("Available", "2026-12-03T00:40:00Z")
        self.files["ms_rss"] = rss(rss_item(title="Microsoft Admin Center", status="Available",
                                           pub="Wed, 02 Dec 2026 23:40:00 +0000"))
        out = self.run_watch(when="2026-12-03T00:40:30Z")
        self.assertIn("🟢 Microsoft 365: กลับสู่สถานะปกติ", out)
        self.assertIn("Mail is slow", out)
        self.assertFalse(self.state()["ms365"]["active"])

    def test_json_rss_status_mismatch_is_remarked(self):
        self.run_watch()
        self.files["ms_json"] = ms_json("Service degradation", "2026-12-03T00:05:00Z", "Mail is slow",
                                        ms_message(current="Investigating."))
        self.files["ms_rss"] = rss(rss_item(title="Microsoft Admin Center", status="Available",
                                            desc=ms_message(current="Everything is fine.")))
        out = self.run_watch(when="2026-12-03T00:05:30Z")
        self.assertIn("⚠️ Remark: Microsoft 365 (เทียบ JSON กับ RSS)", out)
        self.assertIn("ไม่ตรงกัน", out)

    def test_stale_incident_is_remarked_and_cleared(self):
        self.run_watch()
        self.files["ms_json"] = ms_json("Service degradation", "2026-12-03T00:00:00Z", "Mail is slow",
                                        ms_message(current="Investigating."))
        self.run_watch(when="2026-12-03T00:05:30Z")
        # ไม่มี update เกิน STALE_HOURS
        out = self.run_watch(when="2026-12-03T09:00:00Z")
        self.assertIn("⚠️ Remark: Microsoft 365 (ความสดของข้อมูล)", out)
        self.assertIn("ข้อมูลอาจค้าง", out)
        self.assertTrue(self.state()["health"]["ms_stale"]["alerted"])

    # -- Microsoft 365 consumer
    def test_consumer_degradation_and_recovery(self):
        self.run_watch()
        self.files["ms_consumer"] = consumer_json([("Exchange Online", "Service degradation"),
                                                  ("Microsoft Teams", "Operational")])
        out = self.run_watch(when="2026-12-03T00:02:00Z")
        self.assertIn("🔴 Microsoft consumer: Exchange Online", out)
        self.assertEqual(self.state()["ms_consumer"]["Exchange Online"], "Service degradation")

        self.files["ms_consumer"] = consumer_json([("Exchange Online", "Operational"),
                                                  ("Microsoft Teams", "Operational")])
        out = self.run_watch(when="2026-12-03T00:03:00Z")
        self.assertIn("🟢 Microsoft consumer: Exchange Online", out)
        self.assertEqual(self.state()["ms_consumer"]["Exchange Online"], "Operational")

    # -- Azure
    def test_azure_item_appears_and_is_removed(self):
        self.run_watch()
        self.files["azure"] = rss(rss_item(title="Storage latency in West Europe", guid="az-1",
                                           desc="Storage is slow."))
        out = self.run_watch(when="2026-12-03T00:02:00Z")
        self.assertIn("🔴 Azure: พบประกาศใหม่", out)
        self.assertIn("Storage latency in West Europe", out)
        self.files["azure"] = rss()
        out = self.run_watch(when="2026-12-03T00:03:00Z")
        self.assertIn("🟢 Azure: ประกาศถูกถอดออกจาก feed", out)

    # -- AWS
    def test_aws_alerts_only_for_new_items(self):
        self.files["aws"] = rss(rss_item(title="Service disruption: Increased Error Rates",
                                        guid="https://status.aws.amazon.com/#EC2-us-east-1_1700000001",
                                        pub="Wed, 02 Dec 2026 22:00:00 +0000"))
        self.run_watch()
        self.files["aws"] = rss(
            rss_item(title="Service disruption: Increased Error Rates",
                     guid="https://status.aws.amazon.com/#EC2-us-east-1_1700000001",
                     pub="Wed, 02 Dec 2026 22:00:00 +0000"),
            rss_item(title="Service impact: Increased Connectivity Issues",
                     guid="https://status.aws.amazon.com/#RDS-eu-west-1_1700000002",
                     pub="Wed, 02 Dec 2026 23:30:00 +0000"))
        out = self.run_watch(when="2026-12-03T00:02:00Z")
        self.assertIn("🔴 AWS: RDS (eu-west-1)", out)
        self.assertNotIn("EC2 (us-east-1)", out)

    def test_aws_old_items_are_logged_but_not_sent(self):
        self.run_watch()
        self.files["aws"] = rss(rss_item(title="Old news", guid="https://status.aws.amazon.com/#S3-us-east-1_1600000000",
                                        pub="Wed, 02 Dec 2026 00:00:00 +0000"))
        out = self.run_watch(when="2026-12-03T02:00:00Z")
        self.assertNotIn("🔴 AWS", out)
        rows = [r for r in self.log_rows() if r.get("skip_reason") == "old"]
        self.assertTrue(rows)

    def test_aws_filter_limits_regions(self):
        self.run_watch()
        self.files["aws"] = rss(
            rss_item(title="Service disruption in eu-west-1", guid="https://status.aws.amazon.com/#EC2-eu-west-1_1700000003",
                     pub="Wed, 02 Dec 2026 23:30:00 +0000"),
            rss_item(title="Service disruption in us-east-1", guid="https://status.aws.amazon.com/#EC2-us-east-1_1700000004",
                     pub="Wed, 02 Dec 2026 23:30:00 +0000"))
        out = self.run_watch(when="2026-12-03T00:02:00Z", env={"AWS_ALERT_FILTER": "eu-west-1"})
        self.assertIn("eu-west-1", out)
        self.assertNotIn("us-east-1", out)

    # -- Claude
    def test_claude_new_and_resolved_incident(self):
        self.files["claude"] = rss(claude_item("aaa", "Old incident", "Resolved",
                                              "Wed, 02 Dec 2026 20:00:00 +0000"))
        self.run_watch()
        self.files["claude"] = rss(claude_item("bbb", "Elevated errors for Claude", "Investigating",
                                               "Wed, 02 Dec 2026 23:40:00 +0000"))
        out = self.run_watch(when="2026-12-03T00:02:00Z")
        self.assertIn("🔴 Claude: พบ incident ใหม่", out)
        self.assertIn("Elevated errors for Claude", out)

        self.files["claude"] = rss(claude_item("bbb", "Elevated errors for Claude", "Resolved",
                                               "Wed, 02 Dec 2026 23:55:00 +0000", updates=3))
        out = self.run_watch(when="2026-12-03T00:03:00Z")
        self.assertIn("🟢 Claude: incident ปิดแล้ว", out)

    # -- UPenn admin center
    def test_upenn_watched_incident_lifecycle(self):
        self.run_watch()
        self.files["upenn"] = upenn_page(
            upenn_entry(id="MO2000002", title="Users are seeing intermittent connection failures", svc="Exchange Online"),
            upenn_entry(id="MO3000003", title="Advisory: something for Copilot", svc="Microsoft 365 Copilot (Microsoft 365)",
                        cls="advisory"),
        )
        out = self.run_watch(when="2026-12-03T00:02:00Z")
        self.assertIn("🔴 Microsoft 365 (admin center): พบ incident ใหม่", out)
        self.assertIn("MO2000002", out)
        self.assertNotIn("MO3000003", out)
        self.assertTrue(any(r.get("skip_reason") == "filtered" for r in self.log_rows()))

        self.files["upenn"] = upenn_page(
            upenn_entry(id="MO2000002", title="Users are seeing intermittent connection failures",
                        svc="Exchange Online", status="serviceRestored", final="The issue is resolved.",
                        end="Wed Dec 2 22:00:00 2026 UTC (Wed Dec 2 17:00:00 2026 EST)"))
        out = self.run_watch(when="2026-12-03T00:03:00Z")
        self.assertIn("🟢 Microsoft 365 (admin center): ปิดเหตุแล้ว", out)
        self.assertIn("The issue is resolved", out)

    def test_upenn_readings_are_reported(self):
        out = self.run_watch()
        self.assertIn("admin center", out)

    # -- Remark lifecycle
    def test_remark_after_two_failures_then_cleared(self):
        self.run_watch()
        self.files["azure"] = "HTTP 503\n"
        out = self.run_watch(when="2026-12-03T00:02:00Z")
        self.assertNotIn("Remark: Azure Status", out)          # ต้องล้มติดกัน 2 รอบ
        out = self.run_watch(when="2026-12-03T00:03:00Z")
        self.assertIn("⚠️ Remark: Azure Status", out)
        self.assertIn("HTTP 503", out)
        self.assertTrue(self.state()["health"]["azure"]["alerted"])

        self.files["azure"] = rss()
        out = self.run_watch(when="2026-12-03T00:04:00Z")
        self.assertIn("🟢 Remark ปิด: Azure Status", out)
        self.assertNotIn("azure", self.state()["health"])

    def test_parse_failure_is_a_remark_immediately(self):
        self.run_watch()
        self.files["claude"] = "<rss><channel>"
        out = self.run_watch(when="2026-12-03T00:02:00Z")
        self.assertIn("⚠️ Remark: Claude Status", out)
        self.assertIn("อ่านข้อมูลไม่ได้", out)

    def test_open_remark_is_appended_to_new_alerts(self):
        self.run_watch()
        self.files["claude"] = "<rss><channel>"
        self.run_watch(when="2026-12-03T00:02:00Z")
        self.files["azure"] = rss(rss_item(title="Storage latency", guid="az-1", desc="slow"))
        out = self.run_watch(when="2026-12-03T00:03:00Z")
        self.assertIn("Remark ที่ยังเปิดอยู่", out)

    # -- state พัง
    def test_corrupt_state_is_quarantined_and_the_run_continues(self):
        self.run_watch()
        (self.sd / "state.json").write_text('{"aws": {"seen": [', encoding="utf-8")
        out = self.run_watch(when="2026-12-03T00:02:00Z")
        self.assertIn("⚠️ Remark: ไฟล์ state", out)
        self.assertTrue((self.sd / "state.json.corrupt").exists())
        self.assertIsInstance(self.state(), dict)
        self.assertIn("aws", self.state())

    def test_state_that_is_not_an_object_is_quarantined(self):
        self.sd.mkdir(parents=True, exist_ok=True)
        (self.sd / "state.json").write_text("[]", encoding="utf-8")
        out = self.run_watch()
        self.assertIn("ไม่ใช่ JSON object", out)
        self.assertIsInstance(self.state(), dict)

    # -- CLI
    def test_invalid_now_is_a_usage_error(self):
        with mock.patch.object(sys, "argv", ["watch.py", "--dry-run", "--now", "yesterday",
                                            "--state-dir", str(self.sd)]), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as ctx:
                watch.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--now", err.getvalue())

    def test_missing_webhook_is_refused_without_dry_run(self):
        argv = ["watch.py", "--state-dir", str(self.sd)]
        env = {k: v for k, v in os.environ.items() if k != "DISCORD_WEBHOOK_URL"}
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(SystemExit) as ctx:
                watch.main()
        self.assertIn("DISCORD_WEBHOOK_URL", str(ctx.exception.code))

    def test_missing_fixture_is_reported_not_crashed(self):
        self.run_watch()
        del self.files["aws"]
        (self.fx / "aws.txt").unlink()
        self.run_watch(when="2026-12-03T00:02:00Z")
        out = self.run_watch(when="2026-12-03T00:03:00Z")
        self.assertIn("⚠️ Remark: AWS Health", out)
        self.assertIn("ไม่มีไฟล์ fixture", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
