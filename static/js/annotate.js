let currentPair = null;
let isSaving = false;
let isProcessing = false;

// URL routing helpers
function updateUrlHash() {
    if (currentPair) {
        window.history.replaceState(null, '', `#pair/${currentPair.id}`);
    }
}

async function loadPairFromHash() {
    const hash = window.location.hash;
    const match = hash.match(/#pair\/(\d+)/);
    if (match) {
        const pairId = parseInt(match[1]);
        try {
            const response = await fetch(`/api/pair/${pairId}`);
            if (!response.ok) {
                window.location.hash = '';
                return false;
            }
            const pair = await response.json();
            currentPair = pair;
            renderPair(currentPair);
            clearForm();
            markSaved();
            loadDrafts();
            window.scrollTo(0, 0);
            return true;
        } catch (error) {
            console.error('Error loading pair from hash:', error);
            window.location.hash = '';
            return false;
        }
    }
    return false;
}

// Debounce wrapper for button handlers
function setButtonLoading(btnId, isLoading) {
    const btn = document.getElementById(btnId);
    if (!btn) return;

    if (isLoading) {
        btn.disabled = true;
        btn.dataset.originalText = btn.textContent;
        btn.textContent = '⏳ ' + btn.textContent;
        btn.style.opacity = '0.6';
    } else {
        btn.disabled = false;
        btn.textContent = btn.dataset.originalText || btn.textContent;
        btn.style.opacity = '1';
    }
}

// Debounced handlers to prevent double-clicks
async function handleSave() {
    if (isProcessing) return;
    isProcessing = true;
    setButtonLoading('save-btn', true);
    try {
        await savePair();
    } finally {
        isProcessing = false;
        setButtonLoading('save-btn', false);
    }
}

async function handleSkip() {
    if (isProcessing) return;
    isProcessing = true;
    setButtonLoading('skip-btn', true);
    try {
        await skipPair();
    } finally {
        isProcessing = false;
        setButtonLoading('skip-btn', false);
    }
}

// Track unsaved changes and last pair
let lastPairId = null;
let hasUnsavedChanges = false;

// Draft persistence functions
function saveDrafts() {
    if (!currentPair) return;
    const drafts = {
        pair_id: currentPair.id,
        label: document.querySelector("input[name='label']:checked")?.value || '',
        quote: document.getElementById('quote').value,
        explanation: document.getElementById('explanation').value,
        timestamp: Date.now()
    };
    localStorage.setItem('annotation_draft', JSON.stringify(drafts));
}

function loadDrafts() {
    try {
        const saved = localStorage.getItem('annotation_draft');
        if (!saved || !currentPair) return;

        const drafts = JSON.parse(saved);
        // Only load drafts if they're for the current pair
        if (drafts.pair_id === currentPair.id) {
            if (drafts.label) {
                const labelEl = document.getElementById(`label-${drafts.label.toLowerCase().replace(/_/g, '-')}`);
                if (labelEl) labelEl.checked = true;
            }
            if (drafts.quote) document.getElementById('quote').value = drafts.quote;
            if (drafts.explanation) document.getElementById('explanation').value = drafts.explanation;
            markChanged();
        }
    } catch (error) {
        console.error('Error loading drafts:', error);
    }
}

function clearDrafts() {
    localStorage.removeItem('annotation_draft');
}

function markChanged() {
    hasUnsavedChanges = true;
}

function markSaved() {
    hasUnsavedChanges = false;
}

// Warn before leaving with unsaved changes
window.addEventListener('beforeunload', (e) => {
    const quote = document.getElementById('quote').value.trim();
    const explanation = document.getElementById('explanation').value.trim();
    if ((quote || explanation) && hasUnsavedChanges) {
        e.preventDefault();
        e.returnValue = '';
        return '';
    }
});

// Intercept skip to warn about unsaved changes
async function skipWithWarning() {
    const quote = document.getElementById('quote').value.trim();
    const explanation = document.getElementById('explanation').value.trim();
    if ((quote || explanation) && hasUnsavedChanges) {
        if (!confirm(i18n('js.confirm_skip_unsaved'))) {
            return;
        }
    }
    clearDrafts();
    await handleSkip();
}

function goBackToLastPair() {
    if (!lastPairId) return;
    // Reload last pair and populate form with existing annotation for editing
    currentPair = null;
    Promise.all([
        fetch(`/api/pair/${lastPairId}`).then(r => r.json()),
        fetch(`/api/pair/${lastPairId}/annotation`).then(r => r.json()).catch(() => ({}))
    ]).then(([pair, annotationData]) => {
        currentPair = pair;
        updateUrlHash();
        renderPair(pair);
        clearForm();
        // If annotation exists, populate form with it for editing
        if (annotationData && annotationData.annotation) {
            const ann = annotationData.annotation;
            if (ann.label) {
                const labelEl = document.getElementById(`label-${ann.label.toLowerCase().replace(/_/g, '-')}`);
                if (labelEl) labelEl.checked = true;
            }
            if (ann.quote) document.getElementById('quote').value = ann.quote;
            if (ann.explanation) document.getElementById('explanation').value = ann.explanation;
        }
        markSaved();
        clearDrafts();
        window.scrollTo(0, 0);
    });
}

// Initialize on page load
document.addEventListener("DOMContentLoaded", async () => {
    // Fetch the user's last annotation to enable "Go Back" button
    try {
        const lastAnnRes = await fetch("/api/last-annotation");
        if (lastAnnRes.ok) {
            const data = await lastAnnRes.json();
            if (data.pair_id) {
                lastPairId = data.pair_id;
                // Show the back button since there's a previous annotation
                const goBackBtn = document.getElementById('go-back-btn');
                if (goBackBtn) {
                    goBackBtn.style.visibility = 'visible';
                    goBackBtn.style.width = 'auto';
                    goBackBtn.style.margin = '0';
                    goBackBtn.style.padding = '0.5rem 1rem';
                }
            }
        }
    } catch (error) {
        console.error('Error fetching last annotation:', error);
    }

    // Check if there's a specific pair in the URL hash
    if (!await loadPairFromHash()) {
        // If no hash or invalid hash, load next pair
        await loadNextPair();
    }
    updateProgress();
    loadUserTarget();
    setupKeyboardShortcuts();

    // Listen for hash changes (back/forward buttons)
    window.addEventListener('hashchange', () => {
        loadPairFromHash();
    });

    // Track form changes and save drafts
    const quoteInput = document.getElementById('quote');
    const explanationInput = document.getElementById('explanation');

    quoteInput.addEventListener('input', () => {
        markChanged();
        saveDrafts();
    });

    explanationInput.addEventListener('input', () => {
        markChanged();
        saveDrafts();
    });

    document.querySelectorAll("input[name='label']").forEach(el => {
        el.addEventListener('change', () => {
            markChanged();
            saveDrafts();
        });
    });

    // Load saved drafts on page load
    loadDrafts();
});

function setupKeyboardShortcuts() {
    document.addEventListener("keydown", (e) => {
        // Don't trigger shortcuts if typing in a textarea
        if (e.target.tagName === "TEXTAREA") return;

        const labelMap = {
            "1": "Supported",
            "2": "Not Supported",
            "3": "Mixed",
            "4": "Unverifiable",
            "5": "Source link error",
        };

        if (e.key in labelMap) {
            document.getElementById(`label-${labelMap[e.key].toLowerCase().replace(/_/g, "-")}`).checked = true;
        }
    });
}

async function loadNextPair() {
    try {
        // Store current pair as last before loading next
        if (currentPair) {
            lastPairId = currentPair.id;
            const goBackBtn = document.getElementById('go-back-btn');
            if (goBackBtn) {
                goBackBtn.style.visibility = 'visible';
                goBackBtn.style.width = 'auto';
                goBackBtn.style.margin = '0';
                goBackBtn.style.padding = '0.5rem 1rem';
            }
        }

        const endpoint = (typeof previewMode !== 'undefined' && previewMode) ? "/api/pair/preview" : "/api/pair/next";
        const response = await fetch(endpoint);
        const data = await response.json();

        if (!response.ok || data.status !== "ok") {
            // Known non-error statuses get a specific, translated message.
            const statusMessages = {
                cap_reached: "js.status_cap_reached",
                project_complete: "js.status_project_complete",
                no_candidates: "js.status_no_candidates",
            };
            if (data.status === "no_samples") {
                showStatus("info", i18n("js.no_samples_preview"));
            } else if (statusMessages[data.status]) {
                showStatus("info", i18n(statusMessages[data.status]));
            } else {
                showStatus("error", data.error || i18n("js.failed_next"));
            }
            disableForm();
            return;
        }

        currentPair = data.pair;
        updateUrlHash();
        renderPair(currentPair);
        clearForm();
        markSaved();
        loadDrafts();
        window.scrollTo(0, 0);

        // In preview mode, disable save/skip buttons
        if (typeof previewMode !== 'undefined' && previewMode) {
            document.querySelectorAll(".btn-group button").forEach(btn => {
                btn.disabled = true;
                btn.style.opacity = "0.5";
                btn.style.cursor = "not-allowed";
            });
        }
    } catch (error) {
        showStatus("error", i18n("js.error_loading_pair", { msg: error.message }));
        disableForm();
    }
}

function renderPair(pair) {
    // Article title (prominent header)
    const articleTitle = pair.article_title || i18n("js.unknown_article");
    document.getElementById("articleLink").textContent = articleTitle;
    // Arabic pairs come from ar.wikipedia.org; the content boxes follow the pair's language (RTL for Arabic).
    const pairLang = pair.language === "ar" ? "ar" : "en";
    document.getElementById("articleLink").href = `https://${pairLang}.wikipedia.org/wiki/${encodeURIComponent(articleTitle)}`;
    ["articleLink", "contextContent", "citationText", "citationMeta"].forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.setAttribute("data-content-lang", pairLang);
    });

    // Passage to Evaluate (now shows full passage context with fact highlighting)
    const contextEl = document.getElementById("contextContent");
    if (pair.passage_context) {
        const highlighted = highlightFacts(pair.passage_context);
        contextEl.innerHTML = `<div class="fact-check-note"><span>${i18n("js.fact_note")}</span></div><pre>${highlighted}</pre>`;
        contextEl.classList.remove("empty-state");
    } else {
        contextEl.innerHTML = `<span class="empty-state">${i18n("js.no_passage")}</span>`;
        contextEl.classList.add("empty-state");
    }

    // Citation (English source text; the fallback is a UI message, so it gets its own direction)
    const citationEl = document.getElementById("citationText");
    if (pair.citation_raw_text) {
        citationEl.textContent = pair.citation_raw_text.substring(0, 10000);
    } else {
        citationEl.innerHTML = `<span class="empty-state">${i18n("js.no_citation_text")}</span>`;
    }

    // Note: citation_title, citation_journal, and citation_year are not in the dataset
    // Only citation_source_url and citation_raw_text are available
    document.getElementById("citationMeta").textContent = "—";

    // Source link: the citation TITLE is the link text (falls back to the site name), the URL is the target
    const urlEl = document.getElementById("citationUrl");
    if (pair.citation_source_url) {
        urlEl.href = pair.citation_source_url;
        urlEl.rel = "noopener noreferrer";
        urlEl.title = pair.citation_source_url;
        urlEl.setAttribute("dir", "auto");
        let label = (pair.citation_title || "").trim();
        if (!label) {
            try { label = new URL(pair.citation_source_url).hostname; } catch { label = pair.citation_source_url.substring(0, 60); }
        }
        urlEl.textContent = label;
        urlEl.style.pointerEvents = "";
        urlEl.style.color = "#059669";
    } else {
        urlEl.textContent = i18n("js.no_url");
        urlEl.href = "#";
        urlEl.style.pointerEvents = "none";
        urlEl.style.color = "#999";
    }
}

function clearForm() {
    document.querySelectorAll("input[name='label']").forEach((el) => (el.checked = false));
    document.getElementById("quote").value = "";
    document.getElementById("explanation").value = "";
    document.getElementById("quote").focus();
}

function disableForm() {
    document.querySelectorAll("#annotationForm input, #annotationForm textarea, #annotationForm button").forEach(
        (el) => (el.disabled = true)
    );
}

function validateForm() {
    const label = document.querySelector("input[name='label']:checked");
    const quote = document.getElementById("quote").value.trim();
    const explanation = document.getElementById("explanation").value.trim();
    const errors = [];

    if (!label) {
        errors.push(i18n("js.pick_label"));
    }

    if (!quote) {
        errors.push(i18n("js.pick_quote"));
    }

    if (!explanation) {
        errors.push(i18n("js.pick_explanation"));
    }

    if (errors.length > 0) {
        showStatus("error", i18n("js.complete_form") + "\n" + errors.join("\n"));
        return false;
    }

    return true;
}

async function savePair() {
    if (isSaving) return;
    if (!currentPair) return;
    if (!validateForm()) return;

    isSaving = true;

    const label = document.querySelector("input[name='label']:checked").value;
    const quote = document.getElementById("quote").value.trim();
    const explanation = document.getElementById("explanation").value.trim();

    try {
        const response = await fetch("/api/annotation", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                pair_id: currentPair.id,
                label,
                quote,
                explanation,
            }),
        });

        if (!response.ok) {
            const data = await response.json();
            showStatus("error", data.error || i18n("js.save_failed"));
            return;
        }

        showStatus("success", i18n("js.saved_next"));
        clearDrafts();
        updateProgress();
        setTimeout(loadNextPair, 500);
    } catch (error) {
        showStatus("error", i18n("js.error_saving", { msg: error.message }));
    } finally {
        isSaving = false;
    }
}

async function skipPair() {
    if (!currentPair) return;

    try {
        const response = await fetch("/api/annotation/skip", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ pair_id: currentPair.id }),
        });

        if (!response.ok) {
            showStatus("error", i18n("js.skip_failed"));
            return;
        }

        showStatus("info", i18n("js.skipped"));
        updateProgress();
        setTimeout(loadNextPair, 500);
    } catch (error) {
        showStatus("error", i18n("js.error_skipping", { msg: error.message }));
    }
}

async function updateProgress() {
    try {
        const [progressRes, targetRes] = await Promise.all([
            fetch("/api/progress"),
            fetch("/api/user/target")
        ]);

        const data = await progressRes.json();
        const userData = await targetRes.json();

        const current = data.annotations_count || 0;
        const target = userData.annotation_target;

        let progressText = i18nPlural("js.annotations", current);
        let progressPercent = 0;

        if (target && target > 0) {
            progressPercent = Math.min(100, (current / target) * 100);
            progressText = `${current} / ${target}`;
            document.getElementById("target-info").textContent = i18n("js.target_info", { count: i18nPlural("js.annotations", target) });
        } else if (data.max_annotations_cap && data.max_annotations_cap > 0) {
            const remaining = data.remaining_until_cap || 0;
            progressPercent = Math.min(100, ((current / data.max_annotations_cap) * 100));
            progressText = `${current} / ${data.max_annotations_cap}`;
            document.getElementById("target-info").textContent = i18n("js.cap_info", { cap: i18nPlural("js.annotations", data.max_annotations_cap), remaining: remaining });
        } else {
            document.getElementById("target-info").textContent = i18n("js.no_target");
        }

        document.getElementById("progress-text").textContent = progressText;
        document.getElementById("progress-fill").style.width = progressPercent + "%";
    } catch (error) {
        console.error("Error updating progress:", error);
    }
}

async function loadUserTarget() {
    try {
        const response = await fetch("/api/user/target");
        const data = await response.json();
        if (data.annotation_target) {
            document.getElementById("targetInput").value = data.annotation_target;
        }
    } catch (error) {
        console.error("Error loading target:", error);
    }
}

function openTargetModal() {
    document.getElementById("targetModal").classList.remove("hidden");
    loadUserTarget();
}

function closeTargetModal() {
    document.getElementById("targetModal").classList.add("hidden");
}

async function saveTarget() {
    const target = document.getElementById("targetInput").value.trim();
    if (!target) {
        alert(i18n("js.enter_target"));
        return;
    }

    try {
        const response = await fetch("/api/user/target", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ target: parseInt(target) }),
        });

        if (!response.ok) {
            const data = await response.json();
            alert(data.error || i18n("js.save_target_failed"));
            return;
        }

        closeTargetModal();
        updateProgress();
        showStatus("success", i18n("js.target_updated"));
    } catch (error) {
        alert(i18n("js.error_saving_target", { msg: error.message }));
    }
}

async function clearTarget() {
    if (!confirm(i18n("js.confirm_clear_target"))) {
        return;
    }

    try {
        const response = await fetch("/api/user/target", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ target: null }),
        });

        if (!response.ok) {
            alert(i18n("js.clear_target_failed"));
            return;
        }

        closeTargetModal();
        updateProgress();
        showStatus("success", i18n("js.target_cleared"));
    } catch (error) {
        alert(i18n("js.error_clearing_target", { msg: error.message }));
    }
}

function showStatus(type, message) {
    const container = document.getElementById("status-container");
    const classes = {
        success: "status-success",
        error: "status-error",
        info: "status-info",
    };
    const className = classes[type] || "status-info";

    const el = document.createElement("div");
    el.className = `status-message ${className}`;
    el.textContent = message;
    container.innerHTML = "";
    container.appendChild(el);

    setTimeout(() => {
        if (container.contains(el)) {
            el.remove();
        }
    }, 5000);
}

function toggleCollapsible(event) {
    const header = event.currentTarget;
    const content = header.nextElementSibling;
    header.classList.toggle("open");
    content.classList.toggle("open");
}

// escapeHtml() and highlightFacts() live in fact_utils.js (loaded before this file).
