/**
 * Client-side translation. The server injects window.I18N (the `js.*` catalog for the
 * page's language) -- there is no client-side fallback language, so a missing key is
 * shown as [[key]] and logged instead of silently mixing languages.
 */
function i18n(key, params) {
    const catalog = window.I18N || {};
    let text = catalog[key];
    if (text === undefined) {
        console.error('Missing translation:', key);
        return '[[' + key + ']]';
    }
    if (params) {
        Object.keys(params).forEach(function (name) {
            text = text.split('{' + name + '}').join(String(params[name]));
        });
    }
    return text;
}

/** CLDR plural category; mirrors i18n/catalog.py plural_category(). */
function pluralCategory(n) {
    n = Math.abs(parseInt(n, 10) || 0);
    if (document.documentElement.lang === 'ar') {
        if (n === 0) return 'zero';
        if (n === 1) return 'one';
        if (n === 2) return 'two';
        const r = n % 100;
        if (r >= 3 && r <= 10) return 'few';
        if (r >= 11 && r <= 99) return 'many';
        return 'other';
    }
    return n === 1 ? 'one' : 'other';
}

/** i18nPlural('js.annotations', 3) -> uses js.annotations.<category>, {n} is supplied. */
function i18nPlural(key, n, params) {
    return i18n(key + '.' + pluralCategory(n), Object.assign({n: n}, params || {}));
}
