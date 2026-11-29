"""Which language's DATA (datasets, test sets, previews) a request may see.

Arabic and English data never mix:
    annotator / logged-out visitor -> the UI language of the request (i18n.web.current_lang)
    admin                          -> session["admin_data_lang"] (default English), switched with ?lang=ar|en
                                      on the admin preview pages (the admin UI itself stays English)
There is deliberately NO fallback to the other language when a language has no data: the page shows its
empty state instead of leaking the other language's samples.
"""
from flask import session

from i18n import catalog

ADMIN_LANG_KEY = "admin_data_lang"


def is_admin_context():
    from auth import get_current_user
    if session.get("admin_authenticated"):
        return True
    user = get_current_user()
    return bool(user and user.is_admin)


def set_admin_data_lang(lang):
    session[ADMIN_LANG_KEY] = catalog.normalize_lang(lang)
    return session[ADMIN_LANG_KEY]


def content_lang():
    """Data language ('en' or 'ar') for the current request."""
    if is_admin_context():
        return catalog.normalize_lang(session.get(ADMIN_LANG_KEY))
    from i18n.web import current_lang
    return current_lang()
