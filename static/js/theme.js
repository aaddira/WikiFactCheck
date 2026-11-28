/**
 * Theme management: Light/Dark mode toggle with localStorage persistence
 */

function getPreferredTheme() {
    const stored = localStorage.getItem('theme');
    if (stored === 'light' || stored === 'dark') {
        return stored;
    }
    // Light is the default; the system preference is deliberately ignored.
    return 'light';
}

function applyTheme(theme, persist = false) {
    const html = document.documentElement;

    if (theme === 'dark') {
        html.classList.add('dark');
        html.setAttribute('data-theme', 'dark');
    } else {
        html.classList.remove('dark');
        html.setAttribute('data-theme', 'light');
    }

    // Persist only explicit choices, so the default can change without being frozen into old visits.
    if (persist) localStorage.setItem('theme', theme);

    // Dispatch custom event for components to react (e.g., Chart.js)
    const event = new CustomEvent('themechange', { detail: { theme } });
    document.dispatchEvent(event);
}

function toggleTheme() {
    const current = document.documentElement.getAttribute('data-theme') || 'light';
    const next = current === 'dark' ? 'light' : 'dark';
    applyTheme(next, true);
}

// Initialize on page load
document.addEventListener('DOMContentLoaded', () => {
    const theme = getPreferredTheme();
    applyTheme(theme);
});
