/** Small shared helpers. */

/** Escape text for safe insertion into innerHTML (usernames, quotes and titles are user/dataset data). */
function escHtml(value) {
    return String(value == null ? '' : value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

/** Locale for toLocaleDateString/toLocaleString: Arabic with Western digits (matches the server), else browser default. */
function uiLocale() {
    return document.documentElement.lang === 'ar' ? 'ar-u-nu-latn' : undefined;
}
