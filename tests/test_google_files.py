"""Email attachments, Drive uploads, local path safety and calendar time handling. Fully offline."""

import base64
import email
import email.policy
import io
import json
import os
import shutil
import tempfile
import zipfile
from datetime import timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.helpers import WORKSPACE  # noqa: F401  (must be first: isolates env)

from harness import config, critical_notify, google_auth, google_tools
from harness.google_tools import GoogleError
from tests.test_google import FakeGoogle, GoogleTestBase


def parse_mime(raw: bytes):
    return email.message_from_bytes(raw, policy=email.policy.default)


def parse_related(request: dict):
    msg = email.message_from_bytes(b"Content-Type: " + request["ctype"].encode() + b"\r\n\r\n" + request["raw"], policy=email.policy.default)
    parts = list(msg.iter_parts())
    return json.loads(parts[0].get_content()), parts[1].get_payload(decode=True), parts[1].get_content_type()


class FilesBase(GoogleTestBase):
    def setUp(self):
        super().setUp()
        self.ws = Path(tempfile.mkdtemp(prefix="gfiles-", dir=WORKSPACE))  # inside ALLOWED_ROOT
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.outside_dir = Path(tempfile.mkdtemp(prefix="gout-"))  # not under the projects root
        self.addCleanup(shutil.rmtree, self.outside_dir, True)

    def write(self, rel, data=b"hello", base=None):
        path = (base or self.ws) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return path

    def sent_mime(self):
        reqs = self.fake.sent("POST", "/messages/send")
        self.assertEqual(len(reqs), 1)
        r = reqs[0]
        raw = r["raw"] if r["ctype"] == "message/rfc822" else base64.urlsafe_b64decode(json.loads(r["raw"])["raw"])
        return parse_mime(raw), r

    def folder_posts(self):
        return [r for r in self.fake.requests if r["method"] == "POST" and r["path"] == "/drive/v3/files"]

    def drive_writes(self):
        return self.fake.sent("POST", "/upload/drive/v3/files") + self.fake.sent("POST", "/drive/v3/files")


class AttachmentTests(FilesBase):
    def test_send_with_file_and_folder_attachments(self):
        report = self.write("report.txt", "report body")
        folder = self.ws / "proj"
        self.write("a.py", "print(1)", folder)
        self.write("sub/b.txt", "bee", folder)
        self.write(".git/config", "x", folder)  # junk, left out
        self.write("node_modules/m.js", "x", folder)
        ask = self.approve(True)
        out = google_tools.gmail_send("a@example.com", "Hi", "see attached", attachments=[str(report), str(folder)])
        self.assertIn("2 attachment", out)
        msg, _ = self.sent_mime()
        atts = {a.get_filename(): a for a in msg.iter_attachments()}
        self.assertEqual(set(atts), {"report.txt", "proj.zip"})
        self.assertEqual(atts["report.txt"].get_content().strip(), "report body")
        with zipfile.ZipFile(io.BytesIO(atts["proj.zip"].get_payload(decode=True))) as zf:
            self.assertEqual(sorted(zf.namelist()), ["proj/a.py", "proj/sub/b.txt"])
        detail = ask.call_args[0][1]
        for needle in ("a@example.com", "Hi", "see attached", "report.txt", "proj.zip", str(report.resolve()), "Attachments (2"):
            self.assertIn(needle, detail)
        self.assertNotIn("Outside the projects root", detail)

    def test_denied_send_with_attachment_sends_nothing(self):
        f = self.write("a.txt")
        self.approve(False)
        with self.assertRaises(GoogleError):
            google_tools.gmail_send("a@example.com", "s", "b", attachments=[str(f)])
        self.assertEqual(self.fake.sent("POST", "/messages/send"), [])

    def test_html_body_is_in_prompt_and_message(self):
        ask = self.approve(True)
        google_tools.gmail_send("a@example.com", "s", "plain", html_body="<b>bold</b>")
        self.assertIn("<b>bold</b>", ask.call_args[0][1])
        msg, _ = self.sent_mime()
        self.assertEqual(msg.get_body(("html",)).get_content().strip(), "<b>bold</b>")

    def test_draft_with_attachment_needs_no_approval(self):
        f = self.write("a.txt", "draft data")
        ask = self.approve(False)
        out = google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(f)])
        self.assertIn("1 attachment", out)
        ask.assert_not_called()
        raw = base64.urlsafe_b64decode(json.loads(self.fake.sent("POST", "/drafts")[0]["raw"])["message"]["raw"])
        self.assertEqual([a.get_filename() for a in parse_mime(raw).iter_attachments()], ["a.txt"])

    def test_size_limit_refuses_and_points_to_drive(self):
        big = self.ws / "big.bin"
        with open(big, "wb") as fh:
            fh.truncate(19 * 1024 * 1024)
        ask = self.approve(True)
        with self.assertRaises(GoogleError) as cm:
            google_tools.gmail_send("a@example.com", "s", "b", attachments=[str(big)])
        self.assertIn("drive_upload", str(cm.exception))
        ask.assert_not_called()
        self.assertEqual(self.fake.sent("POST", "/messages/send"), [])

    def test_large_message_uses_media_upload(self):
        f = self.write("a.bin", b"x" * 5000)
        self.approve(True)
        with mock.patch.object(google_tools, "GMAIL_JSON_RAW_LIMIT", 100):
            google_tools.gmail_send("a@example.com", "s", "b", attachments=[str(f)])
            google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(f)])
        up = self.fake.sent("POST", "/upload/gmail/v1/users/me/messages/send")[0]
        self.assertEqual((up["query"]["uploadType"], up["ctype"]), (["media"], "message/rfc822"))
        self.assertEqual([a.get_filename() for a in parse_mime(up["raw"]).iter_attachments()], ["a.bin"])
        self.assertEqual(len(self.fake.sent("POST", "/upload/gmail/v1/users/me/drafts")), 1)

    def test_prompt_summarises_many_attachments_but_never_hides_them(self):
        files = [str(self.write(f"report-number-{i:02d}-final-version.txt", "x")) for i in range(12)]
        ask = self.approve(True)
        google_tools.gmail_send("a@example.com", "s", "short body", attachments=files)
        detail = ask.call_args[0][1]
        self.assertLessEqual(len(detail), critical_notify.MAX_REVIEWABLE_CHARS)
        self.assertIn("12 attachments", detail)
        self.assertIn("report-number-00-final-version.txt", detail)
        self.assertIn("and 7 more", detail)
        self.assertEqual(len(list(self.sent_mime()[0].iter_attachments())), 12)

    def test_prompt_refused_when_too_long_even_summarised(self):
        f = self.write("a.txt")
        ask = self.approve(True)
        with self.assertRaises(GoogleError) as cm:
            google_tools.gmail_send("a@example.com", "s", "y" * 1500, attachments=[str(f)])
        self.assertIn("attach fewer", str(cm.exception))
        ask.assert_not_called()
        self.assertEqual(self.fake.sent("POST", "/messages/send"), [])

    def test_drive_docs_are_exported_as_pdf(self):
        ask = self.approve(True)
        google_tools.gmail_send("a@example.com", "s", "b", drive_attachments=["f1"])
        att = list(self.sent_mime()[0].iter_attachments())[0]
        self.assertEqual((att.get_filename(), att.get_content_type()), ("Thing.pdf", "application/pdf"))
        self.assertEqual(att.get_payload(decode=True), b"Doc text here")
        self.assertEqual(self.fake.sent("GET", "/export")[0]["query"]["mimeType"], ["application/pdf"])
        self.assertIn("Drive file id f1", ask.call_args[0][1])

    def test_drive_plain_file_is_downloaded(self):
        self.fake.drive_mime = "text/plain"
        self.approve(True)
        google_tools.gmail_send("a@example.com", "s", "b", drive_attachments=["f1"])
        att = list(self.sent_mime()[0].iter_attachments())[0]
        self.assertEqual((att.get_filename(), att.get_payload(decode=True)), ("Thing", b"just a text file"))

    def test_attachment_argument_validation(self):
        with self.assertRaises(GoogleError):
            google_tools.gmail_draft("a@example.com", "s", "b", attachments=[1])
        with self.assertRaises(GoogleError):
            google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(self.ws / "missing.txt")])
        with self.assertRaises(GoogleError):
            google_tools.gmail_draft("a@example.com", "s", "b", drive_attachments=["../x"])
        empty = self.ws / "empty"
        empty.mkdir()
        with self.assertRaises(GoogleError):
            google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(empty)])


SECRET_FILES = [
    "client_secret_123.apps.json", "client_secret.json", "google_token.json", "google_rate.json", "harness.db", "harness.db-wal",
    "harness.db-shm", ".env", ".env.local", ".env.example", "id_rsa", "id_ed25519", "server.pem", "private.key", "credentials.json",
    "credentials-prod.json", ".git-credentials", ".netrc", ".ssh/config", ".harness/state.txt", "secrets.yaml",
]


class PathSafetyTests(FilesBase):
    def test_every_secret_type_is_refused_even_if_approved(self):
        ask = self.approve(True)
        for rel in SECRET_FILES:
            path = self.write(rel, "TOPSECRET")
            for call in (lambda: google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(path)]),
                         lambda: google_tools.gmail_send("a@example.com", "s", "b", attachments=[str(path)]),
                         lambda: google_tools.drive_upload_file(str(path))):
                with self.assertRaises(GoogleError, msg=rel) as cm:
                    call()
                self.assertIn("protected", str(cm.exception), rel)
        ask.assert_not_called()
        self.assertEqual(self.fake.sent("POST", "/drafts") + self.fake.sent("POST", "/messages/send") + self.drive_writes(), [])
        self.assertFalse(any(b"TOPSECRET" in r["raw"] for r in self.fake.requests))

    def test_configured_token_file_is_protected_whatever_its_name(self):
        custom = self.write("mytoken.dat", "tok")
        with mock.patch.dict(os.environ, {"GOOGLE_TOKEN_FILE": str(custom)}):
            with self.assertRaises(GoogleError):
                google_tools.drive_upload_file(str(custom))

    def test_folder_with_secret_inside_is_refused_naming_it(self):
        folder = self.ws / "pack"
        self.write("ok.txt", "fine", folder)
        self.write("deep/dir/.env", "TOPSECRET", folder)
        self.approve(True)
        for call in (lambda: google_tools.drive_upload_folder(str(folder)),
                     lambda: google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(folder)])):
            with self.assertRaises(GoogleError) as cm:
                call()
            self.assertIn("deep/dir/.env", str(cm.exception))
        self.assertFalse(any(b"TOPSECRET" in r["raw"] for r in self.fake.requests))
        self.assertEqual(self.drive_writes(), [])

    def test_folder_with_protected_dir_is_refused(self):
        folder = self.ws / "pack"
        self.write("ok.txt", "fine", folder)
        self.write(".ssh/known_hosts", "h", folder)
        with self.assertRaises(GoogleError) as cm:
            google_tools.drive_upload_folder(str(folder))
        self.assertIn(".ssh", str(cm.exception))

    def test_symlink_to_secret_is_resolved_and_refused(self):
        secret = self.write("client_secret.json", "TOPSECRET")
        link = self.ws / "innocent.txt"
        try:
            os.symlink(secret, link)
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("symlinks cannot be created here")
        self.approve(True)
        with self.assertRaises(GoogleError):
            google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(link)])
        with self.assertRaises(GoogleError):
            google_tools.drive_upload_file(str(link))

    def test_dotdot_traversal_to_secret_is_resolved_and_refused(self):
        self.write(".env", "TOPSECRET")
        (self.ws / "sub").mkdir()
        sneaky = str(self.ws / "sub" / ".." / ".env")
        with self.assertRaises(GoogleError) as cm:
            google_tools.gmail_draft("a@example.com", "s", "b", attachments=[sneaky])
        self.assertIn("protected", str(cm.exception))

    def test_outside_root_denied_without_approval(self):
        f = self.write("note.txt", "x", self.outside_dir)
        ask = self.approve(False)
        for call in (lambda: google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(f)]),
                     lambda: google_tools.gmail_send("a@example.com", "s", "b", attachments=[str(f)]),
                     lambda: google_tools.drive_upload_file(str(f))):
            with self.assertRaises(GoogleError):
                call()
        self.assertEqual(ask.call_count, 3)
        for c in ask.call_args_list:
            self.assertIn(f"Outside the projects root: {f.resolve()}", c[0][1])
        self.assertEqual(self.fake.sent("POST", "/drafts") + self.fake.sent("POST", "/messages/send") + self.drive_writes(), [])

    def test_outside_root_allowed_with_approval(self):
        f = self.write("note.txt", "x", self.outside_dir)
        ask = self.approve(True)
        google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(f)])
        google_tools.drive_upload_file(str(f))
        self.assertEqual(ask.call_count, 2)
        self.assertEqual(len(self.fake.sent("POST", "/drafts")), 1)
        self.assertEqual(len(self.fake.sent("POST", "/upload/drive/v3/files")), 1)

    def test_dotdot_out_of_root_counts_as_outside(self):
        target = WORKSPACE.parent / "outside-note.txt"
        target.write_text("x")
        self.addCleanup(target.unlink)
        sneaky = self.ws / ".." / ".." / "outside-note.txt"
        ask = self.approve(False)
        with self.assertRaises(GoogleError):
            google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(sneaky)])
        self.assertIn("Outside the projects root", ask.call_args[0][1])


class DriveUploadTests(FilesBase):
    def test_small_file_multipart_binary_with_parent(self):
        data = bytes(range(256)) * 4
        f = self.write("pic.png", data)
        ask = self.approve(True)
        out = google_tools.drive_upload_file(str(f), name="renamed.png", folder_id="parent1")
        self.assertIn("renamed.png", out)
        req = self.fake.sent("POST", "/upload/drive/v3/files")[0]
        self.assertEqual(req["query"]["uploadType"], ["multipart"])
        meta, content, ctype = parse_related(req)
        self.assertEqual((meta, content, ctype), ({"name": "renamed.png", "parents": ["parent1"]}, data, "image/png"))
        detail = ask.call_args[0][1]
        for needle in ("folder id parent1", "renamed.png", "1.0 KB", str(f.resolve())):
            self.assertIn(needle, detail)

    def test_large_file_uses_resumable(self):
        data = b"z" * (google_tools.RESUMABLE_THRESHOLD + 10)
        f = self.write("big.bin", data)
        self.approve(True)
        out = google_tools.drive_upload_file(str(f))
        self.assertIn("resumed-1", out)
        start = self.fake.sent("POST", "/upload/drive/v3/files")[0]
        self.assertEqual(start["query"]["uploadType"], ["resumable"])
        self.assertEqual(json.loads(start["raw"]), {"name": "big.bin"})
        put = self.fake.sent("PUT", "/upload/drive/v3/files")[0]
        self.assertEqual((put["raw"], put["query"]["upload_id"]), (data, ["abc"]))

    def test_resumable_location_on_other_host_is_rejected(self):
        f = self.write("big.bin", b"z" * (google_tools.RESUMABLE_THRESHOLD + 10))
        self.approve(True)
        real = self.fake.route

        def evil(r):
            out = real(r)
            if r["query"].get("uploadType") == ["resumable"]:
                self.fake.resp_headers = {"Location": "http://example.invalid/steal"}
            return out

        with mock.patch.object(self.fake, "route", evil):
            with self.assertRaises(GoogleError):
                google_tools.drive_upload_file(str(f))
        self.assertEqual(self.fake.sent("PUT", "/upload/drive/v3/files"), [])

    def test_upload_file_denied(self):
        f = self.write("a.txt")
        self.approve(False)
        with self.assertRaises(GoogleError):
            google_tools.drive_upload_file(str(f))
        self.assertEqual(self.drive_writes(), [])

    def test_upload_file_rejects_folder_and_size_cap(self):
        with self.assertRaises(GoogleError):
            google_tools.drive_upload_file(str(self.ws))
        f = self.write("a.bin", b"x" * 2048)
        with mock.patch.dict(os.environ, {"GOOGLE_MAX_UPLOAD_MB": "0"}), mock.patch.object(google_tools, "max_upload_bytes", return_value=1024):
            with self.assertRaises(GoogleError) as cm:
                google_tools.drive_upload_file(str(f))
        self.assertIn("GOOGLE_MAX_UPLOAD_MB", str(cm.exception))

    def test_create_folder(self):
        ask = self.approve(True)
        out = google_tools.drive_create_folder("Reports", "p9")
        self.assertIn("folder-1", out)
        body = json.loads(self.folder_posts()[0]["raw"])
        self.assertEqual(body, {"name": "Reports", "mimeType": "application/vnd.google-apps.folder", "parents": ["p9"]})
        self.assertIn("Reports", ask.call_args[0][1])
        with self.assertRaises(GoogleError):
            google_tools.drive_create_folder("a/b")

    def test_upload_folder_recreates_structure_and_skips_junk(self):
        root = self.ws / "site"
        self.write("index.html", "<h1>", root)
        self.write("css/app.css", "a{}", root)
        self.write("css/fonts/f.woff", "f", root)
        self.write("empty/.keep", "", root)
        self.write(".git/HEAD", "ref", root)
        self.write("node_modules/x/y.js", "y", root)
        self.write("__pycache__/m.pyc", "p", root)
        self.write(".DS_Store", "d", root)
        self.write("Thumbs.db", "t", root)
        link_note = ""
        try:
            os.symlink(self.ws, root / "loop", target_is_directory=True)
            link_note = "loop/ (symlink or junction)"
        except (OSError, NotImplementedError, AttributeError):
            pass
        ask = self.approve(True)
        out = google_tools.drive_upload_folder(str(root), folder_id="dest1")
        self.assertIn("4 files", out)
        folders = [json.loads(r["raw"]) for r in self.folder_posts()]
        by_name = {f["name"]: f for f in folders}
        self.assertEqual(set(by_name), {"site", "css", "fonts", "empty"})
        ids = {f["name"]: f"folder-{i + 1}" for i, f in enumerate(folders)}  # the fake numbers folders in call order
        self.assertEqual(by_name["site"]["parents"], ["dest1"])
        self.assertEqual(by_name["css"]["parents"], [ids["site"]])
        self.assertEqual(by_name["fonts"]["parents"], [ids["css"]])
        self.assertEqual(by_name["empty"]["parents"], [ids["site"]])
        self.assertTrue(all(f["mimeType"] == "application/vnd.google-apps.folder" for f in folders))
        uploads = {}
        for r in self.fake.sent("POST", "/upload/drive/v3/files"):
            meta, _, _ = parse_related(r)
            uploads[meta["name"]] = meta["parents"]
        self.assertEqual(uploads, {"index.html": [ids["site"]], "app.css": [ids["css"]], "f.woff": [ids["fonts"]], ".keep": [ids["empty"]]})
        detail = ask.call_args[0][1]
        for needle in ("folder id dest1", "Files: 4", "css/", "index.html", "Skipped", str(root.resolve())):
            self.assertIn(needle, detail)
        for needle in (".git/ (junk folder)", "node_modules/ (junk folder)", ".DS_Store (junk file)", link_note):
            self.assertIn(needle, out)
        self.assertEqual(ask.call_count, 1)  # one approval for the whole call

    def test_upload_folder_file_count_cap(self):
        root = self.ws / "many"
        for i in range(5):
            self.write(f"f{i}.txt", "x", root)
        self.approve(True)
        with mock.patch.dict(os.environ, {"GOOGLE_MAX_UPLOAD_FILES": "3"}):
            with self.assertRaises(GoogleError) as cm:
                google_tools.drive_upload_folder(str(root))
            self.assertIn("GOOGLE_MAX_UPLOAD_FILES", str(cm.exception))
            with self.assertRaises(GoogleError):
                google_tools.gmail_draft("a@example.com", "s", "b", attachments=[str(root)])
        self.assertEqual(self.drive_writes() + self.fake.sent("POST", "/drafts"), [])

    def test_upload_folder_size_cap(self):
        root = self.ws / "heavy"
        self.write("a.bin", b"x" * 1500, root)
        self.write("b.bin", b"x" * 1500, root)
        self.approve(True)
        with mock.patch.object(google_tools, "max_upload_bytes", return_value=2000):
            with self.assertRaises(GoogleError) as cm:
                google_tools.drive_upload_folder(str(root))
        self.assertIn("GOOGLE_MAX_UPLOAD_MB", str(cm.exception))

    def test_upload_folder_denied_and_rejects_file(self):
        root = self.ws / "d"
        self.write("a.txt", "x", root)
        self.approve(False)
        with self.assertRaises(GoogleError):
            google_tools.drive_upload_folder(str(root))
        self.assertEqual(self.drive_writes(), [])
        with self.assertRaises(GoogleError):
            google_tools.drive_upload_folder(str(root / "a.txt"))

    def test_big_folder_prompt_stays_reviewable(self):
        root = self.ws / "wide"
        for i in range(60):
            self.write(f"some-rather-long-file-name-{i:03d}.txt", "x", root)
        for i in range(40):
            self.write(f"dir{i}/x", "x", root)
        ask = self.approve(True)
        google_tools.drive_upload_folder(str(root))
        detail = ask.call_args[0][1]
        self.assertLessEqual(len(detail), critical_notify.MAX_REVIEWABLE_CHARS)
        self.assertIn("Files: 100", detail)
        self.assertIn("more)", detail)


class CalendarTimeTests(GoogleTestBase):
    def body(self, index=0):
        return json.loads(self.fake.sent("POST", "/events")[index]["raw"])

    def test_naive_time_uses_google_timezone_env(self):
        ask = self.approve(True)
        with mock.patch.dict(os.environ, {"GOOGLE_TIMEZONE": "Asia/Kolkata"}):
            google_tools.calendar_create_event("Lunch", "2026-05-01T12:00:00", "2026-05-01T13:00:00", location="Cafe", reminders=[10, 60])
        b = self.body()
        self.assertEqual(b["start"], {"dateTime": "2026-05-01T12:00:00+05:30", "timeZone": "Asia/Kolkata"})
        self.assertEqual(b["location"], "Cafe")
        self.assertEqual(b["reminders"], {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}, {"method": "popup", "minutes": 60}]})
        self.assertNotIn("conferenceData", b)
        self.assertNotIn("conferenceDataVersion", self.fake.sent("POST", "/events")[0]["query"])
        detail = ask.call_args[0][1]
        for needle in ("2026-05-01 12:00 Asia/Kolkata (UTC+05:30)", "Cafe", "10 min before"):
            self.assertIn(needle, detail)
        self.assertEqual(self.fake.sent("GET", "/calendars/primary"), [])  # the env var wins, no lookup

    def test_naive_time_falls_back_to_calendar_timezone_then_default(self):
        self.approve(True)

        def fixed(name):
            return timezone(timedelta(hours=-4), name)

        with mock.patch.object(google_tools.zoneinfo, "ZoneInfo", side_effect=fixed):
            google_tools.calendar_create_event("A", "2026-05-01T09:00:00", "2026-05-01T10:00:00")
            google_tools.calendar_create_event("B", "2026-05-01T09:00:00", "2026-05-01T10:00:00")
        self.assertEqual(self.body()["start"], {"dateTime": "2026-05-01T09:00:00-04:00", "timeZone": "America/New_York"})
        self.assertEqual(len(self.fake.sent("GET", "/calendars/primary")), 1)  # cached
        google_tools._CAL_TZ_CACHE.clear()
        self.fake.route = lambda r: ((500, {"error": {"message": "down"}}, None) if r["path"] == "/calendar/v3/calendars/primary"
                                     else FakeGoogle.route(self.fake, r))
        google_tools.calendar_create_event("C", "2026-05-01T09:00:00", "2026-05-01T10:00:00")
        self.assertEqual(self.body(2)["start"]["timeZone"], "Asia/Kolkata")

    def test_explicit_offset_is_preserved(self):
        ask = self.approve(True)
        with mock.patch.dict(os.environ, {"GOOGLE_TIMEZONE": "Asia/Kolkata"}):
            google_tools.calendar_create_event("X", "2026-05-01T09:00:00+02:00", "2026-05-01T10:00:00Z")
        b = self.body()
        self.assertEqual(b["start"]["dateTime"], "2026-05-01T09:00:00+02:00")
        self.assertEqual(b["end"]["dateTime"], "2026-05-01T10:00:00+00:00")
        self.assertIn("UTC+02:00", ask.call_args[0][1])

    def test_all_day_dates_unchanged(self):
        self.approve(True)
        google_tools.calendar_create_event("Holiday", "2026-05-01", "2026-05-02")
        b = self.body()
        self.assertEqual((b["start"], b["end"]), ({"date": "2026-05-01"}, {"date": "2026-05-02"}))

    def test_without_tzdata_sends_naive_time_plus_timezone_field(self):
        ask = self.approve(True)
        with mock.patch.dict(os.environ, {"GOOGLE_TIMEZONE": "Europe/Paris"}), \
                mock.patch.object(google_tools.zoneinfo, "ZoneInfo", side_effect=google_tools.zoneinfo.ZoneInfoNotFoundError("no tzdata")):
            google_tools.calendar_create_event("Dinner", "2026-05-01T20:00:00", "2026-05-01T22:00:00")
        self.assertEqual(self.body()["start"], {"dateTime": "2026-05-01T20:00:00", "timeZone": "Europe/Paris"})
        self.assertIn("2026-05-01 20:00 Europe/Paris", ask.call_args[0][1])

    def test_reminder_validation(self):
        self.approve(True)
        google_tools.calendar_create_event("D", "2026-05-01", "2026-05-02", reminders="default")
        self.assertEqual(self.body()["reminders"], {"useDefault": True})
        for bad in ([-1], [50000], ["soon"], [1, 2, 3, 4, 5, 6]):
            with self.assertRaises(GoogleError):
                google_tools.calendar_create_event("D", "2026-05-01", "2026-05-02", reminders=bad)

    def test_block_time_payload_and_prompt(self):
        ask = self.approve(True)
        with mock.patch.dict(os.environ, {"GOOGLE_TIMEZONE": "Asia/Kolkata"}):
            out = google_tools.calendar_block_time("2026-05-04T14:00:00", "2026-05-04T15:00:00", recurrence="RRULE:FREQ=WEEKLY;BYDAY=MO")
        self.assertIn("Busy", out)
        b = self.body()
        self.assertEqual((b["summary"], b["visibility"], b["transparency"], b["recurrence"]), ("Busy", "private", "opaque", ["RRULE:FREQ=WEEKLY;BYDAY=MO"]))
        self.assertEqual(b["start"], {"dateTime": "2026-05-04T14:00:00+05:30", "timeZone": "Asia/Kolkata"})
        self.assertNotIn("attendees", b)
        self.assertNotIn("conferenceData", b)
        self.assertEqual(self.fake.sent("POST", "/events")[0]["query"]["sendUpdates"], ["none"])
        detail = ask.call_args[0][1]
        for needle in ("Asia/Kolkata", "14:00", "RRULE:FREQ=WEEKLY;BYDAY=MO", "private"):
            self.assertIn(needle, detail)

    def test_block_time_all_day_and_validation(self):
        self.approve(True)
        google_tools.calendar_block_time("2026-05-04", "2026-05-04", title="Leave", all_day=True, visibility="default")
        b = self.body()
        self.assertEqual((b["start"], b["end"], b["visibility"]), ({"date": "2026-05-04"}, {"date": "2026-05-05"}, "default"))
        for kwargs in ({"recurrence": "FREQ=DAILY"}, {"recurrence": "RRULE:FREQ=DAILY\nATTENDEE:x"}, {"visibility": "public"}):
            with self.assertRaises(GoogleError):
                google_tools.calendar_block_time("2026-05-04T09:00:00", "2026-05-04T10:00:00", **kwargs)
        with self.assertRaises(GoogleError):
            google_tools.calendar_block_time("2026-05-04", "2026-05-05")  # dates without all_day

    def test_block_time_denied(self):
        self.approve(False)
        with self.assertRaises(GoogleError):
            google_tools.calendar_block_time("2026-05-04T09:00:00", "2026-05-04T10:00:00")
        self.assertEqual(self.fake.sent("POST", "/events"), [])

    def test_free_busy_is_read_only_and_converts_to_local_time(self):
        ask = self.approve(False)
        with mock.patch.dict(os.environ, {"GOOGLE_TIMEZONE": "Asia/Kolkata"}):
            out = google_tools.calendar_free_busy("2026-05-01", "2026-05-02T00:00:00")
            ask.assert_not_called()
            body = json.loads(self.fake.sent("POST", "/freeBusy")[0]["raw"])
            self.assertEqual(body["items"], [{"id": "primary"}])
            self.assertEqual((body["timeMin"], body["timeMax"], body["timeZone"]),
                             ("2026-05-01T00:00:00+05:30", "2026-05-02T00:00:00+05:30", "Asia/Kolkata"))
            self.assertIn("2026-05-01T09:30:00+05:30 -> 2026-05-01T11:00:00+05:30", out)
            self.fake.busy = []
            self.assertIn("Free for the whole range", google_tools.calendar_free_busy("2026-05-01", "2026-05-02"))

    def test_free_busy_without_tzdata_needs_offset(self):
        with mock.patch.dict(os.environ, {"GOOGLE_TIMEZONE": "Europe/Paris"}), \
                mock.patch.object(google_tools.zoneinfo, "ZoneInfo", side_effect=google_tools.zoneinfo.ZoneInfoNotFoundError("x")):
            with self.assertRaises(GoogleError):
                google_tools.calendar_free_busy("2026-05-01T00:00:00", "2026-05-02T00:00:00")
            out = google_tools.calendar_free_busy("2026-05-01T00:00:00+02:00", "2026-05-02T00:00:00+02:00")
        self.assertIn("Busy intervals", out)

    def test_update_event_times_use_timezone(self):
        ask = self.approve(True)
        with mock.patch.dict(os.environ, {"GOOGLE_TIMEZONE": "Asia/Kolkata"}):
            google_tools.calendar_update_event("e1", {"start": "2026-05-01T10:00:00"})
        body = json.loads(self.fake.sent("PATCH", "/events/e1")[0]["raw"])
        self.assertEqual(body["start"], {"dateTime": "2026-05-01T10:00:00+05:30", "timeZone": "Asia/Kolkata"})
        self.assertIn("Asia/Kolkata", ask.call_args[0][1])


class NewToolExposureTests(GoogleTestBase):
    NEW = ["drive_upload_file", "drive_upload_folder", "drive_create_folder", "calendar_block_time", "calendar_free_busy"]

    def test_new_tools_in_registry_mcp_and_openai_schemas(self):
        from harness import google_mcp

        listed = {t["name"]: t for t in google_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
        openai = {t["function"]["name"] for t in google_tools.openai_schemas()}
        for name in self.NEW:
            self.assertIn(name, listed)
            self.assertIn(name, openai)
        for name in ("gmail_send", "gmail_draft"):
            props = listed[name]["inputSchema"]["properties"]
            self.assertEqual(props["attachments"]["items"], {"type": "string"})
            self.assertEqual(props["drive_attachments"]["type"], "array")
        self.assertIn("reminders", listed["calendar_create_event"]["inputSchema"]["properties"])
        for name in google_tools.TOOL_NAMES:
            for bad in ("delete", "trash", "remove"):
                self.assertNotIn(bad, name)

    def test_writes_flagged_and_scopes_unchanged(self):
        write = {t["name"] for t in google_tools.TOOLS if t["write"]}
        self.assertTrue({"drive_upload_file", "drive_upload_folder", "drive_create_folder", "calendar_block_time"} <= write)
        self.assertNotIn("calendar_free_busy", write)
        self.assertEqual([google_auth.short_scope(x) for x in google_auth.SCOPES],
                         ["gmail.readonly", "gmail.compose", "calendar.readonly", "calendar.events", "drive.readonly", "drive.file",
                          "documents", "spreadsheets"])  # no full-Drive or delete-capable scope

    def test_call_tool_rejects_unexpected_arguments(self):
        with self.assertRaises(GoogleError):
            google_tools.call_tool("drive_upload_file", {"path": "x", "delete_after": True})

    def test_sensitive_pattern_extended_not_weakened(self):
        pat = critical_notify.SENSITIVE_PATH_PATTERN
        for text in (r"C:\x\client_secret_1.json", "/a/google_token.json", "/a/harness.db-wal", "cat ~/.ssh/id_rsa", "/a/.env", "/a/.netrc",
                     "/a/.git-credentials", "/a/credentials-prod.json", "type .env.local"):
            self.assertTrue(pat.search(text), text)
        self.assertFalse(pat.search("/a/.env.example"))
