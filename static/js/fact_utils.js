/**
 * Helpers shared by the annotation page and the qualification test page.
 * (The test page must NOT load annotate.js: its startup code requests the next pair from the
 * annotation API, which rejects not-yet-approved users and showed them a red error banner.)
 */

function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text;
    return div.innerHTML;
}

function highlightFacts(text) {
    // Find <fact>...</fact> markers and highlight using CSS class (supports dark mode)
    const escaped = escapeHtml(text);
    return escaped.replace(
        /&lt;fact&gt;(.*?)&lt;\/fact&gt;/gs,
        '<span class="fact-highlight">$1</span>'
    );
}
