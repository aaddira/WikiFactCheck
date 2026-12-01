"""i18n regression tests. Run from the project root: python -m unittest tests.test_i18n -v

Covers: catalog consistency, every referenced key exists, no English leaking into rendered Arabic
pages (and no Arabic into English ones), RTL attributes, account language defaults, and that each
email is rendered entirely in one language.
"""
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Isolated sqlite DB + Arabic UI on, before main is imported.
_tmp = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
os.environ["ARABIC_UI_ENABLED"] = "true"
os.environ["SCHEDULER_ENABLED"] = "false"
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_EMAILS", "admin@example.com")

from i18n import catalog  # noqa: E402

ARABIC = re.compile(r"[؀-ۿ]")
# Latin words that legitimately appear inside Arabic pages (brand, proper nouns, example inputs).
LATIN_ALLOWED = {"wikifactcheck", "wikipedia", "admin", "login", "mywikiusername", "your", "email", "example", "com"}


def visible_text(html):
    attrs = " ".join(re.findall(r'(?:placeholder|title|aria-label|alt)="([^"]*)"', html))
    html = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", html)
    html = re.sub(r"(?s)<!--.*?-->", " ", html)
    text = re.sub(r"<[^>]+>", " ", html)
    return f"{text} {attrs}"


class CatalogTests(unittest.TestCase):
    def test_catalogs_consistent(self):
        self.assertEqual(catalog.validate_catalogs(), [])

    def test_script_purity(self):
        self.assertEqual(catalog.check_script_purity(), [])

    def test_plural_arabic(self):
        got = [str(catalog.plural("unit.day", n, "ar")) for n in (0, 1, 2, 3, 10, 11, 99, 100)]
        self.assertEqual(got, ["0 يوم", "يوم واحد", "يومان", "3 أيام", "10 أيام", "11 يومًا", "99 يومًا", "100 يوم"])

    def test_no_fallback_between_languages(self):
        with self.assertRaises(catalog.MissingTranslation):
            catalog.translate("does.not.exist", "ar")

    def test_all_referenced_keys_exist(self):
        keys = set()
        files = list(ROOT.glob("templates/*.html")) + list(ROOT.glob("*.py")) + list(ROOT.glob("static/js/*.js"))
        for path in files:
            text = path.read_text(encoding="utf-8", errors="replace")
            keys |= set(re.findall(r"""\bt[n]?\(\s*['"]([a-z_]+(?:\.[a-z_0-9]+)+)['"]""", text))
            keys |= set(re.findall(r"""\btr\(\s*['"]([a-z_]+(?:\.[a-z_0-9]+)+)['"]""", text))
            keys |= set(re.findall(r"""i18n\(\s*['"]([a-z_]+(?:\.[a-z_0-9]+)+)['"]""", text))
        en = catalog.load_catalogs()["en"]
        missing = sorted(k for k in keys if k not in en and not any(x.startswith(k + ".") for x in en))
        self.assertEqual(missing, [])


class ClientKeyTests(unittest.TestCase):
    """Keys used from JavaScript must live in a namespace that is shipped to the browser."""

    def test_js_keys_are_shipped(self):
        files = list(ROOT.glob("templates/*.html")) + list(ROOT.glob("static/js/*.js"))
        bad = set()
        for path in files:
            text = path.read_text(encoding="utf-8", errors="replace")
            for key in re.findall(r"""i18n(?:Plural)?\(\s*['"]([a-z_]+(?:\.[a-z_0-9]+)+)['"]""", text):
                if not key.startswith(catalog.JS_PREFIXES):
                    bad.add((path.name, key))
        self.assertEqual(sorted(bad), [], "JS uses keys that are not shipped to the browser (rename into js.*)")

    def test_labels_and_plurals_reach_the_browser(self):
        shipped = catalog.js_catalog("ar")
        self.assertIn("label.mixed", shipped)
        self.assertIn("js.annotations.few", shipped)


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        cls.main = main
        main.app.config.update(TESTING=True)
        with main.app.app_context():
            main.db.create_all()

    def client(self, lang=None):
        c = self.main.app.test_client()
        if lang:
            c.set_cookie("lang", lang)
        return c

    def test_english_default_has_no_arabic(self):
        for path in ("/", "/login", "/register", "/resend-confirmation", "/forgot-username"):
            html = self.client().get(path).get_data(as_text=True)
            self.assertIn('lang="en" dir="ltr"', html, path)
            self.assertFalse(ARABIC.search(visible_text(html).replace("العربية", "")), f"Arabic leaked into EN {path}")

    def test_arabic_pages_rtl_and_no_english_leak(self):
        for path in ("/", "/login", "/register", "/resend-confirmation", "/forgot-username"):
            html = self.client("ar").get(path).get_data(as_text=True)
            self.assertIn('lang="ar" dir="rtl"', html, path)
            words = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", visible_text(html))}
            leaked = sorted(words - LATIN_ALLOWED - {"english"})
            self.assertEqual(leaked, [], f"English words leaked into AR {path}: {leaked}")

    def test_arabic_labels_follow_terminology(self):
        html = self.client("ar").get("/").get_data(as_text=True)
        for term in ("مصدر صحيح", "مصدر غير صحيح", "تدقيق المصادر"):
            self.assertIn(term, html)

    def test_label_values_stay_english(self):
        html = self.client("ar").get("/").get_data(as_text=True)
        self.assertIn('value="Supported"', html)
        self.assertIn('value="Not Supported"', html)

    def test_switcher_and_safe_redirect(self):
        c = self.client()
        r = c.get("/set-language/ar?next=/login")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/login"))
        self.assertIn("lang=ar", r.headers["Set-Cookie"])
        self.assertEqual(c.get("/set-language/ar?next=//evil.com").headers["Location"], "/")
        self.assertEqual(c.get("/set-language/ar?next=https://evil.com").headers["Location"], "/")
        self.assertEqual(c.get("/set-language/fr").status_code, 400)

    def test_unconverted_pages_not_in_translated_set(self):
        from i18n.web import TRANSLATED_ENDPOINTS
        self.assertNotIn("admin_page", TRANSLATED_ENDPOINTS)  # admin stays English

    def test_disabled_flag_serves_english_only(self):
        app = self.main.app
        app.config["ARABIC_UI_ENABLED"] = False
        try:
            html = self.client("ar").get("/login").get_data(as_text=True)
            self.assertIn('lang="en" dir="ltr"', html)
            self.assertNotIn("lang-switch", html)
        finally:
            app.config["ARABIC_UI_ENABLED"] = True

    def test_register_language_defaults(self):
        main = self.main
        sent = {}
        orig = main.send_confirmation_email
        main.send_confirmation_email = lambda user, token, url, app=None, **kw: sent.update(lang=user.email_language)
        try:
            c = self.client("ar")
            r = c.post("/register", data={"email": "ar.user@example.com", "wiki_username": "مستخدم"})
            self.assertEqual(r.status_code, 200)
            with main.app.app_context():
                u = main.User.query.filter_by(email="ar.user@example.com").first()
                self.assertEqual((u.language, u.email_language), ("ar", "ar"))
            self.assertEqual(sent["lang"], "ar")
            dup = c.post("/register", data={"email": "ar.user@example.com", "wiki_username": "x"}).get_data(as_text=True)
            self.assertIn("هذا البريد الإلكتروني مسجّل مسبقًا", dup)

            self.client("en").post("/register", data={"email": "en.user@example.com", "wiki_username": "EnUser"})
            with main.app.app_context():
                u = main.User.query.filter_by(email="en.user@example.com").first()
                self.assertEqual((u.language, u.email_language), ("en", "en"))
        finally:
            main.send_confirmation_email = orig


def seed_qualification_sets(main):
    with main.app.app_context():
        if not main.TestSampleSet.query.filter_by(name="qt-set").first():
            ds = main.Dataset(name="qt-ds", is_active=False)
            main.db.session.add(ds)
            main.db.session.flush()
            pair = main.Pair(dataset_id=ds.id, pair_id="qt1", article_title="Red panda", is_test_sample=True,
                             passage_text="The red panda lives in the Himalayas.",
                             passage_context="<fact>The red panda lives in the Himalayas.</fact>",
                             citation_raw_text="The red panda is native to the eastern Himalayas.",
                             citation_source_url="https://example.com/redpanda")
            main.db.session.add(pair)
            main.db.session.flush()
            s = main.TestSampleSet(name="qt-set", is_active=True)
            main.db.session.add(s)
            main.db.session.flush()
            main.db.session.add(main.TestSampleSetMembership(test_set_id=s.id, pair_id=pair.id, correct_label="Supported"))
            main.db.session.commit()
        if not main.TestSampleSet.query.filter_by(name="qt-set-ar").first():
            ds = main.Dataset(name="qt-ds-ar", is_active=False, language="ar")
            main.db.session.add(ds)
            main.db.session.flush()
            pair = main.Pair(dataset_id=ds.id, pair_id="qt-ar-1", language="ar", article_title="الباندا الحمراء", is_test_sample=True,
                             passage_text="تعيش الباندا الحمراء في جبال الهيمالايا.",
                             passage_context="<fact>تعيش الباندا الحمراء في جبال الهيمالايا.</fact>",
                             citation_raw_text="الباندا الحمراء حيوان موطنه شرق الهيمالايا.",
                             citation_title="عنوان المصدر التجريبي", citation_source_url="https://example.com/redpanda-ar")
            main.db.session.add(pair)
            main.db.session.flush()
            s = main.TestSampleSet(name="qt-set-ar", is_active=True, language="ar")
            main.db.session.add(s)
            main.db.session.flush()
            main.db.session.add(main.TestSampleSetMembership(test_set_id=s.id, pair_id=pair.id, correct_label="Supported"))
            main.db.session.commit()


class AnnotatorBase:
    """Helpers for logged-in annotator page tests (mixin: not collected on its own)."""
    DATA_WORDS = set()  # English sample-content words that legitimately appear (Wikipedia text, URLs)

    @classmethod
    def setUpClass(cls):
        import main
        cls.main = main
        main.app.config.update(TESTING=True)
        with main.app.app_context():
            main.db.create_all()

    def make_user(self, email, lang, approved):
        main = self.main
        with main.app.app_context():
            u = main.User(email=email, wiki_username=email.split("@")[0], email_confirmed=True,
                          language=lang, email_language=lang, test_approved_by_admin=approved)
            main.db.session.add(u)
            main.db.session.commit()
            return u.id

    def login(self, uid):
        c = self.main.app.test_client()
        with c.session_transaction() as s:
            s["user_id"] = uid
        return c

    def assert_clean(self, html, lang, where):
        words = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", visible_text(html))}
        if lang == "ar":
            self.assertIn('lang="ar" dir="rtl"', html, where)
            self.assertEqual(sorted(words - LATIN_ALLOWED - self.DATA_WORDS - {"english"}), [], f"English leaked into {where}")
        else:
            self.assertIn('lang="en" dir="ltr"', html, where)
            self.assertFalse(ARABIC.search(visible_text(html).replace("العربية", "")), f"Arabic leaked into {where}")


class AnnotatorWebTests(AnnotatorBase, unittest.TestCase):
    """Annotation page + API."""

    def test_annotate_page_arabic_and_english(self):
        for approved in (True, False):  # full interface and read-only preview
            for lang in ("ar", "en"):
                uid = self.make_user(f"an{int(approved)}{lang}@example.com", lang, approved)
                html = self.login(uid).get("/annotate").get_data(as_text=True)
                self.assert_clean(html, lang, f"/annotate approved={approved} lang={lang}")
                self.assertIn('value="Source link error"', html)  # stored value untouched

    def test_api_errors_follow_user_language(self):
        uid = self.make_user("unapproved_ar@example.com", "ar", False)
        r = self.login(uid).get("/api/pair/next")
        self.assertEqual(r.status_code, 403)
        self.assertIn("يجب أن يقبلك المشرف", r.get_json()["error"])
        uid = self.make_user("unapproved_en@example.com", "en", False)
        self.assertEqual(self.login(uid).get("/api/pair/next").get_json()["error"], "Must be approved by admin to annotate")

    def test_logged_out_api_error_follows_cookie_language(self):
        def anon(lang):
            c = self.main.app.test_client()
            c.set_cookie("lang", lang)
            return c.get("/api/pair/next")
        self.assertEqual(anon("ar").status_code, 401)
        self.assertIn("انتهت جلستك", anon("ar").get_json()["error"])
        self.assertEqual(anon("en").get_json()["error"], "Unauthorized")

    def test_language_entry_urls(self):
        c = self.main.app.test_client()
        r = c.get("/ar")
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["Location"], "/")
        self.assertIn("lang=ar", r.headers["Set-Cookie"])
        r = c.get("/ar/register?x=1")
        self.assertEqual(r.headers["Location"], "/register?x=1")
        self.assertIn('dir="rtl"', c.get("/register").get_data(as_text=True))
        r = self.main.app.test_client().get("/ar//evil.com")
        self.assertFalse(r.headers["Location"].startswith("//"))
        self.assertEqual(self.main.app.test_client().get("/fr").status_code, 404)

    def test_light_theme_is_default(self):
        html = self.main.app.test_client().get("/login").get_data(as_text=True)
        self.assertNotIn("prefers-color-scheme", html)
        js = open("static/js/theme.js", encoding="utf-8").read()
        self.assertNotIn("matchMedia", js)

    def test_language_entry_urls(self):
        c = self.main.app.test_client()
        r = c.get("/ar")
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["Location"], "/")
        self.assertIn("lang=ar", r.headers["Set-Cookie"])
        r = c.get("/ar/register?x=1")
        self.assertEqual(r.headers["Location"], "/register?x=1")
        self.assertIn('dir="rtl"', c.get("/register").get_data(as_text=True))
        r = self.main.app.test_client().get("/ar//evil.com")
        self.assertTrue(r.headers["Location"].startswith("/") and not r.headers["Location"].startswith("//"))
        self.assertEqual(self.main.app.test_client().get("/fr").status_code, 404)

    def test_light_theme_is_default(self):
        html = self.main.app.test_client().get("/login").get_data(as_text=True)
        self.assertNotIn("prefers-color-scheme: dark", html)
        js = open("static/js/theme.js", encoding="utf-8").read()
        self.assertNotIn("prefers-color-scheme", js.replace("// Light is the default; the system preference is deliberately ignored.", ""))

    def test_js_catalog_shipped_in_arabic(self):
        uid = self.make_user("js_ar@example.com", "ar", True)
        html = self.login(uid).get("/annotate").get_data(as_text=True)
        self.assertIn("window.I18N", html)
        self.assertIn("js.annotations.few", html)


class AccountPagesTests(AnnotatorBase, unittest.TestCase):
    """Dashboard, history and settings pages (+ settings API messages and language preferences)."""

    def test_pages_both_languages(self):
        for lang in ("ar", "en"):
            uid = self.make_user(f"acct_{lang}@example.com", lang, True)
            for path in ("/dashboard", "/history", "/settings"):
                html = self.login(uid).get(path).get_data(as_text=True)
                self.assert_clean(html, lang, f"{path} lang={lang}")

    def test_settings_language_card_and_arabic_errors(self):
        uid = self.make_user("acct_err@example.com", "ar", True)
        c = self.login(uid)
        r = c.post("/api/settings/email", json={"new_email": "not-an-email"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("صيغة البريد", r.get_json()["error"])
        r = c.put("/api/settings/language", json={"email_language": "en"})
        self.assertEqual(r.status_code, 200)
        with self.main.app.app_context():
            u = self.main.db.session.get(self.main.User, uid)
            self.assertEqual((u.language, u.email_language), ("ar", "en"))  # independent preferences
        self.assertEqual(c.put("/api/settings/language", json={"language": "fr"}).status_code, 400)

    def test_ui_language_change_switches_pages(self):
        uid = self.make_user("acct_switch@example.com", "en", True)
        c = self.login(uid)
        self.assertIn('lang="en"', c.get("/settings").get_data(as_text=True))
        c.put("/api/settings/language", json={"language": "ar"})
        self.assertIn('lang="ar" dir="rtl"', c.get("/settings").get_data(as_text=True))


class QualificationTestPageTests(AnnotatorBase, unittest.TestCase):
    """Qualification test, results and approved pages."""
    DATA_WORDS = {"fact", "the", "red", "panda", "lives", "himalayas", "native", "eastern", "https", "example", "com", "redpanda"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        main = cls.main
        seed_qualification_sets(main)

    def submitted_user(self, email, lang, approved):
        import datetime as dt
        uid = self.make_user(email, lang, approved)
        with self.main.app.app_context():
            u = self.main.db.session.get(self.main.User, uid)
            u.test_submitted = True
            u.test_submission_date = dt.datetime(2026, 9, 3, 20, 33)
            u.test_approval_date = dt.datetime(2026, 9, 5, 9, 0) if approved else None
            u.qualification_score = 4
            self.main.db.session.commit()
        return uid

    def test_test_page_both_languages(self):
        for lang in ("ar", "en"):
            uid = self.make_user(f"qt_{lang}@example.com", lang, False)
            for path in ("/test/post-login", "/test"):
                html = self.login(uid).get(path).get_data(as_text=True)
                self.assert_clean(html, lang, f"{path} lang={lang}")
                self.assertIn('value="Not Supported"', html)
                self.assertIn("&lt;fact&gt;", html)   # the claim to check is tagged (and highlighted by fact_utils.js)
                if lang == "ar":   # the source link reads as the citation TITLE, pointing at the real URL
                    self.assertRegex(html, r'href="https://example.com/redpanda-ar"[^>]*>عنوان المصدر التجريبي</a>')
                # each language sees ONLY its own qualification set
                self.assertIn("الباندا الحمراء" if lang == "ar" else "Red panda", html)
                self.assertNotIn("Red panda" if lang == "ar" else "الباندا الحمراء", html)

    def test_test_page_does_not_load_annotation_script(self):
        # annotate.js asks the annotation API for the next pair on startup, which rejects unapproved users
        # and used to put a red "Must be approved" banner on the qualification test.
        uid = self.make_user("qt_noscript@example.com", "en", False)
        html = self.login(uid).get("/test/post-login").get_data(as_text=True)
        self.assertIn("fact_utils.js", html)
        self.assertNotIn("annotate.js", html)

    def test_approved_page_both_languages(self):
        for lang in ("ar", "en"):
            uid = self.make_user(f"qa_{lang}@example.com", lang, True)
            html = self.login(uid).get("/test/post-login").get_data(as_text=True)
            self.assert_clean(html, lang, f"approved page lang={lang}")

    def test_results_page_localized_dates(self):
        for approved in (False, True):
            uid = self.submitted_user(f"qr_ar{int(approved)}@example.com", "ar", approved)
            html = self.login(uid).get("/test/results" if not approved else "/test/results", follow_redirects=False)
            if approved:
                self.assertEqual(html.status_code, 302)  # approved users are redirected to /annotate
                continue
            text = html.get_data(as_text=True)
            self.assert_clean(text, "ar", "/test/results ar")
            self.assertIn("3 سبتمبر 2026 الساعة 8:33 م", text)
        uid = self.submitted_user("qr_en@example.com", "en", False)
        text = self.login(uid).get("/test/results").get_data(as_text=True)
        self.assert_clean(text, "en", "/test/results en")
        self.assertIn("September 3, 2026 at 8:33 PM", text)

    def test_submit_api_errors_in_arabic(self):
        uid = self.make_user("qs_ar@example.com", "ar", False)
        r = self.login(uid).post("/api/test/submit", json={"answers": {}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("لم تُقدَّم", r.get_json()["error"])


class EmailTests(unittest.TestCase):
    class U:
        wiki_username = "TestUser"
        email = "u@example.com"

    def _check(self, subject, html, lang):
        text = visible_text(html) + " " + subject
        words = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", text)}
        if lang == "ar":
            self.assertIn('dir="rtl"', html)
            leaked = sorted(words - {"wikifactcheck", "wikipedia", "testuser", "https", "app", "example", "com", "confirm", "abc"})  # "abc" = token in the test link
            self.assertEqual(leaked, [], f"English in Arabic email: {leaked}")
        else:
            self.assertIn('dir="ltr"', html)
            self.assertFalse(ARABIC.search(text), "Arabic in English email")

    def test_all_emails_single_language(self):
        import email_templates as et
        u, link, url = self.U(), "https://app.example.com/confirm/abc123", "https://app.example.com"
        for lang in ("en", "ar"):
            for subject, html in [
                et.render_confirmation(u, link, url, lang),
                et.render_confirmation(u, link, url, lang, reminder=True, days=7),
                et.render_username_reminder(u, url, lang),
                et.render_approval(u, url, lang),
                et.render_rejection(u, url, lang),
            ]:
                self._check(str(subject), str(html), lang)

    def test_user_data_is_escaped(self):
        import email_templates as et

        class Evil:
            wiki_username = "<script>x</script>"
            email = "e@example.com"
        _, html = et.render_confirmation(Evil(), "https://x/confirm/1", "https://x", "ar")
        self.assertNotIn("<script>x", str(html))

    def test_reminder_days_plural(self):
        import email_templates as et
        _, html = et.render_confirmation(self.U(), "https://x/c/1", "https://x", "ar", reminder=True, days=7)
        self.assertIn("7 أيام", str(html))
        _, html = et.render_confirmation(self.U(), "https://x/c/1", "https://x", "en", reminder=True, days=1)
        self.assertIn("1 day.", str(html))


if __name__ == "__main__":
    unittest.main()


class DataLanguageSeparationTests(AnnotatorBase, unittest.TestCase):
    """Arabic and English data never mix: preview, next pair, pair lookup, history, test sets, admin previews."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        main = cls.main
        seed_qualification_sets(main)
        with main.app.app_context():
            if not main.Dataset.query.filter_by(name="sep-en").first():
                for lang, text in (("en", "English passage about otters."), ("ar", "فقرة عربية عن ثعالب الماء.")):
                    ds = main.Dataset(name=f"sep-{lang}", is_active=True, language=lang)
                    main.db.session.add(ds)
                    main.db.session.flush()
                    main.db.session.add(main.Pair(
                        dataset_id=ds.id, pair_id=f"sep-{lang}-1", language=lang, article_title=f"Article {lang}",
                        passage_text=text, passage_context=f"<fact>{text}</fact>",
                        citation_raw_text=text, citation_source_url="https://example.com/x"))
                main.db.session.commit()

    def pair_ids(self, lang):
        with self.main.app.app_context():
            return {p.pair_id: p.id for p in self.main.Pair.query.filter(self.main.Pair.pair_id.like("sep-%")).all()}

    def test_preview_follows_language_without_fallback(self):
        for lang, marker in (("en", "otters"), ("ar", "ثعالب")):
            data = self.client_lang(lang).get("/api/pair/preview").get_json()
            self.assertEqual(data["pair"]["language"], lang)
        # only pairs of the viewer's language are ever drawn, however often we ask
        seen = {self.client_lang("ar").get("/api/pair/preview").get_json()["pair"]["language"] for _ in range(15)}
        self.assertEqual(seen, {"ar"})

    def client_lang(self, lang):
        c = self.main.app.test_client()
        c.set_cookie("lang", lang)
        return c

    def test_next_pair_and_lookup_are_language_scoped(self):
        for lang in ("ar", "en"):
            uid = self.make_user(f"sep_{lang}@example.com", lang, True)
            c = self.login(uid)
            nxt = c.get("/api/pair/next").get_json()
            if nxt.get("status") == "ok":
                self.assertEqual(nxt["pair"]["language"], lang)
            other = self.pair_ids(lang)[f"sep-{'en' if lang == 'ar' else 'ar'}-1"]
            self.assertEqual(c.get(f"/api/pair/{other}").status_code, 404)
            own = self.pair_ids(lang)[f"sep-{lang}-1"]
            self.assertEqual(c.get(f"/api/pair/{own}").status_code, 200)

    def test_test_sets_activate_per_language(self):
        main = self.main
        with main.app.app_context():
            a = main.TestSampleSet(name="act-en", language="en", is_active=False)
            b = main.TestSampleSet(name="act-ar", language="ar", is_active=False)
            main.db.session.add_all([a, b]); main.db.session.flush()
            b.activate(); main.db.session.commit()
            a.activate(); main.db.session.commit()
            self.assertTrue(main.db.session.get(main.TestSampleSet, b.id).is_active)  # English activation left Arabic alone
            self.assertTrue(main.db.session.get(main.TestSampleSet, a.id).is_active)
            others = main.TestSampleSet.query.filter(main.TestSampleSet.language == "en", main.TestSampleSet.id != a.id).all()
            self.assertFalse(any(s.is_active for s in others))
            # leave no stray active sets behind for the other tests sharing this database
            for s in (a, b):
                main.db.session.delete(s)
            main.db.session.commit()
            for lang, name in (("en", "qt-set"), ("ar", "qt-set-ar")):   # re-activate the shared fixtures
                s = main.TestSampleSet.query.filter_by(name=name).first()
                s.activate()
            main.db.session.commit()

    def test_admin_previews_follow_lang_param(self):
        c = self.main.app.test_client()
        with c.session_transaction() as s:
            s["admin_authenticated"] = True
            s["is_admin"] = True
            with self.main.app.app_context():
                admin = self.main.User.query.filter_by(email="admin@system.internal").first()
                if not admin:
                    admin = self.main.User(email="admin@system.internal", is_admin=True)
                    self.main.db.session.add(admin); self.main.db.session.commit()
                s["user_id"] = admin.id
        self.assertEqual(c.get("/admin/preview?lang=ar").status_code, 200)
        self.assertEqual(c.get("/api/pair/preview").get_json()["pair"]["language"], "ar")
        self.assertEqual(c.get("/admin/preview?lang=en").status_code, 200)
        self.assertEqual(c.get("/api/pair/preview").get_json()["pair"]["language"], "en")
        html = c.get("/admin/preview-test?lang=ar").get_data(as_text=True)
        self.assertIn("الباندا الحمراء", html)
        self.assertNotIn("Red panda", html)


class QualificationLeakageTests(AnnotatorBase, unittest.TestCase):
    """Qualification pairs are test-only: never served to annotators, and re-uploading them as annotator data is refused."""

    @staticmethod
    def jsonl(rows):
        path = Path(tempfile.mkdtemp()) / "d.jsonl"
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        return str(path)

    def test_qualification_flow_and_leak_guard(self):
        main = self.main
        qual_row = {"pair_id": "qx1", "article_title": "اختبار", "passage_text": "جملة اختبار التأهيل الخاصة بالمعيار.",
                    "passage_context": "<fact>جملة اختبار التأهيل الخاصة بالمعيار.</fact>", "citation_raw_text": "نص المصدر",
                    "citation_url": "https://example.com/qual-source", "correct_label": "Unverifiable"}
        normal_row = {"pair_id": "nx1", "article_title": "عادي", "passage_text": "جملة عادية للتدقيق العادي.",
                      "passage_context": "<fact>جملة عادية للتدقيق العادي.</fact>", "citation_raw_text": "نص",
                      "citation_url": "https://example.com/normal"}
        with main.app.app_context():
            qds = main.Dataset(name="qual-ds", language="ar", is_active=False)
            main.db.session.add(qds); main.db.session.commit()
            res = main.parse_jsonl_file(self.jsonl([qual_row]), qds, citation_type="WEB", qualification=True)
            self.assertEqual((res["loaded"], res["errors"]), (1, []))
            bad = main.parse_jsonl_file(self.jsonl([{**qual_row, "pair_id": "qx2", "correct_label": None}]), qds, qualification=True)
            self.assertEqual(bad["loaded"], 0)                                   # label is mandatory
            case = main.parse_jsonl_file(self.jsonl([{**qual_row, "pair_id": "qx3", "citation_url": "https://example.com/q3",
                                                      "passage_text": "جملة ثالثة مختلفة تماما للاختبار هنا.", "correct_label": "Source Link Error"}]),
                                         qds, qualification=True)
            self.assertEqual(case["loaded"], 1)                                  # label case is normalised
            self.assertEqual(main.Pair.query.filter_by(pair_id="qx3").one().correct_label, "Source link error")
            qpair = main.Pair.query.filter_by(pair_id="qx1").one()
            self.assertTrue(qpair.is_test_sample)
            self.assertEqual(qpair.correct_label, "Unverifiable")

            # annotator upload: a renumbered copy with the same passage, and one with the same URL, are both refused
            ads = main.Dataset(name="ann-ds", language="ar", is_active=True)
            main.db.session.add(ads); main.db.session.commit()
            dup_passage = {**qual_row, "pair_id": "zz1", "citation_url": "https://example.com/other", "passage_text": "جملة  اختبار التأهيل الخاصة، بالمعيار!"}
            dup_url = {**normal_row, "pair_id": "zz2", "citation_url": "https://example.com/qual-source"}
            res = main.parse_jsonl_file(self.jsonl([dup_passage, dup_url, normal_row]), ads, citation_type="WEB")
            self.assertEqual((res["loaded"], res["skipped_qualification_leak"]), (1, 2))
            self.assertIsNone(main.Pair.query.filter_by(pair_id="zz1").first())

            # never served: not in the assignment queue, not in the public preview
            uid = self.make_user("qual_leak@example.com", "ar", True)
            from assignment import get_next_pair
            for _ in range(5):
                got = get_next_pair(uid, lang="ar")["pair"]
                if got:
                    self.assertNotEqual(got.pair_id, "qx1")
                    main.Claim.query.filter_by(pair_id=got.id).delete(); main.db.session.commit()
            qid = qdsid = qds.id
        for _ in range(10):
            pair = self.client_ar().get("/api/pair/preview").get_json()["pair"]
            self.assertTrue(pair is None or pair["pair_id"] != "qx1")

        # admin builds + activates the Arabic test set straight from the qualification dataset
        c = self.main.app.test_client()
        with c.session_transaction() as s:
            s["admin_authenticated"] = True
            with main.app.app_context():
                admin = main.User.query.filter_by(email="admin@system.internal").first()
                if not admin:
                    admin = main.User(email="admin@system.internal", is_admin=True)
                    main.db.session.add(admin); main.db.session.commit()
                s["user_id"] = admin.id
        r = c.post(f"/admin/dataset/{qdsid}/create-test-set", json={"name": "ar-qual-v1", "activate": True})
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        self.assertEqual((r.get_json()["language"], r.get_json()["is_active"], r.get_json()["sample_count"]), ("ar", True, 2))
        html = self.login(self.make_user("qual_taker@example.com", "ar", False)).get("/test").get_data(as_text=True)
        self.assertIn("جملة اختبار التأهيل", html)
        with main.app.app_context():                                             # leave the shared DB as the other tests expect
            main.TestSampleSet.query.filter_by(name="ar-qual-v1").first().is_active = False
            main.TestSampleSet.query.filter_by(name="qt-set-ar").first().activate()
            main.db.session.commit()

    def client_ar(self):
        c = self.main.app.test_client()
        c.set_cookie("lang", "ar")
        return c


class CitationLinkTests(AnnotatorBase, unittest.TestCase):
    """Every pair needs a citation link; the link is shown as the citation title."""

    def test_loader_requires_a_valid_link_and_reads_legacy_nesting(self):
        main = self.main
        base = {"passage_text": "جملة للاختبار فيها عدد كاف من الكلمات هنا.", "citation_raw_text": "نص"}
        rows = [
            {**base, "pair_id": "cl1", "citation_url": ""},                                          # blank
            {**base, "pair_id": "cl2", "passage_text": "جملة ثانية مختلفة للاختبار هنا اليوم.", "citation_url": "not-a-link"},   # invalid
            {**base, "pair_id": "cl3", "passage_text": "جملة ثالثة مختلفة للاختبار هنا اليوم.", "citation_fields": {"url": "https://example.com/legacy"}},  # legacy nesting is fine
        ]
        path = Path(tempfile.mkdtemp()) / "d.jsonl"
        path.write_text(chr(10).join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        with main.app.app_context():
            ds = main.Dataset(name="cl-ds", language="ar", is_active=True)
            main.db.session.add(ds); main.db.session.commit()
            res = main.parse_jsonl_file(str(path), ds, citation_type="WEB")
            self.assertEqual((res["loaded"], res["missing_citation_url"]), (1, 2))
            self.assertEqual(main.Pair.query.filter_by(pair_id="cl3").one().citation_source_url, "https://example.com/legacy")

    def test_preview_api_carries_the_link(self):
        main = self.main
        seed_qualification_sets(main)
        with main.app.app_context():
            ds = main.Dataset(name="cl-prev", language="ar", is_active=True)
            main.db.session.add(ds); main.db.session.flush()
            main.db.session.add(main.Pair(dataset_id=ds.id, pair_id="clp1", language="ar", passage_text="نص", citation_title="عنوان",
                                          citation_source_url="https://example.com/prev"))
            main.db.session.commit()
        c = main.app.test_client(); c.set_cookie("lang", "ar")
        seen = [c.get("/api/pair/preview").get_json()["pair"] for _ in range(25)]
        self.assertTrue(all(p["citation_source_url"] for p in seen if p))

    def test_admin_audit_lists_missing_links(self):
        main = self.main
        with main.app.app_context():
            ds = main.Dataset(name="cl-audit", language="en", is_active=False)
            main.db.session.add(ds); main.db.session.flush()
            main.db.session.add(main.Pair(dataset_id=ds.id, pair_id="aud1", language="en", passage_text="x", citation_source_url=""))
            main.db.session.commit()
        c = main.app.test_client()
        with c.session_transaction() as s:
            s["admin_authenticated"] = True
            with main.app.app_context():
                admin = main.User.query.filter_by(email="admin@system.internal").first()
                if not admin:
                    admin = main.User(email="admin@system.internal", is_admin=True)
                    main.db.session.add(admin); main.db.session.commit()
                s["user_id"] = admin.id
        rows = c.get("/admin/audit/citations").get_json()
        row = next(r for r in rows if r["name"] == "cl-audit")
        self.assertEqual((row["missing_url"], row["missing_url_pair_ids"]), (1, ["aud1"]))


class AfterSubmissionTests(AnnotatorBase, unittest.TestCase):
    """After submitting the qualification test: no score/verdict, 'under review' wording, answers stay editable."""

    DATA_WORDS = {"fact"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        seed_qualification_sets(cls.main)

    def ar_pair_id(self):
        with self.main.app.app_context():
            return self.main.Pair.query.filter_by(pair_id="qt-ar-1").one().id

    def test_submit_shows_no_result_and_answers_stay_editable(self):
        uid = self.make_user("after_submit@example.com", "ar", False)
        c = self.login(uid)
        pid = self.ar_pair_id()

        first = c.post("/api/test/submit", json={"answers": {str(pid): "Supported"}})
        self.assertEqual(first.status_code, 200)
        body = first.get_json()
        self.assertEqual(set(body), {"status", "message"})                 # no score, percentage, threshold or pass flag
        self.assertEqual(body["status"], "submitted")

        results = c.get("/test/results").get_data(as_text=True)
        self.assertIn("قيد المراجعة", results)                              # the approved 'Under Review' wording
        self.assertIn("شكرًا لتقديم اختبار التأهيل", results)
        self.assertIn("خلال 3 أيام", results)
        self.assertNotIn("البحثي", results)
        self.assertIn("مراجعة إجاباتي أو تعديلها", results)                 # edit option
        for forbidden in ("درجتك", "/ 5", "درجة النجاح", "إعادة الاختبار", "80%", "٨٠"):
            self.assertNotIn(forbidden, results)

        edit = c.get("/test/post-login").get_data(as_text=True)            # review page: saved answer pre-selected, banner shown
        self.assertIn("أُرسِلَتْ إجاباتك سلفًا وهي محفوظة", edit)
        self.assertIn("فريق المشروع", edit)
        self.assertNotIn("البحثي", edit)
        self.assertIn("تحديث إجاباتي", edit)
        self.assertRegex(edit, r'const PREFILL = \{\s*"%d":\s*"Supported"\s*\}' % pid)

        second = c.post("/api/test/submit", json={"answers": {str(pid): "Mixed"}})   # revise and resubmit
        self.assertEqual(second.status_code, 200)
        self.assertEqual(set(second.get_json()), {"status", "message"})
        self.assertRegex(c.get("/test/post-login").get_data(as_text=True), r'const PREFILL = \{\s*"%d":\s*"Mixed"\s*\}' % pid)
        with self.main.app.app_context():                                  # admins review the latest batch
            batches = {s.submission_batch_id for s in self.main.TestSubmission.query.filter_by(user_id=uid)}
            self.assertEqual(len(batches), 2)

    def test_english_results_page_has_no_score(self):
        uid = self.make_user("after_submit_en@example.com", "en", False)
        with self.main.app.app_context():
            u = self.main.db.session.get(self.main.User, uid)
            u.test_submitted = True; u.qualification_score = 4
            self.main.db.session.commit()
        text = self.login(uid).get("/test/results").get_data(as_text=True)
        self.assertIn("Under Review", text)
        self.assertIn("Review or edit my responses", text)
        for forbidden in ("Your Score", "/ 5", "threshold", "Retake"):
            self.assertNotIn(forbidden, text)


class NoResearchTeamWordingTests(unittest.TestCase):
    """The team is called the 'Project Team' (فريق المشروع) everywhere users can read it."""

    def test_no_research_team_in_either_catalog(self):
        for lang, catalog_ in catalog.load_catalogs().items():
            hits = [k for k, v in catalog_.items() if re.search(r"research team|البحثي(?!ة)|فريق البحث", str(v), re.I)]
            self.assertEqual(hits, [], f"{lang}: 'research team' wording left in {hits}")


class TestReceiptEmailTests(unittest.TestCase):
    """Participant receipt: every submission/edit, one language only, edit link, no score."""

    def _render(self, lang, update):
        import email_templates as et
        class U: wiki_username = "Sam"; email = "s@example.com"; email_language = "en"
        return et.render_test_submission_receipt(U(), "https://x.example", lang, update=update)

    def test_arabic_receipt_is_arabic_only_with_edit_link(self):
        for update in (False, True):
            subject, html = self._render("ar", update)
            html = str(html)
            self.assertIn("خلال 3 أيام", html)
            self.assertIn("https://x.example/test/post-login", html)
            self.assertNotIn("Thank you", html)
            self.assertNotIn("Best regards", html)
            self.assertRegex(subject, r"[\u0600-\u06FF]")

    def test_english_receipt_mentions_3_days_and_edit(self):
        subject, html = self._render("en", True)
        self.assertIn("within 3 days", str(html))
        self.assertIn("/test/post-login", str(html))


class ArabicNoCalqueTests(unittest.TestCase):
    """House style: no 'خاص بك' (calque of 'your'), no 'تم + مصدر', no 'بواسطة'."""

    def test_banned_phrases(self):
        import re
        ar = catalog.load_catalogs()["ar"]
        hits = [k for k, v in ar.items() if re.search(r"خاص(ة|ّ)? ?بك|الخاص|\bتم[ّ]? |بواسطة|بهذا الشكل", str(v))]
        self.assertEqual(hits, [], hits)


class RejectionEmailTests(unittest.TestCase):
    def test_no_retake_invitation_in_either_language(self):
        import email_templates as et
        class U: wiki_username = "S"; email = "s@example.com"
        for lang, forbidden in (("ar", ("إعادة الاختبار", "المحاولة مرة أخرى")), ("en", ("retake", "try again"))):
            subject, html = et.render_rejection(U(), "https://x.example", lang, reason="custom admin text")
            for word in forbidden:
                self.assertNotIn(word, str(html))
            self.assertNotIn("custom admin text", str(html))
        self.assertIn("مع تحيّات فريق المشروع", str(et.render_rejection(U(), "https://x", "ar")[1]))
