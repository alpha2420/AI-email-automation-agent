// This app is reverse-proxied under a subpath in production
// (go4database.in/AI-email-automation-agent/), but every fetch() call in this
// file targets an absolute "/api/..." URL. A leading slash resolves against
// the domain root regardless of what path the page is served from, so those
// requests would silently land on whatever OTHER app owns "/api/" at the
// domain root instead of this backend. Rewrite them here, once, using the
// prefix the backend injects via window.API_BASE (see main.py's read_root),
// rather than editing every call site.
// General Solution instance: show the solution's own name instead of
// Go4Database, and hide what only exists for the main Go4Database agent (the
// Sales Agent hand-off and Gemini "customized" first emails, which are written
// around Go4Database's own offers -- solutions send from their templates).
document.addEventListener("DOMContentLoaded", () => {
    const name = window.SOLUTION_NAME;
    if (!name) return;
    document.querySelectorAll("h2").forEach(h => { if (h.textContent.trim() === "Go4Database") h.textContent = name; });
    document.querySelectorAll(".terminal-title").forEach(t => { t.textContent = t.textContent.replace("Go4Database", name); });
    document.querySelectorAll("th").forEach(th => { if (th.textContent.trim() === "Matched Go4Database Offer") th.textContent = "Template"; });
    const handoff = document.getElementById("sales-handoff-section");
    if (handoff) handoff.style.display = "none";
    const mode = document.getElementById("import-content-mode");
    if (mode) {
        const custom = mode.querySelector('option[value="customized"]');
        if (custom) custom.remove();
        const remarks = mode.querySelector('option[value="remarks"]');
        if (remarks) remarks.remove();
        mode.value = "generic";
    }
    const senderName = document.getElementById("settings-sender-name");
    if (senderName && senderName.value === "Go4Database Sales Team") senderName.value = "";
});

// Every General Solution instance lives under the same domain (go4database.in/
// general_solution/s/<slug>/), so each one keeps its login under its own
// storage key -- otherwise opening one solution would log you out of the others
// and of the main Email Agent (which keeps the plain "session_token" key).
const SESSION_KEY = window.SOLUTION_NAME ? "session_token:" + (window.API_BASE || "") : "session_token";

(function patchFetchForSubpathMount() {
    const API_BASE = window.API_BASE || "";
    if (!API_BASE) return;
    const originalFetch = window.fetch.bind(window);
    window.fetch = (input, init) => {
        if (typeof input === "string" && input.startsWith("/api")) {
            input = API_BASE + input;
        } else if (input instanceof Request) {
            const u = new URL(input.url);
            if (u.pathname.startsWith("/api")) {
                input = new Request(API_BASE + u.pathname + u.search, input);
            }
        }
        return originalFetch(input, init);
    };
})();

// State Management
let state = {
    leads: [],
    logs: [],
    settings: {},
    campaignStatus: {},
    selectedLeadId: null,
    selectedHyperLeadId: null,
    activeSeqTab: 'initial_pitch',
    campaigns: [],
    activeCampaignId: null,
    users: [],
    currentUser: null
};

// Polling interval ID
let pollingIntervalId = null;

// FastAPI's `detail` field is a plain string for handler-raised HTTPExceptions,
// but an array of {msg, loc, ...} objects for automatic Pydantic validation
// errors (422s) -- naive string concatenation on the array renders as the
// useless "[object Object]". Normalize both shapes into one readable string.
function formatApiError(detail) {
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
        return detail.map(e => (e && e.msg) ? e.msg : JSON.stringify(e)).join("; ");
    }
    if (detail && typeof detail === "object") return JSON.stringify(detail);
    return String(detail);
}

// Document Ready
document.addEventListener("DOMContentLoaded", () => {
    initAuth();
    
    initTabs();
    initUpload();
    initTemplates();
    initSchedule();
    initSettings();
    initCampaignControls();
    initEmailEditor();
    initHyperAgent();
    initCampaignSelector();
    initSessionsDashboard();
    initTeamManagementUI();
    initLogoutButton();
    initLoginForm();
    initDeliverability();
    
    // Hook Hot Leads Assignee Filter
    const filterEl = document.getElementById("hot-leads-assignee-filter");
    if (filterEl) {
        filterEl.addEventListener("change", () => {
            renderHotLeadsTable();
        });
    }
});

// Theme Manager: Instantly Light & Dark themes
function initTheme() {
    const savedTheme = localStorage.getItem("ui_theme") || "light";
    if (savedTheme === "dark") {
        document.body.classList.add("dark-theme");
    }
    const btn = document.getElementById("btn-theme-toggle");
    if (btn) {
        updateThemeIcons(savedTheme);
        btn.onclick = () => {
            const isDark = document.body.classList.toggle("dark-theme");
            const newTheme = isDark ? "dark" : "light";
            localStorage.setItem("ui_theme", newTheme);
            updateThemeIcons(newTheme);
            if (typeof renderDashboard === "function" && document.getElementById("tab-overview")?.classList.contains("active")) {
                renderDashboard();
            }
        };
    }
}

function updateThemeIcons(theme) {
    const sun = document.querySelector("#btn-theme-toggle .sun-icon");
    const moon = document.querySelector("#btn-theme-toggle .moon-icon");
    if (sun && moon) {
        sun.style.display = theme === "dark" ? "block" : "none";
        moon.style.display = theme === "dark" ? "none" : "block";
    }
}

// Four sidebar sections; each shows its own pages as tabs along the top
function showSection(section) {
    if (!section) return;
    const bar = document.getElementById("section-tabs");
    if (bar) bar.dataset.current = section;
    document.body.dataset.section = section;   // Pause / Stop / Reset only show in Campaigns
    document.querySelectorAll(".nav-section").forEach(b => {
        b.classList.toggle("active", b.dataset.section === section);
        // A section with no page this user may open is hidden
        const any = Array.from(document.querySelectorAll(`.section-tabs .nav-item[data-section="${b.dataset.section}"]`))
            .some(n => n.style.display !== "none");
        b.style.display = any ? "" : "none";
    });
}

// The auto-reply's default words - the same as MQL_AUTOREPLY_DEFAULT_TEXT in backend/main.py
const NURTURE_AUTOREPLY_TEXT = "Hello! Thank you for your interest in Go4Database.\n\n"
    + "Our sales team will get back to you shortly with more details on how we can help, including a free data sample you can evaluate.\n\n"
    + "Looking forward to connecting!";
const MQL_AUTOREPLY_TEXT = "Hello! Thank you for reaching out to Go4Database.\n\n"
    + "We\u2019ve received your enquiry. Our team will review your requirements and get back to you shortly with a relevant data sample for evaluation.\n\n"
    + "Looking forward to connecting!";

// Tab Management
function initTabs() {
    initTheme();
    const navItems = document.querySelectorAll(".nav-item");
    const panes = document.querySelectorAll(".tab-pane");
    const pageTitle = document.getElementById("page-title");
    const pageSubtitle = document.getElementById("page-subtitle");

    const titles = {
        'sessions': { title: 'Campaigns', sub: 'Every campaign: start, pause and see how each one is doing.' },
        'customers': { title: 'Customers', sub: 'Everyone using the email platform: approve new sign-ups, see each workspace\'s usage, suspend, log in as, reset passwords.' },
        'overview': { title: 'Overview', sub: 'How your emails and replies are doing, night by night.' },
        'import': { title: 'New Campaign', sub: 'Pick the emails, mailboxes and hours, then upload your list.' },
        'inbox': { title: 'Inbox', sub: 'Browse a sender mailbox directly -- Inbox, Sent and Spam/Junk -- read-only.' },
        'verification': { title: 'Email Verification', sub: 'Check which addresses in a list are real, working mailboxes.' },
        'leads': { title: 'Leads & ICP Matching', sub: 'Every lead in your campaigns, its status and its AI match.' },
        'hot-leads': { title: 'Hot Leads (Interested Prospects)', sub: 'Centralized directory of interested prospects who replied positively. Copy details or reply directly.' },
        'replies': { title: 'Replies Inbox', sub: 'Review replies received from email targets and their automated AI classifications.' },
        'reply-center': { title: 'Replies & Alerts', sub: 'Every reply, auto-reply and bounce from every campaign and mailbox, newest first, with alerts when a new one arrives.' },
        'agent-training': { title: 'Agent Training & Pipeline', sub: 'Customize SDR stage transition guidelines and track prospect progression.' },
        'hyper-agent': { title: 'Hyper-Agent Workspace', sub: 'Manage hyper-personalized conversation guidelines and draft responses for hot leads.' },
        'email-preview': { title: 'Email Editor', sub: 'Read and edit the emails each lead gets.' },
        'warmup': { title: 'Warmup', sub: 'Mailbox-to-mailbox warmup network, health scores, and spam checks for every mailbox.' },
        'deliverability': { title: 'Deliverability', sub: 'Send test emails to seed inboxes you control and check whether they land in Inbox or Spam per provider.' },
        'campaign-tracker': { title: 'Campaign Tracker', sub: 'Every campaign in one place -- sends per stage, junk, replies, and whether it still has anything left to send.' },
        'today': { title: 'Tonight', sub: 'What goes out tonight: first emails, follow-ups due, each campaign\'s hours and whether its mailboxes have room.' },
        'lead-lookup': { title: 'Find a Lead', sub: 'Anyone you have ever emailed: their campaign, the content they got, every email sent and every reply.' },
        'restarts': { title: 'Restarted campaigns', sub: 'How each restart is doing: emails sent since, new replies, positives and bounces.' },
        'send-report': { title: 'Send Report', sub: 'How many emails went out: per day, per campaign and per mailbox, split by first email and follow-ups.' },
        'mailbox-availability': { title: 'Mailbox Availability', sub: 'See which mailboxes still have room in today\'s daily cap before starting a new campaign.' },
        'mailboxes': { title: 'Mailboxes & Tracking', sub: 'Sender mailboxes by provider, send / receive / tracking tests, and bounces, spam and unsubscribes from your relays.' },
        'spam-monitor': { title: 'Spam Monitor', sub: 'Which sending domains and mailboxes are landing in spam -- blocklists, authentication and inbox-placement tests.' },
        'settings': { title: 'Settings', sub: 'Configure API keys, SMTP credentials, and sequence automation parameters.' }
    };

    navItems.forEach(item => {
        item.addEventListener("click", () => {
            const tab = item.getAttribute("data-tab");
            
            navItems.forEach(n => n.classList.remove("active"));
            panes.forEach(p => p.classList.remove("active"));
            
            item.classList.add("active");
            document.getElementById(`tab-${tab}`).classList.add("active");
            showSection(item.getAttribute("data-section"));
            
            const t = titles[tab] || { title: item.textContent.trim(), sub: "" };
            pageTitle.textContent = t.title;
            pageSubtitle.textContent = t.sub;

            // Lead-based tabs: fetch fresh data now instead of waiting for the next 5 s poll
            if (["leads", "hot-leads", "replies", "hyper-agent", "email-preview", "agent-training"].includes(tab)) {
                setTimeout(() => fetchState(true), 0);
            }

            // Import: mailbox quota changes all day (sends, new daily limits): reload it on every visit
            if (tab === 'import' && typeof loadImportCapacity === "function") loadImportCapacity();

            // Trigger data updates on specific tabs
            if (tab === 'customers') {
                renderCustomers();
            } else if (tab === 'overview') {
                renderDashboard();
            } else if (tab === 'sessions') {
                renderSessionsPage();
            } else if (tab === 'leads') {
                renderLeadsTable();
            } else if (tab === 'hot-leads') {
                renderHotLeadsTable();
            } else if (tab === 'replies') {
                renderRepliesTable();
            } else if (tab === 'reply-center') {
                renderReplyCenter();
            } else if (tab === 'agent-training') {
                loadSdrTrainingSettings();
                renderPipelineBoard();
            } else if (tab === 'hyper-agent') {
                renderHyperAgentTab();
            } else if (tab === 'email-preview') {
                renderOutreachQueue();
            } else if (tab === 'warmup') {
                renderWarmupNetwork();
                renderInboxTest();
            } else if (tab === 'deliverability') {
                renderSeedAccountsForm();
                renderDeliverabilityTests();
            } else if (tab === 'inbox') {
                initInboxTabIfNeeded();
            } else if (tab === 'verification') {
                renderVerificationBatches();
            } else if (tab === 'campaign-tracker') {
                renderCampaignTracker();
            } else if (tab === 'mailbox-availability') {
                renderMailboxAvailability();
            } else if (tab === 'restarts') {
                renderRestarts();
            } else if (tab === 'lead-lookup') {
                initLeadLookup();
            } else if (tab === 'send-report') {
                renderSendReport();
            } else if (tab === 'today') {
                renderToday();
            } else if (tab === 'mailboxes') {
                renderMailboxesTab();
            } else if (tab === 'spam-monitor') {
                renderSpamMonitor();
            }
        });
    });

    const btnSaveTraining = document.getElementById("btn-save-training");
    if (btnSaveTraining) {
        btnSaveTraining.addEventListener("click", saveSdrTrainingSettings);
    }

    // Sidebar sections open their first page the user may see (some are hidden by permissions)
    document.querySelectorAll(".nav-section").forEach(btn => {
        btn.addEventListener("click", () => {
            const pages = Array.from(document.querySelectorAll(`.section-tabs .nav-item[data-section="${btn.dataset.section}"]`))
                .filter(n => n.style.display !== "none");
            const page = pages.find(n => n.classList.contains("active")) || pages[0];
            if (page) page.click();
        });
    });
    // The Replies section shows the same unread count as its Replies & Alerts tab
    const rcBadge = document.getElementById("rc-nav-badge");
    const sectionBadge = document.getElementById("section-badge-replies");
    if (rcBadge && sectionBadge) {
        new MutationObserver(() => {
            sectionBadge.textContent = rcBadge.textContent;
            sectionBadge.style.display = rcBadge.style.display;
        }).observe(rcBadge, { attributes: true, childList: true, characterData: true, subtree: true });
    }
    const firstActive = document.querySelector(".nav-item.active");
    showSection(firstActive ? firstActive.getAttribute("data-section") : "campaigns");

    // Set initial title based on active tab button
    const activeNav = document.querySelector(".nav-item.active");
    if (activeNav) {
        const initialTab = activeNav.getAttribute("data-tab");
        if (titles[initialTab]) {
            pageTitle.textContent = titles[initialTab].title;
            pageSubtitle.textContent = titles[initialTab].sub;
        }
    }

    // Handle links in Quickstart panel
    document.querySelectorAll(".tab-link").forEach(link => {
        link.addEventListener("click", (e) => {
            e.preventDefault();
            const target = link.getAttribute("data-target");
            const navBtn = document.getElementById(`nav-${target}`);
            if (navBtn) navBtn.click();
        });
    });
}

// Fetch settings and API key status
async function fetchSettings() {
    if (state.currentUser && state.currentUser.role === "Sales Rep") {
        return;
    }
    try {
        const res = await fetch("/api/settings");
        state.settings = await res.json();
        populateSettingsInputs();
        renderImportSenderCheckboxes();
        
        // Update warning status
        const warning = document.getElementById("key-warning");
        const statusConfigured = document.getElementById("api-key-configured-status");
        const keyInput = document.getElementById("settings-api-key");
        
        if (state.settings.gemini_api_key) {
            warning.style.display = "none";
            if (statusConfigured) statusConfigured.style.display = "block";
            if (keyInput) keyInput.value = state.settings.gemini_api_key;
        } else {
            warning.style.display = "flex";
            if (statusConfigured) statusConfigured.style.display = "none";
        }
    } catch (e) {
        console.error("Error fetching settings:", e);
    }
}

// Fetch Campaign Status, Leads, and Logs
// Fetch Campaign Status, Leads, and Logs efficiently based on active tab
let _fetchStateBusy = false, _fetchStateAgain = false;
async function fetchState(force) {
    // One poll at a time: when the server is slow, 5-second polls used to pile up on each other.
    if (_fetchStateBusy) {
        if (force) _fetchStateAgain = true;      // a tab switch / click: run once more right after
        return;
    }
    if (!force && document.hidden) return;      // tab in the background: don't poll
    _fetchStateBusy = true;
    try {
        await _fetchStateInner();
    } finally {
        _fetchStateBusy = false;
        if (_fetchStateAgain) {
            _fetchStateAgain = false;
            setTimeout(() => fetchState(true), 0);
        }
    }
}

async function _fetchStateInner() {
    try {
        const role = state.currentUser ? state.currentUser.role : "Sales Rep";
        const activeNav = document.querySelector(".nav-item.active");
        const activeTab = activeNav ? activeNav.getAttribute("data-tab") : "sessions";
        
        if (role !== "Sales Rep") {
            // Fetch campaigns list dynamically to keep dropdown in sync
            await fetchCampaigns();
            
            // 1. Fetch Campaign Status
            const resStatus = await fetch("/api/campaign/status");
            if (resStatus.ok) {
                state.campaignStatus = await resStatus.json();
                updateCampaignButtons();
                updateOverviewMetrics();
            }
        }
        
        // Fetch Users only when on team management or settings
        if (role === "Admin" && (activeTab === "settings" || activeTab === "sessions")) {
            const resUsers = await fetch("/api/users");
            if (resUsers.ok) {
                state.users = await resUsers.json();
                renderTeamMembersTable();
            }
        }
        
        // Fetch Leads conditionally only when active tab requires lead data
        let leadsChanged = true;
        if (["leads", "hot-leads", "replies", "hyper-agent", "email-preview", "agent-training"].includes(activeTab)) {
            // the server answers 304 when nothing changed (ETag); the browser then hands back
            // its cached copy, so compare the text and skip re-rendering identical data
            const resLeads = await fetch("/api/leads");
            if (resLeads.ok) {
                const text = await resLeads.text();
                const key = (state.activeCampaignId || "") + "|" + text.length + "|" + text.slice(0, 200) + text.slice(-200);
                if (key === state._leadsKey && text === state._leadsText) {
                    leadsChanged = false;
                } else {
                    state.leads = JSON.parse(text);
                    state._leadsText = text;
                    state._leadsKey = key;
                }
            }
        }
        
        if (role !== "Sales Rep") {
            updateSetupSteps();
        }
        
        // Render current active tab view
        if (activeTab === "sessions") {
            renderSessionsPage();
        } else if (activeTab === "leads" && leadsChanged) {
            renderLeadsTable();
        } else if (activeTab === "hot-leads" && leadsChanged) {
            renderHotLeadsTable();
        } else if (activeTab === "replies" && leadsChanged) {
            renderRepliesTable();
        } else if (activeTab === "email-preview" && leadsChanged) {
            // Leads that arrive after the tab was opened: show the first one.
            renderOutreachQueue(true);
        } else if (activeTab === "hyper-agent" && leadsChanged) {
            renderHyperAgentTab(false);
        } else if (activeTab === "warmup") {
            renderWarmupNetwork(true);
        }
        
        // Fetch logs only when on overview or sessions tab
        if (role !== "Sales Rep" && ["overview", "sessions"].includes(activeTab)) {
            const resLogs = await fetch("/api/campaign/logs");
            if (resLogs.ok) {
                state.logs = await resLogs.json();
                renderLogsTerminal();
            }
        }
        
    } catch (e) {
        console.error("Error polling state:", e);
    }
}

// Fetch Campaign sessions list
async function fetchCampaigns() {
    if (state.currentUser && state.currentUser.role === "Sales Rep") {
        return;
    }
    try {
        const resList = await fetch("/api/campaigns");
        const campaigns = await resList.json();
        
        const resActive = await fetch("/api/campaigns/active");
        const { active_campaign_id } = await resActive.json();
        
        state.campaigns = campaigns;
        state.activeCampaignId = active_campaign_id;
        
        const select = document.getElementById("campaign-select");
        if (select) {
            // Check if active element is select. If so, skip rendering option list to avoid disrupting user interaction
            if (document.activeElement !== select) {
                // To minimize DOM operations, let's compare if option list is different
                const newHtml = campaigns.map(c => `<option value="${c.id}" ${c.id === active_campaign_id ? 'selected' : ''}>${c.name} (${c.size} leads)</option>`).join("");
                const currentHtml = Array.from(select.options).map(o => `<option value="${o.value}" ${o.selected ? 'selected' : ''}>${o.textContent}</option>`).join("");
                
                if (newHtml !== currentHtml) {
                    select.innerHTML = "";
                    campaigns.forEach(c => {
                        const opt = document.createElement("option");
                        opt.value = c.id;
                        opt.textContent = `${c.name} (${c.size} leads)`;
                        if (c.id === active_campaign_id) {
                            opt.selected = true;
                        }
                        select.appendChild(opt);
                    });
                }
            } else {
                if (select.value !== active_campaign_id) {
                    select.value = active_campaign_id;
                }
            }
        }
    } catch (e) {
        console.error("Error fetching campaigns:", e);
    }
}

// Initialize active switching and deletion interactions
function initCampaignSelector() {
    const select = document.getElementById("campaign-select");
    if (select) {
        select.addEventListener("change", async () => {
            const campaignId = select.value;
            try {
                const res = await fetch(`/api/campaigns/active/${campaignId}`, {
                    method: "POST"
                });
                if (res.ok) {
                    state.selectedLeadId = null;
                    document.getElementById("email-editor-workspace").style.display = "none";
                    document.getElementById("email-editor-empty-state").style.display = "block";
                    state.activeCampaignId = campaignId;
                    await fetchState();
                }
            } catch (e) {
                alert("Failed to switch campaign: " + e);
            }
        });
    }

    const btnDelete = document.getElementById("btn-delete-campaign");
    if (btnDelete) {
        btnDelete.addEventListener("click", async () => {
            const campaignId = state.activeCampaignId;
            if (!campaignId) return;
            
            const campaign = state.campaigns.find(c => c.id === campaignId);
            const name = campaign ? campaign.name : "this session";
            
            if (confirm(`Are you sure you want to delete "${name}"? All leads, logs, and drafts for this session will be permanently deleted.`)) {
                try {
                    const res = await fetch(`/api/campaigns/delete/${campaignId}`, {
                        method: "POST"
                    });
                    if (res.ok) {
                        state.selectedLeadId = null;
                        document.getElementById("email-editor-workspace").style.display = "none";
                        document.getElementById("email-editor-empty-state").style.display = "block";
                        await fetchCampaigns();
                        await fetchState();
                    }
                } catch (e) {
                    alert("Failed to delete campaign: " + e);
                }
            }
        });
    }
}

function initSettings() {
    const btnSave = document.getElementById("btn-save-settings");
    
    btnSave.addEventListener("click", async () => {
        const warmupSchedule = {};
        document.querySelectorAll(".warmup-day-input").forEach(inp => {
            warmupSchedule[inp.dataset.day] = parseInt(inp.value) || 0;
        });

        const settings = {
            gemini_api_key: document.getElementById("settings-api-key").value.trim ? document.getElementById("settings-api-key").value.trim() : document.getElementById("settings-api-key").value,
            intent_playbook: (document.getElementById("settings-intent-playbook") || {}).value || "",
            smtp_server: document.getElementById("settings-smtp-server").value,
            smtp_port: parseInt(document.getElementById("settings-smtp-port").value) || 587,
            imap_server: document.getElementById("settings-imap-server").value,
            imap_port: parseInt(document.getElementById("settings-imap-port").value) || 993,
            smtp_user: document.getElementById("settings-smtp-user").value,
            smtp_password: document.getElementById("settings-smtp-pass").value,
            sender_name: document.getElementById("settings-sender-name").value,
            sender_email: document.getElementById("settings-sender-email").value,
            daily_cap: parseInt(document.getElementById("settings-primary-daily-cap").value) || 50,
            daily_limit: parseInt(document.getElementById("settings-limit").value) || 50,
            min_delay: parseInt(document.getElementById("settings-min-delay").value) || 5,
            max_delay: parseInt(document.getElementById("settings-max-delay").value) || 5,
            followup_delay_1_hours: parseFloat(document.getElementById("settings-followup-delay-1").value) || 48,
            followup_delay_2_hours: parseFloat(document.getElementById("settings-followup-delay-2").value) || 48,
            followup_delay_3_hours: parseFloat(document.getElementById("settings-followup-delay-3").value) || 48,
            auto_followup_delay_days: parseFloat(document.getElementById("settings-followup-delay-1").value) || 48,
            automation_mode: document.getElementById("settings-auto-mode").checked,
            sender_accounts: state.settings.sender_accounts || [],
            warmup_total_cap: parseInt(document.getElementById("settings-warmup-total-cap").value) || 50,
            allow_duplicate_leads: document.getElementById("settings-allow-duplicate-leads").checked,
            pause_on_warmup_complete: document.getElementById("settings-pause-on-warmup-complete").checked,
            mql_autoreply_enabled: document.getElementById("settings-mql-autoreply-enabled").checked,
            mql_autoreply_cc: document.getElementById("settings-mql-autoreply-cc").value.trim(),
            mql_autoreply_text: document.getElementById("settings-mql-autoreply-text").value.trim() || MQL_AUTOREPLY_TEXT,
            nurture_autoreply_enabled: document.getElementById("settings-nurture-autoreply-enabled").checked,
            nurture_autoreply_text: document.getElementById("settings-nurture-autoreply-text").value.trim() || NURTURE_AUTOREPLY_TEXT,
            sales_handoff_enabled: document.getElementById("settings-sales-handoff-enabled").checked,
            sales_handoff_url: document.getElementById("settings-sales-handoff-url").value.trim(),
            sales_handoff_secret: document.getElementById("settings-sales-handoff-secret").value || "__UNCHANGED__",
            warmup_schedule: warmupSchedule
        };
        
        try {
            const res = await fetch("/api/settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(settings)
            });
            const data = await res.json();
            if (data.status === "success") {
                state.settings = data.settings;
                alert("Settings saved successfully!");
                fetchSettings();
            }
        } catch (e) {
            alert("Failed to save settings: " + e);
        }
    });
    const inputSmtpUser = document.getElementById("settings-smtp-user");
    if (inputSmtpUser) {
        inputSmtpUser.addEventListener("input", (e) => {
            const val = e.target.value.trim().toLowerCase();
            const smtpServerInput = document.getElementById("settings-smtp-server");
            const smtpPortInput = document.getElementById("settings-smtp-port");
            const imapServerInput = document.getElementById("settings-imap-server");
            const imapPortInput = document.getElementById("settings-imap-port");
            
            if (val.includes("@outlook.com") || val.includes("@hotmail.com") || val.includes("@live.com") || val.includes("@msn.com") || val.includes("@office365.com")) {
                if (smtpServerInput) smtpServerInput.value = "smtp.office365.com";
                if (smtpPortInput) smtpPortInput.value = "587";
                if (imapServerInput) imapServerInput.value = "outlook.office365.com";
                if (imapPortInput) imapPortInput.value = "993";
            } else if (val.includes("@gmail.com")) {
                if (smtpServerInput) smtpServerInput.value = "smtp.gmail.com";
                if (smtpPortInput) smtpPortInput.value = "587";
                if (imapServerInput) imapServerInput.value = "imap.gmail.com";
                if (imapPortInput) imapPortInput.value = "993";
            } else if (val.includes("@yahoo.com") || val.includes("@myyahoo.com")) {
                if (smtpServerInput) smtpServerInput.value = "smtp.mail.yahoo.com";
                if (smtpPortInput) smtpPortInput.value = "587";
                if (imapServerInput) imapServerInput.value = "imap.mail.yahoo.com";
                if (imapPortInput) imapPortInput.value = "993";
            } else if (val.includes("@zoho.com") || val.includes("@zohomail.com")) {
                if (smtpServerInput) smtpServerInput.value = "smtp.zoho.com";
                if (smtpPortInput) smtpPortInput.value = "587";
                if (imapServerInput) imapServerInput.value = "imap.zoho.com";
                if (imapPortInput) imapPortInput.value = "993";
            }
        });
    }

    initRotationAccountsUI();
}

// Populate Settings Form once loaded
function populateSettingsInputs() {
    if (!state.settings) return;
    
    document.getElementById("settings-api-key").value = state.settings.gemini_api_key || "";
    const playbookEl = document.getElementById("settings-intent-playbook");
    if (playbookEl) {
        playbookEl.value = state.settings.intent_playbook || "";
        if (!playbookEl.value) {
            fetch("/api/intent-playbook-default").then(r => r.ok ? r.json() : null)
                .then(d => { if (d && !playbookEl.value) playbookEl.value = d.playbook; }).catch(() => {});
        }
    }
    document.getElementById("settings-smtp-server").value = state.settings.smtp_server || "";
    document.getElementById("settings-smtp-port").value = state.settings.smtp_port || 587;
    document.getElementById("settings-imap-server").value = state.settings.imap_server || "";
    document.getElementById("settings-imap-port").value = state.settings.imap_port || 993;
    document.getElementById("settings-smtp-user").value = state.settings.smtp_user || "";
    document.getElementById("settings-smtp-pass").value = state.settings.smtp_password || "";
    document.getElementById("settings-sender-name").value = state.settings.sender_name || "";
    document.getElementById("settings-sender-email").value = state.settings.sender_email || "";
    document.getElementById("settings-primary-daily-cap").value = state.settings.daily_cap || 50;
    document.getElementById("settings-limit").value = state.settings.daily_limit || 50;
    document.getElementById("settings-min-delay").value = state.settings.min_delay || 5;
    document.getElementById("settings-max-delay").value = state.settings.max_delay || state.settings.min_delay || 5;
    document.getElementById("settings-followup-delay-1").value = state.settings.followup_delay_1_hours || 48;
    document.getElementById("settings-followup-delay-2").value = state.settings.followup_delay_2_hours || 48;
    document.getElementById("settings-followup-delay-3").value = state.settings.followup_delay_3_hours || 48;
    document.getElementById("settings-auto-mode").checked = state.settings.automation_mode || false;
    document.getElementById("settings-warmup-total-cap").value = state.settings.warmup_total_cap || 50;
    document.getElementById("settings-allow-duplicate-leads").checked = state.settings.allow_duplicate_leads !== false;
    document.getElementById("settings-pause-on-warmup-complete").checked = state.settings.pause_on_warmup_complete === true;
    // On unless switched off; the team's address CC'd unless changed (owner, 2026-11-10)
    document.getElementById("settings-mql-autoreply-enabled").checked = state.settings.mql_autoreply_enabled !== false;
    document.getElementById("settings-mql-autoreply-cc").value = state.settings.mql_autoreply_cc ?? "anna@go4database.com";
    document.getElementById("settings-mql-autoreply-text").value = state.settings.mql_autoreply_text || MQL_AUTOREPLY_TEXT;
    document.getElementById("settings-nurture-autoreply-enabled").checked = state.settings.nurture_autoreply_enabled !== false;
    document.getElementById("settings-nurture-autoreply-text").value = state.settings.nurture_autoreply_text || NURTURE_AUTOREPLY_TEXT;
    document.getElementById("settings-sales-handoff-enabled").checked = state.settings.sales_handoff_enabled === true;
    document.getElementById("settings-sales-handoff-url").value = state.settings.sales_handoff_url || "";
    document.getElementById("settings-sales-handoff-secret").value = "";
    document.getElementById("settings-sales-handoff-secret").placeholder =
        state.settings.sales_handoff_secret ? "•••••••• (set, leave blank to keep)" : "same as in the Sales Agent";

    const warmupTbody = document.getElementById("warmup-schedule-tbody");
    if (warmupTbody) {
        warmupTbody.innerHTML = "";
        const schedule = state.settings.warmup_schedule || {
            "1": 5, "2": 8, "3": 10, "4": 12, "5": 15, "6": 18, "7": 20,
            "8": 25, "9": 30, "10": 35, "11": 40, "12": 45, "13": 50, "14": 50
        };
        for (let day = 1; day <= 14; day++) {
            const tr = document.createElement("tr");
            const dayCell = document.createElement("td");
            dayCell.innerHTML = `<strong>Day ${day}</strong>`;
            
            const limitCell = document.createElement("td");
            const input = document.createElement("input");
            input.type = "number";
            input.className = "form-control form-control-sm warmup-day-input";
            input.style.width = "120px";
            input.dataset.day = day;
            input.value = schedule[day] || schedule[String(day)] || 50;
            limitCell.appendChild(input);
            
            tr.appendChild(dayCell);
            tr.appendChild(limitCell);
            warmupTbody.appendChild(tr);
        }
    }

    renderRotationAccounts();
}

function renderRotationAccounts() {
    const tbody = document.getElementById("rotation-accounts-tbody");
    if (!tbody) return;
    
    tbody.innerHTML = "";
    const accounts = state.settings.sender_accounts || [];
    
    if (accounts.length === 0) {
        tbody.innerHTML = `
            <tr>
                <td colspan="8" class="text-center text-muted" style="padding: 20px;">
                    No additional rotation accounts added yet. Primary sender account will be used exclusively.
                </td>
            </tr>
        `;
        return;
    }
    
    accounts.forEach(acc => {
        const tr = document.createElement("tr");
        
        const nameCell = document.createElement("td");
        nameCell.textContent = acc.name || "Unnamed";
        tr.appendChild(nameCell);
        
        const emailCell = document.createElement("td");
        emailCell.textContent = acc.smtp_user || "";
        tr.appendChild(emailCell);
        
        const smtpCell = document.createElement("td");
        smtpCell.textContent = `${acc.smtp_server}:${acc.smtp_port}`;
        tr.appendChild(smtpCell);
        
        const imapCell = document.createElement("td");
        imapCell.textContent = `${acc.imap_server || "Autodetect"}:${acc.imap_port || "993"}`;
        tr.appendChild(imapCell);

        const capCell = document.createElement("td");
        const capInput = document.createElement("input");
        capInput.type = "number";
        capInput.min = "1";
        capInput.value = acc.daily_cap || 50;
        capInput.style.width = "70px";
        capInput.className = "form-control";
        capInput.style.padding = "4px 6px";
        capInput.style.fontSize = "12px";
        capInput.addEventListener("change", () => {
            const val = parseInt(capInput.value, 10);
            if (!val || val < 1) {
                alert("Daily cap must be a positive number.");
                capInput.value = acc.daily_cap || 50;
                return;
            }
            updateRotationAccountCap(acc.id, val);
        });
        capCell.appendChild(capInput);
        const capSuffix = document.createElement("span");
        capSuffix.textContent = "/day";
        capSuffix.style.marginLeft = "4px";
        capSuffix.style.fontSize = "11px";
        capSuffix.className = "text-muted";
        capCell.appendChild(capSuffix);
        tr.appendChild(capCell);

        const replyCell = document.createElement("td");
        if (acc.receive_only) {
            replyCell.innerHTML = '<span class="text-muted" style="font-size: 11px;">Receive-only mailbox</span>';
        } else {
            const replyInput = document.createElement("input");
            replyInput.type = "email";
            replyInput.value = acc.reply_to || "";
            replyInput.placeholder = "Own inbox (leave blank)";
            replyInput.className = "form-control";
            replyInput.style.width = "160px";
            replyInput.style.padding = "4px 6px";
            replyInput.style.fontSize = "12px";
            replyInput.addEventListener("change", () => {
                updateRotationAccountReplyTo(acc.id, replyInput.value.trim());
            });
            replyCell.appendChild(replyInput);
        }
        tr.appendChild(replyCell);

        // Status cell with toggle
        const statusCell = document.createElement("td");
        const isActive = acc.is_active !== false;
        
        const toggleLabel = document.createElement("label");
        toggleLabel.className = "toggle-switch-label";
        toggleLabel.style.display = "inline-flex";
        toggleLabel.style.alignItems = "center";
        
        const toggleInput = document.createElement("input");
        toggleInput.type = "checkbox";
        toggleInput.checked = isActive;
        toggleInput.addEventListener("change", () => toggleRotationAccountActive(acc.id));
        
        const toggleSlider = document.createElement("span");
        toggleSlider.className = "toggle-switch-slider";
        
        toggleLabel.appendChild(toggleInput);
        toggleLabel.appendChild(toggleSlider);
        statusCell.appendChild(toggleLabel);
        tr.appendChild(statusCell);
        
        // Actions cell with delete button
        const actionsCell = document.createElement("td");
        const btnDelete = document.createElement("button");
        btnDelete.className = "btn btn-secondary";
        btnDelete.style.padding = "4px 8px";
        btnDelete.style.fontSize = "11px";
        btnDelete.style.backgroundColor = "#ef4444";
        btnDelete.style.color = "#ffffff";
        btnDelete.style.border = "none";
        btnDelete.style.borderRadius = "4px";
        btnDelete.style.cursor = "pointer";
        btnDelete.textContent = "Delete";
        btnDelete.addEventListener("click", () => deleteRotationAccount(acc.id));
        
        actionsCell.appendChild(btnDelete);
        tr.appendChild(actionsCell);
        
        tbody.appendChild(tr);
    });
}

async function saveRotationAccountsToServer() {
    try {
        const res = await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(state.settings)
        });
        const data = await res.json();
        if (data.status === "success") {
            state.settings = data.settings;
            renderRotationAccounts();
        }
    } catch (e) {
        console.error("Failed to sync rotation accounts:", e);
        alert("Failed to sync rotation accounts with backend: " + e);
    }
}

function toggleRotationAccountActive(id) {
    if (!state.settings.sender_accounts) return;
    const acc = state.settings.sender_accounts.find(a => a.id === id);
    if (acc) {
        acc.is_active = (acc.is_active === false) ? true : false;
        saveRotationAccountsToServer();
    }
}

function updateRotationAccountCap(id, newCap) {
    if (!state.settings.sender_accounts) return;
    const acc = state.settings.sender_accounts.find(a => a.id === id);
    if (acc) {
        acc.daily_cap = newCap;
        saveRotationAccountsToServer();
    }
}

function updateRotationAccountReplyTo(id, newReplyTo) {
    if (!state.settings.sender_accounts) return;
    const acc = state.settings.sender_accounts.find(a => a.id === id);
    if (acc) {
        acc.reply_to = newReplyTo;
        saveRotationAccountsToServer();
    }
}

function deleteRotationAccount(id) {
    if (!state.settings.sender_accounts) return;
    if (confirm("Are you sure you want to remove this account from the rotation pool?")) {
        state.settings.sender_accounts = state.settings.sender_accounts.filter(a => a.id !== id);
        saveRotationAccountsToServer();
    }
}

function initRotationAccountsUI() {
    const btnAdd = document.getElementById("btn-add-rotation-account");
    if (!btnAdd) return;
    
    const inputRotationUser = document.getElementById("rotation-user");
    if (inputRotationUser) {
        inputRotationUser.addEventListener("input", (e) => {
            const val = e.target.value.trim().toLowerCase();
            const smtpServerInput = document.getElementById("rotation-smtp-server");
            const smtpPortInput = document.getElementById("rotation-smtp-port");
            const imapServerInput = document.getElementById("rotation-imap-server");
            const imapPortInput = document.getElementById("rotation-imap-port");
            
            if (val.includes("@outlook.com") || val.includes("@hotmail.com") || val.includes("@live.com") || val.includes("@msn.com") || val.includes("@office365.com")) {
                if (smtpServerInput) smtpServerInput.value = "smtp.office365.com";
                if (smtpPortInput) smtpPortInput.value = "587";
                if (imapServerInput) imapServerInput.value = "outlook.office365.com";
                if (imapPortInput) imapPortInput.value = "993";
            } else if (val.includes("@gmail.com")) {
                if (smtpServerInput) smtpServerInput.value = "smtp.gmail.com";
                if (smtpPortInput) smtpPortInput.value = "587";
                if (imapServerInput) imapServerInput.value = "imap.gmail.com";
                if (imapPortInput) imapPortInput.value = "993";
            } else if (val.includes("@yahoo.com") || val.includes("@myyahoo.com")) {
                if (smtpServerInput) smtpServerInput.value = "smtp.mail.yahoo.com";
                if (smtpPortInput) smtpPortInput.value = "587";
                if (imapServerInput) imapServerInput.value = "imap.mail.yahoo.com";
                if (imapPortInput) imapPortInput.value = "993";
            } else if (val.includes("@zoho.com") || val.includes("@zohomail.com")) {
                if (smtpServerInput) smtpServerInput.value = "smtp.zoho.com";
                if (smtpPortInput) smtpPortInput.value = "587";
                if (imapServerInput) imapServerInput.value = "imap.zoho.com";
                if (imapPortInput) imapPortInput.value = "993";
            }
        });
    }
    
    btnAdd.addEventListener("click", () => {
        const nameVal = document.getElementById("rotation-name").value.trim();
        const userVal = document.getElementById("rotation-user").value.trim();
        const passVal = document.getElementById("rotation-pass").value;
        const fromEmailVal = document.getElementById("rotation-from-email").value.trim();
        const smtpServerVal = document.getElementById("rotation-smtp-server").value.trim();
        const smtpPortVal = parseInt(document.getElementById("rotation-smtp-port").value) || 587;
        const imapServerVal = document.getElementById("rotation-imap-server").value.trim();
        const imapPortVal = parseInt(document.getElementById("rotation-imap-port").value) || 993;
        const dailyCapVal = parseInt(document.getElementById("rotation-daily-cap").value) || 50;
        const replyToVal = document.getElementById("rotation-reply-to").value.trim();
        const receiveOnlyVal = document.getElementById("rotation-receive-only").checked;

        if (!nameVal || !userVal || !passVal) {
            alert("Sender Name, Username, and Password are required fields.");
            return;
        }

        if (!state.settings.sender_accounts) {
            state.settings.sender_accounts = [];
        }

        // Unique ID
        const newAcc = {
            id: "rot_" + Date.now() + "_" + Math.random().toString(36).substr(2, 5),
            name: nameVal,
            smtp_user: userVal,
            smtp_password: passVal,
            // Falls back to the auth username when left blank (the normal
            // case for Gmail/Zoho, where the mailbox IS the login). Only
            // needed when auth username isn't a real address, e.g. SendGrid's
            // "apikey" username with a separately-verified From address.
            email: fromEmailVal || userVal,
            smtp_server: smtpServerVal || "smtp.gmail.com",
            smtp_port: smtpPortVal,
            imap_server: imapServerVal,
            imap_port: imapPortVal,
            is_active: true,
            daily_cap: dailyCapVal,
            reply_to: replyToVal,
            receive_only: receiveOnlyVal
        };

        state.settings.sender_accounts.push(newAcc);
        saveRotationAccountsToServer();

        // Reset inputs
        document.getElementById("rotation-name").value = "";
        document.getElementById("rotation-user").value = "";
        document.getElementById("rotation-pass").value = "";
        document.getElementById("rotation-from-email").value = "";
        document.getElementById("rotation-smtp-server").value = "smtp.gmail.com";
        document.getElementById("rotation-smtp-port").value = "587";
        document.getElementById("rotation-imap-server").value = "";
        document.getElementById("rotation-imap-port").value = "993";
        document.getElementById("rotation-daily-cap").value = "50";
        document.getElementById("rotation-reply-to").value = "";
        document.getElementById("rotation-receive-only").checked = false;
    });
}

// Ingestion (Drag-and-Drop + Pasted Table)
function initUpload() {
    const dropzone = document.getElementById("file-dropzone");
    const fileInput = document.getElementById("lead-file-input");
    const btnPaste = document.getElementById("btn-paste-import");
    const pasteInput = document.getElementById("paste-input");
    const campaignNameInput = document.getElementById("import-campaign-name");
    
    // File browse
    fileInput.addEventListener("change", () => {
        if (fileInput.files.length > 0) {
            uploadFile(fileInput.files[0]);
        }
    });
    
    // Drag & Drop
    dropzone.addEventListener("dragover", (e) => {
        e.preventDefault();
        dropzone.classList.add("dragover");
    });
    
    dropzone.addEventListener("dragleave", () => {
        dropzone.classList.remove("dragover");
    });
    
    dropzone.addEventListener("drop", (e) => {
        e.preventDefault();
        dropzone.classList.remove("dragover");
        if (e.dataTransfer.files.length > 0) {
            uploadFile(e.dataTransfer.files[0]);
        }
    });
    
    // Paste upload
    btnPaste.addEventListener("click", async () => {
        const text = pasteInput.value.trim();
        if (!text) {
            alert("Please paste some comma or tab-delimited lead table data first.");
            return;
        }

        const selectedSenders = getSelectedImportSenderEmails();
        if (getAllSenderEmails().length > 0 && document.querySelectorAll("#import-sender-checkboxes .import-sender-checkbox:checked").length === 0) {
            alert("Select at least one sender inbox for this session.");
            return;
        }

        btnPaste.disabled = true;
        btnPaste.textContent = "Importing...";

        const campaignName = campaignNameInput ? campaignNameInput.value.trim() : "";
        const startDateInput = document.getElementById("import-start-date");
        const startDate = startDateInput ? startDateInput.value : "";
        const campaignTypeInput = document.getElementById("import-campaign-type");
        const campaignType = campaignTypeInput ? campaignTypeInput.value : "warmup";
        const contentModeInput = document.getElementById("import-content-mode");
        const contentMode = contentModeInput ? contentModeInput.value : "customized";
        const selectedTemplateIds = getSelectedImportTemplateIds();
        if (contentMode === "generic" && selectedTemplateIds.length === 0) {
            alert("Select at least one template for this Generic-mode session (or switch back to Customized).");
            btnPaste.disabled = false;
            btnPaste.textContent = "Import Pasted Data";
            return;
        }

        const formData = new FormData();
        formData.append("pasted_data", text);
        if (selectedSenders.length > 0) {
            formData.append("allowed_emails", selectedSenders.join(","));
        }
        formData.append("campaign_type", campaignType);
        formData.append("content_mode", contentMode);
        if (contentMode === "generic") {
            formData.append("selected_template_ids", selectedTemplateIds.join(","));
        }
        if (campaignName) {
            formData.append("campaign_name", campaignName);
        }
        if (startDate) {
            formData.append("start_date", startDate);
        }
        if (!appendScheduleToFormData(formData) || !appendCapacityToFormData(formData)) {
            btnPaste.disabled = false;
            btnPaste.textContent = "Import Pasted Data";
            return;
        }

        try {
            const res = await fetch("/api/leads/upload", {
                method: "POST",
                body: formData
            });
            const data = await res.json();
            if (res.ok) {
                const skippedMsg = data.invalid_format_skipped ? ` (${data.invalid_format_skipped} row(s) had a malformed email address -- added and marked Junk, never sent to)` : "";
                const overMsg = data.over_capacity_count ? `\n\n${data.over_capacity_count} lead(s) were over the mailboxes' capacity (max ${data.max_leads}) and were NOT imported -- they're downloading now as a CSV for your next campaign.` : "";
                alert(`Successfully ingested ${data.added_count} leads!${skippedMsg}${overMsg}`);
                downloadOverCapacity(data.over_capacity, data.over_capacity_columns);
                pasteInput.value = "";
                if (campaignNameInput) campaignNameInput.value = "";
                if (startDateInput) startDateInput.value = "";
                await fetchCampaigns();
                document.getElementById("nav-leads").click();
            } else {
                alert("Import failed: " + data.detail);
            }
        } catch (e) {
            alert("Error sending pasted leads: " + e);
        } finally {
            btnPaste.disabled = false;
            btnPaste.textContent = "Import Pasted Data";
        }
    });
}

async function uploadFile(file) {
    if (getAllSenderEmails().length > 0 && document.querySelectorAll("#import-sender-checkboxes .import-sender-checkbox:checked").length === 0) {
        alert("Select at least one sender inbox for this session.");
        return;
    }

    const campaignNameInput = document.getElementById("import-campaign-name");
    const campaignName = campaignNameInput ? campaignNameInput.value.trim() : "";
    const startDateInput = document.getElementById("import-start-date");
    const startDate = startDateInput ? startDateInput.value : "";
    const campaignTypeInput = document.getElementById("import-campaign-type");
    const campaignType = campaignTypeInput ? campaignTypeInput.value : "warmup";
    const contentModeInput = document.getElementById("import-content-mode");
    const contentMode = contentModeInput ? contentModeInput.value : "customized";
    const selectedTemplateIds = getSelectedImportTemplateIds();
    if (contentMode === "generic" && selectedTemplateIds.length === 0) {
        alert("Select at least one template for this Generic-mode session (or switch back to Customized).");
        return;
    }
    const selectedSenders = getSelectedImportSenderEmails();

    const formData = new FormData();
    formData.append("file", file);
    formData.append("campaign_type", campaignType);
    formData.append("content_mode", contentMode);
    if (contentMode === "generic") {
        formData.append("selected_template_ids", selectedTemplateIds.join(","));
    }
    if (selectedSenders.length > 0) {
        formData.append("allowed_emails", selectedSenders.join(","));
    }
    if (campaignName) {
        formData.append("campaign_name", campaignName);
    }
    if (startDate) {
        formData.append("start_date", startDate);
    }
    if (!appendScheduleToFormData(formData) || !appendCapacityToFormData(formData)) {
        return;
    }

    const banner = document.querySelector(".dropzone-text");
    const originalText = banner.textContent;
    banner.textContent = `Uploading ${file.name}...`;
    
    try {
        const res = await fetch("/api/leads/upload", {
            method: "POST",
            body: formData
        });
        const data = await res.json();
        if (res.ok) {
            const skippedMsg = data.invalid_format_skipped ? ` (${data.invalid_format_skipped} row(s) had a malformed email address -- added and marked Junk, never sent to)` : "";
            const overMsg = data.over_capacity_count ? `\n\n${data.over_capacity_count} lead(s) were over the mailboxes' capacity (max ${data.max_leads}) and were NOT imported -- they're downloading now as a CSV for your next campaign.` : "";
            alert(`File parsed successfully! Ingested ${data.added_count} leads.${skippedMsg}${overMsg}`);
            downloadOverCapacity(data.over_capacity, data.over_capacity_columns);
            if (campaignNameInput) campaignNameInput.value = "";
            if (startDateInput) startDateInput.value = "";
            await fetchCampaigns();
            document.getElementById("nav-leads").click();
        } else {
            alert("Upload failed: " + data.detail);
        }
    } catch (e) {
        alert("Upload error: " + e);
    } finally {
        banner.textContent = originalText;
    }
}

// Email Templates (editable library backing "Generic" content-mode sessions)
const TEMPLATE_STAGES = [
    { key: "initial_pitch", label: "Initial Pitch" },
    { key: "follow_up_1", label: "Follow-Up 1" },
    { key: "follow_up_2", label: "Follow-Up 2" },
    { key: "follow_up_3", label: "Follow-Up 3" }
];
let cachedTemplates = [];
// The ten built-in Go4Database emails ("std:1".."std:10"), selectable next to
// the user's own templates. Always empty inside a General Solution.
let cachedStandardTemplates = [];

function getSelectedImportTemplateIds() {
    return Array.from(document.querySelectorAll("#import-template-checkboxes .import-template-checkbox:checked")).map(cb => cb.value);
}

function renderImportTemplateCheckboxes() {
    const container = document.getElementById("import-template-checkboxes");
    if (!container) return;
    if (cachedTemplates.length === 0 && cachedStandardTemplates.length === 0) {
        container.innerHTML = '<span class="text-muted" style="font-size:12px;">No templates yet -- create one in the Email Templates panel on the right.</span>';
        return;
    }
    // With no saved templates of your own, the 10 standard emails start ticked
    // so a Generic session can go straight out; otherwise your own start ticked.
    const ownTicked = cachedTemplates.length > 0;
    const row = (t, checked, kind) => `
        <label style="display:flex; align-items:center; gap:6px; margin:4px 0; cursor:pointer; font-size:12px;">
            <input type="checkbox" class="import-template-checkbox" data-kind="${kind}" value="${t.id}" ${checked ? "checked" : ""} style="margin:0; cursor:pointer; width:13px; height:13px;">
            <span>${escapeHtml(t.label)}</span>
        </label>`;
    let html = "";
    if (cachedTemplates.length > 0) {
        html += '<div style="font-size:11px; font-weight:700; text-transform:uppercase; opacity:.7; margin:2px 0 4px;">My templates</div>';
        html += cachedTemplates.map(t => row(t, true, "own")).join("");
    }
    if (cachedStandardTemplates.length > 0) {
        html += `<div style="font-size:11px; font-weight:700; text-transform:uppercase; opacity:.7; margin:${cachedTemplates.length ? "10px" : "2px"} 0 4px;">Standard emails (ready-made, ${cachedStandardTemplates.length})</div>`;
        html += cachedStandardTemplates.map(t => row(t, !ownTicked, "std")).join("");
    }
    container.innerHTML = html;
    const hasStd = cachedStandardTemplates.length > 0, hasOwn = cachedTemplates.length > 0;
    const stdBtn = document.getElementById("import-templates-standard");
    const ownBtn = document.getElementById("import-templates-own");
    if (stdBtn) stdBtn.style.display = hasStd && hasOwn ? "" : "none";
    if (ownBtn) ownBtn.style.display = hasStd && hasOwn ? "" : "none";
}

function tickImportTemplates(kind) {
    document.querySelectorAll("#import-template-checkboxes .import-template-checkbox").forEach(cb => {
        cb.checked = kind === "all" ? true : kind === "none" ? false : cb.dataset.kind === kind;
    });
}

function renderTemplatesList() {
    renderStandardTemplatesList();
    const listEl = document.getElementById("email-templates-list");
    if (!listEl) return;
    if (cachedTemplates.length === 0) {
        listEl.innerHTML = '<span class="text-muted">No templates yet. Click "+ New Template" to create your first one.</span>';
        return;
    }
    listEl.innerHTML = cachedTemplates.map(t => `
        <div style="display:flex; align-items:center; justify-content:space-between; gap:10px; padding:8px 0; border-bottom:1px solid rgba(255,255,255,0.06);">
            <div style="overflow:hidden;">
                <div style="font-weight:600;">${escapeHtml(t.label)}</div>
                <div class="text-muted" style="font-size:11px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${escapeHtml(t.initial_pitch.subject || "(no subject)")}</div>
            </div>
            <div style="display:flex; gap:6px; flex-shrink:0;">
                <button class="btn btn-secondary btn-sm template-edit-btn" data-id="${t.id}">Edit</button>
                <button class="btn btn-secondary btn-sm template-delete-btn" data-id="${t.id}" style="color:#b91c1c;">Delete</button>
            </div>
        </div>
    `).join("");
    listEl.querySelectorAll(".template-edit-btn").forEach(btn => {
        btn.addEventListener("click", () => openTemplateEditor(cachedTemplates.find(t => t.id === btn.dataset.id)));
    });
    listEl.querySelectorAll(".template-delete-btn").forEach(btn => {
        btn.addEventListener("click", () => deleteTemplate(btn.dataset.id));
    });
}

function renderStandardTemplatesList() {
    const listEl = document.getElementById("standard-templates-list");
    const wrap = document.getElementById("standard-templates-section");
    if (!listEl || !wrap) return;
    wrap.style.display = cachedStandardTemplates.length ? "block" : "none";
    listEl.innerHTML = cachedStandardTemplates.map(t => `
        <div style="display:flex; align-items:center; justify-content:space-between; gap:10px; padding:8px 0; border-bottom:1px solid rgba(255,255,255,0.06);">
            <div style="overflow:hidden;">
                <div style="font-weight:600;">${escapeHtml(t.label)}</div>
                <div class="text-muted" style="font-size:11px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${escapeHtml(t.initial_pitch.subject || "(no subject)")}</div>
            </div>
            <div style="display:flex; gap:6px; flex-shrink:0;">
                <button class="btn btn-secondary btn-sm template-std-copy-btn" data-id="${t.id}" title="Open in the editor; saving makes it one of your own templates">View / copy</button>
            </div>
        </div>
    `).join("");
    listEl.querySelectorAll(".template-std-copy-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            const t = cachedStandardTemplates.find(x => x.id === btn.dataset.id);
            if (!t) return;
            openTemplateEditor({ ...t, id: "", label: t.label.replace(/^Standard #\d+: /, "") + " (my copy)" }, "Copy of a standard email");
        });
    });
}

async function loadTemplates() {
    try {
        const res = await fetch("/api/templates");
        if (!res.ok) return;
        const data = await res.json();
        cachedTemplates = data.templates || [];
    } catch (e) {
        cachedTemplates = [];
    }
    try {
        const res = await fetch("/api/templates/standard");
        cachedStandardTemplates = res.ok ? ((await res.json()).templates || []) : [];
    } catch (e) {
        cachedStandardTemplates = [];
    }
    renderTemplatesList();
    renderImportTemplateCheckboxes();
}

function renderTemplateEditorStages(existing) {
    const container = document.getElementById("template-editor-stages");
    container.innerHTML = TEMPLATE_STAGES.map(stage => {
        const content = (existing && existing[stage.key]) || { subject: "", body: "" };
        return `
            <div class="form-group mb-3" style="padding:10px; background:rgba(255,255,255,0.03); border-radius:6px;">
                <label style="font-size:12px; font-weight:700;">${stage.label}</label>
                <input type="text" class="form-control template-stage-subject" data-stage="${stage.key}" placeholder="Subject" value="${escapeHtml(content.subject)}" style="margin-bottom:6px;">
                <textarea class="form-control template-stage-body" data-stage="${stage.key}" rows="3" placeholder="Body -- use {first_name}, {company}, {industry}, {title}, {location} to insert each contact's real data (see the variables guide above)">${escapeHtml(content.body)}</textarea>
            </div>
        `;
    }).join("");
}

function openTemplateEditor(existing, title) {
    document.getElementById("template-editor-title").textContent = title || (existing ? "Edit Template" : "New Template");
    document.getElementById("template-editor-id").value = existing ? existing.id : "";
    document.getElementById("template-editor-label").value = existing ? existing.label : "";
    document.getElementById("template-editor-signature").checked = !!(existing && existing.add_signature);
    document.getElementById("template-editor-logo").checked = existing ? existing.add_logo !== false : true;
    renderTemplateEditorStages(existing);
    document.getElementById("template-preview-box").style.display = "none";
    document.getElementById("template-editor").style.display = "block";
    document.getElementById("template-editor").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function closeTemplateEditor() {
    document.getElementById("template-editor").style.display = "none";
}

async function saveTemplateFromEditor() {
    const id = document.getElementById("template-editor-id").value;
    const label = document.getElementById("template-editor-label").value.trim();
    if (!label) {
        alert("Enter a template label.");
        return;
    }
    const payload = { label,
        add_signature: document.getElementById("template-editor-signature").checked,
        add_logo: document.getElementById("template-editor-logo").checked };
    TEMPLATE_STAGES.forEach(stage => {
        const subjectEl = document.querySelector(`.template-stage-subject[data-stage="${stage.key}"]`);
        const bodyEl = document.querySelector(`.template-stage-body[data-stage="${stage.key}"]`);
        payload[stage.key] = { subject: subjectEl.value, body: bodyEl.value };
    });

    const saveBtn = document.getElementById("btn-save-template");
    saveBtn.disabled = true;
    saveBtn.textContent = "Saving...";
    try {
        const res = await fetch(id ? `/api/templates/${id}` : "/api/templates", {
            method: id ? "PUT" : "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!res.ok) {
            alert("Failed to save template: " + (data.detail || res.statusText));
            return;
        }
        closeTemplateEditor();
        await loadTemplates();
    } catch (e) {
        alert("Error saving template: " + e);
    } finally {
        saveBtn.disabled = false;
        saveBtn.textContent = "Save Template";
    }
}

async function previewTemplateFromEditor() {
    const box = document.getElementById("template-preview-box");
    const btn = document.getElementById("btn-preview-template");
    const payload = {};
    TEMPLATE_STAGES.forEach(stage => {
        const subjectEl = document.querySelector(`.template-stage-subject[data-stage="${stage.key}"]`);
        const bodyEl = document.querySelector(`.template-stage-body[data-stage="${stage.key}"]`);
        payload[stage.key] = { subject: subjectEl.value, body: bodyEl.value };
    });
    btn.disabled = true;
    try {
        const res = await fetch("/api/templates/preview", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!res.ok) {
            alert("Preview failed: " + (data.detail || res.statusText));
            return;
        }
        const parts = TEMPLATE_STAGES.map(stage => {
            const d = data.drafts[stage.key];
            return `${stage.label}\nSubject: ${d.subject}\n${d.body}`;
        });
        box.textContent = `Preview for ${data.preview_for}\n\n` + parts.join("\n\n-----\n\n");
        box.style.display = "block";
    } catch (e) {
        alert("Error previewing template: " + e);
    } finally {
        btn.disabled = false;
    }
}

async function deleteTemplate(id) {
    if (!confirm("Delete this template? Any session already using it keeps working, but it will drop out of the pool for new sessions.")) return;
    try {
        const res = await fetch(`/api/templates/${id}`, { method: "DELETE" });
        if (!res.ok) {
            const data = await res.json();
            alert("Failed to delete: " + (data.detail || res.statusText));
            return;
        }
        await loadTemplates();
    } catch (e) {
        alert("Error deleting template: " + e);
    }
}

function initTemplates() {
    // Not fetched here -- see the comment in fetchCurrentUser: this early,
    // before login, there's no session token yet and the request just 401s.
    const contentModeInput = document.getElementById("import-content-mode");
    const selectorDiv = document.getElementById("import-template-selector");
    if (contentModeInput && selectorDiv) {
        const syncSelectorVisibility = () => {
            selectorDiv.style.display = contentModeInput.value === "generic" ? "block" : "none";
        };
        contentModeInput.addEventListener("change", syncSelectorVisibility);
        syncSelectorVisibility();
    }

    const selectAllBtn = document.getElementById("import-templates-select-all");
    const selectNoneBtn = document.getElementById("import-templates-select-none");
    if (selectAllBtn) selectAllBtn.addEventListener("click", () => tickImportTemplates("all"));
    if (selectNoneBtn) selectNoneBtn.addEventListener("click", () => tickImportTemplates("none"));
    const stdOnlyBtn = document.getElementById("import-templates-standard");
    if (stdOnlyBtn) stdOnlyBtn.addEventListener("click", () => tickImportTemplates("std"));
    const ownOnlyBtn = document.getElementById("import-templates-own");
    if (ownOnlyBtn) ownOnlyBtn.addEventListener("click", () => tickImportTemplates("own"));

    const newBtn = document.getElementById("btn-new-template");
    if (newBtn) newBtn.addEventListener("click", () => openTemplateEditor(null));
    const saveBtn = document.getElementById("btn-save-template");
    if (saveBtn) saveBtn.addEventListener("click", saveTemplateFromEditor);
    const previewBtn = document.getElementById("btn-preview-template");
    if (previewBtn) previewBtn.addEventListener("click", previewTemplateFromEditor);
    const cancelBtn = document.getElementById("btn-cancel-template");
    if (cancelBtn) cancelBtn.addEventListener("click", closeTemplateEditor);
}

// Per-campaign sending schedule (timezone, daily time window, days of week)
function getScheduleFormValues() {
    const instant = document.getElementById("import-schedule-instant").checked;
    const timezone = document.getElementById("import-schedule-timezone").value || "Asia/Kolkata";
    const from = document.getElementById("import-schedule-from").value || "18:30";
    const to = document.getElementById("import-schedule-to").value || "00:30";
    const days = Array.from(document.querySelectorAll("#import-schedule-days .schedule-day-cb:checked")).map(cb => cb.value);
    return { instant, timezone, from, to, days };
}

function appendScheduleToFormData(formData) {
    const s = getScheduleFormValues();
    if (s.days.length === 0) {
        alert("Select at least one sending day for the schedule.");
        return false;
    }
    formData.append("schedule_timezone", s.timezone);
    formData.append("schedule_days", s.days.join(","));
    formData.append("schedule_instant", s.instant ? "true" : "false");
    if (!s.instant) {
        formData.append("schedule_from", s.from);
        formData.append("schedule_to", s.to);
    }
    return true;
}

async function loadTimezones() {
    try {
        const res = await fetch("/api/timezones");
        if (res.ok) {
            const data = await res.json();
            const select = document.getElementById("import-schedule-timezone");
            select.innerHTML = data.timezones.map(tz => `<option value="${tz.value}">${escapeHtml(tz.label)}</option>`).join("");
            select.value = "Asia/Kolkata";
        }
    } catch (e) {
        // Leave the dropdown empty -- the backend still defaults to Asia/Kolkata if nothing is sent.
    }
}

function initSchedule() {
    // NOTE: not fetched here -- at DOMContentLoaded there is no session token
    // yet on a fresh login, so an authenticated GET fired this early always
    // 401s and silently leaves the dropdown empty forever (fetchCurrentUser's
    // post-login reload never re-ran it). loadTimezones() is instead called
    // from fetchCurrentUser once login actually succeeds -- see initAuth.
    const instantCb = document.getElementById("import-schedule-instant");
    const timeFields = document.getElementById("import-schedule-time-fields");
    if (instantCb && timeFields) {
        instantCb.addEventListener("change", () => {
            timeFields.style.display = instantCb.checked ? "none" : "block";
            // send now = no hours and every day (any day can still be unticked)
            if (instantCb.checked) document.querySelectorAll("#import-schedule-days .schedule-day-cb").forEach(cb => { cb.checked = true; });
        });
    }
}

// Inbox viewer (read-only IMAP browsing of a real sender mailbox)
const inboxState = { accountId: "", folder: "INBOX", page: 1, pageSize: 25, total: 0, initialized: false, messages: [], selectedId: null,
                     query: "", hasMore: false, accounts: [] };
const INBOX_PROVIDER = { google: "Gmail", zoho: "Zoho", microsoft: "Microsoft 365", brevo: "Brevo", sendgrid: "SendGrid",
                         mailgun: "Mailgun", smtp2go: "SMTP2GO", ses: "Amazon SES", hostinger: "Hostinger", other: "" };

function renderInboxAccountOptions() {
    const sel = document.getElementById("inbox-account-select");
    const q = ((document.getElementById("inbox-account-search") || {}).value || "").toLowerCase().trim();
    const words = q.split(/\s+/).filter(Boolean);
    const cur = sel.value;
    const list = inboxState.accounts.filter(a => {
        const t = [a.email, a.name, a.provider, INBOX_PROVIDER[a.provider] || "", a.active ? "on active" : "off inactive switched",
                   a.via === "zoho_api" ? "api" : "imap", a.readable ? "" : "unreadable"].join(" ").toLowerCase();
        return words.every(w => t.includes(w));
    });
    sel.innerHTML = `<option value="">${list.length ? `Select a mailbox... (${list.length} of ${inboxState.accounts.length})` : "No mailbox matches"}</option>` +
        list.map(a => `<option value="${escapeHtml(a.id)}" ${a.readable ? "" : "disabled"}>${escapeHtml(a.email)}  ·  ${escapeHtml(a.name || "")}${INBOX_PROVIDER[a.provider] ? "  ·  " + INBOX_PROVIDER[a.provider] : ""}${a.via === "zoho_api" ? " (API)" : ""}${a.active ? "" : "  ·  off"}${a.readable ? "" : "  ·  can't be read"}</option>`).join("");
    if (list.some(a => a.id === cur)) sel.value = cur;
}

// Deterministic per-sender color, Gmail-style avatar circles -- same email
// always gets the same color, spread across a fixed palette instead of a
// literal hash-to-hex (which tends to clump on muddy, low-contrast colors).
const _INBOX_AVATAR_COLORS = ["#7c3aed", "#0891b2", "#c2410c", "#15803d", "#be123c", "#4338ca", "#a16207", "#0f766e"];
function inboxAvatarColor(email) {
    let hash = 0;
    for (let i = 0; i < email.length; i++) hash = (hash * 31 + email.charCodeAt(i)) >>> 0;
    return _INBOX_AVATAR_COLORS[hash % _INBOX_AVATAR_COLORS.length];
}
function inboxAvatarInitial(name, email) {
    const source = (name || email || "?").trim();
    return source.charAt(0) || "?";
}
function inboxAvatarHtml(name, email, sizeClass) {
    const color = inboxAvatarColor(email || name || "");
    return `<div class="inbox-avatar ${sizeClass || ''}" style="background:${color};">${escapeHtml(inboxAvatarInitial(name, email))}</div>`;
}

function initInboxTabIfNeeded() {
    if (inboxState.initialized) return;
    inboxState.initialized = true;

    const accountSelect = document.getElementById("inbox-account-select");
    const folderSelect = document.getElementById("inbox-folder-select");
    const prevBtn = document.getElementById("inbox-prev-page");
    const nextBtn = document.getElementById("inbox-next-page");

    fetch("/api/inbox/accounts")
        .then(res => res.ok ? res.json() : Promise.reject(res))
        .then(data => {
            inboxState.accounts = (data.accounts || []).slice().sort((a, b) => (a.email || "").localeCompare(b.email || ""));
            renderInboxAccountOptions();
        })
        .catch(() => {
            accountSelect.innerHTML = '<option value="">Failed to load mailbox list</option>';
        });

    accountSelect.addEventListener("change", () => {
        inboxState.accountId = accountSelect.value;
        inboxState.page = 1;
        document.getElementById("inbox-message-detail").innerHTML = '<span class="text-muted">Select a message on the left to read it here.</span>';
        if (!inboxState.accountId) {
            folderSelect.disabled = true;
            folderSelect.innerHTML = '<option value="INBOX">Inbox</option>';
            document.getElementById("inbox-message-list").innerHTML = '<div class="text-muted" style="padding:16px 4px; font-size:13px;">Select a mailbox above to load its messages.</div>';
            document.getElementById("inbox-page-info").textContent = "";
            prevBtn.disabled = true;
            nextBtn.disabled = true;
            return;
        }
        loadInboxFolders();
    });

    folderSelect.addEventListener("change", () => {
        inboxState.folder = folderSelect.value;
        inboxState.page = 1;
        loadInboxMessages();
    });

    prevBtn.addEventListener("click", () => {
        if (inboxState.page > 1) {
            inboxState.page -= 1;
            loadInboxMessages();
        }
    });
    nextBtn.addEventListener("click", () => {
        if (inboxState.hasMore || inboxState.page * inboxState.pageSize < inboxState.total) {
            inboxState.page += 1;
            loadInboxMessages();
        }
    });

    const accSearch = document.getElementById("inbox-account-search");
    if (accSearch) accSearch.addEventListener("input", renderInboxAccountOptions);

    // Whole-folder search on the mail server (Enter, or a pause in typing)
    const searchInput = document.getElementById("inbox-search");
    const clearBtn = document.getElementById("inbox-search-clear");
    const runSearch = () => {
        const q = searchInput.value.trim();
        if (q === inboxState.query) return;
        inboxState.query = q;
        inboxState.page = 1;
        if (clearBtn) clearBtn.style.display = q ? "" : "none";
        if (inboxState.accountId) loadInboxMessages();
    };
    if (searchInput) {
        let t = null;
        searchInput.addEventListener("keydown", e => { if (e.key === "Enter") { clearTimeout(t); runSearch(); } });
        searchInput.addEventListener("input", () => { clearTimeout(t); t = setTimeout(runSearch, 700); });
    }
    if (clearBtn) clearBtn.addEventListener("click", () => { searchInput.value = ""; runSearch(); });
}

async function loadInboxFolders() {
    const folderSelect = document.getElementById("inbox-folder-select");
    folderSelect.disabled = true;
    folderSelect.innerHTML = '<option value="INBOX">Loading...</option>';
    try {
        const res = await fetch(`/api/inbox/folders?account_id=${encodeURIComponent(inboxState.accountId)}`);
        const data = await res.json();
        if (!res.ok) {
            document.getElementById("inbox-message-list").innerHTML = `<div class="text-muted" style="padding:16px 4px; font-size:13px; color:var(--color-danger);">${escapeHtml(data.detail || "Could not connect to this mailbox.")}</div>`;
            folderSelect.innerHTML = '<option value="INBOX">Inbox</option>';
            return;
        }
        const folders = data.folders || [{ id: "INBOX", label: "Inbox" }];
        folderSelect.innerHTML = folders.map(f => `<option value="${escapeHtml(f.id)}">${escapeHtml(f.label)}</option>`).join("");
        folderSelect.disabled = false;
        inboxState.folder = folders[0].id;
        // Which folder ids are "Sent" -- their rows show the recipient, not the sender.
        inboxState.sentFolders = new Set(folders.filter(f => f.kind === "sent").map(f => f.id));
        loadInboxMessages();
    } catch (e) {
        document.getElementById("inbox-message-list").innerHTML = '<div class="text-muted" style="padding:16px 4px; font-size:13px; color:var(--color-danger);">Error connecting to this mailbox.</div>';
        folderSelect.innerHTML = '<option value="INBOX">Inbox</option>';
    }
}

async function loadInboxMessages() {
    const listEl = document.getElementById("inbox-message-list");
    const pageInfo = document.getElementById("inbox-page-info");
    const prevBtn = document.getElementById("inbox-prev-page");
    const nextBtn = document.getElementById("inbox-next-page");
    listEl.innerHTML = '<div class="text-muted" style="padding:16px 4px; font-size:13px;">Loading...</div>';
    prevBtn.disabled = true;
    nextBtn.disabled = true;

    try {
        const params = new URLSearchParams({
            account_id: inboxState.accountId,
            folder: inboxState.folder,
            page: inboxState.page,
            page_size: inboxState.pageSize,
            q: inboxState.query || ""
        });
        const res = await fetch(`/api/inbox/messages?${params.toString()}`);
        const data = await res.json();
        if (!res.ok) {
            listEl.innerHTML = `<div class="text-muted" style="padding:16px 4px; font-size:13px; color:var(--color-danger);">${escapeHtml(data.detail || "Could not load this mailbox.")}</div>`;
            return;
        }
        inboxState.total = data.total || 0;
        inboxState.hasMore = !!data.has_more;
        inboxState.messages = data.messages || [];
        inboxState.selectedId = null;
        renderInboxMessageList("");

        const start = inboxState.messages.length === 0 ? 0 : (inboxState.page - 1) * inboxState.pageSize + 1;
        const end = (inboxState.page - 1) * inboxState.pageSize + inboxState.messages.length;
        const of = data.has_more ? `${inboxState.total - 1}+` : inboxState.total;
        pageInfo.textContent = `${start}-${end} of ${of}${inboxState.query ? " matching" : ""}`;
        prevBtn.disabled = inboxState.page <= 1;
        nextBtn.disabled = !(data.has_more || end < inboxState.total);
    } catch (e) {
        listEl.innerHTML = '<div class="text-muted" style="padding:16px 4px; font-size:13px; color:var(--color-danger);">Error loading messages.</div>';
    }
}

// Gmail-style row: avatar, sender + subject/snippet on one line, date on the
// right. Search only filters the CURRENTLY loaded page's messages -- it is
// not a mailbox-wide search (that would need real IMAP SEARCH support).
function renderInboxMessageList(query) {
    const listEl = document.getElementById("inbox-message-list");
    const q = (query || "").trim().toLowerCase();
    const messages = q
        ? inboxState.messages.filter(m =>
            (m.from_name || "").toLowerCase().includes(q) ||
            (m.from_email || "").toLowerCase().includes(q) ||
            (m.to_name || "").toLowerCase().includes(q) ||
            (m.to_email || "").toLowerCase().includes(q) ||
            (m.subject || "").toLowerCase().includes(q))
        : inboxState.messages;

    if (messages.length === 0) {
        listEl.innerHTML = `<div class="text-muted" style="padding:16px 4px; font-size:13px;">${q || inboxState.query ? "No messages match your search in this folder." : "No messages in this folder."}</div>`;
        return;
    }
    const isSent = inboxState.sentFolders && inboxState.sentFolders.has(inboxState.folder);
    listEl.innerHTML = messages.map(m => `
        <div class="inbox-message-row ${m.is_read || isSent ? '' : 'unread'} ${inboxState.selectedId === m.id ? 'selected' : ''}" data-id="${escapeHtml(m.id)}">
            ${isSent ? inboxAvatarHtml(m.to_name, m.to_email) : inboxAvatarHtml(m.from_name, m.from_email)}
            <div class="inbox-row-main">
                <div class="inbox-row-sender">${isSent ? "To: " + escapeHtml(m.to_name || m.to_email || "(no recipient)") : escapeHtml(m.from_name || m.from_email)}</div>
                <div class="inbox-row-subject">${escapeHtml(m.subject)}<span class="inbox-snippet"> - ${escapeHtml(m.snippet || "")}</span></div>
            </div>
            <div class="inbox-row-date">${escapeHtml(formatInboxDate(m.date))}</div>
        </div>
    `).join("");
    listEl.querySelectorAll(".inbox-message-row").forEach(row => {
        row.addEventListener("click", () => openInboxMessage(row.getAttribute("data-id")));
    });
}

function formatInboxDate(dateStr) {
    if (!dateStr) return "";
    const d = new Date(dateStr);
    if (isNaN(d.getTime())) return dateStr;
    return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

async function openInboxMessage(messageId) {
    inboxState.selectedId = messageId;
    renderInboxMessageList("");

    const detailEl = document.getElementById("inbox-message-detail");
    detailEl.innerHTML = '<span class="text-muted">Loading...</span>';
    try {
        const params = new URLSearchParams({
            account_id: inboxState.accountId,
            folder: inboxState.folder,
            message_id: messageId
        });
        const res = await fetch(`/api/inbox/message?${params.toString()}`);
        const data = await res.json();
        if (!res.ok) {
            detailEl.innerHTML = `<span style="color:var(--color-danger);">${escapeHtml(data.detail || "Could not load this message.")}</span>`;
            return;
        }
        let bodyHtml;
        if (data.body_html) {
            // Rendered inside a sandboxed iframe with NO allow-scripts -- this can
            // be a real spam/phishing email, so any embedded script/form in it
            // must never be able to run in this app's own page context.
            const escapedSrcdoc = data.body_html.replace(/"/g, "&quot;");
            bodyHtml = `<iframe sandbox="allow-same-origin" srcdoc="${escapedSrcdoc}" style="width:100%; min-height:400px; border:1px solid var(--border-color); border-radius:6px; background:#fff;"></iframe>`;
        } else if (data.body_text) {
            bodyHtml = `<pre style="white-space:pre-wrap; word-break:break-word; font-family:var(--font-body); font-size:13px;">${escapeHtml(data.body_text)}</pre>`;
        } else {
            bodyHtml = '<span class="text-muted">(empty message body)</span>';
        }
        detailEl.innerHTML = `
            <div class="inbox-detail-subject">${escapeHtml(data.subject)}</div>
            <div class="inbox-detail-sender-row">
                ${inboxAvatarHtml(data.from_name, data.from_email)}
                <div class="inbox-detail-sender-meta">
                    <div class="inbox-detail-sender-name">${escapeHtml(data.from_name || data.from_email)} <span class="text-muted" style="font-weight:400;">&lt;${escapeHtml(data.from_email)}&gt;</span></div>
                    <div class="inbox-detail-sender-to">to ${escapeHtml(data.to)}</div>
                </div>
                <div class="inbox-detail-sender-date">${escapeHtml(data.date)}</div>
            </div>
            <div id="inbox-translation"></div>
            ${bodyHtml}
        `;
        inboxTranslate(data.body_text || data.body_html || "");
    } catch (e) {
        detailEl.innerHTML = '<span style="color:var(--color-danger);">Error loading this message.</span>';
    }
}

// An email in another language: its English (the person's own words) above the original.
async function inboxTranslate(text) {
    const box = document.getElementById("inbox-translation");
    if (!box || !text) return;
    try {
        const r = await mbxApi("/api/replies/translate", { method: "POST", body: { text } });
        if (!r.text_en || !document.body.contains(box)) return;
        box.innerHTML = `<div class="inbox-translation"><div class="tr-note">Translated from ${escapeHtml(r.lang_name || r.lang)}
            (their message, without the quoted thread)</div>${escapeHtml(r.text_en).replace(/\n/g, "<br>")}</div>`;
    } catch (e) { /* no translator reachable: the original stays as it is */ }
}

// Campaign states: running / paused (can resume, keeps its schedule of follow-ups) /
// stopped (ended: nothing more is sent, its mailboxes are free; Start resumes it).
function campaignStateOf(c) {
    if (!c) return "paused";
    if (c.is_running) return "running";
    return c.stopped ? "stopped" : "paused";
}
const CAMPAIGN_STATE_LABEL = { running: "● Running", paused: "⏸ Paused", stopped: "⏹ Stopped" };

async function stopCampaignById(campaignId, name) {
    if (!confirm(`Stop "${name || "this campaign"}"?\n\nNo more first emails or follow-ups will be sent, and its mailboxes become free for other campaigns. Replies to what it already sent are still detected.\n\nYou can start it again later.`)) return false;
    const res = await fetch(`/api/campaign/stop${campaignId ? "?campaign_id=" + encodeURIComponent(campaignId) : ""}`, { method: "POST" });
    if (!res.ok) { alert("Couldn't stop the campaign."); return false; }
    return true;
}

// Campaign Play/Pause/Reset controls
function initCampaignControls() {
    const btnStart = document.getElementById("btn-start-campaign");
    const btnPause = document.getElementById("btn-pause-campaign");
    const btnReset = document.getElementById("btn-reset-campaign");
    
    btnStart.addEventListener("click", async () => {
        const res = await fetch("/api/campaign/start", { method: "POST" });
        if (res.ok) fetchState();
    });
    
    btnPause.addEventListener("click", async () => {
        const res = await fetch("/api/campaign/pause", { method: "POST" });
        if (res.ok) fetchState();
    });

    const btnStop = document.getElementById("btn-stop-campaign");
    if (btnStop) btnStop.addEventListener("click", async () => {
        const active = (state.campaigns || []).find(c => c.id === state.activeCampaignId);
        if (await stopCampaignById(null, active ? active.name : "")) { fetchState(); if (typeof fetchCampaigns === "function") fetchCampaigns(); }
    });
    
    btnReset.addEventListener("click", async () => {
        if (confirm("WARNING: This will delete all lead database lists, campaign progress, drafts, and audit logs. Proceed?")) {
            const res = await fetch("/api/campaign/reset", { method: "POST" });
            if (res.ok) {
                state.selectedLeadId = null;
                document.getElementById("email-editor-workspace").style.display = "none";
                document.getElementById("email-editor-empty-state").style.display = "block";
                fetchState();
            }
        }
    });

    const btnClearLogs = document.getElementById("btn-clear-logs");
    btnClearLogs.addEventListener("click", () => {
        document.getElementById("agent-console").innerHTML = '<div class="log-line system">[SYSTEM] Console cleared locally. Waiting for new events...</div>';
    });
}

// Enable/Disable Campaign Buttons
function updateCampaignButtons() {
    const btnStart = document.getElementById("btn-start-campaign");
    const btnPause = document.getElementById("btn-pause-campaign");
    
    const btnStop = document.getElementById("btn-stop-campaign");
    const isRunning = state.campaignStatus.is_running;
    const isStopped = !isRunning && !!state.campaignStatus.stopped;
    const hasLeads = state.leads.length > 0;
    
    if (isRunning) {
        btnStart.disabled = true;
        btnPause.disabled = false;
    } else {
        btnStart.disabled = !hasLeads;
        btnPause.disabled = true;
    }
    btnStart.innerHTML = isStopped ? "⚡ Restart Outreach" : "⚡ Start Outreach";
    if (btnStop) btnStop.disabled = isStopped || !hasLeads;
}

// Update Overview panel numbers
function updateOverviewMetrics() {
    const total = state.campaignStatus.total_leads || 0;
    const sent = state.campaignStatus.total_sent || 0;
    const replies = state.campaignStatus.total_replies || 0;
    const interested = state.campaignStatus.total_interested || 0;
    const notInterested = state.campaignStatus.total_not_interested || 0;
    const junk = state.campaignStatus.total_junk || 0;
    
    document.getElementById("val-total-leads").textContent = total;
    document.getElementById("val-total-sent").textContent = sent;
    document.getElementById("val-total-replies").textContent = replies;
    document.getElementById("val-total-interested").textContent = interested;
    document.getElementById("val-total-junk").textContent = junk;
    document.getElementById("val-total-not-interested").textContent = notInterested;
    
    // Funnel Percentages
    const progressPct = total > 0 ? Math.round((sent / total) * 100) : 0;
    const replyPct = sent > 0 ? Math.round((replies / sent) * 100) : 0;
    const interestPct = replies > 0 ? Math.round((interested / replies) * 100) : 0;
    
    document.getElementById("lbl-send-progress").textContent = `${progressPct}% of target sent`;
    document.getElementById("lbl-reply-rate").textContent = `${replyPct}% response rate`;
    document.getElementById("lbl-interest-rate").textContent = `${interestPct}% conversion rate`;
    
    // Visual Funnel Bars
    document.getElementById("lbl-funnel-ingested").textContent = total;
    document.getElementById("lbl-funnel-sent").textContent = sent;
    document.getElementById("lbl-funnel-replies").textContent = replies;
    document.getElementById("lbl-funnel-interested").textContent = interested;
    
    document.getElementById("bar-funnel-ingested").style.width = total > 0 ? "100%" : "0%";
    document.getElementById("bar-funnel-sent").style.width = total > 0 ? `${(sent / total) * 100}%` : "0%";
    document.getElementById("bar-funnel-replies").style.width = total > 0 ? `${(replies / total) * 100}%` : "0%";
    document.getElementById("bar-funnel-interested").style.width = total > 0 ? `${(interested / total) * 100}%` : "0%";
}

// Setup Flow Checklist logic
function updateSetupSteps() {
    const stepKey = document.getElementById("step-key");
    const stepUpload = document.getElementById("step-upload");
    const stepAnalyze = document.getElementById("step-analyze");
    const stepSend = document.getElementById("step-send");
    
    // 1. Key
    if (state.settings.gemini_api_key) {
        stepKey.classList.add("done");
    } else {
        stepKey.classList.remove("done");
    }
    
    // 2. Upload
    if (state.leads.length > 0) {
        stepUpload.classList.add("done");
    } else {
        stepUpload.classList.remove("done");
    }
    
    // 3. Analyze
    const analyzedLeads = state.leads.filter(l => l.status !== "Pending" && l.status !== "Analyzing");
    if (state.leads.length > 0 && analyzedLeads.length === state.leads.length) {
        stepAnalyze.classList.add("done");
    } else {
        stepAnalyze.classList.remove("done");
    }
    
    // 4. Send
    if (state.campaignStatus.is_running) {
        stepSend.classList.add("done");
    } else {
        stepSend.classList.remove("done");
    }
}

// Log Terminal Render
function renderLogsTerminal() {
    const consoleEl = document.getElementById("agent-console");
    if (!consoleEl) return;
    
    // Compare number of lines to avoid constant redraws if logs haven't changed
    const currentLinesCount = consoleEl.querySelectorAll(".log-line").length;
    if (state.logs.length === 0 && currentLinesCount <= 1) return;
    
    let html = "";
    state.logs.forEach(log => {
        const timeStr = new Date(log.timestamp).toLocaleTimeString();
        let classStr = "system";
        if (log.level === "INFO") classStr = "info";
        if (log.level === "AGENT") classStr = "agent";
        if (log.level === "ERROR") classStr = "error";
        
        html += `<div class="log-line ${classStr}"><span class="log-line timestamp">[${timeStr}]</span>[${log.level}] ${log.message}</div>`;
    });
    
    consoleEl.innerHTML = html || '<div class="log-line system">[SYSTEM] Ready. Waiting for events...</div>';
    consoleEl.scrollTop = consoleEl.scrollHeight;
}

// Leads and Match Table Render
// Search, status filter and 50 leads a page -- a campaign can hold thousands,
// and drawing every row at once made the page slow and endless.
const leadsView = { q: "", status: "", page: 1, size: 50 };

// "null"/"undefined"/empty parts are left out instead of printed.
function leadMetaParts(parts) {
    return parts.filter(v => v != null && String(v).trim() !== "" && !/^(null|undefined|none|nan)$/i.test(String(v).trim())).map(String);
}
function leadMetaText(...parts) { return leadMetaParts(parts).join(" · "); }
function leadMetaLine(...parts) { return leadMetaParts(parts).map(escapeHtml).join(" · "); }
function leadRoleText(lead) {
    const role = leadMetaText(lead.title), company = leadMetaText(lead.company);
    return role && company ? `${role} at ${company}` : role || company;
}

function leadStatusLabel(status) {
    return String(status || "").replace(/_/g, " ");
}

function leadStatusClass(status) {
    const s = String(status || "").toLowerCase().replace(/[\s-]+/g, "_");
    if (s.startsWith("follow_up")) return "sent followup";
    return s;
}

function renderLeadsStatusFilter() {
    const sel = document.getElementById("leads-status-filter");
    if (!sel) return;
    const counts = {};
    state.leads.forEach(l => { counts[l.status] = (counts[l.status] || 0) + 1; });
    const keep = leadsView.status;
    sel.innerHTML = `<option value="">All statuses (${state.leads.length.toLocaleString()})</option>` +
        Object.keys(counts).sort((x, y) => counts[y] - counts[x])
            .map(st => `<option value="${escapeHtml(st)}">${escapeHtml(leadStatusLabel(st))} (${counts[st].toLocaleString()})</option>`).join("");
    sel.value = counts[keep] ? keep : "";
    leadsView.status = sel.value;
}

function renderLeadsTable() {
    const tbody = document.getElementById("leads-table-body");
    const countLabel = document.getElementById("lbl-leads-count");
    const pager = document.getElementById("leads-pager");

    countLabel.textContent = `${state.leads.length.toLocaleString()} ${state.leads.length === 1 ? "lead" : "leads"}`;
    renderLeadsStatusFilter();

    if (state.leads.length === 0) {
        if (pager) pager.innerHTML = "";
        tbody.innerHTML = `
            <tr class="empty-state-row">
                <td colspan="6" class="text-center py-5">
                    <div class="empty-state">
                        <svg width="48" height="48" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/></svg>
                        <h4>No leads loaded yet</h4>
                        <p class="text-muted">Import leads via CSV or pastable tables to begin outreach.</p>
                    </div>
                </td>
            </tr>`;
        return;
    }

    const q = leadsView.q.trim().toLowerCase();
    const shown = state.leads.filter(l =>
        (!leadsView.status || l.status === leadsView.status) &&
        (!q || [l.name, l.email, l.company, l.title].some(v => String(v || "").toLowerCase().includes(q))));
    const pages = Math.max(1, Math.ceil(shown.length / leadsView.size));
    leadsView.page = Math.min(Math.max(1, leadsView.page), pages);
    const start = (leadsView.page - 1) * leadsView.size;
    const pageLeads = shown.slice(start, start + leadsView.size);

    if (pager) {
        pager.innerHTML = shown.length <= leadsView.size ? (shown.length ? `<span>${shown.length.toLocaleString()} shown</span>` : "") : `
            <span>${(start + 1).toLocaleString()}–${(start + pageLeads.length).toLocaleString()} of ${shown.length.toLocaleString()}</span>
            <button class="btn btn-secondary btn-mini" ${leadsView.page <= 1 ? "disabled" : ""} onclick="leadsGoPage(${leadsView.page - 1})">‹ Previous</button>
            <span class="ld-page">Page ${leadsView.page} of ${pages}</span>
            <button class="btn btn-secondary btn-mini" ${leadsView.page >= pages ? "disabled" : ""} onclick="leadsGoPage(${leadsView.page + 1})">Next ›</button>`;
    }

    if (!pageLeads.length) {
        tbody.innerHTML = `<tr class="empty-state-row"><td colspan="6" class="text-center py-5"><p class="text-muted">No leads match this search.</p></td></tr>`;
        return;
    }

    let html = "";
    pageLeads.forEach(lead => {
        const seg = lead.matched_segment;
        const offerStr = seg ? `<span class="segment-badge">${seg.go4db_offer}</span>` : '<span class="ld-none">Not matched yet</span>';

        let fitDetailsStr = '<span class="ld-none">—</span>';
        if (seg) {
            const isFallback = seg.personalization_source === "fallback";
            const sourceBadge = `<span class="badge-pill ${isFallback ? 'warning' : 'success'}" style="margin-left: 6px;" title="${isFallback ? 'Gemini call failed or key missing at analysis time; this lead got the generic rule-based template instead of real AI personalization.' : 'Personalized by Gemini.'}">${isFallback ? 'FALLBACK' : 'AI'}</span>`;
            fitDetailsStr = `
                <div class="fit-details-cell">
                    <label>ICP Match: ${sourceBadge}</label>
                    <p>${seg.icp_fit}</p>
                    <label class="mt-1">Angle / Usecase:</label>
                    <p>${seg.data_usecase}</p>
                </div>`;
        }

        let scoreClass = "";
        if (lead.score >= 80) scoreClass = "high";
        else if (lead.score >= 50) scoreClass = "medium";
        const scoreStr = lead.score > 0 ? lead.score : "–";

        // Approve Toggle Switch
        const approvedChecked = lead.is_approved ? "checked" : "";
        const isAutoApproved = lead.score >= 80;
        const autoApprovedLabel = isAutoApproved ? '<span style="display: block; font-size: 9.5px; font-weight: 600; color: #16a34a; margin-top: 3px; text-align: right;">✓ Auto-Approved (80+)</span>' : '';
        const approveToggleHtml = lead.status === "Ready" ? `
            <div style="display: flex; flex-direction: column; align-items: flex-end;">
                <label class="toggle-switch-label" title="Approve this draft email sequence for automated delivery">
                    <input type="checkbox" ${approvedChecked} onchange="toggleApproveLead('${lead.id}')">
                    <span class="toggle-switch-slider"></span>
                    <span style="font-size: 11px;">Approved</span>
                </label>
                ${autoApprovedLabel}
            </div>` : "";

        const role = leadMetaLine(lead.title);
        const company = leadMetaLine(lead.company);
        html += `
            <tr id="row-${lead.id}">
                <td>
                    <div class="prospect-info-cell">
                        <h4>${leadMetaLine(lead.name) || escapeHtml(lead.email || "")}</h4>
                        ${role || company ? `<p>${role}${role && company ? " @ " : ""}${company ? `<strong>${company}</strong>` : ""}</p>` : ""}
                        <p class="text-muted">${leadMetaLine(lead.email, lead.industry, lead.company_size ? "Size " + lead.company_size : "")}</p>
                    </div>
                </td>
                <td>${offerStr}</td>
                <td>${fitDetailsStr}</td>
                <td><span class="score-badge ${scoreClass}">${scoreStr}</span></td>
                <td><span class="status-pill ${leadStatusClass(lead.status)}">${escapeHtml(leadStatusLabel(lead.status))}</span></td>
                <td class="actions-col">
                    <div class="leads-actions">
                        ${approveToggleHtml}
                        ${["Already_Replied", "Blocked"].includes(lead.status) ? `<button class="btn btn-primary btn-mini" onclick="sendLeadAnyway('${lead.id}', '${escapeHtml(lead.email || "")}', '${lead.status}')" title="Email this lead even though it was held back (for example your own test address)">Send anyway</button>` : ""}
                        <button class="btn btn-secondary btn-mini" onclick="selectLeadForPreview('${lead.id}')" title="See this lead's emails">Preview</button>
                        <button class="ld-icon ld-hot" onclick="manuallyUpdateLeadStatus('${lead.id}', 'Interested', 'Marked Interested', 'Marked manually as interested.')" title="Mark as interested (hot lead)" aria-label="Mark as interested">🔥</button>
                        <button class="ld-icon" onclick="manuallyUpdateLeadStatus('${lead.id}', 'Not_Interested', 'Marked Uninterested', 'Marked manually as not interested.')" title="Mark as not interested (stops emails)" aria-label="Mark as not interested"><svg width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/></svg></button>
                        <button class="ld-icon ld-del" onclick="deleteLead('${lead.id}')" title="Remove lead from campaign" aria-label="Remove lead"><svg width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M3 6h18M8 6V4h8v2m-9 0l1 14h8l1-14"/></svg></button>
                    </div>
                </td>
            </tr>`;
    });

    tbody.innerHTML = html;
}

window.leadsGoPage = function(page) {
    leadsView.page = page;
    renderLeadsTable();
    document.getElementById("leads-table")?.scrollIntoView({ block: "start", behavior: "smooth" });
};

(() => {
    const search = document.getElementById("leads-search");
    const filter = document.getElementById("leads-status-filter");
    let t;
    if (search) search.addEventListener("input", () => {
        clearTimeout(t);
        t = setTimeout(() => { leadsView.q = search.value; leadsView.page = 1; renderLeadsTable(); }, 200);
    });
    if (filter) filter.addEventListener("change", () => { leadsView.status = filter.value; leadsView.page = 1; renderLeadsTable(); });
    // The Export menu closes on a click elsewhere; it stays open while a
    // download runs so its "Exporting..." label is seen.
    document.addEventListener("click", e => {
        document.querySelectorAll("details.ld-export[open]").forEach(d => {
            if (!d.contains(e.target)) d.removeAttribute("open");
        });
    });
})();

// Bulk Run AI Ingest & Matching
const btnTriggerAnalysis = document.getElementById("btn-trigger-analysis");
if (btnTriggerAnalysis) {
    btnTriggerAnalysis.addEventListener("click", async () => {
        btnTriggerAnalysis.disabled = true;
        btnTriggerAnalysis.textContent = "AI Agent processing leads...";
        
        try {
            const res = await fetch("/api/leads/analyze", { method: "POST" });
            const data = await res.json();
            if (data.status === "success") {
                alert(`AI Outreach Agent is analyzing ${data.count} leads in the background.`);
                fetchState();
            } else if (data.status === "no_pending_leads") {
                alert("No pending leads to analyze. All leads are already matched or processed!");
            }
        } catch (e) {
            alert("Error launching analysis: " + e);
        } finally {
            btnTriggerAnalysis.disabled = false;
            btnTriggerAnalysis.textContent = "⚙ Run AI matching";
        }
    });
}

// Shared download helper for the two leads-export buttons below (refined-only
// vs. all-leads-incl.-junk) -- same fetch/blob/anchor-click dance either way,
// only the endpoint and button label differ.
async function downloadLeadsExport(fetchUrl, button, idleLabel, fallbackFilename) {
    button.disabled = true;
    button.textContent = "Exporting...";
    try {
        const res = await fetch(fetchUrl);
        if (!res.ok) {
            throw new Error(`Server responded with ${res.status}`);
        }
        const blob = await res.blob();
        const disposition = res.headers.get("Content-Disposition") || "";
        const match = disposition.match(/filename="?([^"]+)"?/);
        const filename = match ? match[1] : fallbackFilename;

        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        link.remove();
        URL.revokeObjectURL(url);
    } catch (e) {
        alert("Error exporting leads: " + e);
    } finally {
        button.disabled = false;
        button.textContent = idleLabel;
    }
}

// Export the refined lead list (junk/bounced leads excluded server-side)
const btnExportRefinedLeads = document.getElementById("btn-export-refined-leads");
if (btnExportRefinedLeads) {
    btnExportRefinedLeads.addEventListener("click", () => downloadLeadsExport(
        "/api/leads/export", btnExportRefinedLeads, "Clean list (no junk)", "refined_leads.csv"
    ));
}

// Export every lead, junk/bounced included
const btnExportAllLeads = document.getElementById("btn-export-all-leads");
if (btnExportAllLeads) {
    btnExportAllLeads.addEventListener("click", () => downloadLeadsExport(
        "/api/leads/export?include_junk=true", btnExportAllLeads, "Everything (incl. junk)", "all_leads.csv"
    ));
}

// Export only the junk leads -- exactly the ones counted in the Junk Mails card
const btnExportJunkLeads = document.getElementById("btn-export-junk-leads");
if (btnExportJunkLeads) {
    btnExportJunkLeads.addEventListener("click", () => downloadLeadsExport(
        "/api/leads/export?only_junk=true", btnExportJunkLeads, "Junk only", "junk_leads.csv"
    ));
}

// Lead actions (exposed globally for HTML onclick inline handlers)
window.deleteLead = async function(leadId) {
    if (confirm("Are you sure you want to delete this lead?")) {
        const res = await fetch(`/api/leads/delete/${leadId}`, { method: "POST" });
        if (res.ok) {
            state.leads = state.leads.filter(l => l.id !== leadId);
            if (state.selectedLeadId === leadId) {
                state.selectedLeadId = null;
                document.getElementById("email-editor-workspace").style.display = "none";
                document.getElementById("email-editor-empty-state").style.display = "block";
            }
            fetchState();
        }
    }
};

window.toggleApproveLead = async function(leadId) {
    const res = await fetch(`/api/leads/toggle-approve/${leadId}`, { method: "POST" });
    if (res.ok) {
        fetchState();
    }
};

window.selectLeadForPreview = function(leadId) {
    state.selectedLeadId = leadId;
    document.getElementById("nav-email-preview").click();
};

// Email Preview & Selector Panel
function renderOutreachQueue(forceSelectFirst = true) {
    const queueList = document.getElementById("queue-lead-list");
    if (!queueList) return;
    
    if (state.leads.length === 0) {
        queueList.innerHTML = `<li class="empty-state text-muted text-center py-4">No leads available</li>`;
        state.selectedLeadId = null;
        document.getElementById("email-editor-workspace").style.display = "none";
        document.getElementById("email-editor-empty-state").style.display = "block";
        return;
    }
    
    let html = "";
    state.leads.forEach(lead => {
        const activeClass = lead.id === state.selectedLeadId ? "active" : "";
        const hasDrafts = lead.email_drafts !== null;
        const offer = lead.matched_segment ? lead.matched_segment.go4db_offer : "";

        let statusText = leadStatusLabel(lead.status);
        if (lead.status === "Ready" && lead.is_approved) {
            statusText += lead.score >= 80 ? " (Auto-Approved)" : " (Approved)";
        }

        html += `
            <li class="queue-item ${activeClass}" onclick="selectLeadFromQueue('${lead.id}')">
                <h4>${leadMetaLine(lead.name) || escapeHtml(lead.email || "")}</h4>
                <p>${leadMetaLine(lead.company, offer)}</p>
                <div class="queue-item-meta">
                    <span class="status-pill ${leadStatusClass(lead.status)}">${escapeHtml(statusText)}</span>
                    ${lead.score > 0 ? `<span class="score text-muted">Score ${lead.score}</span>` : ""}
                </div>
            </li>`;
    });
    
    queueList.innerHTML = html;
    
    // Auto-select first lead if nothing selected yet
    if (forceSelectFirst && !state.selectedLeadId && state.leads.length > 0) {
        selectLeadFromQueue(state.leads[0].id);
    } else if (state.selectedLeadId) {
        // Refresh details for currently selected lead
        populateEmailEditor(state.selectedLeadId);
    }
}

// The Email Editor's "Search leads..." box: hides queue entries that don't
// match (hidden, not removed, so each entry still lines up with state.leads).
(() => {
    const input = document.getElementById("queue-search-input");
    if (!input) return;
    let t;
    input.addEventListener("input", () => {
        clearTimeout(t);
        t = setTimeout(() => {
            const q = input.value.trim().toLowerCase();
            const items = document.querySelectorAll("#queue-lead-list .queue-item");
            state.leads.forEach((l, i) => {
                if (!items[i]) return;
                const hit = !q || [l.name, l.email, l.company].some(v => String(v || "").toLowerCase().includes(q));
                items[i].style.display = hit ? "" : "none";
            });
        }, 200);
    });
})();

window.selectLeadFromQueue = function(leadId) {
    state.selectedLeadId = leadId;
    
    // Highlight list element
    const items = document.querySelectorAll(".queue-item");
    items.forEach(el => el.classList.remove("active"));
    
    // Find index
    const leadIndex = state.leads.findIndex(l => l.id === leadId);
    if (leadIndex !== -1) {
        const queueList = document.getElementById("queue-lead-list");
        const listItems = queueList.querySelectorAll(".queue-item");
        if (listItems[leadIndex]) listItems[leadIndex].classList.add("active");
    }
    
    populateEmailEditor(leadId);
};

// Populate Workspace Panel
function populateEmailEditor(leadId) {
    const lead = state.leads.find(l => l.id === leadId);
    if (!lead) return;
    
    const workspace = document.getElementById("email-editor-workspace");
    const emptyState = document.getElementById("email-editor-empty-state");
    
    if (lead.email_drafts === null) {
        workspace.style.display = "none";
        emptyState.style.display = "block";
        emptyState.innerHTML = `
            <div class="empty-state py-5">
                <svg width="48" height="48" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24"><path d="M9.75 17L9 20l-1 1h8l-1-1-.75-3M3 13h18M5 17h14a2 2 0 0 0 2-2V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2z"/></svg>
                <h4>Lead Analysis Pending</h4>
                <p class="text-muted">This lead has not been matched or analyzed by the AI agent yet.</p>
                <button class="btn btn-primary btn-sm mt-3" onclick="triggerSingleAnalysis('${lead.id}')">Analyze Lead Now</button>
            </div>`;
        return;
    }
    
    workspace.style.display = "flex";
    emptyState.style.display = "none";
    
    // Header summary details
    document.getElementById("edit-prospect-name").textContent = lead.name;
    document.getElementById("edit-prospect-meta").textContent = leadMetaText(leadRoleText(lead), lead.industry, lead.company_size ? "Size " + lead.company_size : "");
    
    const offerBadge = document.getElementById("edit-matched-offer");
    offerBadge.textContent = lead.matched_segment.go4db_offer;

    const sourceBadgeEl = document.getElementById("edit-personalization-source-badge");
    if (sourceBadgeEl) {
        const isFallback = lead.matched_segment.personalization_source === "fallback";
        sourceBadgeEl.textContent = isFallback ? "FALLBACK (not AI)" : "AI Personalized";
        sourceBadgeEl.title = isFallback
            ? "Gemini call failed or key was missing when this lead was analyzed -- this is the generic rule-based template, not real AI personalization."
            : "Personalized by Gemini.";
        sourceBadgeEl.className = `badge-pill ${isFallback ? 'warning' : 'success'}`;
        sourceBadgeEl.style.marginLeft = "8px";
    }

    // Accordion analysis details
    document.getElementById("an-icp-fit").textContent = lead.matched_segment.icp_fit;
    document.getElementById("an-branch").textContent = lead.matched_segment.branch_target;
    document.getElementById("an-pain-point").textContent = lead.matched_segment.pain_point;
    document.getElementById("an-usecase").textContent = lead.matched_segment.data_usecase;
    
    // Check if nurture tab is applicable
    const nurtureTab = document.getElementById("tab-seq-nurture");
    if (lead.email_drafts.reply_nurture) {
        nurtureTab.style.display = "block";
    } else {
        nurtureTab.style.display = "none";
        // Reset active tab if we were on nurture and it got hidden
        if (state.activeSeqTab === 'reply_nurture') {
            state.activeSeqTab = 'initial_pitch';
            document.querySelectorAll(".seq-tab").forEach(t => t.classList.remove("active"));
            document.getElementById("tab-seq-pitch").classList.add("active");
        }
    }
    
    // Populate form editor fields
    const draft = lead.email_drafts[state.activeSeqTab];
    if (draft) {
        document.getElementById("draft-subject").value = draft.subject;
        document.getElementById("draft-body").value = draft.body;
    } else {
        document.getElementById("draft-subject").value = "";
        document.getElementById("draft-body").value = "";
    }
}

// Single AI analyze action
window.triggerSingleAnalysis = async function(leadId) {
    const emptyState = document.getElementById("email-editor-empty-state");
    emptyState.innerHTML = `<div class="empty-state py-5"><h4>Analyzing profile and creating personalized pitches...</h4></div>`;
    
    try {
        // Mock a single trigger by modifying status and calling analysis
        const settings = state.settings;
        const res = await fetch("/api/leads/analyze", { method: "POST" });
        if (res.ok) {
            // Poll immediately to show results
            setTimeout(async () => {
                await fetchState();
                selectLeadFromQueue(leadId);
            }, 1500);
        }
    } catch (e) {
        alert("Single analyze failed: " + e);
    }
};

// Setup email editors interactions
function initEmailEditor() {
    // 1. Accordion Toggle
    const accHeader = document.getElementById("btn-toggle-accordion");
    accHeader.addEventListener("click", () => {
        accHeader.classList.toggle("active");
    });
    
    // 2. Sequence Steps selection
    const seqTabs = document.querySelectorAll(".seq-tab");
    seqTabs.forEach(tab => {
        tab.addEventListener("click", () => {
            seqTabs.forEach(t => t.classList.remove("active"));
            tab.classList.add("active");
            state.activeSeqTab = tab.getAttribute("data-seq");
            
            // Re-populate text fields
            if (state.selectedLeadId) {
                const lead = state.leads.find(l => l.id === state.selectedLeadId);
                if (lead && lead.email_drafts && lead.email_drafts[state.activeSeqTab]) {
                    document.getElementById("draft-subject").value = lead.email_drafts[state.activeSeqTab].subject;
                    document.getElementById("draft-body").value = lead.email_drafts[state.activeSeqTab].body;
                }
            }
        });
    });
    
    // 3. Save Draft
    const btnSaveDraft = document.getElementById("btn-save-draft");
    btnSaveDraft.addEventListener("click", async () => {
        if (!state.selectedLeadId) return;
        
        btnSaveDraft.disabled = true;
        btnSaveDraft.textContent = "Saving...";
        
        const payload = {
            lead_id: state.selectedLeadId,
            email_type: state.activeSeqTab,
            subject: document.getElementById("draft-subject").value,
            body: document.getElementById("draft-body").value
        };
        
        try {
            const res = await fetch("/api/leads/update-email", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const data = await res.json();
            if (data.status === "success") {
                // Refresh local cache representation
                const lead = state.leads.find(l => l.id === state.selectedLeadId);
                if (lead && lead.email_drafts) {
                    lead.email_drafts[state.activeSeqTab].subject = payload.subject;
                    lead.email_drafts[state.activeSeqTab].body = payload.body;
                }
                alert("Email template draft saved!");
            }
        } catch (e) {
            alert("Failed to save draft changes: " + e);
        } finally {
            btnSaveDraft.disabled = false;
            btnSaveDraft.textContent = "Save Draft Changes";
        }
    });

    // 4. Sequence Simulator reply injections
    const btnSimInt = document.getElementById("btn-sim-interested");
    const btnSimUnint = document.getElementById("btn-sim-uninterested");
    const btnSimOoo = document.getElementById("btn-sim-ooo");
    const btnSimWrong = document.getElementById("btn-sim-wrong");
    const btnSimCustom = document.getElementById("btn-sim-custom-reply");
    const customReplyInput = document.getElementById("sim-custom-reply-text");
    
    const injectReply = async (text) => {
        if (!state.selectedLeadId) {
            alert("Select a lead first.");
            return;
        }
        
        try {
            const res = await fetch("/api/campaign/simulate-reply", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    lead_id: state.selectedLeadId,
                    reply_body: text
                })
            });
            const data = await res.json();
            if (data.status === "success") {
                alert(`Injected simulated reply. The agent is analyzing it in the background...`);
                // Poll quickly
                setTimeout(fetchState, 1500);
            }
        } catch (e) {
            alert("Simulation failed: " + e);
        }
    };
    
    btnSimInt.addEventListener("click", () => {
        injectReply("Hi! This sounds like a great list. What is the pricing for the US Tech Buyers Database? Also, can you send over a sample of 20 contacts to inspect? Thanks!");
    });
    
    btnSimUnint.addEventListener("click", () => {
        injectReply("No, we already have our own contact acquisition provider. Please unsubscribe me and stop emailing.");
    });
    
    btnSimOoo.addEventListener("click", () => {
        injectReply("Thank you for your message. I am out of the office on vacation with limited access to email until June 18th. For urgent growth issues, contact my colleague Dave at dave@acme.com.");
    });
    
    btnSimWrong.addEventListener("click", () => {
        injectReply("I am no longer handling lead acquisitions or marketing lists. Please reach out to our Head of Sales, Clara Brown, at clara.brown@acme.com instead.");
    });
    
    btnSimCustom.addEventListener("click", () => {
        const val = customReplyInput.value.trim();
        if (!val) {
            alert("Type a custom response message first.");
            return;
        }
        injectReply(val);
        customReplyInput.value = "";
    });
}

// Dedicated Sessions Dashboard Functions
function initSessionsDashboard() {
    const grid = document.getElementById("sessions-grid");
    if (grid) {
        grid.addEventListener("click", async (e) => {
            // The Replies number opens that campaign's replies in Unibox.
            const repliesLink = e.target.closest(".cl-replies-link");
            if (repliesLink) {
                e.stopPropagation();
                openCampaignReplies(repliesLink.getAttribute("data-replies-id"));
                return;
            }
            const btn = e.target.closest("button");
            
            // If the user clicked a button inside the card
            if (btn) {
                e.stopPropagation(); // Stop event bubbling to card
                
                const campaignId = btn.getAttribute("data-id");
                if (!campaignId) return;
                
                if (btn.classList.contains("btn-schedule-campaign")) {
                    openScheduleDialog(campaignId);
                    return;
                }
                if (btn.classList.contains("btn-restart-campaign")) {
                    openRestartDialog(campaignId);
                    return;
                }
                const campaign = state.campaigns.find(c => c.id === campaignId);
                const name = campaign ? campaign.name : "this session";
                
                if (btn.classList.contains("btn-toggle-outreach")) {
                    const isRunning = btn.getAttribute("data-running") === "true";
                    const endpoint = isRunning ? "/api/campaign/pause" : "/api/campaign/start";
                    try {
                        const res = await fetch(`${endpoint}?campaign_id=${campaignId}`, {
                            method: "POST"
                        });
                        if (res.ok) {
                            await fetchState();
                        }
                    } catch (err) {
                        alert("Failed to toggle campaign state: " + err);
                    }
                } else if (btn.classList.contains("btn-switch-type")) {
                    const to = btn.getAttribute("data-type");
                    const msg = to === "real"
                        ? `Switch "${name}" to Real Outreach?\n\nIt will then send up to each mailbox's daily limit (Mailbox Availability) instead of the slow warmup ramp. Make sure its mailboxes are healthy first.`
                        : `Switch "${name}" back to Warmup Mode?\n\nIt will then send only a few emails per mailbox a day (old 14-day ramp).`;
                    if (!confirm(msg)) return;
                    const res = await fetch(`/api/campaigns/${encodeURIComponent(campaignId)}/type`, {
                        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ campaign_type: to })
                    });
                    if (!res.ok) { alert("Couldn't change the campaign type."); return; }
                    await fetchCampaigns(); await fetchState(true);
                } else if (btn.classList.contains("btn-send-now")) {
                    const cc = state.campaigns.find(x => x.id === campaignId) || {};
                    if (!confirm(`Send "${name}" now, at any time of day, every day?\n\nIts sending hours and days are removed, so it starts within a minute. Each mailbox's daily limit still applies, and paused or stopped campaigns stay paused. You can set hours again with "Change hours".`)) return;
                    try {
                        await mbxApi(`/api/campaigns/${encodeURIComponent(campaignId)}/schedule`, { method: "POST",
                            body: { timezone: cc.schedule_timezone || "Asia/Kolkata", from_time: "00:00", to_time: "00:00", instant: true, days: SCHED_DAYS.map(d => d[0]) } });
                        await fetchCampaigns();
                        const g = document.getElementById("sessions-grid"); if (g) g._lastHtml = null; renderSessionsPage();
                    } catch (e) { alert("Couldn't switch it to send now: " + e.message); }
                } else if (btn.classList.contains("btn-edit-window")) {
                    const cc = state.campaigns.find(x => x.id === campaignId) || {};
                    openScheduleEditor(campaignId, name, { timezone: cc.schedule_timezone, from_minutes: cc.schedule_from_minutes,
                        to_minutes: cc.schedule_to_minutes, days: cc.schedule_days }, () => { const g = document.getElementById("sessions-grid"); if (g) g._lastHtml = null; renderSessionsPage(); });
                } else if (btn.classList.contains("btn-stop-outreach")) {
                    if (await stopCampaignById(campaignId, name)) { await fetchCampaigns(); await fetchState(); }
                } else if (btn.classList.contains("btn-delete")) {
                    openDeleteCampaign(campaignId);
                }
                return;
            }
            
            // If the user clicked on the card itself, activate it and go to Overview
            const card = e.target.closest(".session-card");
            if (card) {
                if (card.classList.contains("opening")) return;   // already switching: ignore double clicks
                // Ignore clicks if the click target is a checkbox, checkbox label, or list box
                if (e.target.closest(".campaign-sender-checkbox") || e.target.closest("label") || e.target.closest(".session-card-senders") || e.target.closest(".cl-more")) {
                    return;
                }
                const campaignId = card.getAttribute("data-id");
                if (!campaignId) return;
                card.classList.add("opening");
                
                try {
                    const res = await fetch(`/api/campaigns/active/${campaignId}`, {
                        method: "POST"
                    });
                    if (res.ok) {
                        state.selectedLeadId = null;
                        const workspace = document.getElementById("email-editor-workspace");
                        const emptyState = document.getElementById("email-editor-empty-state");
                        if (workspace) workspace.style.display = "none";
                        if (emptyState) emptyState.style.display = "block";
                        state.activeCampaignId = campaignId;
                        // open the campaign's leads at once; its data loads in the background
                        const navLeads = document.getElementById("nav-leads");
                        if (navLeads) {
                            navLeads.click();
                        }
                        fetchState(true);
                    }
                } catch (err) {
                    alert("Failed to switch campaign: " + err);
                } finally {
                    card.classList.remove("opening");
                }
            }
        });

        // Event listener for allowed email checkboxes
        grid.addEventListener("change", async (e) => {
            const cb = e.target.closest(".campaign-sender-checkbox");
            if (cb) {
                const campaignId = cb.getAttribute("data-campaign-id");
                const campaignCard = cb.closest(".session-card");
                if (!campaignCard) return;
                
                const checkboxes = campaignCard.querySelectorAll(".campaign-sender-checkbox:not([disabled])");  // frozen ones can't be picked
                const allEmails = Array.from(checkboxes);
                const selectedEmails = [];
                checkboxes.forEach(box => {
                    if (box.checked) {
                        selectedEmails.push(box.getAttribute("data-email"));
                    }
                });
                
                // If all configured emails are selected (or zero), treat as "Rotating All" (allowed_emails = "")
                let allowedEmailsStr = selectedEmails.join(",");
                if (allEmails.length > 0 && selectedEmails.length === allEmails.length) {
                    allowedEmailsStr = "";
                }
                
                // Update local state immediately so fast polling doesn't overwrite
                const campaign = state.campaigns.find(c => c.id === campaignId);
                if (campaign) {
                    campaign.allowed_emails = allowedEmailsStr;
                }
                
                // Update UI badge & label text colors in-place without wiping DOM
                const badge = campaignCard.querySelector(".session-card-senders span.text-muted");
                if (badge) {
                    badge.textContent = allowedEmailsStr ? 'Filtered' : 'Rotating All';
                }
                checkboxes.forEach(box => {
                    const label = box.closest("label");
                    if (label) {
                        label.style.color = box.checked ? 'var(--text-main)' : 'var(--text-muted)';
                    }
                });

                try {
                    const res = await fetch(`/api/campaigns/${campaignId}/allowed-emails`, {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json"
                        },
                        body: JSON.stringify({ allowed_emails: allowedEmailsStr })
                    });
                    if (!res.ok) {
                        const data = await res.json();
                        alert("Failed to update allowed senders: " + data.detail);
                    }
                } catch (err) {
                    alert("Error updating allowed senders: " + err);
                }
            }
        });

        // Event listener for the "Generic content (no AI cost)" toggle
        grid.addEventListener("change", async (e) => {
            const cb = e.target.closest(".campaign-content-mode-checkbox");
            if (cb) {
                const campaignId = cb.getAttribute("data-campaign-id");
                const contentMode = cb.checked ? "generic" : "customized";
                try {
                    const res = await fetch(`/api/campaigns/${campaignId}/content-mode`, {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ content_mode: contentMode })
                    });
                    if (res.ok) {
                        const campaign = state.campaigns.find(c => c.id === campaignId);
                        if (campaign) {
                            campaign.content_mode = contentMode;
                        }
                    } else {
                        const data = await res.json();
                        alert("Failed to update content mode: " + data.detail);
                        cb.checked = !cb.checked;
                    }
                } catch (err) {
                    alert("Error updating content mode: " + err);
                    cb.checked = !cb.checked;
                }
            }
        });
    }
}

function renderImportSenderCheckboxes() {
    const container = document.getElementById("import-sender-checkboxes");
    if (!container) return;

    const allEmails = getAllSenderEmails().slice().sort((a, b) => a.localeCompare(b));
    const frozen = frozenSenders();
    container.innerHTML = allEmails.length === 0
        ? `<div class="text-muted" style="font-size: 11px; font-style: italic;">No sender accounts configured in Settings.</div>`
        : allEmails.map(email => frozen[email] ? `
            <label style="display: flex; align-items: center; gap: 6px; margin: 4px 0; cursor: not-allowed; font-size: 12px; user-select: none; opacity: .6;">
                <input type="checkbox" class="import-sender-checkbox" data-email="${email}" data-frozen="1" disabled style="margin: 0; width: 13px; height: 13px;">
                <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${email}</span>${frozenPickerLabel(frozen[email])}
            </label>` : `
            <label style="display: flex; align-items: center; gap: 6px; margin: 4px 0; cursor: pointer; font-size: 12px; user-select: none;">
                <input type="checkbox" class="import-sender-checkbox" data-email="${email}" checked style="margin: 0; cursor: pointer; width: 13px; height: 13px;">
                <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${email}</span>
            </label>
        `).join("");

    const selectAllBtn = document.getElementById("import-senders-select-all");
    const selectNoneBtn = document.getElementById("import-senders-select-none");
    // With a search typed, Select All / None only touch the mailboxes that are shown
    const visibleBoxes = () => Array.from(container.querySelectorAll(".import-sender-checkbox"))
        .filter(cb => { const l = cb.closest("label"); return !cb.disabled && (!l || l.style.display !== "none"); });
    if (selectAllBtn) {
        selectAllBtn.onclick = () => {
            visibleBoxes().forEach(cb => cb.checked = true);
            updateImportCapacity();
        };
    }
    if (selectNoneBtn) {
        selectNoneBtn.onclick = () => {
            visibleBoxes().forEach(cb => cb.checked = false);
            updateImportCapacity();
        };
    }
    const search = document.getElementById("import-sender-search");
    if (search && !search.dataset.wired) {
        search.dataset.wired = "1";
        search.addEventListener("input", filterImportSenders);
    }
    wireImportSenderShortcuts();
    filterImportSenders();
    loadImportCapacity();
}

// "Same mailboxes as <campaign>" and the Show: chips above the mailbox list
function wireImportSenderShortcuts() {
    const copy = document.getElementById("import-senders-copy");
    if (copy) {
        const campaigns = (state.campaigns || []).filter(c => c.name)
            .slice().sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
        copy.innerHTML = '<option value="">Pick an earlier campaign...</option>' + campaigns.map(c => {
            const n = (c.allowed_emails || "").split(",").filter(e => e.trim()).length;
            return `<option value="${escapeHtml(c.id)}">${escapeHtml(c.name)} (${n ? n + " mailboxes" : "all mailboxes"})</option>`;
        }).join("");
        copy.onchange = () => {
            const c = (state.campaigns || []).find(x => x.id === copy.value);
            if (!c) return;
            const wanted = (c.allowed_emails || "").split(",").map(e => e.trim().toLowerCase()).filter(Boolean);
            document.querySelectorAll("#import-sender-checkboxes .import-sender-checkbox").forEach(cb => {
                cb.checked = !wanted.length || wanted.includes((cb.getAttribute("data-email") || "").toLowerCase());
            });
            setImportSenderSearch("selected");
            updateImportCapacity();
        };
    }
    document.querySelectorAll("#import-sender-chips .ip-chip").forEach(chip => {
        chip.onclick = () => setImportSenderSearch(chip.dataset.q || "");
    });
}

function setImportSenderSearch(q) {
    const search = document.getElementById("import-sender-search");
    if (search) search.value = q;
    document.querySelectorAll("#import-sender-chips .ip-chip").forEach(chip => chip.classList.toggle("active", (chip.dataset.q || "") === q));
    filterImportSenders();
}

// Daily limits reset at 6:30 PM India time. Before then, a campaign whose sending
// hours start at or after 6:30 PM first sends on tonight's fresh limits, not on
// what is left of the previous evening (which is usually 0 by the afternoon).
const SEND_DAY_RESET_MINUTES = 18 * 60 + 30;

// India-time clock helpers: the send day, the reset and scheduled starts are all
// India time, whatever the browser's own zone is.
function istNowParts() {
    const p = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hour12: false }).formatToParts(new Date());
    const g = t => p.find(x => x.type === t).value;
    return { date: `${g("year")}-${g("month")}-${g("day")}`, min: (Number(g("hour")) % 24) * 60 + Number(g("minute")), hm: `${g("hour") % 24}`.padStart(2, "0") + ":" + g("minute") };
}
function istDatePlus(date, days) {
    const d = new Date(date + "T00:00:00Z");
    d.setUTCDate(d.getUTCDate() + days);
    return d.toISOString().slice(0, 10);
}
function beforeSendReset() { return istNowParts().min < SEND_DAY_RESET_MINUTES; }
// The next 6:30 PM: tonight before the reset, tomorrow after it.
function nextSendResetIST() {
    const n = istNowParts();
    return (n.min < SEND_DAY_RESET_MINUTES ? n.date : istDatePlus(n.date, 1)) + "T18:30";
}
// "2026-11-12T18:30" (India time) -> "Thu 12 Nov, 6:30 PM"
function fmtStartAt(v) {
    const m = String(v || "").match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
    if (!m) return String(v || "");
    const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
    const wd = d.toLocaleDateString("en-GB", { weekday: "short", timeZone: "UTC" });
    const mon = d.toLocaleDateString("en-GB", { month: "short", timeZone: "UTC" });
    let h = +m[4];
    const ap = h >= 12 ? "PM" : "AM";
    h = h % 12 || 12;
    return `${wd} ${+m[3]} ${mon}, ${h}:${m[5]} ${ap}`;
}

// Schedule box for an existing campaign: pick when it starts by itself.
function openScheduleDialog(campaignId) {
    const c = (state.campaigns || []).find(x => x.id === campaignId);
    if (!c) return;
    let dlg = document.getElementById("sched-dialog");
    if (!dlg) {
        dlg = document.createElement("dialog");
        dlg.id = "sched-dialog";
        dlg.className = "sched-dialog";
        document.body.appendChild(dlg);
    }
    const n = istNowParts();
    const nextReset = nextSendResetIST();
    const resetLabel = nextReset.startsWith(n.date) ? "Tonight 6:30 PM" : "Tomorrow 6:30 PM";
    const after = istDatePlus(nextReset.slice(0, 10), 1) + "T18:30";
    dlg.innerHTML = `
        <form method="dialog" class="sched-form">
            <h3>Schedule “${escapeHtml(c.name)}”</h3>
            <p class="sched-sub">${c.start_date ? `Now set to start <b>${escapeHtml(fmtStartAt(c.start_date))}</b>.` : "Pick when this campaign starts by itself."}
                It waits paused until then, and after that it only sends inside its sending hours.</p>
            <div class="sched-quick">
                <button type="button" class="btn btn-secondary btn-sm" data-at="${nextReset}">${resetLabel}</button>
                <button type="button" class="btn btn-secondary btn-sm" data-at="${after}">${escapeHtml(fmtStartAt(after).replace(", 6:30 PM", ""))}, 6:30 PM</button>
            </div>
            <label class="sched-label" for="sched-at">Date and time (India time)</label>
            <input type="datetime-local" id="sched-at" class="form-control" min="${n.date}T${n.hm}" value="${escapeHtml(c.start_date || nextReset)}">
            <div class="sched-err" id="sched-err"></div>
            <div class="sched-actions">
                ${c.start_date ? '<button type="button" class="btn btn-secondary btn-sm" id="sched-clear">Cancel the schedule</button>' : "<span></span>"}
                <div>
                    <button type="button" class="btn btn-secondary btn-sm" id="sched-close">Close</button>
                    <button type="button" class="btn btn-primary btn-sm" id="sched-save">Save schedule</button>
                </div>
            </div>
        </form>`;
    const input = dlg.querySelector("#sched-at");
    const err = dlg.querySelector("#sched-err");
    dlg.querySelectorAll(".sched-quick [data-at]").forEach(b => b.onclick = () => { input.value = b.dataset.at; });
    dlg.querySelector("#sched-close").onclick = () => dlg.close();
    const send = async (value) => {
        err.textContent = "";
        try {
            await mbxApi(`/api/campaigns/${encodeURIComponent(campaignId)}/start-at`, { method: "POST", body: { start_at: value } });
            dlg.close();
            fetchState(true);
        } catch (e) { err.textContent = e.message; }
    };
    dlg.querySelector("#sched-save").onclick = () => input.value ? send(input.value) : (err.textContent = "Pick a date and time.");
    const clr = dlg.querySelector("#sched-clear");
    if (clr) clr.onclick = () => send("");
    dlg.showModal();
}

// Restart: send the campaign again from email 1, each lead getting the same emails
// it got before. Shows who gets them and who is left out, then when to start.
async function openRestartDialog(campaignId) {
    const c = (state.campaigns || []).find(x => x.id === campaignId);
    if (!c) return;
    let dlg = document.getElementById("restart-dialog");
    if (!dlg) {
        dlg = document.createElement("dialog");
        dlg.id = "restart-dialog";
        dlg.className = "sched-dialog";
        document.body.appendChild(dlg);
    }
    dlg.innerHTML = `<div class="sched-form"><h3>Restart “${escapeHtml(c.name)}”</h3><p class="sched-sub">Counting the leads...</p></div>`;
    dlg.showModal();
    let p;
    try { p = await mbxApi(`/api/campaigns/${encodeURIComponent(campaignId)}/restart-preview`); }
    catch (e) { dlg.innerHTML = `<div class="sched-form"><h3>Restart</h3><div class="sched-err">${escapeHtml(e.message)}</div><div class="sched-actions"><span></span><button type="button" class="btn btn-secondary btn-sm" onclick="this.closest('dialog').close()">Close</button></div></div>`; return; }
    const fmt = n => Number(n || 0).toLocaleString();
    const by = p.resend_by_step || {};
    const steps = [["Sent", "had email 1"], ["Follow_Up_1_Sent", "had follow-up 1"], ["Follow_Up_2_Sent", "had follow-up 2"], ["Follow_Up_3_Sent", "finished all 4"]]
        .filter(([k]) => by[k]).map(([k, label]) => `${fmt(by[k])} ${label}`).join(" · ");
    const nextReset = nextSendResetIST();
    const tonight = nextReset.startsWith(istNowParts().date);
    dlg.innerHTML = `
        <form method="dialog" class="sched-form">
            <h3>Restart “${escapeHtml(c.name)}”</h3>
            <p class="sched-sub">Sends the campaign again from email 1, then its follow-ups. Replies, out-of-office, junk and wrong contacts are left out.</p>
            <label class="sched-label">Which emails?</label>
            <div class="rs-when">
                <label class="cl-check"><input type="radio" name="rs-emails" value="same" checked> Same emails as last time</label>
                <label class="cl-check"><input type="radio" name="rs-emails" value="templates"> New emails from templates</label>
            </div>
            <div class="rs-tpl" id="rs-tpl" style="display:none">
                <div class="rs-muted">Tick one or more. Each lead gets one of them, filled in with its own name and company, and the campaign uses these templates from now on.</div>
                <div class="rs-tpl-list" id="rs-tpl-list"><span class="rs-muted">Loading templates...</span></div>
            </div>
            <div class="rs-box">
                <div class="rs-big"><b id="rs-count">${fmt(p.resend)}</b> leads get the emails again</div>
                ${steps ? `<div class="rs-muted">${steps}</div>` : ""}
                <div class="rs-muted">Left out: <b>${fmt(p.replied)}</b> replied · <b>${fmt(p.ooo)}</b> out of office · <b>${fmt(p.junk)}</b> junk / bounced · <b>${fmt(p.wrong_contact)}</b> wrong contact</div>
                ${p.not_sent_yet ? `<div class="rs-muted">${fmt(p.not_sent_yet)} not emailed yet stay as they are.</div>` : ""}
                ${p.no_drafts ? `<div class="rs-muted" id="rs-nodrafts">${fmt(p.no_drafts)} were emailed but their email wasn't saved, so they can't get the same one again (pick new templates to include them).</div>` : ""}
            </div>
            <label class="sched-label">When should it start?</label>
            <div class="rs-when">
                <label class="cl-check"><input type="radio" name="rs-when" value="now" checked> Now (sends inside its hours)</label>
                <label class="cl-check"><input type="radio" name="rs-when" value="reset"> ${tonight ? "Tonight" : "Tomorrow"} at 6:30 PM</label>
                <label class="cl-check"><input type="radio" name="rs-when" value="pick"> Pick a date and time</label>
                <label class="cl-check"><input type="radio" name="rs-when" value="later"> Don't start yet</label>
            </div>
            <input type="datetime-local" id="rs-at" class="form-control" style="display:none" value="${nextReset}">
            <div class="sched-err" id="rs-err"></div>
            <div class="sched-actions">
                <span class="rs-muted">Earlier sends stay in the reports.</span>
                <div>
                    <button type="button" class="btn btn-secondary btn-sm" id="rs-close">Close</button>
                    <button type="button" class="btn btn-primary btn-sm" id="rs-go" ${p.resend ? "" : "disabled"}>Restart</button>
                </div>
            </div>
        </form>`;
    const at = dlg.querySelector("#rs-at");
    const go = dlg.querySelector("#rs-go");
    const err = dlg.querySelector("#rs-err");
    const tplBox = dlg.querySelector("#rs-tpl");
    const tplList = dlg.querySelector("#rs-tpl-list");
    const useTemplates = () => dlg.querySelector('input[name="rs-emails"]:checked').value === "templates";
    const pickedTemplates = () => Array.from(dlg.querySelectorAll(".rs-tpl-cb:checked")).map(cb => cb.value);
    const label = () => {
        const n = useTemplates() ? p.resend_with_templates : p.resend;
        dlg.querySelector("#rs-count").textContent = fmt(n);
        const nd = dlg.querySelector("#rs-nodrafts");
        if (nd) nd.style.display = useTemplates() ? "none" : "";
        go.textContent = `Restart ${fmt(n)} lead${n === 1 ? "" : "s"}`;
        go.disabled = !n || (useTemplates() && !pickedTemplates().length);
    };
    const fillTemplates = async () => {
        if (!cachedTemplates.length && !cachedStandardTemplates.length) await loadTemplates();
        const current = new Set(c.selected_template_ids || []);
        const row = t => `<label class="cl-check"><input type="checkbox" class="rs-tpl-cb" value="${escapeHtml(t.id)}" ${current.has(t.id) ? "checked" : ""}> ${escapeHtml(t.label || t.id)}</label>`;
        tplList.innerHTML = (cachedTemplates.length ? `<div class="rs-tpl-head">My templates</div>${cachedTemplates.map(row).join("")}` : "")
            + (cachedStandardTemplates.length ? `<div class="rs-tpl-head">Standard emails</div>${cachedStandardTemplates.map(row).join("")}` : "")
            || `<span class="rs-muted">No templates yet. Add one under New Campaign → Email Templates.</span>`;
        tplList.querySelectorAll(".rs-tpl-cb").forEach(cb => cb.addEventListener("change", label));
        label();
    };
    dlg.querySelectorAll('input[name="rs-emails"]').forEach(r => r.addEventListener("change", () => {
        tplBox.style.display = useTemplates() ? "" : "none";
        if (useTemplates() && !tplList.querySelector(".rs-tpl-cb")) fillTemplates();
        label();
    }));
    dlg.querySelectorAll('input[name="rs-when"]').forEach(r => r.addEventListener("change", () => {
        at.style.display = dlg.querySelector('input[name="rs-when"]:checked').value === "pick" ? "" : "none";
    }));
    label();
    dlg.querySelector("#rs-close").onclick = () => dlg.close();
    go.onclick = async () => {
        const when = dlg.querySelector('input[name="rs-when"]:checked').value;
        if (when === "pick" && !at.value) { err.textContent = "Pick a date and time."; return; }
        go.disabled = true; err.textContent = "";
        try {
            const r = await mbxApi(`/api/campaigns/${encodeURIComponent(campaignId)}/restart`, { method: "POST", body: { template_ids: useTemplates() ? pickedTemplates() : [] } });
            if (when === "now") await mbxApi(`/api/campaign/start?campaign_id=${encodeURIComponent(campaignId)}`, { method: "POST" });
            else if (when === "reset" || when === "pick")
                await mbxApi(`/api/campaigns/${encodeURIComponent(campaignId)}/start-at`, { method: "POST", body: { start_at: when === "reset" ? nextReset : at.value } });
            dlg.close();
            fetchState(true);
            alert(`${fmt(r.restarted)} lead${r.restarted === 1 ? "" : "s"} will get ${useTemplates() ? "new emails from the picked templates" : "the same emails again"}, from email 1.` +
                (when === "now" ? " The campaign is running." : when === "later" ? " Press Start when you're ready." : ""));
        } catch (e) { err.textContent = e.message; go.disabled = false; }
    };
}

// The new campaign's first email goes out after the next 6:30 PM reset (scheduled for
// tonight / later, or its sending hours only open at 6:30 PM): count each mailbox's room
// from 6:30 PM then, not what is left of today's limit right now.
function importStartsAfterReset() {
    const startVal = (document.getElementById("import-start-date") || {}).value || "";
    return !!((startVal && startVal >= nextSendResetIST()) || importSendsOnFreshLimits());
}
// What a mailbox has free for this campaign when it starts: [free, usable]
function importMailboxFree(email) {
    const m = (importCap.plan || {})[email];
    const a = importCap.byEmail[email];
    if (!m) return [a && !a.exhausted ? Math.max(0, importStartsAfterReset() ? (a.daily_cap || 0) : (a.remaining_today || 0)) : 0, !!a];
    if (importStartsAfterReset() && importCap.fresh) return [m.free || 0, !!m.usable];
    return [m.free_now != null ? m.free_now : m.free, !!(m.usable_now != null ? m.usable_now : m.usable)];
}

function importSendsOnFreshLimits() {
    const instant = (document.getElementById("import-schedule-instant") || {}).checked;
    const tz = (document.getElementById("import-schedule-timezone") || {}).value || "Asia/Kolkata";
    if (instant || tz !== "Asia/Kolkata") return false;
    const [fh, fm] = ((document.getElementById("import-schedule-from") || {}).value || "18:30").split(":").map(Number);
    const parts = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false })
        .formatToParts(new Date());
    const nowMin = Number(parts.find(p => p.type === "hour").value) % 24 * 60 + Number(parts.find(p => p.type === "minute").value);
    return nowMin < SEND_DAY_RESET_MINUTES && fh * 60 + fm >= SEND_DAY_RESET_MINUTES;
}

// New Campaign, step 4: start now / at the next 6:30 PM / at a picked time.
// The choice is written into #import-start-date, which the create code sends.
(() => {
    const input = document.getElementById("import-start-date");
    const note = document.getElementById("import-start-note");
    const resetLabel = document.getElementById("import-start-reset-label");
    const radios = document.querySelectorAll('input[name="import-start-mode"]');
    if (!input || !radios.length) return;
    const apply = () => {
        const mode = (document.querySelector('input[name="import-start-mode"]:checked') || {}).value || "now";
        const n = istNowParts();
        const next = nextSendResetIST();
        const tonight = next.startsWith(n.date);
        if (resetLabel) resetLabel.textContent = tonight ? "Tonight at 6:30 PM" : "Tomorrow at 6:30 PM";
        input.min = `${n.date}T${n.hm}`;
        input.style.display = mode === "pick" ? "" : "none";
        if (mode === "now") {
            input.value = "";
            note.textContent = "It starts as soon as it's created and sends only inside the hours above.";
        } else if (mode === "reset") {
            input.value = next;
            note.textContent = `It waits, then starts by itself ${fmtStartAt(next)} (India time).`;
        } else {
            if (!input.value || input.value < input.min) input.value = next;
            note.textContent = input.value ? `It waits, then starts by itself ${fmtStartAt(input.value)} (India time), and sends only inside the hours above.` : "";
        }
        input.dispatchEvent(new Event("change"));
    };
    radios.forEach(r => r.addEventListener("change", apply));
    input.addEventListener("input", () => {
        if (input.value) note.textContent = `It waits, then starts by itself ${fmtStartAt(input.value)} (India time), and sends only inside the hours above.`;
    });
    apply();
})();

// ---- Import: pick healthy, free mailboxes and keep the list within their capacity ----
const importCap = { byEmail: {}, loaded: false, maxLeads: null, wired: false };
const IC_HEALTH = { healthy: "Healthy", spammed: "Spam", not_working: "Not working", warning: "Warning", not_checked: "Not checked" };

async function loadImportCapacity() {
    wireImportCapacity();
    try {
        const res = await fetch("/api/senders/availability");
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        importCap.byEmail = {};
        (data.accounts || []).forEach(a => { importCap.byEmail[(a.email || "").toLowerCase().trim()] = a; });
        importCap.loaded = true;
    } catch (e) {
        importCap.loaded = false;
    }
    // what each mailbox has free today once the running campaigns' planned emails are out
    try {
        const plan = await mbxApi("/api/today-plan");
        importCap.plan = {};
        (plan.mailboxes || []).forEach(m => { importCap.plan[(m.email || "").toLowerCase().trim()] = m; });
        importCap.fresh = !!plan.reset_pending;
    } catch (e) { importCap.plan = null; }
    annotateImportSenders();
    updateImportCapacity();
}

function wireImportCapacity() {
    if (importCap.wired) return;
    importCap.wired = true;
    const container = document.getElementById("import-sender-checkboxes");
    if (container) container.addEventListener("change", updateImportCapacity);
    document.querySelectorAll(".schedule-day-cb").forEach(cb => cb.addEventListener("change", updateImportCapacity));
    document.querySelectorAll('input[name="import-start-mode"]').forEach(r => r.addEventListener("change", updateImportCapacity));
    ["import-capacity-days", "import-cap-limit", "import-start-date", "import-schedule-from", "import-schedule-to", "import-schedule-timezone", "import-schedule-instant"].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.addEventListener("change", updateImportCapacity);
    });
    const roomBtn = document.getElementById("import-senders-room");
    if (roomBtn) roomBtn.addEventListener("click", async () => {
        if (!importCap.plan) await loadImportCapacity();
        let n = 0;
        document.querySelectorAll("#import-sender-checkboxes .import-sender-checkbox").forEach(cb => {
            if (cb.disabled) return;   // frozen
            const email = (cb.getAttribute("data-email") || "").toLowerCase();
            const a = importCap.byEmail[email];
            const bad = a && ["bad", "inactive"].includes(capacityGroupOf(a));
            const [free, usable] = importMailboxFree(email);
            cb.checked = !!(a && a.is_active && usable && free > 0 && !bad);
            if (cb.checked) n++;
        });
        updateImportCapacity();
        setImportSenderSearch("selected");
        if (!n) alert(importStartsAfterReset() ? "No mailbox has room from 6:30 PM: the running campaigns use it all (see Tonight → Mailboxes today)."
            : "No mailbox has room right now" + (importCap.fresh ? ".\n\nThey get their full daily limit again at 6:30 PM: choose \"Tonight at 6:30 PM\" in step 4 and tick again." : ": the running campaigns use it all (see Tonight → Mailboxes today)."));
    });
    const btn = document.getElementById("import-senders-healthy");
    if (btn) btn.addEventListener("click", async () => {
        if (!importCap.loaded) await loadImportCapacity();
        let n = 0;
        // No mailbox has ever been health-tested: "healthy" can't be known, so instead of
        // unticking everything (capacity 0) tick the ones that can send now and say so.
        const anyTested = Object.values(importCap.byEmail).some(a => ((a.health || {}).status || "not_checked") !== "not_checked");
        document.querySelectorAll("#import-sender-checkboxes .import-sender-checkbox").forEach(cb => {
            if (cb.disabled) { cb.checked = false; return; }   // frozen
            const email = (cb.getAttribute("data-email") || "").toLowerCase();
            const a = importCap.byEmail[email];
            const g = a ? capacityGroupOf(a) : "";
            if (anyTested) {
                const [free, usable] = importMailboxFree(email);
                cb.checked = !!(a && (a.health || {}).status === "healthy" && a.is_active && usable && free > 0);
            } else {
                const [free, usable] = importMailboxFree(email);
                cb.checked = !!(a && a.is_active && !["bad", "inactive"].includes(g) && usable && free > 0);
            }
            if (cb.checked) n++;
        });
        const lim = document.getElementById("import-cap-limit");
        if (lim) lim.checked = true;
        importCap.healthNote = anyTested ? "" : `No mailbox has a health test yet (Spam Monitor → Check mailboxes), so this ticked every working mailbox with room ${importStartsAfterReset() ? "from 6:30 PM" : "now"} instead.`;
        updateImportCapacity();
        setImportSenderSearch("selected");
        if (!n) alert(importStartsAfterReset() ? "No healthy mailbox has room from 6:30 PM: running campaigns use it all, or they free up when those finish."
            : "No mailbox has room right now.\n\nThey get their full daily limit again at 6:30 PM: choose \"Tonight at 6:30 PM\" in step 4 and tick again.");
    });
}

// Smart search: every word must match the mailbox's address, provider, health or state
// ("zoho healthy", "free gmail", "spam", "getgo4database anna", "checked" / "unchecked").
function importSenderSearchText(cb) {
    const email = (cb.getAttribute("data-email") || "").toLowerCase();
    const a = importCap.byEmail[email];
    const acc = (state.settings && state.settings.sender_accounts || []).find(x => ((x.email || x.smtp_user || "").toLowerCase().trim()) === email) || {};
    const host = ((acc.smtp_server || "") + " " + (acc.imap_server || "")).toLowerCase();
    const provider = /gmail|google/.test(host) ? "gmail google workspace" : /zoho/.test(host) ? "zoho"
        : /office365|outlook/.test(host) ? "microsoft outlook office365 m365" : /brevo|sendinblue/.test(host) ? "brevo relay"
        : /sendgrid/.test(host) ? "sendgrid relay" : /mailgun/.test(host) ? "mailgun relay" : /smtp2go/.test(host) ? "smtp2go relay" : "";
    const parts = [email, (acc.name || "").toLowerCase(), provider, cb.checked ? "checked selected" : "unchecked"];
    if (a) {
        const h = (a.health || {}).status || "not_checked";
        const grp = capacityGroupOf(a);
        parts.push(h.replace("_", " "), { healthy: "healthy good inbox", spammed: "spam spammed bad blocklist", not_working: "not working broken bad",
            warning: "warning", not_checked: "not checked unchecked untested" }[h] || "");
        parts.push({ ready: "free ready available", busy: "busy running campaign in use", capped: "capped no quota full", unverified: "unverified",
            bad: "bad problems", inactive: "inactive off problems" }[grp] || "");
        parts.push(a.is_active ? "active" : "inactive off");
    } else {
        parts.push("inactive receive only");
    }
    return parts.join(" ");
}

function filterImportSenders() {
    const container = document.getElementById("import-sender-checkboxes");
    if (!container) return;
    const q = ((document.getElementById("import-sender-search") || {}).value || "").toLowerCase().trim();
    const words = q.split(/[\s,]+/).filter(Boolean);
    let shown = 0, total = 0;
    container.querySelectorAll(".import-sender-checkbox").forEach(cb => {
        const label = cb.closest("label");
        if (!label) return;
        total++;
        const text = words.length ? importSenderSearchText(cb) : "";
        const ok = words.every(w => w.startsWith("-") ? !text.includes(w.slice(1)) : text.includes(w));
        label.style.display = ok ? "" : "none";
        if (ok) shown++;
    });
    const cnt = document.getElementById("import-sender-count");
    const sel = container.querySelectorAll(".import-sender-checkbox:checked").length;
    if (cnt) cnt.textContent = words.length ? `${shown} of ${total} shown · ${sel} selected` : `${total} mailboxes · ${sel} selected`;
}

function annotateImportSenders() {
    document.querySelectorAll("#import-sender-checkboxes .import-sender-checkbox").forEach(cb => {
        const label = cb.closest("label");
        if (!label || cb.disabled) return;   // frozen: its own label says so
        let tag = label.querySelector(".ic-tag");
        if (!tag) { tag = document.createElement("span"); tag.className = "ic-tag"; label.appendChild(tag); }
        const a = importCap.byEmail[(cb.getAttribute("data-email") || "").toLowerCase()];
        if (!a) { tag.innerHTML = '<span class="sm-badge not_checked">inactive / receive-only</span>'; return; }
        const h = (a.health || {}).status || "not_checked";
        const grp = capacityGroupOf(a);
        // What it can send RIGHT NOW first; before 6:30 PM also its full limit from the reset.
        const leftNow = a.exhausted ? "blocked today" : `${Math.max(0, a.remaining_today || 0)} left now`;
        const left = beforeSendReset()
            ? `${leftNow} <span class="ic-later" title="Every mailbox gets its full daily limit again at 6:30 PM">· ${a.daily_cap || 0} from 6:30 PM</span>`
            : leftNow;
        const m = (importCap.plan || {})[(cb.getAttribute("data-email") || "").toLowerCase()];
        // free = what a new campaign can use now (after what running campaigns are sending now)
        const later = importStartsAfterReset() && importCap.fresh;
        const freeN = m ? (later ? m.free : m.free_now != null ? m.free_now : m.free) : 0;
        const free = m && (later ? m.usable : m.usable_now != null ? m.usable_now : m.usable) ? (freeN > 0
            ? `<span class="ic-free" title="${later ? "free for this campaign once the limits reset at 6:30 PM" : (m.left_now != null ? m.left_now : m.left) + " left now, the rest is being sent by running campaigns"}">${freeN} free ${later ? "from 6:30 PM" : "now"}</span>`
            : `<span class="ic-nofree" title="Nothing left right now${importCap.fresh ? "; " + m.free + " free from 6:30 PM" : ""}">no room now${importCap.fresh && m.free ? ` · ${m.free} from 6:30 PM` : ""}</span>`) : "";
        tag.innerHTML = `<span class="sm-badge ${escapeHtml(h)}">${IC_HEALTH[h] || escapeHtml(h)}</span>
            <span class="ic-left">${left}</span>${free}${grp === "busy" ? '<span class="ic-busy" title="' + escapeHtml((a.active_claimant_names || []).join(", ")) + '">in another campaign</span>' : ""}`;
    });
    // most free room first; frozen / unusable at the end
    const box = document.getElementById("import-sender-checkboxes");
    if (box && importCap.plan) {
        const score = l => { const cb = l.querySelector(".import-sender-checkbox"); if (!cb || cb.disabled) return -2;
            const m = importCap.plan[(cb.getAttribute("data-email") || "").toLowerCase()];
            if (!m) return -1;
            const fNow = m.free_now != null ? m.free_now : m.free;
            return (m.usable_now != null ? m.usable_now : m.usable) ? fNow * 10000 + (m.free || 0) : -1; };   // room now first, then tonight's
        [...box.querySelectorAll(":scope > label")].sort((x, y) => score(y) - score(x)).forEach(l => box.appendChild(l));
    }
}

function updateImportCapacity() {
    filterImportSenders();
    const info = document.getElementById("import-capacity-info");
    if (!info) return;
    if (!importCap.loaded) { info.textContent = "Mailbox health couldn't be loaded; no capacity limit will be applied."; importCap.maxLeads = null; return; }
    const days = parseInt((document.getElementById("import-capacity-days") || {}).value || "1", 10) || 1;
    const startVal = (document.getElementById("import-start-date") || {}).value || "";
    const startsLater = importStartsAfterReset();
    const roomBtn = document.getElementById("import-senders-room");
    if (roomBtn) roomBtn.textContent = startsLater ? "Tick all with room from 6:30 PM" : "Tick all with room now";
    annotateImportSenders();
    const checked = Array.from(document.querySelectorAll("#import-sender-checkboxes .import-sender-checkbox:checked"))
        .map(cb => importCap.byEmail[(cb.getAttribute("data-email") || "").toLowerCase()]).filter(Boolean);
    let leftToday = 0, perDay = 0, freeNow = 0, freeTonight = 0;
    const warn = { bad: [], unverified: [], busy: [], capped: [] };
    checked.forEach(a => {
        const m = (importCap.plan || {})[(a.email || "").toLowerCase().trim()];
        if (m && a.is_active && capacityGroupOf(a) !== "bad") {
            freeNow += m.free_now != null ? m.free_now : m.free;
            freeTonight += m.free || 0;
        }
        const g = capacityGroupOf(a);
        if (warn[g]) warn[g].push(a.email);
        if (!a.is_active || g === "bad") return;          // spam / not working mailboxes add no usable capacity
        perDay += a.daily_cap || 0;
        leftToday += a.exhausted ? 0 : Math.max(0, a.remaining_today || 0);
    });
    // what a new campaign really gets today: what is left, minus what running campaigns send now
    const plan = !!importCap.plan;
    const firstDay = startsLater ? (plan && importCap.fresh ? freeTonight : perDay) : (plan ? freeNow : leftToday);
    const maxLeads = firstDay + perDay * (days - 1);
    const limitOn = (document.getElementById("import-cap-limit") || {}).checked;
    importCap.maxLeads = limitOn ? maxLeads : null;
    const fmt = n => Number(n).toLocaleString();
    const lines = [];
    lines.push(`<b>${checked.length}</b> mailbox${checked.length === 1 ? "" : "es"} selected · <b>${fmt(perDay)}</b> emails/day in total · <b>${fmt(leftToday)}</b> left now`
        + (beforeSendReset() ? ` <span class="text-muted">(full ${fmt(perDay)} again from 6:30 PM)</span>` : ""));
    if (plan) lines.push(`<b class="ic-max">${fmt(startsLater ? freeTonight || perDay : freeNow)}</b> free for this campaign ${startsLater ? "from 6:30 PM" : "now"} <span class="text-muted">(after what running campaigns are sending: ${fmt(Math.max(0, (startsLater ? perDay : leftToday) - (startsLater ? freeTonight || perDay : freeNow)))})</span>`);
    if (importCap.healthNote) lines.push(`<span class="ic-note">${escapeHtml(importCap.healthNote)}</span>`);
    lines.push(`Max leads for this campaign: <b class="ic-max">${fmt(maxLeads)}</b> <span class="text-muted">(${startsLater ? "sending starts after the 6:30 PM reset" : "what is free today"}${days > 1 ? ` + ${days - 1} more day${days > 2 ? "s" : ""} of daily caps` : ""}; follow-ups use the same quota on later days)</span>`
        + (limitOn ? "" : ' <span class="ic-warn">limit is OFF: the whole file will be imported</span>'));
    if (warn.bad.length) lines.push(`<span class="ic-warn">${warn.bad.length} selected mailbox(es) are going to spam / not working and add no capacity: ${escapeHtml(warn.bad.join(", "))}</span>`);
    if (warn.busy.length) lines.push(`<span class="ic-warn">${warn.busy.length} selected mailbox(es) are already used by a running campaign, so they'll share their quota: ${escapeHtml(warn.busy.join(", "))}</span>`);
    if (warn.unverified.length) lines.push(`<span class="ic-note">${warn.unverified.length} selected mailbox(es) have no health test yet: ${escapeHtml(warn.unverified.join(", "))}</span>`);
    if (warn.capped.length) lines.push(`<span class="ic-note">${warn.capped.length} selected mailbox(es) have no quota left today.</span>`);
    lines.push(`<a href="#" id="import-cap-refresh" style="font-size:11px;">Refresh quota</a>`);
    info.innerHTML = lines.map(l => `<div>${l}</div>`).join("");
    renderImportPlanSummary({ mailboxes: checked.length, firstDay, perDay, maxLeads, limitOn, startsLater });
    const rf = document.getElementById("import-cap-refresh");
    if (rf) rf.onclick = (e) => { e.preventDefault(); loadImportCapacity(); };
}

// Step 4's "Your campaign" box: everything the campaign will do, in one place.
function renderImportPlanSummary(p) {
    const box = document.getElementById("import-plan-summary");
    if (!box) return;
    const fmt = n => Number(n).toLocaleString();
    const v = id => (document.getElementById(id) || {}).value || "";
    const instant = (document.getElementById("import-schedule-instant") || {}).checked;
    const days = Array.from(document.querySelectorAll(".schedule-day-cb:checked")).map(cb => cb.value);
    const allDays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
    const dayTxt = days.length === 7 ? "every day" : !days.length ? "no days ticked" :
        days.map(d => d[0].toUpperCase() + d.slice(1)).join(", ");
    const t12 = hm => { if (!hm) return ""; let [h, m] = hm.split(":").map(Number); const ap = h >= 12 ? "PM" : "AM"; h = h % 12 || 12; return `${h}:${String(m).padStart(2, "0")} ${ap}`; };
    const tz = (v("import-schedule-timezone") || "Asia/Kolkata").replace("Asia/Kolkata", "India time");
    const mode = (document.querySelector('input[name="import-start-mode"]:checked') || {}).value || "now";
    const startVal = v("import-start-date");
    let starts;
    if (mode === "now") starts = p.startsLater ? `as soon as it's created; first emails at <b>${t12(v("import-schedule-from"))}</b>` : "<b>right away</b>, as soon as it's created";
    else if (!startVal) starts = '<span class="ic-warn">pick a date and time</span>';
    else {
        const mins = Math.round((new Date(startVal + ":00+05:30") - new Date()) / 60000);
        const inTxt = mins > 0 ? ` <span class="text-muted">(in ${mins >= 1440 ? Math.floor(mins / 1440) + " d " : ""}${Math.floor(mins % 1440 / 60)} h ${mins % 60} m)</span>` : "";
        starts = `<b>${escapeHtml(fmtStartAt(startVal))}</b>${inTxt}`;
    }
    const problems = [];
    if (!p.mailboxes) problems.push("Tick at least one mailbox in step 3.");
    if (!days.length) problems.push("Tick at least one sending day.");
    if (mode === "pick" && startVal && startVal < `${istNowParts().date}T${istNowParts().hm}`) problems.push("The start time is in the past.");
    if (mode === "pick" && startVal && !instant && !days.includes(allDays[(new Date(startVal + ":00+05:30").getUTCDay() + 6) % 7]))
        problems.push("The start day isn't one of the ticked sending days: it will wait for the next ticked day.");
    const row = (k, val) => `<div class="ips-row"><span>${k}</span><div>${val}</div></div>`;
    box.innerHTML = `<div class="ips-title">Your campaign</div>` +
        row("Starts", starts) +
        row("Sends", instant ? `any time, ${dayTxt}` : `${t12(v("import-schedule-from"))} – ${t12(v("import-schedule-to"))}, ${dayTxt} <span class="text-muted">(${escapeHtml(tz)})</span>`) +
        row("Mailboxes", `<b>${p.mailboxes}</b> ticked · <b>${fmt(p.firstDay)}</b> emails free on the first day · ${fmt(p.perDay)} a day after`) +
        row("Leads", p.limitOn ? `up to <b>${fmt(p.maxLeads)}</b> from your file; the rest download as a CSV` : "the <b>whole file</b> (no limit)") +
        (problems.length ? `<div class="ips-problems">${problems.map(x => `<div>⚠ ${escapeHtml(x)}</div>`).join("")}</div>`
                         : `<div class="ips-ok">✓ Ready: upload the list in step 5 to create it.</div>`);
}

function appendCapacityToFormData(formData) {
    if (importCap.maxLeads == null) return true;
    if (importCap.maxLeads <= 0) {
        alert("The selected mailboxes have no sending capacity left (spam / no quota today). Pick other mailboxes, choose more days, or turn the limit off.");
        return false;
    }
    formData.append("max_leads", String(importCap.maxLeads));
    return true;
}

function downloadOverCapacity(rows, uploadColumns) {
    if (!rows || !rows.length) return;
    const esc = v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
    let csv;
    if (uploadColumns && uploadColumns.length && rows.every(r => Array.isArray(r.row))) {
        // the rows exactly as uploaded, every column
        csv = [uploadColumns.map(esc).join(",")].concat(rows.map(r => uploadColumns.map((_, i) => esc(r.row[i])).join(","))).join("\n");
    } else {
        const cols = ["name", "email", "company", "title", "industry", "location"];
        csv = [cols.join(",")].concat(rows.map(r => cols.map(c => esc(r[c])).join(","))).join("\n");
    }
    csv = "\ufeff" + csv;
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
    a.download = `leads-not-imported-over-capacity-${rows.length}.csv`;
    document.body.appendChild(a); a.click(); a.remove();
}

function getSelectedImportSenderEmails() {
    const container = document.getElementById("import-sender-checkboxes");
    if (!container) return [];
    const all = Array.from(container.querySelectorAll(".import-sender-checkbox")).filter(cb => !cb.disabled);  // frozen ones can't be picked
    const checked = all.filter(cb => cb.checked).map(cb => cb.getAttribute("data-email"));
    // If every configured inbox is checked, treat it the same as "no filter" (rotate all)
    // rather than sending an explicit list that has to stay in sync with future account changes.
    if (all.length > 0 && checked.length === all.length) return [];
    return checked;
}

// Mailboxes frozen while they warm up (Settings: frozen_until): they keep warming up,
// but no campaign can pick them until that date. email -> "YYYY-MM-DD".
function frozenSenders() {
    const today = new Date(Date.now() + 5.5 * 3600 * 1000).toISOString().slice(0, 10);  // IST day
    const out = {};
    ((state.settings && state.settings.sender_accounts) || []).forEach(acc => {
        const email = (acc.email || acc.smtp_user || "").toLowerCase().trim();
        const until = String(acc.frozen_until || "").trim().slice(0, 10);
        if (email && until && until > today) out[email] = until;
    });
    return out;
}

function frozenPickerLabel(until) {
    return `<span title="New mailbox warming up - no campaign can use it until then" style="color: #b45309; font-size: 10px; white-space: nowrap;">frozen until ${escapeHtml(until)}</span>`;
}

function getAllSenderEmails() {
    const emails = [];
    if (state.settings && state.settings.smtp_user) {
        emails.push(state.settings.smtp_user.toLowerCase().trim());
    }
    if (state.settings && state.settings.sender_accounts) {
        state.settings.sender_accounts.forEach(acc => {
            const email = (acc.email || acc.smtp_user || "").toLowerCase().trim();
            if (email && !emails.includes(email)) {
                emails.push(email);
            }
        });
    }
    return emails;
}

function renderSessionsPage() {
    const grid = document.getElementById("sessions-grid");
    if (!grid) return;

    // Update summary metrics
    const totalSessions = state.campaigns.length;
    const activeSessions = state.campaigns.filter(c => c.is_running).length;
    const totalIngestedLeads = state.campaigns.reduce((sum, c) => sum + (c.size || 0), 0);
    
    const valTotal = document.getElementById("val-total-sessions");
    const valActive = document.getElementById("val-active-sessions");
    const valLeads = document.getElementById("val-total-ingested-leads");
    
    if (valTotal) valTotal.textContent = totalSessions;
    if (valActive) valActive.textContent = activeSessions;
    if (valLeads) valLeads.textContent = totalIngestedLeads;
    
    if (state.campaigns.length === 0) {
        grid.innerHTML = `
            <div class="empty-state py-5 text-center" style="grid-column: 1 / -1; width: 100%;">
                <svg width="48" height="48" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24" style="margin: 0 auto 16px auto; display: block; color: var(--text-muted);">
                    <path d="M19 11H5m14 0a2 2 0 012 2v6a2 2 0 01-2 2H5a2 2 0 01-2-2v-6a2 2 0 012-2m14 0V9a2 2 0 00-2-2M5 11V9a2 2 0 012-2m0 0V5a2 2 0 012-2h6a2 2 0 012 2v2M7 7h10"/>
                </svg>
                <h4 style="font-family: var(--font-heading); font-weight: 600; color: var(--text-main); margin-bottom: 8px;">No campaign sessions found</h4>
                <p class="text-muted" style="margin-bottom: 20px;">Get started by importing leads or creating a new campaign.</p>
                <button class="btn btn-primary" onclick="document.getElementById('nav-import').click()">+ Create Session</button>
            </div>
        `;
        return;
    }

    // Preserve DOM focus & checkboxes if user is actively interacting with the grid
    if (grid.children.length > 0 && grid.contains(document.activeElement)) {
        state.campaigns.forEach(c => {
            const card = grid.querySelector(`.session-card[data-id="${c.id}"]`);
            if (!card) return;
            const metrics = card.querySelectorAll(".session-metric-val");
            if (metrics.length >= 3) {
                metrics[0].textContent = c.size || 0;
                metrics[1].textContent = c.total_sent || 0;
                metrics[2].textContent = c.total_replies || 0;
            }
            const badge = card.querySelector(".session-status-badge");
            if (badge) {
                const st = campaignStateOf(c);
                badge.className = `session-status-badge ${st === 'running' ? 'running' : 'paused'} ${st}`;
                badge.textContent = CAMPAIGN_STATE_LABEL[st];
            }
        });
        return;
    }

    const senderScrollPositions = {};
    grid.querySelectorAll(".session-card[data-id]").forEach(card => {
        const list = card.querySelector(".campaign-senders-list");
        if (list) senderScrollPositions[card.getAttribute("data-id")] = list.scrollTop;
    });

    const gridHtml = state.campaigns.map(c => {
        const isActive = (c.id === state.activeCampaignId);
        const isRunning = c.is_running;
        
        let dateStr = "N/A";
        if (c.created_at) {
            try {
                dateStr = new Date(c.created_at).toLocaleDateString(undefined, {
                    month: 'short',
                    day: 'numeric',
                    year: 'numeric',
                    hour: '2-digit',
                    minute: '2-digit'
                });
            } catch (e) {
                console.error("Error formatting date:", e);
            }
        }
        
        const allEmails = getAllSenderEmails();
        // If allowed_emails is empty/null, ALL configured accounts are active ("Rotating All")
        const hasFilter = c.allowed_emails && c.allowed_emails.trim() !== "";
        const allowedEmailsList = hasFilter 
            ? c.allowed_emails.split(",").map(e => e.trim().toLowerCase()) 
            : allEmails.map(e => e.trim().toLowerCase());
        
        const sendersHtml = allEmails.length === 0 
            ? `<div class="text-muted" style="font-size: 11px; font-style: italic;">No sender accounts configured in Settings.</div>`
            : allEmails.map(email => {
                const until = frozenSenders()[email.toLowerCase()];
                if (until) return `
                    <label style="display: flex; align-items: center; gap: 6px; margin: 4px 0; cursor: not-allowed; color: var(--text-muted); font-size: 11px; user-select: none; opacity: .6;">
                        <input type="checkbox" class="campaign-sender-checkbox" data-campaign-id="${c.id}" data-email="${email}" data-frozen="1" disabled style="margin: 0; width: 13px; height: 13px;">
                        <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${escapeHtml(email)}</span>${frozenPickerLabel(until)}
                    </label>`;
                const isSelected = allowedEmailsList.includes(email.toLowerCase());
                return `
                    <label style="display: flex; align-items: center; gap: 6px; margin: 4px 0; cursor: pointer; color: ${isSelected ? 'var(--text-main)' : 'var(--text-muted)'}; font-size: 11px; user-select: none;">
                        <input type="checkbox" class="campaign-sender-checkbox" data-campaign-id="${c.id}" data-email="${email}" ${isSelected ? 'checked' : ''} style="margin: 0; cursor: pointer; width: 13px; height: 13px;">
                        <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${escapeHtml(email)}</span>
                    </label>
                `;
            }).join("");
        
        const st = campaignStateOf(c);
        const hours = (c.schedule_from_minutes === 0 && c.schedule_to_minutes >= 1440) ? "All day"
            : `${_hhmm(c.schedule_from_minutes == null ? 1110 : c.schedule_from_minutes)}–${_hhmm(c.schedule_to_minutes == null ? 30 : c.schedule_to_minutes)}`;
        const days = (c.schedule_days || ["mon", "tue", "wed", "thu", "fri", "sat"]);
        const daysText = days.length === 7 ? "every day" : days.map(d => d[0].toUpperCase() + d.slice(1)).join(" ");
        // people who replied (out-of-office not counted) per person who got the first email
        const reached = c.total_contacted || c.total_sent;
        const replyRate = reached ? (100 * (c.total_replies || 0) / reached).toFixed(1) : "0.0";
        const frozenNow = frozenSenders();   // frozen mailboxes don't count: no campaign sends from them
        const mailboxCount = (hasFilter ? allowedEmailsList : allEmails).filter(e => !frozenNow[e.toLowerCase()]).length;
        const contentLabel = { remarks: "Remarks-based", intent: "Intent-based (AI)", generic: "Templates", customized: "AI-personalized" }[c.content_mode] || "AI-personalized";

        // One row per campaign (2026-11-10): the numbers and the main buttons in
        // view, the mailboxes and settings under "Settings". Same button classes
        // as the old cards, so the grid's click handler drives them unchanged.
        return `
            <div class="session-card cl-row ${isActive ? 'active' : ''} cl-${st}" data-id="${c.id}" title="Click to open this campaign's leads">
                <div class="cl-line">
                    <div class="cl-main">
                        <div class="cl-name">${escapeHtml(c.name)}</div>
                        <div class="cl-sub">
                            <span class="session-status-badge cl-pill ${isRunning ? 'running' : 'paused'} ${st}">${CAMPAIGN_STATE_LABEL[st]}</span>
                            <span class="cl-tag">${c.campaign_type === 'real' ? 'Real outreach' : 'Warmup'}</span>
                            <span class="cl-muted">${escapeHtml(dateStr)}</span>
                            ${c.start_date && !isRunning ? `<span class="cl-sched" title="Starts by itself at this time (India time)">⏰ Starts ${escapeHtml(fmtStartAt(c.start_date))}</span>` : ''}
                        </div>
                    </div>
                    <div class="session-card-metrics cl-metrics">
                        <div class="session-metric-item"><div class="session-metric-val">${c.size || 0}</div><div class="session-metric-lbl">Leads</div></div>
                        <div class="session-metric-item"><div class="session-metric-val">${c.total_sent || 0}</div><div class="session-metric-lbl">Sent</div></div>
                        <button type="button" class="session-metric-item cl-replies-link" data-replies-id="${c.id}" title="See this campaign's replies"><div class="session-metric-val">${c.total_replies || 0}</div><div class="session-metric-lbl">Replies · ${replyRate}% <span class="cl-go">→</span></div>${(c.total_ooo || c.total_wrong_contact) ? `<div class="cl-ooo" title="Included in the Replies number">incl. ${[c.total_ooo ? `${c.total_ooo} out of office` : "", c.total_wrong_contact ? `${c.total_wrong_contact} wrong contact` : ""].filter(Boolean).join(" · ")}</div>` : ""}</button>
                    </div>
                    <div class="cl-when">
                        <div>${escapeHtml(hours)}</div>
                        <div class="cl-muted">${escapeHtml(daysText)} · ${escapeHtml((c.schedule_timezone || "Asia/Kolkata").replace("Asia/Kolkata", "IST"))}</div>
                        ${(hours === "All day" && days.length === 7)
                            ? `<div class="cl-anytime">⚡ Sends any time</div>`
                            : `<button class="btn btn-primary btn-mini btn-send-now cl-sendnow" data-id="${c.id}" type="button" title="Remove the sending hours and days: it sends any time, every day, starting within a minute. Daily mailbox limits still apply.">⚡ Send now</button>`}
                    </div>
                    <div class="session-card-actions cl-actions">
                        <button class="btn ${isRunning ? 'btn-secondary' : 'btn-primary'} btn-sm btn-toggle-outreach" data-id="${c.id}" data-running="${isRunning}">
                            ${isRunning ? '⏸ Pause' : c.stopped ? '▶ Resume' : '▶ Start'}
                        </button>
                        ${c.stopped ? '' : `<button class="btn btn-secondary btn-sm btn-stop-outreach" data-id="${c.id}" title="End this campaign: nothing more is sent, its mailboxes become free">⏹ Stop</button>`}
                        ${isRunning ? '' : `<button class="btn btn-secondary btn-sm btn-schedule-campaign" data-id="${c.id}" title="Pick a date and time for this campaign to start by itself">⏰ ${c.start_date ? 'Change' : 'Schedule'}</button>`}
                        ${isRunning || !(c.total_sent > 0) ? '' : `<button class="btn btn-secondary btn-sm btn-restart-campaign" data-id="${c.id}" title="Send this campaign again from email 1: each lead gets the same emails as last time">↻ Restart</button>`}
                        <button class="btn btn-secondary btn-sm btn-delete cl-delete" data-id="${c.id}" title="Delete this campaign and its leads" aria-label="Delete campaign ${escapeHtml(c.name)}">🗑 Delete</button>
                    </div>
                </div>
                <details class="cl-more">
                    <summary>Settings · ${mailboxCount} mailbox${mailboxCount === 1 ? "" : "es"} · ${escapeHtml(contentLabel)}</summary>
                    <div class="cl-more-grid">
                        <div class="session-card-senders">
                            <div class="cl-more-title">Mailboxes <span class="cl-muted">(${hasFilter ? 'only the ticked ones' : 'all of them, in turn'})</span></div>
                            <div class="campaign-senders-list cl-senders">${sendersHtml}</div>
                        </div>
                        <div>
                            <div class="cl-more-title">Emails</div>
                            ${c.content_mode === 'remarks' || c.content_mode === 'intent'
                                ? `<div class="cl-muted">${escapeHtml(contentLabel)}</div>`
                                : `<label class="cl-check" style="display:${window.SOLUTION_NAME ? 'none' : 'flex'}" title="Templates instead of Gemini: no AI cost, less personal">
                                    <input type="checkbox" class="campaign-content-mode-checkbox" data-campaign-id="${c.id}" ${c.content_mode === 'generic' ? 'checked' : ''}> Use templates (no AI cost)</label>`}
                            <div class="cl-more-title" style="margin-top:14px">Sending hours</div>
                            <div class="cl-muted">${escapeHtml(hours)} · ${escapeHtml(daysText)}</div>
                            <button class="btn btn-secondary btn-mini btn-edit-window" data-id="${c.id}" type="button">Change hours</button>
                            <div class="cl-more-title" style="margin-top:14px">Type</div>
                            <button type="button" class="btn btn-secondary btn-mini btn-switch-type" data-id="${c.id}" data-type="${c.campaign_type === 'real' ? 'warmup' : 'real'}">
                                ${c.campaign_type === 'real' ? 'Switch to old warmup mode' : 'Switch to real outreach'}</button>
                            <div class="cl-danger">

                            </div>
                        </div>
                    </div>
                </details>
            </div>
        `;
    }).join("");
    // Re-rendering identical cards every 5 s replaced the element under the mouse mid-click,
    // so clicks were lost (users had to click a card 3-4 times). Only rebuild on a change.
    if (grid._lastHtml === gridHtml) { annotateCampaignWhy(grid); return; }
    grid._lastHtml = gridHtml;
    // A row whose Settings are open stays open when the numbers refresh
    const openIds = Array.from(grid.querySelectorAll(".session-card[data-id] .cl-more[open]")).map(d => d.closest(".session-card").getAttribute("data-id"));
    grid.innerHTML = gridHtml;
    openIds.forEach(id => { const d = grid.querySelector(`.session-card[data-id="${id}"] .cl-more`); if (d) d.open = true; });

    grid.querySelectorAll(".session-card[data-id]").forEach(card => {
        const list = card.querySelector(".campaign-senders-list");
        const savedTop = senderScrollPositions[card.getAttribute("data-id")];
        if (list && savedTop) list.scrollTop = savedTop;
    });
    annotateCampaignWhy(grid);
}

// Why a running campaign isn't sending right now, on its card (from the Tonight plan):
// "its mailbox reached today's limit", "no usable mailbox", "follow-ups on hold" ...
const campWhy = { at: 0, rows: {}, busy: false };
const CAMP_WHY = {
    mailboxes_full: r => `Waiting: ${r.mailboxes === 1 ? "its mailbox has" : "all its mailboxes have"} reached today's sending limit. It sends again after the 6:30 PM reset, or add a mailbox with room (Settings below).`,
    no_mailbox: r => "Not sending: none of its mailboxes can send (switched off, frozen, password refused or blocked today). Pick other mailboxes in Settings below.",
    followups_on_hold: r => "Follow-ups wait until other campaigns' first emails are out.",
    global_limit: r => "Not sending: the global daily limit (Settings) is reached.",
    not_a_sending_day: r => "Not a sending day for this campaign (Change hours).",
    waiting_for_window: r => "Waiting for its sending hours (⚡ Send now to send any time).",
    // Nothing is due tonight. Say when the next follow-up is, and mention leads held back
    // (replied elsewhere / blocked by their server) only as skipped -- they are not the reason.
    nothing_due: r => {
        if (r.sent_today) return "";
        const held = [r.held_replied ? `${r.held_replied} already replied in another campaign` : "",
                      r.held_blocked ? `${r.held_blocked} blocked by their server` : ""].filter(Boolean).join(", ");
        const skipped = held ? ` Skipped, not emailed again: ${held} (open the leads and press "Send anyway" for a test address).` : "";
        if (r.next_followup) return `Nothing due right now. Next follow-up ${tdTime(r.next_followup)}.${skipped}`;
        return held ? `Nothing left to send.${skipped}` : "";
    },
};
async function annotateCampaignWhy(grid) {
    if (Date.now() - campWhy.at > 30000 && !campWhy.busy) {
        campWhy.busy = true;
        try {
            const d = await mbxApi("/api/today-plan");
            campWhy.rows = {};
            (d.campaigns || []).forEach(r => { campWhy.rows[r.id] = r; });
            campWhy.at = Date.now();
        } catch (e) { /* the card just shows no reason */ }
        campWhy.busy = false;
    }
    grid.querySelectorAll(".session-card[data-id]").forEach(card => {
        const r = campWhy.rows[card.getAttribute("data-id")];
        const c = (state.campaigns || []).find(x => x.id === card.getAttribute("data-id")) || {};
        let el = card.querySelector(".cl-why");
        const why = r && c.is_running && (r.first_ready || r.followups_due_total || r.status === "nothing_due") && CAMP_WHY[r.status] ? CAMP_WHY[r.status](r) : "";
        if (!why) { if (el) el.remove(); return; }
        if (!el) { el = document.createElement("div"); el.className = "cl-why"; (card.querySelector(".cl-main") || card).appendChild(el); }
        el.textContent = why;
        el.classList.toggle("bad", ["mailboxes_full", "no_mailbox", "global_limit"].includes(r.status));
    });
}

function escapeHtml(text) {
    if (!text) return "";
    return text.toString()
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}

function populateAssigneeFilter() {
    const filterEl = document.getElementById("hot-leads-assignee-filter");
    if (!filterEl) return;
    
    const currentVal = filterEl.value;
    
    const userIds = state.users.map(u => u.id).join(",");
    if (filterEl.dataset.userIds === userIds) return;
    
    filterEl.innerHTML = `
        <option value="all">All Assignees</option>
        <option value="unassigned">Unassigned</option>
        ${state.users.map(u => `<option value="${u.id}">${escapeHtml(u.name)}</option>`).join("")}
    `;
    
    filterEl.dataset.userIds = userIds;
    filterEl.value = currentVal;
    if (!filterEl.value) filterEl.value = "all";
}

window.assignLead = async function(leadId, userId) {
    try {
        const res = await fetch(`/api/leads/assign/${leadId}`, {
            method: "POST",
            headers: { 
                "Content-Type": "application/json"
            },
            body: JSON.stringify({ assigned_to: userId || null })
        });
        if (res.ok) {
            const lead = state.leads.find(l => l.id === leadId);
            if (lead) lead.assigned_to = userId || null;
            renderHotLeadsTable();
        } else {
            alert("Failed to assign lead: " + (await res.text()));
        }
    } catch (e) {
        alert("Error assigning lead: " + e);
    }
};

// Hot leads = every positive lead (interested, sample request, MQL / SQL, with Sales) in
// EVERY campaign -- the same people the Overview counts as Opportunities. (It used to be
// "Interested" in the open campaign only.)
async function renderHotLeadsTable() {
    const tbody = document.getElementById("hot-leads-table-body");
    const countLabel = document.getElementById("lbl-hot-leads-count");
    if (!tbody) return;

    populateAssigneeFilter();

    const filterEl = document.getElementById("hot-leads-assignee-filter");
    const filterVal = filterEl ? filterEl.value : "all";

    let hotLeads;
    try { hotLeads = (await mbxApi("/api/hot-leads")).leads || []; }
    catch (e) { tbody.innerHTML = `<tr><td colspan="7" style="color:var(--color-danger)">Couldn't load hot leads: ${escapeHtml(e.message)}</td></tr>`; return; }
    
    let filteredHotLeads = hotLeads;
    if (filterVal === "unassigned") {
        filteredHotLeads = hotLeads.filter(l => !l.assigned_to);
    } else if (filterVal !== "all") {
        filteredHotLeads = hotLeads.filter(l => l.assigned_to === filterVal);
    }
    
    if (countLabel) {
        countLabel.textContent = `${filteredHotLeads.length.toLocaleString()} hot lead${filteredHotLeads.length === 1 ? "" : "s"} · all campaigns`;
    }
    
    if (filteredHotLeads.length === 0) {
        tbody.innerHTML = `
            <tr class="empty-state-row">
                <td colspan="7" class="text-center py-5">
                    <div class="empty-state">
                        <svg width="48" height="48" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24" style="margin: 0 auto 16px auto; display: block; color: var(--text-muted);">
                            <path d="M17.657 18.657A8 8 0 016.343 7.343S7 9 9 9q3 0 3-4c0 0 5 3 5 8a8 8 0 01-.343 3.657zM9.879 16.121A3 3 0 1012.015 11L11 11.5c-1 1-1.5 2-1.121 4.621z"/>
                        </svg>
                        <h4>No hot leads detected</h4>
                        <p class="text-muted">Prospects who reply with positive/interested sentiment will automatically appear here.</p>
                    </div>
                </td>
            </tr>`;
        return;
    }
    
    tbody.innerHTML = filteredHotLeads.map(lead => {
        // Find latest reply content
        let latestReply = "No reply text recorded.";
        let latestReplyObj = null;
        if (lead.replies && lead.replies.length > 0) {
            latestReplyObj = lead.replies[lead.replies.length - 1];
            latestReply = latestReplyObj.body;
        } else if (lead.history && lead.history.length > 0) {
            const replies = lead.history.filter(h => h.action && h.action.toLowerCase().includes("reply"));
            if (replies.length > 0) {
                latestReply = replies[replies.length - 1].details || latestReply;
            }
        }
        
        const displayReply = latestReplyObj ? replyBodyHtml(latestReply, latestReplyObj.body_en, latestReplyObj.lang_name, latestReplyObj.lang === "en")
                                            : escapeHtml(latestReply).replace(/\n/g, "<br>");
        
        let scoreClass = "";
        if (lead.score >= 80) scoreClass = "high";
        else if (lead.score >= 50) scoreClass = "medium";
        const scoreStr = lead.score > 0 ? lead.score : "-";
        
        const webLink = lead.company_website || (lead.matched_segment ? lead.matched_segment.website : "") || "";
        const formattedWebLink = webLink ? `<a href="${webLink.startsWith('http') ? webLink : 'https://' + webLink}" target="_blank" class="text-primary d-block">${escapeHtml(webLink)}</a>` : '<span class="text-muted">-</span>';
        
        const linkedin = lead.linkedin_url || (lead.matched_segment ? lead.matched_segment.linkedin : "") || "";
        const formattedLinkedin = linkedin ? `<a href="${linkedin.startsWith('http') ? linkedin : 'https://' + linkedin}" target="_blank" class="text-primary d-block">${escapeHtml(linkedin)}</a>` : '<span class="text-muted">-</span>';

        const assigneeOptions = state.users.map(u => 
            `<option value="${u.id}" ${lead.assigned_to === u.id ? 'selected' : ''}>${escapeHtml(u.name)} (${escapeHtml(u.role)})</option>`
        ).join("");
        
        const assigneeSelect = `
            <select class="form-control form-control-sm" onchange="assignLead('${lead.id}', this.value)" style="background: var(--bg-surface-hover); border-color: var(--border-color); color: var(--text-main); font-size: 12px; padding: 4px 8px; border-radius: 4px; width: 140px;">
                <option value="">Unassigned</option>
                ${assigneeOptions}
            </select>
        `;

        return `
            <tr>
                <td>
                    <div style="font-weight: 600; color: var(--text-main);">${escapeHtml(lead.name)}</div>
                    <div style="font-size: 11px; color: var(--text-muted);">${escapeHtml(lead.title)} at <strong>${escapeHtml(lead.company)}</strong></div>
                    <div class="hl-meta"><span class="status-pill ${leadStatusClass(lead.status)}">${escapeHtml(leadStatusLabel(lead.status))}</span>
                        <span class="hl-camp">${escapeHtml(lead.campaign_name || "")}</span></div>
                </td>
                <td>
                    <div style="display: flex; align-items: center; gap: 6px;">
                        <span>${escapeHtml(lead.email)}</span>
                        <button class="btn btn-secondary btn-sm p-1" onclick="navigator.clipboard.writeText('${lead.email}'); alert('Email copied: ${lead.email}')" title="Copy Email">
                            📋
                        </button>
                        <a href="mailto:${lead.email}" class="btn btn-secondary btn-sm p-1" title="Send Direct Email">
                            ✉
                        </a>
                    </div>
                </td>
                <td>
                    <div style="font-size: 12px;">
                        <div>Web: ${formattedWebLink}</div>
                        <div>IN: ${formattedLinkedin}</div>
                    </div>
                </td>
                <td style="max-width: 300px; font-size: 12px; line-height: 1.4; color: var(--text-main);">
                    <div style="max-height: 80px; overflow-y: auto; background: var(--bg-surface-hover); border: 1px solid var(--border-color); border-radius: 4px; padding: 6px 10px;">
                        ${displayReply}
                    </div>
                </td>
                <td>
                    <span class="score-badge ${scoreClass}">${scoreStr}</span>
                </td>
                <td>
                    ${assigneeSelect}
                </td>
                <td>
                    <div style="display: flex; align-items: center; gap: 4px; width: max-content;">
                        <button class="btn btn-primary btn-sm btn-open-editor" onclick="openLeadInEditor('${lead.id}', '${escapeHtml(lead.campaign_id || "")}')">
                            ✏ Reply
                        </button>
                        <button class="btn btn-secondary btn-sm" onclick="manuallyUpdateLeadStatus('${lead.id}', 'Not_Interested', 'Marked Uninterested', 'Marked manually as not interested.')" title="Mark Not Interested">
                            ⏸ Opt-out
                        </button>
                        <button class="btn btn-secondary btn-sm" onclick="manuallyUpdateLeadStatus('${lead.id}', 'Junk', 'Marked Junk', 'Marked manually as junk / bounce.')" title="Mark Junk">
                            🗑 Junk
                        </button>
                    </div>
                </td>
            </tr>
        `;
    }).join("");
}

window.sendLeadAnyway = async function(leadId, email, status) {
    const why = status === "Blocked" ? "its server refused our mailbox before" : "this person already replied (in this or another campaign)";
    if (!confirm(`Email ${email} anyway?\n\nIt was held back because ${why}. Use this for your own test addresses or when you know it's fine.\nIt goes back into the sequence and is emailed within a minute (inside the campaign's hours and its mailboxes' limits).`)) return;
    try {
        await mbxApi(`/api/leads/${encodeURIComponent(leadId)}/send-anyway`, { method: "POST" });
        await fetchState(true);
    } catch (e) { alert("Couldn't do it: " + e.message); }
};

window.manuallyUpdateLeadStatus = async function(leadId, status, action, details) {
    try {
        const res = await fetch(`/api/leads/set-status/${leadId}`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status, action, details })
        });
        if (res.ok) {
            await fetchState();
        } else {
            alert("Failed to update status: " + (await res.text()));
        }
    } catch (e) {
        alert("Error updating status: " + e);
    }
};

window.openLeadInEditor = async function(leadId, campaignId) {
    // a hot lead from another campaign: open that campaign first
    if (campaignId && !state.leads.some(l => l.id === leadId)) {
        try {
            const res = await fetch(`/api/campaigns/active/${encodeURIComponent(campaignId)}`, { method: "POST" });
            if (res.ok) { state.activeCampaignId = campaignId; await fetchState(true); }
        } catch (e) { /* stays on the open campaign */ }
    }
    state.selectedLeadId = leadId;
    
    const navBtn = document.getElementById("nav-email-preview");
    if (navBtn) {
        navBtn.click();
    }
};

window.renderRepliesTable = function() {
    const tbody = document.getElementById("replies-table-body");
    const countLabel = document.getElementById("lbl-replies-count");
    if (!tbody) return;
    
    // Filter leads that have replied (status in Replied, Interested, Not_Interested, OOO, Wrong_Contact, Sample_Approval)
    // Same rule as the campaign rows and the Overview: people who replied, plus out-of-office shown apart
    const HUMAN = ["Replied", "Nurture", "Interested", "Not_Interested", "Wrong_Contact", "Sample_Approval", "Sample Approval", "MQL", "SQL", "Handed_to_Sales"];
    const repliedLeads = state.leads.filter(l => HUMAN.includes(l.status) || l.status === "OOO");
    const people = repliedLeads.filter(l => l.status !== "OOO").length;
    const ooo = repliedLeads.length - people;
    const camp = (state.campaigns || []).find(c => c.id === state.activeCampaignId);

    if (countLabel) {
        countLabel.textContent = `${people.toLocaleString()} replied${ooo ? ` · ${ooo.toLocaleString()} out of office` : ""}${camp ? ` · ${camp.name}` : ""}`;
    }
    
    if (repliedLeads.length === 0) {
        tbody.innerHTML = `
            <tr class="empty-state-row">
                <td colspan="5" class="text-center py-5">
                    <div class="empty-state">
                        <svg width="48" height="48" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24" style="margin: 0 auto 16px auto; display: block; color: var(--text-muted);">
                            <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>
                        </svg>
                        <h4>No replies detected yet</h4>
                        <p class="text-muted">Replies from prospects will automatically appear here as they are received.</p>
                    </div>
                </td>
            </tr>`;
        return;
    }
    
    tbody.innerHTML = repliedLeads.map(lead => {
        // Find latest reply content
        let latestReply = "No reply text recorded.";
        let latestReplyTo = null;
        let latestReplyObj = null;
        if (lead.replies && lead.replies.length > 0) {
            const lastReply = lead.replies[lead.replies.length - 1];
            latestReply = lastReply.body;
            latestReplyTo = lastReply.to;
            latestReplyObj = lastReply;
        } else if (lead.history && lead.history.length > 0) {
            const replies = lead.history.filter(h => h.action && h.action.toLowerCase().includes("reply"));
            if (replies.length > 0) {
                latestReply = replies[replies.length - 1].details || latestReply;
            }
        }

        const displayReply = latestReplyObj ? replyBodyHtml(latestReply, latestReplyObj.body_en, latestReplyObj.lang_name, latestReplyObj.lang === "en")
                                            : escapeHtml(latestReply).replace(/\n/g, "<br>");
        const statusClass = lead.status.toLowerCase();
        
        let sentimentHtml = lead.status === "Blocked"
            ? `<span class="status-pill blocked" title="Not delivered: the receiving server refused our sending mailbox. The address isn't bad, so other campaigns can still email it.">Blocked (our mailbox)</span>`
            : `<span class="status-pill ${statusClass}">${lead.status.replace(/_/g, ' ')}</span>`;
        if (lead.lead_stage) {
            const stageClass = lead.lead_stage.toLowerCase();
            const intentClass = (lead.buying_intent || 'medium').toLowerCase();
            const score = lead.qualification_score || 0;
            let scoreClass = 'medium';
            if (score >= 85) scoreClass = 'high';
            else if (score < 40) scoreClass = 'low';
            
            sentimentHtml = `
                <div style="display: flex; flex-direction: column; gap: 6px;">
                    <div style="display: flex; align-items: center; gap: 4px; flex-wrap: wrap;">
                        <span class="status-pill ${stageClass}">${lead.lead_stage}</span>
                        <span class="score-badge ${scoreClass}" style="font-size: 10px; padding: 2px 4px; height: auto;">Score: ${score}</span>
                    </div>
                    <div style="font-size: 11px; display: flex; align-items: center; gap: 4px; margin-top: 2px;">
                        <span class="text-muted" style="font-size: 10px;">Intent:</span>
                        <span class="status-pill ${intentClass}" style="font-size: 9px; padding: 1px 4px; line-height: 1;">${lead.buying_intent}</span>
                    </div>
                    ${lead.pain_points && lead.pain_points.length > 0 ? `
                        <div style="font-size: 10.5px; color: var(--text-muted); max-width: 180px; line-height: 1.2; margin-top: 2px;">
                            <strong>Pains:</strong> ${escapeHtml(lead.pain_points.join(', '))}
                        </div>
                    ` : ''}
                    ${lead.next_action ? `
                        <div style="font-size: 10.5px; color: #b45309; max-width: 180px; line-height: 1.2; margin-top: 2px;">
                            <strong>Next:</strong> ${escapeHtml(lead.next_action)}
                        </div>
                    ` : ''}
                </div>
            `;
        }
        
        return `
            <tr>
                <td>
                    <div style="font-weight: 600; color: var(--text-main);">${escapeHtml(lead.name)}</div>
                    <div style="font-size: 11px; color: var(--text-muted);">${escapeHtml(lead.title)} at <strong>${escapeHtml(lead.company)}</strong></div>
                    <div class="hl-meta"><span class="status-pill ${leadStatusClass(lead.status)}">${escapeHtml(leadStatusLabel(lead.status))}</span>
                        <span class="hl-camp">${escapeHtml(lead.campaign_name || "")}</span></div>
                </td>
                <td>
                    <div style="display: flex; flex-direction: column; gap: 4px; font-size: 11.5px;">
                        <div><span class="text-muted">From:</span> ${escapeHtml(lead.email)}</div>
                        <div><span class="text-muted">To:</span> ${escapeHtml(latestReplyTo || "Unknown")}</div>
                        <button class="btn btn-secondary btn-mini" onclick="navigator.clipboard.writeText('${lead.email}'); alert('Email copied: ${lead.email}')" title="Copy Email">
                            📋 Copy Email
                        </button>
                    </div>
                </td>
                <td>
                    ${sentimentHtml}
                </td>
                <td style="max-width: 400px; font-size: 12px; line-height: 1.4; color: var(--text-main);">
                    <div style="max-height: 100px; overflow-y: auto; background: var(--bg-surface-hover); border: 1px solid var(--border-color); border-radius: 4px; padding: 8px 12px; font-family: monospace;">
                        ${displayReply}
                    </div>
                </td>
                <td>
                    <div style="display: flex; flex-direction: column; gap: 4px; width: max-content;">
                        <button class="btn btn-primary btn-sm btn-open-editor" onclick="openLeadInEditor('${lead.id}', '${escapeHtml(lead.campaign_id || "")}')">
                            ✏ Reply in Editor
                        </button>
                        <div style="display: flex; gap: 4px;">
                            <button class="btn btn-secondary btn-sm" onclick="manuallyUpdateLeadStatus('${lead.id}', 'Interested', 'Marked Interested', 'Marked manually as interested.')" title="Mark Hot (Interested)" style="border-color: var(--color-success); color: var(--color-success);">
                                🔥 Hot
                            </button>
                            <button class="btn btn-secondary btn-sm" onclick="manuallyUpdateLeadStatus('${lead.id}', 'Not_Interested', 'Marked Uninterested', 'Marked manually as not interested.')" title="Mark Not Interested" style="border-color: #64748b; color: #64748b;">
                                Opt-out
                            </button>
                        </div>
                    </div>
                </td>
            </tr>
        `;
    }).join("");
};

// Authentication and RBAC Logic

function initAuth() {
    // Intercept fetch
    const originalFetch = window.fetch;
    window.fetch = function(url, options = {}) {
        const token = localStorage.getItem(SESSION_KEY);
        if (token) {
            if (!options.headers) {
                options.headers = {};
            }
            if (options.headers instanceof Headers) {
                options.headers.set("X-Session-Token", token);
            } else if (Array.isArray(options.headers)) {
                const hasToken = options.headers.some(h => h[0].toLowerCase() === 'x-session-token');
                if (!hasToken) {
                    options.headers.push(["X-Session-Token", token]);
                }
            } else {
                options.headers["X-Session-Token"] = token;
            }
        }
        return originalFetch(url, options).then(response => {
            if (response.status === 401 && !url.includes("/api/auth/login") && !url.includes("/api/auth/me")) {
                localStorage.removeItem(SESSION_KEY);
                state.currentUser = null;
                showLogin();
                throw new Error("Unauthorized");
            }
            return response;
        });
    };

    checkAuth();
}

async function checkAuth() {
    // General Solution: the control panel's "Open" button arrives with #sso=<token>.
    const sso = (window.location.hash.match(/[#&]sso=([^&]+)/) || [])[1];
    if (sso) {
        history.replaceState(null, "", window.location.pathname + window.location.search);
        try {
            const res = await fetch("/api/auth/sso", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ token: decodeURIComponent(sso) })
            });
            if (res.ok) {
                localStorage.setItem(SESSION_KEY, (await res.json()).token);
            }
        } catch (e) { /* fall through to the normal login */ }
    }
    const token = localStorage.getItem(SESSION_KEY);
    if (!token) {
        showLogin();
    } else {
        fetchCurrentUser(token);
    }
}

async function fetchCurrentUser(token) {
    try {
        const res = await fetch("/api/auth/me");
        if (res.ok) {
            state.currentUser = await res.json();
            showApp();
            applyRoleRestrictions();
            
            // Trigger initial fetch since now we are authorized
            fetchSettings().then(() => {
                fetchCampaigns().then(() => {
                    fetchState();
                    if (!pollingIntervalId) {
                        pollingIntervalId = setInterval(fetchState, 5000);
                    }
                });
            });
            // These also fire once at DOMContentLoaded, before any session
            // token exists on a fresh login -- that first attempt always
            // 401s and silently leaves them empty. Re-run now that a token
            // is actually confirmed valid.
            loadTimezones();
            loadTemplates();
        } else {
            localStorage.removeItem(SESSION_KEY);
            showLogin();
        }
    } catch (e) {
        console.error("Error fetching current user:", e);
        localStorage.removeItem(SESSION_KEY);
        showLogin();
    }
}

function showLogin() {
    if (window.PLATFORM_URL) {   // a platform workspace: its login page is the platform's
        window.location.href = window.PLATFORM_URL;
        return;
    }
    document.getElementById("login-overlay").style.display = "flex";
    document.getElementById("app-container").style.display = "none";
    if (pollingIntervalId) {
        clearInterval(pollingIntervalId);
        pollingIntervalId = null;
    }
}

function showApp() {
    document.getElementById("login-overlay").style.display = "none";
    document.getElementById("app-container").style.display = "flex";
    setTimeout(handleOAuthReturn, 300);
    setTimeout(initCustomersNav, 500);
    if (typeof rcStartPoller === "function") rcStartPoller();
    if (window.SOLUTION_NAME) loadSolutionProfile();
}

// --- General Solution: "Agent & intents" (settings.solution_profile) ---------
const SP_STAGES = [["MQL", "mql"], ["SQL", "sql"], ["Sample Approval", "sample"]];
const SP_DEFAULT_LABELS = { "MQL": "Interested", "SQL": "Qualified", "Sample Approval": "Ready" };

function applyStageLabels(profile) {
    const stages = (profile && profile.stages) || {};
    const label = k => ((stages[k] || {}).label) || SP_DEFAULT_LABELS[k];
    const set = (countId, text) => {
        const el = document.getElementById(countId);
        if (el && el.previousElementSibling) el.previousElementSibling.textContent = text;
    };
    set("pipe-count-mql", label("MQL"));
    set("pipe-count-sql", label("SQL"));
    set("pipe-count-sample-approval", label("Sample Approval"));
}

async function loadSolutionProfile() {
    const card = document.getElementById("solution-profile-card");
    const oldCard = document.getElementById("sdr-training-card");
    if (!card) return;
    card.style.display = "";
    if (oldCard) oldCard.style.display = "none";
    try {
        const res = await fetch("/api/settings", { headers: { "X-Session-Token": localStorage.getItem(SESSION_KEY) || "" } });
        if (!res.ok) return;
        const settings = await res.json();
        const p = settings.solution_profile || {};
        const stages = p.stages || {};
        document.getElementById("sp-agent-name").value = p.agent_name || "";
        document.getElementById("sp-goal").value = p.goal || "";
        document.getElementById("sp-offer").value = p.offer || "";
        document.getElementById("sp-persona").value = p.persona || "Write like a friendly, professional person replying to an email: short, clear, natural.";
        SP_STAGES.forEach(([key, id]) => {
            document.getElementById("sp-label-" + id).value = (stages[key] || {}).label || SP_DEFAULT_LABELS[key];
            document.getElementById("sp-rule-" + id).value = (stages[key] || {}).rule || "";
        });
        document.getElementById("sp-not-interested").value = p.not_interested_rules || "";
        document.getElementById("sp-escalation").value = p.escalation_rules || "";
        applyStageLabels(p);
    } catch (e) { /* the form stays editable */ }
}

document.addEventListener("click", async (ev) => {
    if (!ev.target || ev.target.id !== "sp-save-btn") return;
    const status = document.getElementById("sp-save-status");
    const stages = {};
    SP_STAGES.forEach(([key, id]) => {
        stages[key] = {
            label: document.getElementById("sp-label-" + id).value.trim() || SP_DEFAULT_LABELS[key],
            rule: document.getElementById("sp-rule-" + id).value.trim()
        };
    });
    const profile = {
        agent_name: document.getElementById("sp-agent-name").value.trim(),
        goal: document.getElementById("sp-goal").value.trim(),
        offer: document.getElementById("sp-offer").value.trim(),
        persona: document.getElementById("sp-persona").value.trim(),
        stages,
        not_interested_rules: document.getElementById("sp-not-interested").value.trim(),
        escalation_rules: document.getElementById("sp-escalation").value.trim()
    };
    status.textContent = "Saving...";
    try {
        const res = await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Session-Token": localStorage.getItem(SESSION_KEY) || "" },
            body: JSON.stringify({ solution_profile: profile })
        });
        status.textContent = res.ok ? "Saved. New replies use this right away." : "Could not save (" + res.status + ").";
        if (res.ok) applyStageLabels(profile);
    } catch (e) {
        status.textContent = "Could not save.";
    }
});

function applyRoleRestrictions() {
    if (!state.currentUser) return;
    const role = state.currentUser.role;
    let permissions = state.currentUser.permissions || [];
    
    if (role === "Admin" && permissions.length === 0) {
        permissions = ["sessions", "overview", "import", "inbox", "leads", "hot-leads", "replies", "agent-training", "hyper-agent", "email-preview", "warmup", "settings"];
    }
    
    const allTabsMap = {
        "sessions": "nav-sessions",
        "overview": "nav-overview",
        "import": "nav-import",
        "inbox": "nav-inbox",
        "leads": "nav-leads",
        "hot-leads": "nav-hot-leads",
        "replies": "nav-replies",
        "agent-training": "nav-agent-training",
        "hyper-agent": "nav-hyper-agent",
        "email-preview": "nav-email-preview",
        "warmup": "nav-warmup",
        "settings": "nav-settings"
    };
    
    // Show or hide based on permissions
    let firstVisibleTabEl = null;
    let activeTabVisible = false;
    
    Object.keys(allTabsMap).forEach(key => {
        const id = allTabsMap[key];
        const el = document.getElementById(id);
        if (el) {
            if (permissions.includes(key)) {
                el.style.display = "flex";
                if (!firstVisibleTabEl) firstVisibleTabEl = el;
                if (el.classList.contains("active")) {
                    activeTabVisible = true;
                }
            } else {
                el.style.display = "none";
            }
        }
    });
    
    // Mailboxes & Tracking holds credentials: only for people who can open Settings
    const navMbx = document.getElementById("nav-mailboxes");
    if (navMbx) navMbx.style.display = permissions.includes("settings") ? "flex" : "none";

    // If the active tab was hidden, navigate to the first visible one
    if (!activeTabVisible && firstVisibleTabEl) {
        firstVisibleTabEl.click();
    }
    const activeNow = document.querySelector(".section-tabs .nav-item.active");
    showSection(activeNow ? activeNow.getAttribute("data-section") : "campaigns");
    
    // Hide controls if not admin
    const btnReset = document.getElementById("btn-reset-campaign");
    const btnPause = document.getElementById("btn-pause-campaign");
    const btnStart = document.getElementById("btn-start-campaign");
    const roleCard = document.getElementById("settings-role-management");
    
    if (role !== "Admin") {
        if (btnReset) btnReset.style.display = "none";
        if (btnPause) btnPause.style.display = "none";
        if (btnStart) btnStart.style.display = "none";
        if (roleCard) roleCard.style.display = "none";
    } else {
        if (btnReset) btnReset.style.display = "block";
        if (btnPause) btnPause.style.display = "block";
        if (btnStart) btnStart.style.display = "block";
        if (roleCard) {
            roleCard.style.display = "block";
            renderTeamMembersTable();
        }
    }
}

function renderTeamMembersTable() {
    const tbody = document.getElementById("team-members-tbody");
    if (!tbody) return;
    
    tbody.innerHTML = "";
    
    if (state.users.length === 0) {
        tbody.innerHTML = `
            <tr>
                <td colspan="4" class="text-center text-muted" style="padding: 20px;">
                    No team members found.
                </td>
            </tr>
        `;
        return;
    }
    
    state.users.forEach(u => {
        const tr = document.createElement("tr");
        
        const nameCell = document.createElement("td");
        nameCell.textContent = u.name;
        tr.appendChild(nameCell);
        
        const usernameCell = document.createElement("td");
        usernameCell.textContent = u.email || u.username;
        tr.appendChild(usernameCell);
        
        const roleCell = document.createElement("td");
        roleCell.textContent = u.role;
        tr.appendChild(roleCell);
        
        const actionsCell = document.createElement("td");
        if (u.id === "admin_user" || u.username === "admin" || u.email === "admin@admin.com") {
            actionsCell.innerHTML = `<span class="text-muted" style="font-size: 11px;">System Admin (Protected)</span>`;
        } else {
            const btnPw = document.createElement("button");
            btnPw.className = "btn btn-secondary";
            btnPw.style.cssText = "padding:4px 8px;font-size:11px;margin-right:6px;";
            btnPw.textContent = "Set password";
            btnPw.addEventListener("click", () => passwordModal({
                title: "New password for " + u.name, submitLabel: "Set password",
                intro: "For a team member who forgot theirs. Tell them the new password; they're logged out everywhere and can change it after logging in.",
                onSubmit: async ({ password }) => {
                    await passwordRequest(`/api/users/${encodeURIComponent(u.id)}/password`, { new_password: password });
                    alert("Password set for " + u.name + ".");
                }
            }));
            actionsCell.appendChild(btnPw);
            const btnDelete = document.createElement("button");
            btnDelete.className = "btn btn-secondary";
            btnDelete.style.padding = "4px 8px";
            btnDelete.style.fontSize = "11px";
            btnDelete.style.backgroundColor = "#ef4444";
            btnDelete.style.color = "#ffffff";
            btnDelete.style.border = "none";
            btnDelete.style.borderRadius = "4px";
            btnDelete.style.cursor = "pointer";
            btnDelete.textContent = "Delete";
            btnDelete.addEventListener("click", () => deleteTeamMember(u.id, u.name));
            actionsCell.appendChild(btnDelete);
        }
        tr.appendChild(actionsCell);
        
        tbody.appendChild(tr);
    });
}

async function deleteTeamMember(userId, name) {
    if (confirm(`Are you sure you want to delete team member "${name}"?`)) {
        try {
            const res = await fetch(`/api/users/delete/${userId}`, {
                method: "POST"
            });
            if (res.ok) {
                alert("Team member deleted successfully.");
                state.users = state.users.filter(u => u.id !== userId);
                renderTeamMembersTable();
            } else {
                alert("Failed to delete team member: " + (await res.text()));
            }
        } catch (e) {
            alert("Error deleting team member: " + e);
        }
    }
}

function initTeamManagementUI() {
    const btnAdd = document.getElementById("btn-add-team-member");
    if (!btnAdd) return;
    
    btnAdd.addEventListener("click", async () => {
        const nameVal = document.getElementById("team-name").value.trim();
        const userVal = document.getElementById("team-email").value.trim();
        const passVal = document.getElementById("team-password").value;
        const roleVal = document.getElementById("team-role").value;
        const checkedPerms = Array.from(document.querySelectorAll('input[name="team-permissions"]:checked')).map(el => el.value);
        
        if (!nameVal || !userVal || !passVal) {
            alert("All fields are required to add a team member.");
            return;
        }
        
        try {
            const res = await fetch("/api/users/add", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    name: nameVal,
                    email: userVal,
                    password: passVal,
                    role: roleVal,
                    permissions: checkedPerms
                })
            });
            const data = await res.json();
            if (res.ok) {
                alert("Team member added successfully!");
                document.getElementById("team-name").value = "";
                document.getElementById("team-email").value = "";
                document.getElementById("team-password").value = "";
                
                await fetchState();
                renderTeamMembersTable();
            } else {
                alert("Failed to add team member: " + data.detail);
            }
        } catch (e) {
            alert("Error adding team member: " + e);
        }
    });
}

function initLoginForm() {
    const form = document.getElementById("login-form");
    if (!form) return;
    
    form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const usernameVal = document.getElementById("login-email").value.trim();
        const passwordVal = document.getElementById("login-password").value;
        const errorMsg = document.getElementById("login-error-msg");
        
        if (errorMsg) errorMsg.style.display = "none";
        
        try {
            const res = await fetch("/api/auth/login", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ email: usernameVal, password: passwordVal })
            });
            const data = await res.json();
            if (res.ok && data.status === "success") {
                localStorage.setItem(SESSION_KEY, data.token);
                state.currentUser = data.user;
                showApp();
                applyRoleRestrictions();
                
                fetchSettings().then(() => {
                    fetchCampaigns().then(() => {
                        fetchState();
                        if (!pollingIntervalId) {
                            pollingIntervalId = setInterval(fetchState, 5000);
                        }
                    });
                });
                loadTimezones();
                loadTemplates();
            } else {
                if (errorMsg) {
                    errorMsg.textContent = data.detail || "Invalid credentials.";
                    errorMsg.style.display = "block";
                }
            }
        } catch (err) {
            if (errorMsg) {
                errorMsg.textContent = "Server communication failure.";
                errorMsg.style.display = "block";
            }
            console.error("Login request error:", err);
        }
    });
}

// A small password form in a pop-up (Change password / Set a team member's password).
function passwordModal({ title, intro, askCurrent, submitLabel, onSubmit }) {
    const old = document.getElementById("pw-modal");
    if (old) old.remove();
    const ov = document.createElement("div");
    ov.id = "pw-modal";
    ov.className = "sched-overlay";
    ov.innerHTML = `<form class="glass-card" role="dialog" aria-modal="true" aria-labelledby="pw-title" style="max-width:420px;width:calc(100% - 32px);padding:22px;">
        <h3 id="pw-title" style="margin:0 0 6px">${escapeHtml(title)}</h3>
        ${intro ? `<p class="text-muted" style="font-size:13px;margin:0 0 10px">${escapeHtml(intro)}</p>` : ""}
        ${askCurrent ? `<label for="pw-current" style="font-size:12px;font-weight:600">Current password</label>
        <input type="password" id="pw-current" class="form-control" autocomplete="current-password" required style="margin-bottom:10px">` : ""}
        <label for="pw-new" style="font-size:12px;font-weight:600">New password (at least 10 characters)</label>
        <input type="password" id="pw-new" class="form-control" autocomplete="new-password" required minlength="10" style="margin-bottom:10px">
        <label for="pw-again" style="font-size:12px;font-weight:600">New password again</label>
        <input type="password" id="pw-again" class="form-control" autocomplete="new-password" required minlength="10">
        <div id="pw-err" role="alert" style="color:var(--color-danger,#b91c1c);font-size:13px;min-height:18px;margin-top:8px"></div>
        <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:6px">
            <button type="button" class="btn btn-secondary btn-sm" id="pw-cancel">Cancel</button>
            <button type="submit" class="btn btn-primary btn-sm" id="pw-ok">${escapeHtml(submitLabel)}</button>
        </div></form>`;
    document.body.appendChild(ov);
    const close = () => { ov.remove(); document.removeEventListener("keydown", onKey); };
    const onKey = e => { if (e.key === "Escape") close(); };
    document.addEventListener("keydown", onKey);
    document.getElementById("pw-cancel").addEventListener("click", close);
    (document.getElementById("pw-current") || document.getElementById("pw-new")).focus();
    ov.querySelector("form").addEventListener("submit", async e => {
        e.preventDefault();
        const err = document.getElementById("pw-err"), nw = document.getElementById("pw-new").value;
        err.textContent = "";
        if (nw !== document.getElementById("pw-again").value) { err.textContent = "The two new passwords don't match."; return; }
        const btn = document.getElementById("pw-ok");
        btn.disabled = true;
        try {
            await onSubmit({ current: (document.getElementById("pw-current") || {}).value, password: nw });
            close();
        } catch (ex) { err.textContent = ex.message; btn.disabled = false; }
    });
}

async function passwordRequest(url, body) {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Something went wrong (" + res.status + ")");
    return data;
}

function initChangePasswordButton() {
    const btn = document.getElementById("btn-change-password");
    if (!btn) return;
    btn.addEventListener("click", () => passwordModal({
        title: "Change password", askCurrent: true, submitLabel: "Save new password",
        intro: "You stay logged in here; any other place you're logged in is logged out.",
        onSubmit: async ({ current, password }) => {
            await passwordRequest("/api/auth/change-password", { current_password: current, new_password: password });
            alert("Your password has been changed.");
        }
    }));
}

function initLogoutButton() {
    initChangePasswordButton();
    const btnLogout = document.getElementById("btn-logout-sidebar");
    if (!btnLogout) return;
    
    btnLogout.addEventListener("click", async () => {
        if (confirm("Are you sure you want to log out?")) {
            try {
                await fetch("/api/auth/logout", { method: "POST" });
            } catch (e) {
                console.error("Logout request failed:", e);
            }
            localStorage.removeItem(SESSION_KEY);
            state.currentUser = null;
            showLogin();
        }
    });
}

async function renderCampaignTracker() {
    const tbody = document.getElementById("campaign-tracker-tbody");
    if (!tbody) return;

    tbody.innerHTML = `<tr><td colspan="15" class="text-muted">Loading...</td></tr>`;

    try {
        const res = await fetch("/api/campaigns/overview");
        if (!res.ok) {
            throw new Error(`HTTP error! status: ${res.status}`);
        }
        const rows = await res.json();

        if (!rows.length) {
            tbody.innerHTML = `<tr><td colspan="15" class="text-muted">No campaigns yet.</td></tr>`;
            return;
        }

        tbody.innerHTML = "";
        rows.forEach(row => {
            const tr = document.createElement("tr");

            const statusBadge = row.is_running
                ? `<span style="color: var(--color-success-text, #16a34a);">Running</span>`
                : row.stopped ? `<span style="color: var(--color-danger); font-weight: 600;">Stopped</span>`
                : `<span class="text-muted">Paused</span>`;

            const finishedBadge = row.finished
                ? `<span style="color: var(--color-success-text, #16a34a); font-weight: 600;">Finished</span>`
                : `<span class="text-muted">In progress</span>`;

            const reportBtnId = `btn-campaign-report-${row.id}`;
            tr.innerHTML = `
                <td>${escapeHtml(row.name)}</td>
                <td>${escapeHtml(row.campaign_type)}</td>
                <td>${statusBadge}</td>
                <td>${row.total_leads}</td>
                <td>${row.initial_sent}</td>
                <td>${row.followup1_sent}</td>
                <td>${row.followup2_sent}</td>
                <td>${row.followup3_sent}</td>
                <td>${row.junk_count}</td>
                <td>${row.reply_count}</td>
                <td>${row.interested_count}</td>
                <td>${row.not_interested_count}</td>
                <td>${row.in_progress_count}</td>
                <td>${finishedBadge}</td>
                <td><button class="btn btn-secondary" id="${reportBtnId}" style="padding: 4px 10px; font-size: 11px;">⬇ Report</button></td>
            `;
            tbody.appendChild(tr);

            const reportBtn = document.getElementById(reportBtnId);
            reportBtn.addEventListener("click", () => downloadLeadsExport(
                `/api/campaigns/${row.id}/report`, reportBtn, "⬇ Report", `campaign_report_${row.name}.csv`
            ));
        });
    } catch (e) {
        tbody.innerHTML = `<tr><td colspan="15" class="text-center" style="color: var(--color-danger);">Failed to load campaign overview: ${escapeHtml(e.message)}</td></tr>`;
    }
}

const btnRefreshCampaignTracker = document.getElementById("btn-refresh-campaign-tracker");
if (btnRefreshCampaignTracker) {
    btnRefreshCampaignTracker.addEventListener("click", renderCampaignTracker);
}

// Estimate only -- based on today's remaining follow-up delay chain and the
// pool's daily send capacity, not a guarantee (replies/bounces will reduce
// the real send count as they come in, which this can't see in advance).
function formatPoolEta(hours, freeAtIso) {
    if (hours === null || hours === undefined) {
        return "Estimated time to free: unknown (no active mailbox capacity in this pool to estimate against).";
    }
    if (hours <= 0) {
        return "Estimated to free up any time now.";
    }

    const days = hours / 24;
    const roundedDays = Math.round(days * 10) / 10;
    const durationText = days < 1
        ? `~${Math.round(hours)} hour(s)`
        : `~${roundedDays} day(s)`;

    let dateText = "";
    if (freeAtIso) {
        const d = new Date(freeAtIso);
        if (!isNaN(d.getTime())) {
            dateText = ` (around ${d.toLocaleDateString(undefined, { month: "short", day: "numeric" })})`;
        }
    }

    return `Estimated free in ${durationText}${dateText} -- estimate only, based on today's follow-up timing and send capacity, not a guarantee.`;
}

// Inbox health from the Spam Monitor: is mail from this mailbox landing in the inbox or in spam?
const AVAIL_HEALTH_LABELS = { healthy: "Healthy (inboxing)", spammed: "Going to spam", warning: "Warning", not_working: "Not working", not_checked: "Not checked" };

function availabilityHealthCell(h) {
    const status = h.status || "not_checked";
    const bits = [];
    if (h.inbox || h.spam) bits.push(`Test: ${h.inbox || 0} inbox · ${h.spam || 0} spam`);
    if (h.warmup_health != null) bits.push(`Warmup ${h.warmup_health}% inbox`);
    const title = (h.reasons || []).join("\n");
    return `<span class="sm-badge ${escapeHtml(status)}" title="${escapeHtml(title)}">${AVAIL_HEALTH_LABELS[status] || escapeHtml(status)}</span>`
        + (bits.length ? `<div class="text-muted" style="font-size: 11px; margin-top: 3px;">${escapeHtml(bits.join(" · "))}</div>` : "");
}

// Groups every mailbox by "can I send from it right now?": health first, then
// today's quota, then whether a running campaign has already claimed it.
const CAPACITY_GROUPS = [
    { key: "ready", title: "Ready to send now", tone: "good", note: "Healthy (inboxing), quota left today, not reserved by any running campaign. Safe for a new campaign." },
    { key: "busy", title: "Healthy, but sending in another campaign today", tone: "busy", note: "Inboxing fine, but a running campaign has emails due from these today. Adding them to a new campaign takes quota away from it. (Mailboxes whose campaigns have nothing due until tomorrow count as Ready.)" },
    { key: "capped", title: "Healthy, but no quota left today", tone: "muted", note: "Inboxing fine; today's daily cap is used up (or the provider blocked more sends today). Free again tomorrow." },
    { key: "unverified", title: "Health not confirmed", tone: "warn", note: "No inbox-placement test yet, or a domain setup warning (SPF / DKIM / DMARC). Run 'Check mailboxes' in Spam Monitor before relying on these." },
    { key: "bad", title: "Going to spam / not working: don't use", tone: "bad", note: "Test emails landed in spam, the domain is on a blocklist, or the mailbox can't send. Sending from these hurts deliverability." },
    { key: "inactive", title: "Switched off", tone: "muted", note: "Inactive in Mailboxes & Tracking, so campaigns never use them." },
];

function capacityGroupOf(acc) {
    const h = (acc.health || {}).status || "not_checked";
    if (!acc.is_active) return "inactive";
    if (h === "spammed" || h === "not_working") return "bad";
    if (h !== "healthy") return "unverified";
    if (acc.exhausted || acc.remaining_today <= 0) return "capped";
    // busy only if a campaign using it actually sends something today (follow-ups due tomorrow don't count)
    if (acc.free_today === false || (acc.free_today === undefined && !acc.pool_free_to_reuse)) return "busy";
    return "ready";
}

function renderCapacitySummary(accounts) {
    const box = document.getElementById("mailbox-health-summary");
    if (!box) return;
    const groups = {};
    CAPACITY_GROUPS.forEach(g => groups[g.key] = []);
    accounts.forEach(a => groups[capacityGroupOf(a)].push(a));
    const left = (list) => list.reduce((n, a) => n + (a.is_active && !a.exhausted ? Math.max(0, a.remaining_today || 0) : 0), 0);
    const cap = (list) => list.reduce((n, a) => n + (a.daily_cap || 0), 0);
    const sent = (list) => list.reduce((n, a) => n + (a.sent_today || 0), 0);
    const fmt = (n) => Number(n).toLocaleString();

    const ready = groups.ready, busy = groups.busy, healthyAll = [...ready, ...busy, ...groups.capped];
    const notUsable = [...groups.bad, ...groups.inactive];
    const tiles = [
        { tone: "good", label: "Can send today (ready mailboxes)", value: fmt(left(ready)), sub: `${ready.length} healthy, free mailbox${ready.length === 1 ? "" : "es"}` },
        { tone: "busy", label: "Healthy but in another campaign", value: fmt(left(busy)), sub: `${busy.length} mailbox${busy.length === 1 ? "" : "es"} · quota left, already claimed` },
        { tone: "warn", label: "Health not confirmed", value: fmt(left(groups.unverified)), sub: `${groups.unverified.length} mailbox${groups.unverified.length === 1 ? "" : "es"} · quota left, unverified` },
        { tone: "bad", label: "Spam / not working / off", value: String(notUsable.length), sub: `mailboxes · ${fmt(left(groups.bad))} quota you shouldn't use` },
    ];

    const rowsFor = (key, list) => {
        if (!list.length) return `<p class="text-muted" style="margin: 8px 0;">None.</p>`;
        const extraHead = key === "busy" ? "<th>Running campaign(s)</th>" : "<th>Health detail</th>";
        return `<div style="overflow-x: auto;"><table class="leads-table cap-table"><thead><tr>
            <th>#</th><th>Name</th><th>Email</th><th>Health</th><th>Sent today</th><th>Daily cap</th><th>Quota left</th>${extraHead}</tr></thead><tbody>
            ${list.map((a, i) => {
                const h = a.health || {};
                const detail = key === "busy" ? escapeHtml((a.active_claimant_names || []).join(", "))
                    : escapeHtml((h.reasons || [])[0] || (h.status === "healthy" ? "Inboxing in the last test" : ""));
                const q = !a.is_active ? "-" : a.exhausted ? "Blocked today" : fmt(Math.max(0, a.remaining_today || 0));
                return `<tr><td>${i + 1}</td><td>${escapeHtml(a.name || "")}</td><td>${escapeHtml(a.email || "")}</td>
                    <td>${availabilityHealthCell(h)}</td><td>${a.sent_today || 0}</td><td>${a.daily_cap || 0}</td><td><b>${q}</b></td>
                    <td style="font-size: 12px;">${detail}</td></tr>`;
            }).join("")}
            <tr class="cap-total"><td></td><td colspan="3"><b>Total: ${list.length} mailbox${list.length === 1 ? "" : "es"}</b></td>
                <td><b>${fmt(sent(list))}</b></td><td><b>${fmt(cap(list))}</b></td><td><b>${key === "inactive" ? "-" : fmt(left(list))}</b></td><td></td></tr>
            </tbody></table></div>`;
    };

    box.innerHTML = `
        <div class="cap-tiles">${tiles.map(t => `<div class="cap-tile ${t.tone}"><div class="cap-tile-label">${t.label}</div>
            <div class="cap-tile-value">${t.value}</div><div class="cap-tile-sub">${t.sub}</div></div>`).join("")}</div>
        <p class="text-muted" style="margin: 10px 0 14px; font-size: 12px;">
            ${accounts.length} mailboxes in total · ${healthyAll.length} healthy · ${fmt(left(accounts))} quota left today across all active mailboxes (including ones you shouldn't use).
        </p>
        ${CAPACITY_GROUPS.map(g => {
            const list = groups[g.key];
            return `<details class="cap-group ${g.tone}" ${g.key === "ready" ? "open" : ""}>
                <summary><span class="cap-group-title">${g.title}</span>
                    <span class="cap-group-stats">${list.length} mailbox${list.length === 1 ? "" : "es"}${g.key === "inactive" ? "" : ` · ${fmt(left(list))} emails left today`}</span></summary>
                <p class="text-muted" style="margin: 6px 0 4px; font-size: 12px;">${g.note}</p>
                ${rowsFor(g.key, list)}
            </details>`;
        }).join("")}`;
}

// "Which mailboxes are free?" -- one plain answer at the top of Availability.
// Free = no running campaign still needs it (paused / stopped / finished ones don't count).
// Busy = a running campaign still has emails to send from it. Off = switched off or warming up.
let mbfView = "free";
function renderFreePanel(accounts, pools) {
    const box = document.getElementById("mb-free-panel");
    if (!box) return;
    const groupOf = a => (!a.is_active || a.frozen_until) ? "off" : a.pool_free_to_reuse ? "free" : "busy";
    const lists = { free: [], busy: [], off: [] };
    accounts.forEach(a => lists[groupOf(a)].push(a));
    const etaFor = a => {
        const key = [...(a.active_claimant_names || [])].sort().join("|");
        const p = (pools || []).find(p => [...(p.active_claimant_names || [])].sort().join("|") === key);
        return p && p.estimated_free_at ? new Date(p.estimated_free_at).toLocaleDateString("en-GB", { day: "numeric", month: "short" }) : "";
    };
    const room = a => a.exhausted ? `<span class="mbf-bad">blocked today</span>`
        : a.remaining_today <= 0 ? `<span class="mbf-bad">daily limit used</span>`
        : `<b>${a.remaining_today}</b> of ${a.daily_cap} left today`;
    const why = (a, g) => {
        if (g === "off") return a.frozen_until ? `warming up until ${escapeHtml(a.frozen_until)}` : "switched off";
        if (g === "busy") {
            const eta = etaFor(a);
            return `in <b>${escapeHtml((a.active_claimant_names || []).join(", "))}</b>` +
                (a.free_today ? ` · nothing due today` : "") + (eta ? ` · free around ${escapeHtml(eta)}` : "");
        }
        const was = [...(a.paused_claimant_names || []), ...(a.stopped_claimant_names || [])];
        return was.length ? `last used in ${escapeHtml(was.slice(0, 3).join(", "))}${was.length > 3 ? ` +${was.length - 3}` : ""} (not running)` : "not in any campaign";
    };
    const tabs = [["free", "✓ Free", "Free: no running campaign needs them. Safe for a new campaign."],
                  ["busy", "● Busy", "Busy: a running campaign is still sending from them."],
                  ["off", "Off", "Switched off or still warming up."]];
    const list = lists[mbfView];
    const sum = l => l.reduce((n, a) => n + (a.exhausted ? 0 : Math.max(0, a.remaining_today || 0)), 0);
    box.innerHTML = `
        <div class="mbf-head">
            <div><h3>Which mailboxes are free?</h3>
                <div class="text-muted mbf-sub">${tabs.find(t => t[0] === mbfView)[2]}</div></div>
            ${mbfView === "free" && list.length ? `<button type="button" class="btn btn-secondary mbf-copy" title="Copy these addresses, one per line">Copy ${list.length} addresses</button>` : ""}
        </div>
        <div class="mbf-tabs">${tabs.map(([k, label]) => `<button type="button" class="mbf-tab ${k} ${k === mbfView ? "on" : ""}" data-v="${k}">
            ${label} <b>${lists[k].length}</b>${k !== "off" ? `<span>${sum(lists[k]).toLocaleString()} emails left today</span>` : ""}</button>`).join("")}</div>
        ${list.length ? `<table class="mbf-table"><tbody>${list
            .slice().sort((x, y) => (y.remaining_today || 0) - (x.remaining_today || 0))
            .map(a => `<tr><td><div class="mbf-name">${escapeHtml(a.email)}</div><div class="text-muted mbf-small">${escapeHtml(a.name || "")}</div></td>
                <td class="mbf-why">${why(a, mbfView)}</td>
                <td class="mbf-room">${mbfView === "off" ? "" : room(a)}</td>
                <td class="mbf-health">${availabilityHealthCell(a.health || {})}</td></tr>`).join("")}</tbody></table>`
          : `<p class="text-muted" style="margin:10px 2px 2px">${mbfView === "free" ? "No mailbox is free right now: every active one is in a running campaign." : "None."}</p>`}`;
    box.querySelectorAll(".mbf-tab").forEach(b => b.addEventListener("click", () => { mbfView = b.dataset.v; renderFreePanel(accounts, pools); }));
    const copy = box.querySelector(".mbf-copy");
    if (copy) copy.addEventListener("click", async () => {
        try { await navigator.clipboard.writeText(list.map(a => a.email).join("\n")); copy.textContent = "Copied ✓"; }
        catch (e) { prompt("Copy these addresses:", list.map(a => a.email).join(", ")); }
    });
}

async function renderMailboxAvailability() {
    const tbody = document.getElementById("mailbox-availability-tbody");
    const poolsList = document.getElementById("mailbox-pools-list");
    if (!tbody) return;

    tbody.innerHTML = `<tr><td colspan="8" class="text-muted">Loading...</td></tr>`;
    if (poolsList) poolsList.innerHTML = `<p class="text-muted">Loading...</p>`;

    try {
        const res = await fetch("/api/senders/availability");
        if (!res.ok) {
            throw new Error(`HTTP error! status: ${res.status}`);
        }
        const data = await res.json();
        const accounts = data.accounts || [];
        const pools = data.pools || [];

        const noteEl = document.getElementById("mailbox-unrestricted-note");
        if (noteEl) {
            const count = data.unrestricted_active_campaigns || 0;
            noteEl.textContent = count > 0
                ? `${count} campaign(s) with no mailbox restriction are still in progress, so they can draw from any mailbox below regardless of what's shown as "free."`
                : "No unrestricted campaigns currently in progress.";
        }

        // Pools summary: one card per distinct set of claiming campaigns.
        if (poolsList) {
            if (!pools.length) {
                poolsList.innerHTML = `<p class="text-muted">No pools to show yet.</p>`;
            } else {
                poolsList.innerHTML = "";
                pools.forEach(pool => {
                    const card = document.createElement("div");
                    card.className = "glass-card mb-2";
                    card.style.cssText = "padding: 12px 16px; border-left: 3px solid " + (pool.pool_free_to_reuse ? "var(--color-success-text, #16a34a)" : "var(--color-danger)") + ";";

                    const label = pool.claimant_names.length
                        ? escapeHtml(pool.claimant_names.join(", "))
                        : "Unclaimed mailboxes (no campaign reserves these)";

                    const statusLine = pool.pool_free_to_reuse
                        ? `<span style="color: var(--color-success-text, #16a34a); font-weight: 600;">Free -- every campaign using this pool has finished. Safe to start a new campaign here.</span>`
                        : `<span style="color: var(--color-danger); font-weight: 600;">Still busy -- in progress: ${escapeHtml(pool.active_claimant_names.join(", "))}</span>`;

                    const etaLine = pool.pool_free_to_reuse ? "" : `<div style="font-size: 12px; margin-top: 4px;" class="text-muted">${formatPoolEta(pool.estimated_hours_remaining, pool.estimated_free_at)}</div>`;

                    card.innerHTML = `
                        <div style="font-weight: 600; margin-bottom: 4px;">${pool.mailbox_count} mailbox(es) -- ${label}</div>
                        <div style="font-size: 12px;">${statusLine}</div>
                        ${etaLine}
                    `;
                    poolsList.appendChild(card);
                });
            }
        }

        window._availAccounts = accounts;
        renderCapacitySummary(accounts);
        renderFreePanel(accounts, pools);

        if (!accounts.length) {
            tbody.innerHTML = `<tr><td colspan="8" class="text-muted">No sender accounts configured yet.</td></tr>`;
            return;
        }

        tbody.innerHTML = "";
        accounts.forEach(acc => {
            const tr = document.createElement("tr");

            const activeBadge = acc.is_active
                ? `<span class="text-muted">Yes</span>`
                : `<span style="color: var(--color-danger);">No</span>`;

            let quotaBadge;
            if (acc.frozen_until) {
                quotaBadge = `<span style="color: var(--color-warning-text, #b45309); font-weight: 600;" title="New mailbox warming up: no campaign can use it until then">Frozen until ${escapeHtml(acc.frozen_until)} (warming up)</span>`;
            } else if (!acc.is_active) {
                quotaBadge = `<span class="text-muted">Inactive</span>`;
            } else if (acc.exhausted) {
                quotaBadge = `<span style="color: var(--color-danger); font-weight: 600;">Blocked (limit error today)</span>`;
            } else if (acc.remaining_today <= 0) {
                quotaBadge = `<span style="color: var(--color-danger); font-weight: 600;">Cap reached</span>`;
            } else {
                quotaBadge = `<span style="color: var(--color-success-text, #16a34a);">${acc.remaining_today} left</span>`;
            }

            // every campaign this mailbox is in, with its state: only RUNNING ones keep it busy
            const chip = (names, cls, label) => names.map(n => `<span class="mb-claim ${cls}" title="${label}">${escapeHtml(n)} · ${label}</span>`).join("");
            const fmtNext = iso => { if (!iso) return ""; const d = new Date(iso); return d.toLocaleString([], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }); };
            const sendingChips = (acc.sending_today || []).map(x => `<span class="mb-claim run" title="sends today">${escapeHtml(x.name)} · ${x.due} due today</span>`).join("");
            const idleChips = (acc.idle_today || []).map(x => `<span class="mb-claim idle" title="running, but nothing due in today's window: free for today">${escapeHtml(x.name)} · nothing due today${x.next_due ? " · next " + escapeHtml(fmtNext(x.next_due)) : ""}</span>`).join("");
            const hasAny = (acc.sending_today || []).length || (acc.idle_today || []).length || (acc.paused_claimant_names || []).length || (acc.stopped_claimant_names || []).length
                || (acc.active_claimant_names || []).length;
            const stillUsedBy = hasAny
                ? `<div class="mb-claims">${acc.sending_today ? sendingChips + idleChips : chip(acc.active_claimant_names, "run", "running")}${chip(acc.paused_claimant_names || [], "pause", "paused")}${chip(acc.stopped_claimant_names || [], "stop", "stopped / finished")}</div>`
                : `<span class="text-muted">Not in any campaign</span>`;

            const freeForNewBadge = acc.pool_free_to_reuse
                ? `<span style="color: var(--color-success-text, #16a34a); font-weight: 600;">Yes</span>`
                : acc.free_today
                    ? `<span style="color: #1d4ed8; font-weight: 600;" title="Its campaigns have nothing due today; they'll use it again when their follow-ups come due">Today: yes</span><div class="text-muted" style="font-size:11px">shared from next follow-up</div>`
                    : `<span style="color: var(--color-danger); font-weight: 600;">No</span>`;

            tr.innerHTML = `
                <td>${escapeHtml(acc.name)} <span class="text-muted">(${escapeHtml(acc.email)})</span></td>
                <td>${activeBadge}</td>
                <td>${acc.sent_today}</td>
                <td>${acc.daily_cap}</td>
                <td>${quotaBadge}</td>
                <td>${stillUsedBy}</td>
                <td>${freeForNewBadge}</td>
                <td>${availabilityHealthCell(acc.health || {})}</td>
            `;
            tbody.appendChild(tr);
        });
    } catch (e) {
        tbody.innerHTML = `<tr><td colspan="8" class="text-center" style="color: var(--color-danger);">Failed to load mailbox availability: ${escapeHtml(e.message)}</td></tr>`;
        const capBox = document.getElementById("mailbox-health-summary");
        if (capBox) capBox.innerHTML = "";
        if (poolsList) poolsList.innerHTML = "";
    }
}

const btnRefreshMailboxAvailability = document.getElementById("btn-refresh-mailbox-availability");
if (btnRefreshMailboxAvailability) {
    btnRefreshMailboxAvailability.addEventListener("click", renderMailboxAvailability);
}

// Deliverability: seed inboxes + inbox/spam placement test history
function initDeliverability() {
    const btnAdd = document.getElementById("btn-add-seed-account");
    const btnSave = document.getElementById("btn-save-seed-accounts");
    const btnRunTest = document.getElementById("btn-run-deliverability-test");

    if (btnAdd) {
        btnAdd.addEventListener("click", () => {
            if (!state.settings.seed_accounts) state.settings.seed_accounts = [];
            state.settings.seed_accounts.push({ email: "", label: "", imap_server: "", imap_port: 993, imap_password: "" });
            renderSeedAccountsForm();
        });
    }

    if (btnSave) {
        btnSave.addEventListener("click", async () => {
            const rows = document.querySelectorAll("#seed-accounts-list .seed-account-row");
            const seedAccounts = Array.from(rows).map(row => ({
                email: row.querySelector(".seed-email").value.trim(),
                label: row.querySelector(".seed-label").value.trim(),
                imap_server: row.querySelector(".seed-imap-server").value.trim(),
                imap_port: parseInt(row.querySelector(".seed-imap-port").value) || 993,
                imap_password: row.querySelector(".seed-imap-password").value
            })).filter(s => s.email);

            try {
                const res = await fetch("/api/deliverability/seed-accounts", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ seed_accounts: seedAccounts })
                });
                const data = await res.json();
                if (res.ok) {
                    state.settings.seed_accounts = seedAccounts;
                    alert("Seed inboxes saved.");
                } else {
                    alert("Failed to save seed inboxes: " + data.detail);
                }
            } catch (e) {
                alert("Error saving seed inboxes: " + e);
            }
        });
    }

    if (btnRunTest) {
        btnRunTest.addEventListener("click", async () => {
            const subject = document.getElementById("deliverability-test-subject").value.trim();
            const body = document.getElementById("deliverability-test-body").value.trim();
            btnRunTest.disabled = true;
            btnRunTest.textContent = "Sending...";
            try {
                const res = await fetch("/api/deliverability/test", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ subject, body })
                });
                const data = await res.json();
                if (res.ok) {
                    if (!state.settings.deliverability_tests) state.settings.deliverability_tests = [];
                    state.settings.deliverability_tests.push(data);
                    renderDeliverabilityTests();
                    alert("Test sent to all seed inboxes. Give it a few minutes, then click Refresh on the test below to check placement.");
                } else {
                    alert("Failed to send test: " + data.detail);
                }
            } catch (e) {
                alert("Error sending test: " + e);
            } finally {
                btnRunTest.disabled = false;
                btnRunTest.textContent = "Send Test to All Seed Inboxes";
            }
        });
    }
}

function renderSeedAccountsForm() {
    const container = document.getElementById("seed-accounts-list");
    if (!container) return;

    const seedAccounts = state.settings.seed_accounts || [];
    if (seedAccounts.length === 0) {
        container.innerHTML = `<div class="text-muted" style="font-size: 12px; font-style: italic;">No seed inboxes added yet.</div>`;
        return;
    }

    container.innerHTML = seedAccounts.map((seed, idx) => `
        <div class="seed-account-row" data-idx="${idx}" style="display: grid; grid-template-columns: 1.5fr 1fr 1.2fr 0.7fr 1.2fr auto; gap: 8px; align-items: center;">
            <input type="email" class="form-control seed-email" placeholder="seed@gmail.com" value="${escapeHtml(seed.email || "")}">
            <input type="text" class="form-control seed-label" placeholder="Label (e.g. Gmail)" value="${escapeHtml(seed.label || "")}">
            <input type="text" class="form-control seed-imap-server" placeholder="imap.gmail.com" value="${escapeHtml(seed.imap_server || "")}">
            <input type="number" class="form-control seed-imap-port" placeholder="993" value="${seed.imap_port || 993}">
            <input type="password" class="form-control seed-imap-password" placeholder="App password" value="${escapeHtml(seed.imap_password || "")}">
            <button class="btn btn-secondary btn-mini" type="button" onclick="removeSeedAccountRow(${idx})">Remove</button>
        </div>
    `).join("");
}

function removeSeedAccountRow(idx) {
    state.settings.seed_accounts.splice(idx, 1);
    renderSeedAccountsForm();
}

async function refreshDeliverabilityTest(testId) {
    try {
        const res = await fetch(`/api/deliverability/tests/${testId}/refresh`, { method: "POST" });
        const data = await res.json();
        if (res.ok) {
            const idx = state.settings.deliverability_tests.findIndex(t => t.id === testId);
            if (idx !== -1) state.settings.deliverability_tests[idx] = data;
            renderDeliverabilityTests();
        } else {
            alert("Failed to refresh: " + data.detail);
        }
    } catch (e) {
        alert("Error refreshing test: " + e);
    }
}

function renderDeliverabilityTests() {
    const container = document.getElementById("deliverability-tests-list");
    if (!container) return;

    const tests = state.settings.deliverability_tests || [];
    if (tests.length === 0) {
        container.innerHTML = `<div class="text-muted" style="font-size: 12px; font-style: italic;">No deliverability tests sent yet.</div>`;
        return;
    }

    container.innerHTML = tests.slice().reverse().map(test => {
        const sentDate = new Date(test.sent_at).toLocaleString();
        const rows = test.results.map(r => {
            let statusColor = "var(--text-muted)";
            if (r.folder_status === "Inbox") statusColor = "var(--color-success)";
            else if (r.folder_status === "Spam") statusColor = "var(--color-danger)";
            return `
                <div style="display: flex; justify-content: space-between; align-items: center; padding: 6px 0; border-bottom: 1px solid var(--border-color);">
                    <span>${escapeHtml(r.label)} <span class="text-muted">(${escapeHtml(r.seed_email)})</span></span>
                    <span style="font-weight: 600; color: ${statusColor};">${escapeHtml(r.folder_status)}</span>
                </div>
            `;
        }).join("");

        return `
            <div class="glass-card" style="padding: 12px; margin-bottom: 10px;">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                    <div>
                        <strong>${escapeHtml(test.subject)}</strong>
                        <div class="text-muted" style="font-size: 11px;">Sent ${sentDate} from ${escapeHtml(test.sender_email || "")}</div>
                    </div>
                    <button class="btn btn-secondary btn-sm" onclick="refreshDeliverabilityTest('${test.id}')">Refresh</button>
                </div>
                ${rows}
            </div>
        `;
    }).join("");
}

// SDR Training & Pipeline Board functions
function loadSdrTrainingSettings() {
    if (!state.settings) {
        return;
    }
    const sdr = state.settings.sdr_training || {};
    const trainCustToMql = document.getElementById("train-customer-to-mql");
    const trainMqlToSql = document.getElementById("train-mql-to-sql");
    const trainSqlToSample = document.getElementById("train-sql-to-sample-approval");
    const trainSdrPersona = document.getElementById("train-sdr-persona");
    
    if (trainCustToMql) trainCustToMql.value = sdr.customer_to_mql || "";
    if (trainMqlToSql) trainMqlToSql.value = sdr.mql_to_sql || "";
    if (trainSqlToSample) trainSqlToSample.value = sdr.sql_to_sample_approval || "";
    if (trainSdrPersona) trainSdrPersona.value = state.settings.sdr_persona || "";
}

async function saveSdrTrainingSettings() {
    const btnSaveTraining = document.getElementById("btn-save-training");
    if (btnSaveTraining) {
        btnSaveTraining.disabled = true;
        btnSaveTraining.textContent = "Saving...";
    }
    
    const sdr_training = {
        customer_to_mql: document.getElementById("train-customer-to-mql").value,
        mql_to_sql: document.getElementById("train-mql-to-sql").value,
        sql_to_sample_approval: document.getElementById("train-sql-to-sample-approval").value
    };
    
    const sdr_persona = document.getElementById("train-sdr-persona").value;
    
    const settings = {
        ...state.settings,
        sdr_training,
        sdr_persona
    };
    
    try {
        const res = await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(settings)
        });
        const data = await res.json();
        if (data.status === "success") {
            state.settings = data.settings;
            alert("Agent Training guidelines saved successfully!");
            fetchSettings();
        }
    } catch (e) {
        alert("Failed to save Agent Training guidelines: " + e);
    } finally {
        if (btnSaveTraining) {
            btnSaveTraining.disabled = false;
            btnSaveTraining.textContent = "Save Training Guidelines";
        }
    }
}

function renderPipelineBoard() {
    const colCustomerList = document.getElementById("pipe-list-customer");
    const colMqlList = document.getElementById("pipe-list-mql");
    const colSqlList = document.getElementById("pipe-list-sql");
    const colSampleList = document.getElementById("pipe-list-sample-approval");
    
    if (!colCustomerList || !colMqlList || !colSqlList || !colSampleList) return;
    
    colCustomerList.innerHTML = "";
    colMqlList.innerHTML = "";
    colSqlList.innerHTML = "";
    colSampleList.innerHTML = "";
    
    const customerLeads = [];
    const mqlLeads = [];
    const sqlLeads = [];
    const sampleApprovalLeads = [];
    
    state.leads.forEach(lead => {
        const status = lead.status;
        if (status === "Interested") {
            sqlLeads.push(lead);
        } else if (status === "Sample_Approval") {
            sampleApprovalLeads.push(lead);
        } else if (status === "Replied") {
            mqlLeads.push(lead);
        } else if (["Pending", "Analyzing", "Ready", "Sending", "Sent", "Follow_Up_1_Sent", "Follow_Up_2_Sent"].includes(status)) {
            customerLeads.push(lead);
        }
    });
    
    document.getElementById("pipe-count-customer").textContent = customerLeads.length;
    document.getElementById("pipe-count-mql").textContent = mqlLeads.length;
    document.getElementById("pipe-count-sql").textContent = sqlLeads.length;
    document.getElementById("pipe-count-sample-approval").textContent = sampleApprovalLeads.length;
    
    const getLeadCardHtml = (lead) => {
        const score = lead.score || 0;
        let scoreClass = 'medium';
        if (score >= 85) scoreClass = 'high';
        else if (score < 40) scoreClass = 'low';
        
        return `
            <div class="pipeline-lead-card" id="pipe-card-${lead.id}">
                <div class="pipeline-card-name">${escapeHtml(lead.name)}</div>
                <div class="pipeline-card-meta">${escapeHtml(lead.title)} at <strong>${escapeHtml(lead.company)}</strong></div>
                <div style="display: flex; gap: 4px; align-items: center; margin-top: 2px;">
                    <span class="status-pill ${lead.status.toLowerCase()}">${lead.status.replace(/_/g, ' ')}</span>
                    ${score > 0 ? `<span class="score-badge ${scoreClass}" style="font-size: 9px; padding: 2px 4px; height: auto;">Fit: ${score}</span>` : ''}
                </div>
                <div class="pipeline-card-footer">
                    <button class="btn btn-secondary btn-mini" onclick="navigateToEmailEditor('${lead.id}')">✏ Reply</button>
                    ${lead.status === 'Sample_Approval' ? `<span class="badge" style="font-size: 9px; padding: 2px 4px; background: #fae8ff; color: #86198f; font-weight: 700; border-radius: 4px;">Wants Sample</span>` : ''}
                </div>
            </div>
        `;
    };
    
    if (customerLeads.length === 0) colCustomerList.innerHTML = `<div class="text-muted text-center" style="font-size: 11px; padding: 10px;">No leads</div>`;
    else colCustomerList.innerHTML = customerLeads.map(getLeadCardHtml).join("");
    
    if (mqlLeads.length === 0) colMqlList.innerHTML = `<div class="text-muted text-center" style="font-size: 11px; padding: 10px;">No leads</div>`;
    else colMqlList.innerHTML = mqlLeads.map(getLeadCardHtml).join("");
    
    if (sqlLeads.length === 0) colSqlList.innerHTML = `<div class="text-muted text-center" style="font-size: 11px; padding: 10px;">No leads</div>`;
    else colSqlList.innerHTML = sqlLeads.map(getLeadCardHtml).join("");
    
    if (sampleApprovalLeads.length === 0) colSampleList.innerHTML = `<div class="text-muted text-center" style="font-size: 11px; padding: 10px;">No leads</div>`;
    else colSampleList.innerHTML = sampleApprovalLeads.map(getLeadCardHtml).join("");
}

window.navigateToEmailEditor = function(leadId) {
    const lead = state.leads.find(l => l.id === leadId);
    if (lead && (lead.status === "Interested" || lead.status === "Sample_Approval")) {
        window.openLeadInHyperAgent(leadId);
    } else {
        const navBtn = document.getElementById("nav-email-preview");
        if (navBtn) {
            navBtn.click();
            selectLeadFromQueue(leadId);
        }
    }
};

window.openLeadInHyperAgent = function(leadId) {
    state.selectedHyperLeadId = leadId;
    const navBtn = document.getElementById("nav-hyper-agent");
    if (navBtn) {
        navBtn.click();
        renderHyperAgentTab(true);
    }
};

function initHyperAgent() {
    // Search input handler
    const searchInput = document.getElementById("hyper-queue-search-input");
    if (searchInput) {
        searchInput.addEventListener("input", () => {
            renderHyperAgentTab(false);
        });
    }

    // Save personalized instructions handler
    const btnSaveInstructions = document.getElementById("btn-save-hyper-instructions");
    if (btnSaveInstructions) {
        btnSaveInstructions.addEventListener("click", async () => {
            if (!state.selectedHyperLeadId) return;
            
            btnSaveInstructions.disabled = true;
            btnSaveInstructions.textContent = "Saving...";
            
            const custom_agent_instructions = document.getElementById("hyper-custom-instructions-text").value.trim();
            
            try {
                const res = await fetch(`/api/leads/custom-instructions/${state.selectedHyperLeadId}`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ custom_agent_instructions })
                });
                const data = await res.json();
                if (data.status === "success") {
                    const lead = state.leads.find(l => l.id === state.selectedHyperLeadId);
                    if (lead) {
                        lead.custom_agent_instructions = custom_agent_instructions;
                    }
                    alert("Hyper-personalized instructions saved for this prospect!");
                }
            } catch (e) {
                alert("Failed to save personalized instructions: " + e);
            } finally {
                btnSaveInstructions.disabled = false;
                btnSaveInstructions.textContent = "Save Personalized Instructions";
            }
        });
    }

    // Save nurture draft handler
    const btnSaveNurture = document.getElementById("btn-save-hyper-draft");
    if (btnSaveNurture) {
        btnSaveNurture.addEventListener("click", async () => {
            if (!state.selectedHyperLeadId) return;
            
            btnSaveNurture.disabled = true;
            btnSaveNurture.textContent = "Saving...";
            
            const payload = {
                lead_id: state.selectedHyperLeadId,
                email_type: "reply_nurture",
                subject: document.getElementById("hyper-draft-subject").value,
                body: document.getElementById("hyper-draft-body").value
            };
            
            try {
                const res = await fetch("/api/leads/update-email", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload)
                });
                const data = await res.json();
                if (data.status === "success") {
                    const lead = state.leads.find(l => l.id === state.selectedHyperLeadId);
                    if (lead) {
                        if (!lead.email_drafts) lead.email_drafts = {};
                        if (!lead.email_drafts.reply_nurture) lead.email_drafts.reply_nurture = {};
                        lead.email_drafts.reply_nurture.subject = payload.subject;
                        lead.email_drafts.reply_nurture.body = payload.body;
                    }
                    alert("Nurture response draft saved!");
                }
            } catch (e) {
                alert("Failed to save draft changes: " + e);
            } finally {
                btnSaveNurture.disabled = false;
                btnSaveNurture.textContent = "Save Nurture Draft";
            }
        });
    }

    // Simulator triggers
    const btnSimInt = document.getElementById("hyper-btn-sim-interested");
    const btnSimUnint = document.getElementById("hyper-btn-sim-uninterested");
    const btnSimOoo = document.getElementById("hyper-btn-sim-ooo");
    const btnSimWrong = document.getElementById("hyper-btn-sim-wrong");
    const btnSimCustom = document.getElementById("hyper-btn-sim-custom-reply");
    const customReplyInput = document.getElementById("hyper-sim-custom-reply-text");
    
    const injectHyperReply = async (text) => {
        if (!state.selectedHyperLeadId) {
            alert("Select a lead first.");
            return;
        }
        
        try {
            const res = await fetch("/api/campaign/simulate-reply", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    lead_id: state.selectedHyperLeadId,
                    reply_body: text
                })
            });
            const data = await res.json();
            if (data.status === "success") {
                alert(`Injected simulated reply. The agent is analyzing it in the background...`);
                // Poll quickly
                setTimeout(async () => {
                    await fetchState();
                    renderHyperAgentTab(false);
                }, 1500);
            }
        } catch (e) {
            alert("Simulation failed: " + e);
        }
    };
    
    if (btnSimInt) {
        btnSimInt.addEventListener("click", () => {
            injectHyperReply("Hi! This sounds like a great list. What is the pricing for the US Tech Buyers Database? Also, can you send over a sample of 20 contacts to inspect? Thanks!");
        });
    }
    if (btnSimUnint) {
        btnSimUnint.addEventListener("click", () => {
            injectHyperReply("No, we already have our own contact acquisition provider. Please unsubscribe me and stop emailing.");
        });
    }
    if (btnSimOoo) {
        btnSimOoo.addEventListener("click", () => {
            injectHyperReply("Thank you for your message. I am out of the office on vacation with limited access to email until June 18th. For urgent growth issues, contact my colleague Dave at dave@acme.com.");
        });
    }
    if (btnSimWrong) {
        btnSimWrong.addEventListener("click", () => {
            injectHyperReply("I am no longer handling lead acquisitions or marketing lists. Please reach out to our Head of Sales, Clara Brown, at clara.brown@acme.com instead.");
        });
    }
    if (btnSimCustom) {
        btnSimCustom.addEventListener("click", () => {
            const val = customReplyInput.value.trim();
            if (!val) {
                alert("Type a custom response message first.");
                return;
            }
            injectHyperReply(val);
            customReplyInput.value = "";
        });
    }
}

function renderHyperAgentTab(forceSelectFirst = true) {
    const queueList = document.getElementById("hyper-queue-lead-list");
    if (!queueList) return;
    
    const hotLeads = state.leads.filter(lead => lead.status === "Interested" || lead.status === "Sample_Approval");
    
    const searchInput = document.getElementById("hyper-queue-search-input");
    const searchQuery = searchInput ? searchInput.value.toLowerCase().trim() : "";
    
    const filteredLeads = hotLeads.filter(lead => {
        if (!searchQuery) return true;
        const offer = lead.matched_segment ? lead.matched_segment.go4db_offer : "";
        return lead.name.toLowerCase().includes(searchQuery) ||
               lead.company.toLowerCase().includes(searchQuery) ||
               offer.toLowerCase().includes(searchQuery);
    });
    
    if (filteredLeads.length === 0) {
        queueList.innerHTML = `<li class="empty-state text-muted text-center py-4">No hot leads available</li>`;
        state.selectedHyperLeadId = null;
        document.getElementById("hyper-workspace").style.display = "none";
        document.getElementById("hyper-workspace-empty-state").style.display = "block";
        return;
    }
    
    let html = "";
    filteredLeads.forEach(lead => {
        const activeClass = lead.id === state.selectedHyperLeadId ? "active" : "";
        const offer = lead.matched_segment ? lead.matched_segment.go4db_offer : "Not Matched";
        
        let statusText = lead.status.replace(/_/g, ' ');
        
        html += `
            <li class="queue-item ${activeClass}" onclick="selectLeadFromHyperQueue('${lead.id}')">
                <h4>${lead.name}</h4>
                <p>${lead.company} • ${offer}</p>
                <div class="queue-item-meta">
                    <span class="status-pill ${lead.status.toLowerCase()}" style="font-size: 9px; padding: 2px 4px;">${statusText}</span>
                    <span class="score text-muted">Score: ${lead.score || '-'}</span>
                </div>
            </li>`;
    });
    
    queueList.innerHTML = html;
    
    // Auto-select first lead if nothing selected yet or if current selection is no longer in the list
    const selectedStillExists = filteredLeads.some(l => l.id === state.selectedHyperLeadId);
    if ((forceSelectFirst && !state.selectedHyperLeadId && filteredLeads.length > 0) || (state.selectedHyperLeadId && !selectedStillExists)) {
        selectLeadFromHyperQueue(filteredLeads[0].id);
    } else if (state.selectedHyperLeadId) {
        populateHyperAgentWorkspace(state.selectedHyperLeadId);
    }
}

window.selectLeadFromHyperQueue = function(leadId) {
    state.selectedHyperLeadId = leadId;
    
    // Highlight active class on DOM items
    const items = document.getElementById("hyper-queue-lead-list").querySelectorAll(".queue-item");
    const hotLeads = state.leads.filter(lead => lead.status === "Interested" || lead.status === "Sample_Approval");
    const searchInput = document.getElementById("hyper-queue-search-input");
    const searchQuery = searchInput ? searchInput.value.toLowerCase().trim() : "";
    const filteredLeads = hotLeads.filter(lead => {
        if (!searchQuery) return true;
        const offer = lead.matched_segment ? lead.matched_segment.go4db_offer : "";
        return lead.name.toLowerCase().includes(searchQuery) ||
               lead.company.toLowerCase().includes(searchQuery) ||
               offer.toLowerCase().includes(searchQuery);
    });
    
    const leadIndex = filteredLeads.findIndex(l => l.id === leadId);
    items.forEach(el => el.classList.remove("active"));
    if (leadIndex !== -1 && items[leadIndex]) {
        items[leadIndex].classList.add("active");
    }
    
    populateHyperAgentWorkspace(leadId);
};

function populateHyperAgentWorkspace(leadId) {
    const lead = state.leads.find(l => l.id === leadId);
    if (!lead) return;
    
    const workspace = document.getElementById("hyper-workspace");
    const emptyState = document.getElementById("hyper-workspace-empty-state");
    
    workspace.style.display = "flex";
    emptyState.style.display = "none";
    
    // Header details
    document.getElementById("hyper-prospect-name").textContent = lead.name;
    document.getElementById("hyper-prospect-meta").textContent = leadMetaText(leadRoleText(lead), lead.industry, lead.company_size ? "Size " + lead.company_size : "");
    
    const statusBadge = document.getElementById("hyper-prospect-status-badge");
    statusBadge.textContent = lead.status.replace(/_/g, ' ');
    statusBadge.className = `matched-pill-indicator status-pill ${lead.status.toLowerCase()}`;
    
    // Live stage status cards
    document.getElementById("hyper-stage-value").textContent = lead.lead_stage || lead.status.replace(/_/g, ' ');
    document.getElementById("hyper-score-value").textContent = lead.qualification_score || lead.score || '-';
    document.getElementById("hyper-intent-value").textContent = lead.buying_intent || 'Medium';
    
    const painPoints = lead.pain_points || [];
    document.getElementById("hyper-pain-points-value").textContent = painPoints.length > 0 ? painPoints.join(", ") : "None detected";
    document.getElementById("hyper-next-action-value").textContent = lead.next_action || "Continue nurturing";
    
    // Custom instructions text
    document.getElementById("hyper-custom-instructions-text").value = lead.custom_agent_instructions || "";
    
    // Latest incoming reply
    const incomingReplyDiv = document.getElementById("hyper-latest-incoming-reply");
    if (lead.replies && lead.replies.length > 0) {
        const lastReply = lead.replies[lead.replies.length - 1];
        incomingReplyDiv.innerHTML = `${escapeHtml(`[${new Date(lastReply.timestamp).toLocaleString()}] ${lead.name}:`)}<br><br>` +
            replyBodyHtml(lastReply.body, lastReply.body_en, lastReply.lang_name, lastReply.lang === "en");
    } else {
        incomingReplyDiv.textContent = "No reply received yet.";
    }
    
    // Nurture draft responses
    const draftSubject = document.getElementById("hyper-draft-subject");
    const draftBody = document.getElementById("hyper-draft-body");
    
    if (lead.email_drafts && lead.email_drafts.reply_nurture) {
        draftSubject.value = lead.email_drafts.reply_nurture.subject || "";
        draftBody.value = lead.email_drafts.reply_nurture.body || "";
    } else {
        draftSubject.value = "";
        draftBody.value = "";
    }
}

// ===== Email Verification (standalone feature, isolated from leads/campaigns) =====

let verificationAccountsCache = null;
// Tracks which batch's detail table is currently open (and which filter), so the
// periodic auto-refresh below can restore it instead of silently collapsing it
// out from under whoever is looking at it.
let verificationOpenDetail = null;

async function fetchVerificationAccounts() {
    if (verificationAccountsCache) return verificationAccountsCache;
    const res = await fetch("/api/verification/accounts");
    verificationAccountsCache = await res.json();
    return verificationAccountsCache;
}

async function renderVerificationBatches() {
    const container = document.getElementById("verify-batches-list");
    if (!container) return;
    try {
        const res = await fetch("/api/verification/batches");
        const batches = await res.json();
        if (!batches.length) {
            container.innerHTML = `<p class="text-muted">No verification lists yet. Upload one above to get started.</p>`;
            return;
        }
        const accounts = await fetchVerificationAccounts();

        // Preserve any in-progress, not-yet-saved form state (ticked checkboxes,
        // typed limit/delay values) across the periodic auto-refresh below --
        // otherwise a poll landing mid-click wipes out what the user was doing.
        const pendingState = {};
        batches.forEach(b => {
            const card = document.getElementById(`verify-batch-${b.id}`);
            if (!card) return;
            const checked = Array.from(card.querySelectorAll(".verify-sender-cb:checked")).map(cb => cb.getAttribute("data-id"));
            const dailyLimitEl = card.querySelector(".verify-daily-limit");
            const sendDelayEl = card.querySelector(".verify-send-delay");
            pendingState[b.id] = {
                selected: checked.length ? checked : null,
                dailyLimit: dailyLimitEl ? dailyLimitEl.value : null,
                sendDelay: sendDelayEl ? sendDelayEl.value : null,
            };
        });

        container.innerHTML = batches.map(b => renderVerificationBatchCard(b, accounts, pendingState[b.id])).join("");
        wireVerificationBatchCards();

        if (verificationOpenDetail && batches.some(b => b.id === verificationOpenDetail.batchId)) {
            openVerificationEmailTable(verificationOpenDetail.batchId, verificationOpenDetail.filterStatus);
        }
    } catch (err) {
        container.innerHTML = `<p class="text-muted">Failed to load verification lists: ${err}</p>`;
    }
}

function renderVerificationBatchCard(batch, accounts, pendingState) {
    const c = batch.counts;
    const selected = new Set((pendingState && pendingState.selected) || batch.sender_account_ids || []);
    const accountRows = accounts.length
        ? accounts.map(a => `
            <label style="display:flex;align-items:center;gap:6px;margin:4px 0;font-size:12px;cursor:pointer;">
                <input type="checkbox" class="verify-sender-cb" data-id="${a.id}" ${selected.has(a.id) ? "checked" : ""} style="margin:0;width:13px;height:13px;">
                <span>${a.email}</span>
            </label>
        `).join("")
        : `<div class="text-muted" style="font-size:11px;font-style:italic;">No sender accounts configured in Settings.</div>`;

    return `
        <div class="glass-card mt-3" style="padding:16px;" id="verify-batch-${batch.id}">
            <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
                <div>
                    <strong>${batch.name}</strong>
                    <span class="session-status-badge ${batch.is_running ? 'running' : 'paused'}" style="margin-left:8px;">${batch.is_running ? 'Running' : 'Stopped'}</span>
                </div>
                <div style="display:flex;gap:8px;">
                    <button class="btn btn-sm verify-view-btn" data-batch="${batch.id}">View List</button>
                    <button class="btn btn-sm verify-export-btn" data-batch="${batch.id}">Download Cleaned List</button>
                    <button class="btn btn-sm verify-export-junk-btn" data-batch="${batch.id}">Download Junk List</button>
                    <button class="btn btn-sm verify-delete-btn" data-batch="${batch.id}" style="color:#b91c1c;">Delete</button>
                </div>
            </div>

            <div style="display:flex;gap:20px;margin-top:12px;flex-wrap:wrap;">
                <div><span class="text-muted" style="font-size:11px;">TOTAL</span><div style="font-weight:700;">${c.total}</div></div>
                <div><span class="text-muted" style="font-size:11px;">PENDING</span><div style="font-weight:700;">${c.Pending}</div></div>
                <div><span class="text-muted" style="font-size:11px;">VALID</span><div style="font-weight:700;color:#15803d;">${c.Valid}</div></div>
                <div>
                    <span class="text-muted" style="font-size:11px;">JUNK</span>
                    <div style="font-weight:700;color:#b91c1c;cursor:pointer;text-decoration:underline;" class="verify-view-junk-btn" data-batch="${batch.id}" title="Click to see which addresses">${c.Junk}</div>
                </div>
            </div>

            <div class="form-group mt-3 mb-3">
                <label>Sender Mailboxes for This List</label>
                <div class="verify-sender-checkboxes">${accountRows}</div>
            </div>
            <div style="display:flex;gap:16px;flex-wrap:wrap;">
                <div class="form-group mb-3" style="max-width:280px;">
                    <label>Max Verifications per Mailbox / Day</label>
                    <input type="number" min="1" class="form-control verify-daily-limit" value="${(pendingState && pendingState.dailyLimit != null) ? pendingState.dailyLimit : batch.daily_limit_per_sender}">
                </div>
                <div class="form-group mb-3" style="max-width:280px;">
                    <label>Speed: Seconds Between Each Send</label>
                    <input type="number" min="0" class="form-control verify-send-delay" value="${(pendingState && pendingState.sendDelay != null) ? pendingState.sendDelay : (batch.send_delay_seconds != null ? batch.send_delay_seconds : 5)}">
                    <small class="text-muted block mt-1">Lower = faster, but too fast can look suspicious to a mail provider.</small>
                </div>
            </div>
            <button class="btn btn-primary verify-start-btn" data-batch="${batch.id}">${batch.is_running ? 'Update & Keep Running' : 'Start Verification'}</button>
            ${batch.is_running ? `<button class="btn btn-sm verify-stop-btn" data-batch="${batch.id}" style="margin-left:8px;">Stop</button>` : ""}

            <div id="verify-detail-${batch.id}" style="display:none;margin-top:14px;"></div>
        </div>
    `;
}

// window.open() navigates directly and never carries the app's X-Session-Token
// header (only injected on fetch() calls), so a plain window.open() download
// always came back 401 Unauthorized. Fetch it authenticated instead, then
// trigger the download from the blob.
async function downloadVerificationCsv(url, filename) {
    try {
        const res = await fetch(url);
        if (!res.ok) {
            alert("Download failed: " + res.status);
            return;
        }
        const blob = await res.blob();
        const objectUrl = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = objectUrl;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        URL.revokeObjectURL(objectUrl);
    } catch (err) {
        alert("Error downloading file: " + err);
    }
}

function wireVerificationBatchCards() {
    document.querySelectorAll(".verify-start-btn").forEach(btn => {
        btn.addEventListener("click", async () => {
            const batchId = btn.getAttribute("data-batch");
            const card = document.getElementById(`verify-batch-${batchId}`);
            const senderIds = Array.from(card.querySelectorAll(".verify-sender-cb:checked")).map(cb => cb.getAttribute("data-id"));
            const dailyLimit = parseInt(card.querySelector(".verify-daily-limit").value, 10) || 200;
            const sendDelay = parseInt(card.querySelector(".verify-send-delay").value, 10);
            if (senderIds.length === 0) {
                alert("Select at least one sender mailbox.");
                return;
            }
            try {
                const res = await fetch(`/api/verification/${batchId}/start`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        sender_account_ids: senderIds,
                        daily_limit_per_sender: dailyLimit,
                        send_delay_seconds: isNaN(sendDelay) ? 5 : sendDelay
                    })
                });
                const data = await res.json();
                if (!res.ok) {
                    alert("Failed to start: " + data.detail);
                    return;
                }
                renderVerificationBatches();
            } catch (err) {
                alert("Error starting verification: " + err);
            }
        });
    });

    document.querySelectorAll(".verify-stop-btn").forEach(btn => {
        btn.addEventListener("click", async () => {
            const batchId = btn.getAttribute("data-batch");
            await fetch(`/api/verification/${batchId}/stop`, { method: "POST" });
            renderVerificationBatches();
        });
    });

    document.querySelectorAll(".verify-delete-btn").forEach(btn => {
        btn.addEventListener("click", async () => {
            const batchId = btn.getAttribute("data-batch");
            if (!confirm("Delete this verification list? This cannot be undone.")) return;
            await fetch(`/api/verification/${batchId}`, { method: "DELETE" });
            renderVerificationBatches();
        });
    });

    document.querySelectorAll(".verify-export-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            const batchId = btn.getAttribute("data-batch");
            downloadVerificationCsv(`/api/verification/${batchId}/export`, `verified_clean_list_${batchId.slice(0, 8)}.csv`);
        });
    });

    document.querySelectorAll(".verify-export-junk-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            const batchId = btn.getAttribute("data-batch");
            downloadVerificationCsv(`/api/verification/${batchId}/export-junk`, `verified_junk_list_${batchId.slice(0, 8)}.csv`);
        });
    });

    document.querySelectorAll(".verify-view-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            toggleVerificationEmailTable(btn.getAttribute("data-batch"), "All");
        });
    });

    document.querySelectorAll(".verify-view-junk-btn").forEach(btn => {
        btn.addEventListener("click", () => {
            toggleVerificationEmailTable(btn.getAttribute("data-batch"), "Junk");
        });
    });
}

function toggleVerificationEmailTable(batchId, filterStatus) {
    const detailDiv = document.getElementById(`verify-detail-${batchId}`);
    if (!detailDiv) return;

    // Clicking again while already showing the same filter collapses it back.
    if (detailDiv.style.display !== "none" && detailDiv.getAttribute("data-filter") === filterStatus) {
        detailDiv.style.display = "none";
        verificationOpenDetail = null;
        return;
    }

    verificationOpenDetail = { batchId, filterStatus };
    openVerificationEmailTable(batchId, filterStatus);
}

async function openVerificationEmailTable(batchId, filterStatus) {
    const detailDiv = document.getElementById(`verify-detail-${batchId}`);
    if (!detailDiv) return;

    detailDiv.setAttribute("data-filter", filterStatus);
    detailDiv.style.display = "block";
    if (!detailDiv.dataset.loaded) {
        detailDiv.innerHTML = `<p class="text-muted">Loading...</p>`;
    }

    try {
        const res = await fetch(`/api/verification/${batchId}`);
        const batch = await res.json();
        detailDiv.dataset.loaded = "1";
        renderVerificationEmailTable(detailDiv, batch.emails || [], filterStatus);
    } catch (err) {
        detailDiv.innerHTML = `<p class="text-muted">Failed to load: ${err}</p>`;
    }
}

function renderVerificationEmailTable(container, emails, filterStatus) {
    const statusColors = { Pending: "#6b7280", Sending: "#2563eb", Valid: "#15803d", Junk: "#b91c1c" };
    const filters = ["All", "Pending", "Valid", "Junk"];
    const filterBar = filters.map(f => `
        <button class="btn btn-sm verify-filter-btn" data-filter="${f}" style="${f === filterStatus ? 'font-weight:700;text-decoration:underline;' : ''}">${f}</button>
    `).join("");

    const rows = emails.filter(e => filterStatus === "All" || e.status === filterStatus);

    const tableRows = rows.length
        ? rows.map(e => `
            <tr>
                <td>${e.email}</td>
                <td style="color:${statusColors[e.status] || '#333'};font-weight:700;">${e.status}</td>
                <td style="font-size:12px;color:var(--color-text-secondary);">${e.reason || ''}</td>
            </tr>
        `).join("")
        : `<tr><td colspan="3" class="text-muted">No emails with this status.</td></tr>`;

    container.innerHTML = `
        <div style="display:flex;gap:6px;margin-bottom:10px;">${filterBar}</div>
        <div style="max-height:320px;overflow-y:auto;">
            <table class="format-table">
                <thead><tr><th>Email</th><th>Status</th><th>Reason</th></tr></thead>
                <tbody>${tableRows}</tbody>
            </table>
        </div>
    `;

    container.querySelectorAll(".verify-filter-btn").forEach(fb => {
        fb.addEventListener("click", () => {
            const newFilter = fb.getAttribute("data-filter");
            container.setAttribute("data-filter", newFilter);
            if (verificationOpenDetail) verificationOpenDetail.filterStatus = newFilter;
            renderVerificationEmailTable(container, emails, newFilter);
        });
    });
}

async function uploadVerificationList(payload) {
    try {
        const res = await fetch("/api/verification/upload", { method: "POST", body: payload });
        const data = await res.json();
        if (res.ok) {
            const skipMsg = data.skipped_malformed ? ` (${data.skipped_malformed} malformed address(es) skipped)` : "";
            alert(`List uploaded! ${data.added_count} email(s) added.${skipMsg}`);
            renderVerificationBatches();
        } else {
            alert("Upload failed: " + data.detail);
        }
    } catch (err) {
        alert("Error uploading list: " + err);
    }
}

document.addEventListener("DOMContentLoaded", () => {
    const dropzone = document.getElementById("verify-file-dropzone");
    const fileInput = document.getElementById("verify-file-input");
    const pasteInput = document.getElementById("verify-paste-input");
    const uploadBtn = document.getElementById("btn-verify-upload");
    const nameInput = document.getElementById("verify-batch-name");

    if (fileInput) {
        fileInput.addEventListener("change", (e) => {
            if (e.target.files && e.target.files[0]) {
                const fd = new FormData();
                fd.append("file", e.target.files[0]);
                if (nameInput && nameInput.value.trim()) fd.append("batch_name", nameInput.value.trim());
                uploadVerificationList(fd);
                fileInput.value = "";
            }
        });
    }

    if (dropzone) {
        ["dragenter", "dragover", "dragleave", "drop"].forEach(evt => {
            dropzone.addEventListener(evt, (e) => { e.preventDefault(); e.stopPropagation(); });
        });
        dropzone.addEventListener("drop", (e) => {
            if (e.dataTransfer.files && e.dataTransfer.files[0]) {
                const fd = new FormData();
                fd.append("file", e.dataTransfer.files[0]);
                if (nameInput && nameInput.value.trim()) fd.append("batch_name", nameInput.value.trim());
                uploadVerificationList(fd);
            }
        });
    }

    if (uploadBtn) {
        uploadBtn.addEventListener("click", () => {
            const pasted = pasteInput ? pasteInput.value.trim() : "";
            if (!pasted) {
                alert("Paste a list of emails, or use the file upload above.");
                return;
            }
            const fd = new FormData();
            fd.append("pasted_data", pasted);
            if (nameInput && nameInput.value.trim()) fd.append("batch_name", nameInput.value.trim());
            uploadVerificationList(fd);
            pasteInput.value = "";
        });
    }

    // Light auto-refresh while the tab is actually visible, so running batches'
    // counts update without needing a manual re-click.
    setInterval(() => {
        const pane = document.getElementById("tab-verification");
        if (pane && pane.classList.contains("active")) {
            renderVerificationBatches();
        }
    }, 8000);

    // ===== Permanent Warmup Pool =====
    const btnWarmupPoolIngest = document.getElementById("btn-warmup-pool-ingest");
    if (btnWarmupPoolIngest) {
        btnWarmupPoolIngest.addEventListener("click", async () => {
            const fileInput = document.getElementById("warmup-pool-ingest-file");
            const listNameInput = document.getElementById("warmup-pool-list-name");
            const file = fileInput.files[0];
            if (!file) {
                alert("Choose a CSV file first.");
                return;
            }
            const listName = listNameInput ? listNameInput.value.trim() : "";
            btnWarmupPoolIngest.disabled = true;
            btnWarmupPoolIngest.textContent = "Adding...";
            try {
                const formData = new FormData();
                formData.append("file", file);
                formData.append("list_name", listName || "Default Pool");
                const res = await fetch("/api/warmup-pool/ingest", { method: "POST", body: formData });
                const data = await res.json();
                if (res.ok) {
                    alert(`Added ${data.added} new leads to list '${data.list_name}' (${data.skipped} already present, skipped).`);
                    fileInput.value = "";
                    renderWarmupPoolStats();
                } else {
                    alert("Failed to add leads: " + formatApiError(data.detail));
                }
            } catch (err) {
                alert("Error adding leads: " + err);
            } finally {
                btnWarmupPoolIngest.disabled = false;
                btnWarmupPoolIngest.textContent = "Upload CSV to List";
            }
        });
    }

    const btnWarmupImportCampaign = document.getElementById("btn-warmup-import-campaign");
    if (btnWarmupImportCampaign) {
        btnWarmupImportCampaign.addEventListener("click", async () => {
            const select = document.getElementById("warmup-pool-campaign-select");
            const campaignId = select ? select.value : "";
            if (!campaignId) {
                alert("Select a campaign list to import.");
                return;
            }
            btnWarmupImportCampaign.disabled = true;
            btnWarmupImportCampaign.textContent = "Importing...";
            try {
                const res = await fetch("/api/warmup-pool/import-campaign", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ campaign_id: campaignId })
                });
                const data = await res.json();
                if (res.ok) {
                    alert(`Imported ${data.added} leads to list '${data.list_name}' (${data.skipped} already present in pool).`);
                    renderWarmupPoolStats();
                } else {
                    alert("Failed to import campaign list: " + formatApiError(data.detail));
                }
            } catch (err) {
                alert("Error importing campaign list: " + err);
            } finally {
                btnWarmupImportCampaign.disabled = false;
                btnWarmupImportCampaign.textContent = "Import Campaign List";
            }
        });
    }

    const selectLeadList = document.getElementById("warmup-select-lead-list");
    if (selectLeadList) {
        selectLeadList.addEventListener("change", () => {
            updateSelectedWarmupListStats();
        });
    }

    const btnWarmupQuickStart = document.getElementById("btn-warmup-quick-start");
    if (btnWarmupQuickStart) {
        btnWarmupQuickStart.addEventListener("click", async () => {
            const assignments = getWarmupMailboxAssignments();
            if (assignments.length === 0) {
                alert("Tick at least one sender mailbox.");
                return;
            }
            // A warmup run has exactly one list, so mailboxes that picked
            // different lists become separate runs -- one quick-start per
            // distinct list, each independent: one list running short must not
            // block the others from starting.
            const groups = groupWarmupAssignmentsByList(assignments);

            btnWarmupQuickStart.disabled = true;
            btnWarmupQuickStart.textContent = "Starting...";
            const results = [];
            try {
                for (const g of groups) {
                    try {
                        const res = await fetch("/api/warmup-pool/quick-start", {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ sender_account_emails: g.emails, list_name: g.list })
                        });
                        const data = await res.json();
                        results.push(res.ok
                            ? `OK: ${g.emails.length} mailbox(es) on '${g.list}' -- ${data.added_count} leads loaded, 14-day ramp running.`
                            : `FAILED: ${g.emails.length} mailbox(es) on '${g.list}' -- ${formatApiError(data.detail)}`);
                    } catch (err) {
                        results.push(`FAILED: ${g.emails.length} mailbox(es) on '${g.list}' -- ${err}`);
                    }
                }
                alert(results.join("\n"));
                renderWarmupPoolStats();
            } finally {
                btnWarmupQuickStart.disabled = false;
                btnWarmupQuickStart.textContent = "Start Warmup";
            }
        });
    }
});

let __warmupPoolAvailable = 0;
let __warmupLeadsPerAccount = 0;
let __warmupPoolLists = [];

// Effective warmup list for each ticked mailbox: its own per-mailbox pick if it
// has one, otherwise the default list chosen in step 2. Returns [{email, list}].
function getWarmupMailboxAssignments() {
    const container = document.getElementById("warmup-quick-sender-checkboxes");
    const defaultList = (document.getElementById("warmup-select-lead-list") || {}).value || "All Leads";
    if (!container) return [];
    return Array.from(container.querySelectorAll(".warmup-quick-sender-cb:checked")).map(cb => {
        const email = cb.getAttribute("data-email");
        const sel = container.querySelector(`.warmup-quick-sender-list[data-email="${CSS.escape(email)}"]`);
        return { email, list: (sel && sel.value) || defaultList };
    });
}

// Group mailboxes by their effective list. "All Leads" is deliberately sorted
// last: it draws from every list, so the specific lists must claim their own
// leads first or an "All Leads" group could consume them out from under a
// mailbox that explicitly asked for that list.
function groupWarmupAssignmentsByList(assignments) {
    const groups = new Map();
    assignments.forEach(a => {
        if (!groups.has(a.list)) groups.set(a.list, []);
        groups.get(a.list).push(a.email);
    });
    return Array.from(groups.entries())
        .map(([list, emails]) => ({ list, emails }))
        .sort((a, b) => (a.list === "All Leads") - (b.list === "All Leads"));
}

function warmupListAvailable(listName) {
    if (listName === "All Leads") return __warmupPoolLists.reduce((sum, l) => sum + (l.available || 0), 0);
    const found = __warmupPoolLists.find(l => l.list_name === listName);
    return found ? (found.available || 0) : 0;
}

async function updateSelectedWarmupListStats() {
    const listSelect = document.getElementById("warmup-select-lead-list");
    const activeList = listSelect ? listSelect.value : "All Leads";
    try {
        const res = await fetch(`/api/warmup-pool/stats?list_name=${encodeURIComponent(activeList)}`);
        const stats = await res.json();
        const totalEl = document.getElementById("warmup-pool-total");
        const availEl = document.getElementById("warmup-pool-available");
        const allocEl = document.getElementById("warmup-pool-allocated");
        const varEl = document.getElementById("warmup-pool-variants");
        if (totalEl) totalEl.textContent = stats.total;
        if (availEl) availEl.textContent = stats.available;
        if (allocEl) allocEl.textContent = stats.allocated;
        if (varEl) varEl.textContent = stats.template_variants;
        __warmupPoolAvailable = stats.available;
        __warmupLeadsPerAccount = stats.leads_per_account_full_cycle;
        updateWarmupLeadsNeededBox();
    } catch (err) {
        console.error("Failed to load warmup list stats:", err);
    }
}

async function renderWarmupPoolStats() {
    const listSelect = document.getElementById("warmup-select-lead-list");

    try {
        // 1. Fetch available lists & update dropdowns
        const listsRes = await fetch("/api/warmup-pool/lists");
        const listsData = await listsRes.json();
        __warmupPoolLists = listsData.pool_lists || [];

        if (listSelect) {
            const currentVal = listSelect.value || "All Leads";
            let optionsHtml = `<option value="All Leads">All Available Leads</option>`;
            if (listsData.pool_lists && listsData.pool_lists.length) {
                optionsHtml += listsData.pool_lists.map(l => 
                    `<option value="${l.list_name}">${l.list_name} (${l.available} available / ${l.total} total)</option>`
                ).join("");
            }
            listSelect.innerHTML = optionsHtml;
            if (Array.from(listSelect.options).some(opt => opt.value === currentVal)) {
                listSelect.value = currentVal;
            }
        }

        const campSelect = document.getElementById("warmup-pool-campaign-select");
        if (campSelect && listsData.campaign_lists) {
            const currentCampVal = campSelect.value;
            campSelect.innerHTML = `<option value="">Select Campaign List...</option>` +
                listsData.campaign_lists.map(c => `<option value="${c.campaign_id}">${c.name} (${c.lead_count} leads)</option>`).join("");
            if (currentCampVal) campSelect.value = currentCampVal;
        }

        // 2. Fetch stats for the selected list
        const activeList = listSelect ? listSelect.value : "All Leads";
        const res = await fetch(`/api/warmup-pool/stats?list_name=${encodeURIComponent(activeList)}`);
        const stats = await res.json();

        document.getElementById("warmup-pool-total").textContent = stats.total;
        document.getElementById("warmup-pool-available").textContent = stats.available;
        document.getElementById("warmup-pool-allocated").textContent = stats.allocated;
        document.getElementById("warmup-pool-variants").textContent = stats.template_variants;
        __warmupPoolAvailable = stats.available;
        __warmupLeadsPerAccount = stats.leads_per_account_full_cycle;
    } catch (err) {
        console.error("Failed to load warmup pool stats:", err);
    }
    await renderWarmupQuickSenderCheckboxes();
    renderWarmupRuns();
}

async function renderWarmupQuickSenderCheckboxes() {
    const container = document.getElementById("warmup-quick-sender-checkboxes");
    if (!container) return;
    const previouslyChecked = new Set(
        Array.from(container.querySelectorAll(".warmup-quick-sender-cb:checked")).map(cb => cb.getAttribute("data-email"))
    );
    const previousListPick = {};
    container.querySelectorAll(".warmup-quick-sender-list").forEach(sel => {
        previousListPick[sel.getAttribute("data-email")] = sel.value;
    });
    try {
        const accounts = await fetchWarmupAccounts();
        const listOptionsHtml = (selected) =>
            `<option value="" ${selected ? "" : "selected"}>Use list from step 2</option>` +
            `<option value="All Leads" ${selected === "All Leads" ? "selected" : ""}>All Available Leads</option>` +
            __warmupPoolLists.map(l =>
                `<option value="${escapeHtml(l.list_name)}" ${selected === l.list_name ? "selected" : ""}>${escapeHtml(l.list_name)} (${l.available} available)</option>`
            ).join("");
        container.innerHTML = accounts.length
            ? accounts.map(a => `
                <div style="display:flex;align-items:center;gap:8px;margin:4px 0;font-size:12px;">
                    <label style="display:flex;align-items:center;gap:6px;cursor:pointer;min-width:260px;">
                        <input type="checkbox" class="warmup-quick-sender-cb" data-email="${escapeHtml(a.email)}" ${previouslyChecked.has(a.email) ? "checked" : ""} style="margin:0;width:13px;height:13px;">
                        <span>${escapeHtml(a.email)}</span>
                    </label>
                    <select class="form-control warmup-quick-sender-list" data-email="${escapeHtml(a.email)}" ${previouslyChecked.has(a.email) ? "" : "disabled"} style="max-width:260px;height:28px;padding:2px 8px;font-size:12px;">
                        ${listOptionsHtml(previousListPick[a.email] || "")}
                    </select>
                </div>
            `).join("")
            : `<div class="text-muted" style="font-size:11px;font-style:italic;">No sender accounts configured in Settings.</div>`;
        // Registered once, not per render -- this function re-runs on every
        // refresh and used to stack a duplicate listener each time.
        if (!container.dataset.bound) {
            container.dataset.bound = "1";
            container.addEventListener("change", (e) => {
                if (e.target.classList.contains("warmup-quick-sender-cb")) {
                    const sel = container.querySelector(`.warmup-quick-sender-list[data-email="${CSS.escape(e.target.getAttribute("data-email"))}"]`);
                    if (sel) sel.disabled = !e.target.checked;
                }
                updateWarmupLeadsNeededBox();
            });
        }
    } catch (err) {
        container.innerHTML = `<p class="text-muted">Failed to load sender accounts: ${err}</p>`;
    }
    updateWarmupLeadsNeededBox();
}

// Live count: how many pool leads a full, uninterrupted 14-day ramp needs for
// the mailboxes currently ticked, vs. how many are actually available right
// now in the selected lead list.
function updateWarmupLeadsNeededBox() {
    const box = document.getElementById("warmup-leads-needed-box");
    if (!box) return;
    const assignments = getWarmupMailboxAssignments();

    if (assignments.length === 0) {
        box.innerHTML = `Tick mailboxes above to see how many pool leads a full 14-day warmup needs.`;
        box.style.color = "";
        return;
    }

    // One line per distinct list -- each list only has to cover the mailboxes
    // actually assigned to it, not every ticked mailbox.
    let anyShortfall = false;
    const lines = groupWarmupAssignmentsByList(assignments).map(g => {
        const needed = g.emails.length * __warmupLeadsPerAccount;
        const available = warmupListAvailable(g.list);
        const shortfall = needed - available;
        if (shortfall > 0) {
            anyShortfall = true;
            return `<div style="color:#c0392b;"><strong>${g.emails.length}</strong> mailbox(es) on '<strong>${escapeHtml(g.list)}</strong>' need up to
                <strong>${needed}</strong> leads, only <strong>${available}</strong> available -- add at least <strong>${shortfall}</strong> more.</div>`;
        }
        return `<div style="color:#1f7a53;"><strong>${g.emails.length}</strong> mailbox(es) on '<strong>${escapeHtml(g.list)}</strong>' need up to
            <strong>${needed}</strong> leads, <strong>${available}</strong> available -- enough for the full 14 days.</div>`;
    });
    box.innerHTML = lines.join("");
    box.style.color = anyShortfall ? "#c0392b" : "#1f7a53";
}

async function fetchWarmupAccounts() {
    const res = await fetch("/api/verification/accounts");
    return await res.json();
}

async function renderWarmupRuns() {
    const container = document.getElementById("warmup-runs-list");
    if (!container) return;
    try {
        const res = await fetch("/api/warmup-pool/runs");
        const runs = await res.json();
        if (!runs.length) {
            container.innerHTML = `<p class="text-muted">No warmup runs yet. Select lead list, tick mailboxes above and click Start Warmup.</p>`;
            return;
        }
        container.innerHTML = runs.map(r => renderWarmupRunCard(r)).join("");
        wireWarmupRunCards();
    } catch (err) {
        container.innerHTML = `<p class="text-muted">Failed to load warmup runs: ${err}</p>`;
    }
}

function renderWarmupRunCard(run) {
    const c = run.counts;
    const senderList = (run.sender_account_ids || []).join(", ") || "none";
    const listBadge = run.list_name ? `<span style="background:rgba(255,255,255,0.1);padding:2px 8px;border-radius:4px;margin-left:6px;font-size:11px;">List: ${run.list_name}</span>` : "";

    return `
        <div class="glass-card mt-3" style="padding:16px;" id="warmup-run-${run.id}">
            <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
                <div>
                    <strong>${run.name}</strong>
                    ${listBadge}
                    <span class="session-status-badge ${run.is_running ? 'running' : 'paused'}" style="margin-left:8px;">${run.is_running ? 'Running' : 'Stopped'}</span>
                </div>
                <div style="display:flex;gap:8px;">
                    <button class="btn btn-sm warmup-view-progress-btn" data-run="${run.id}">View Day-by-Day Progress</button>
                    ${run.is_running ? `<button class="btn btn-sm warmup-stop-btn" data-run="${run.id}">Stop</button>` : ""}
                    <button class="btn btn-sm warmup-delete-btn" data-run="${run.id}" style="color:#b91c1c;">Delete</button>
                </div>
            </div>

            <div class="text-muted" style="font-size:11px;margin-top:8px;">Mailboxes: ${senderList}</div>

            <div style="display:flex;gap:20px;margin-top:12px;flex-wrap:wrap;">
                <div><span class="text-muted" style="font-size:11px;">TOTAL LEADS</span><div style="font-weight:700;">${c.total}</div></div>
                <div><span class="text-muted" style="font-size:11px;">EMAILS SENT</span><div style="font-weight:700;color:#2563eb;">${c.total_sends}</div></div>
                <div><span class="text-muted" style="font-size:11px;">AWAITING NEXT STAGE</span><div style="font-weight:700;">${c.Pending}</div></div>
                <div><span class="text-muted" style="font-size:11px;">COMPLETED</span><div style="font-weight:700;color:#15803d;">${c.Completed}</div></div>
                <div><span class="text-muted" style="font-size:11px;">JUNK</span><div style="font-weight:700;color:#b91c1c;">${c.Junk}</div></div>
            </div>

            <div id="warmup-progress-${run.id}" style="display:none;margin-top:14px;"></div>
        </div>
    `;
}

function wireWarmupRunCards() {
    document.querySelectorAll(".warmup-stop-btn").forEach(btn => {
        btn.addEventListener("click", async () => {
            const runId = btn.getAttribute("data-run");
            await fetch(`/api/warmup-pool/runs/${runId}/stop`, { method: "POST" });
            renderWarmupRuns();
        });
    });

    document.querySelectorAll(".warmup-delete-btn").forEach(btn => {
        btn.addEventListener("click", async () => {
            const runId = btn.getAttribute("data-run");
            if (!confirm("Delete this warmup run? This cannot be undone.")) return;
            await fetch(`/api/warmup-pool/runs/${runId}`, { method: "DELETE" });
            renderWarmupPoolStats();
        });
    });

    document.querySelectorAll(".warmup-view-progress-btn").forEach(btn => {
        btn.addEventListener("click", async () => {
            const runId = btn.getAttribute("data-run");
            const detailDiv = document.getElementById(`warmup-progress-${runId}`);
            if (!detailDiv) return;
            if (detailDiv.style.display !== "none") {
                detailDiv.style.display = "none";
                return;
            }
            detailDiv.style.display = "block";
            detailDiv.innerHTML = `<p class="text-muted">Loading...</p>`;
            try {
                const res = await fetch(`/api/warmup-pool/runs/${runId}/progress`);
                const progress = await res.json();
                renderWarmupProgressTable(detailDiv, progress);
            } catch (err) {
                detailDiv.innerHTML = `<p class="text-muted">Failed to load: ${err}</p>`;
            }
        });
    });
}

function renderWarmupProgressTable(container, progress) {
    const maxSent = Math.max(1, ...progress.by_day.map(d => d.sent));
    const bars = progress.by_day.map(d => {
        const heightPct = Math.round((d.sent / maxSent) * 100);
        return `
            <div style="display:flex;flex-direction:column;align-items:center;gap:4px;flex:1;">
                <div style="font-size:11px;font-weight:700;">${d.sent}</div>
                <div style="width:100%;max-width:28px;height:60px;display:flex;align-items:flex-end;">
                    <div style="width:100%;background:var(--color-primary, #8b5cf6);border-radius:3px 3px 0 0;height:${d.sent ? heightPct : 0}%;min-height:${d.sent ? '3px' : '0'};"></div>
                </div>
                <div class="text-muted" style="font-size:10px;">D${d.day}</div>
            </div>
        `;
    }).join("");

    container.innerHTML = `
        <div class="text-muted" style="font-size:12px;margin-bottom:10px;">
            Total sent: <strong>${progress.total_sent}</strong>${progress.beyond_day_14 ? ` (+${progress.beyond_day_14} beyond day 14)` : ""}
            -- day number is per-mailbox (each account's own day 1 starts at its first send in this run).
        </div>
        <div style="display:flex;gap:6px;align-items:flex-end;">${bars}</div>
    `;
}





// ===========================================================================
// Mailboxes & Tracking tab: mailboxes grouped by provider, send / receive /
// tracking tests, relay delivery tracking (SMTP2GO, SendGrid, Brevo, Mailgun,
// Amazon SES) and downloadable bounce / spam / unsubscribe lists.
// ===========================================================================
const MBX_ORDER = ["google", "microsoft", "zoho", "smtp2go", "sendgrid", "brevo", "mailgun", "ses", "other"];
const MBX_PRESETS = {
    google: { smtp_server: "smtp.gmail.com", smtp_port: 587, imap_server: "imap.gmail.com", imap_port: 993,
        tip: "Use an App Password (Google Account > Security > 2-Step Verification > App passwords), not the normal password." },
    microsoft: { smtp_server: "smtp.office365.com", smtp_port: 587, imap_server: "outlook.office365.com", imap_port: 993,
        tip: "Turn on 'Authenticated SMTP' for this mailbox in the Microsoft 365 admin centre. Microsoft blocks password IMAP, so set a Reply-To mailbox (Google / Zoho, added here) to read replies." },
    zoho: { smtp_server: "smtp.zoho.in", smtp_port: 587, imap_server: "imap.zoho.in", imap_port: 993,
        tip: "Use an app-specific password. Pick the region your Zoho account is on (.com / .in / .eu)." },
    smtp2go: { smtp_server: "mail.smtp2go.com", smtp_port: 2525, imap_server: "", imap_port: 993, relay: true,
        tip: "SMTP user + password from SMTP2GO > Sending > SMTP Users. The From address must be on a verified sender domain. Add the API key (Settings > API Keys) for tracking." },
    sendgrid: { smtp_server: "smtp.sendgrid.net", smtp_port: 587, imap_server: "", imap_port: 993, relay: true, smtp_user: "apikey",
        tip: "Username is literally 'apikey'; the password is the API key. The same key (with Stats + Suppressions read access) powers tracking." },
    brevo: { smtp_server: "smtp-relay.brevo.com", smtp_port: 587, imap_server: "", imap_port: 993, relay: true,
        tip: "SMTP login and SMTP key from Brevo > SMTP & API. For tracking add a Brevo API key (v3)." },
    mailgun: { smtp_server: "smtp.mailgun.org", smtp_port: 587, imap_server: "", imap_port: 993, relay: true,
        tip: "Domain SMTP credentials from Mailgun > Sending > Domain settings. For tracking add the private API key and the sending domain." },
    ses: { smtp_server: "email-smtp.us-east-1.amazonaws.com", smtp_port: 587, imap_server: "", imap_port: 993, relay: true,
        tip: "SES SMTP credentials (SES > SMTP settings). For tracking add an IAM access key with ses:GetSendStatistics, ses:GetSendQuota and ses:ListSuppressedDestinations." },
    other: { smtp_server: "", smtp_port: 587, imap_server: "", imap_port: 993, tip: "Any other SMTP server." },
};
const SECRET = "__UNCHANGED__";
const mbx = { boxes: [], tests: {}, providers: [], editing: null, provider: "google", events: [], eventFilter: "" };
const esc = (t) => escapeHtml(t == null ? "" : String(t));
const ago = (iso) => {
    if (!iso) return "";
    const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400) return Math.round(s / 3600) + " h ago";
    return new Date(iso).toLocaleDateString();
};

async function mbxApi(path, opts = {}) {
    const res = await fetch(path, { method: opts.method || "GET", headers: { "Content-Type": "application/json" },
        body: opts.body ? JSON.stringify(opts.body) : undefined });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Error ${res.status}`);
    return data;
}

function initMailboxesTab() {
    if (initMailboxesTab.done) return;
    initMailboxesTab.done = true;
    document.getElementById("btn-mbx-remove-domain")?.addEventListener("click", openRemoveDomains);
    document.getElementById("mbx-bulk-remove")?.addEventListener("click", () => { const ids = mbxSelectedIds(); if (ids.length) openRemoveMailboxes({ ids }); });
    document.getElementById("mbx-bulk-clear")?.addEventListener("click", () => {
        document.querySelectorAll("#mbx-sections .mbx-sel").forEach((cb) => { cb.checked = false; });
        mbxBulkUpdate();
    });
    document.querySelectorAll(".mbx-subtab").forEach((b) => b.addEventListener("click", () => {
        document.querySelectorAll(".mbx-subtab").forEach((x) => x.classList.toggle("active", x === b));
        const t = b.dataset.mbx;
        document.getElementById("mbx-pane-boxes").style.display = t === "boxes" ? "" : "none";
        document.getElementById("mbx-pane-tracking").style.display = t === "tracking" ? "" : "none";
        if (t === "tracking") loadTracking(); else renderMailboxesTab();
    }));
    document.getElementById("btn-mbx-add").addEventListener("click", () => openMailboxForm(null));
    // a customer workspace of the email platform: the platform provides the sign-in apps
    if (window.PLATFORM_URL) document.getElementById("btn-oauth-setup")?.remove();
    document.getElementById("btn-oauth-setup")?.addEventListener("click", () => openOAuthSetup());
    document.getElementById("btn-connect-google")?.addEventListener("click", () => connectWithSignIn("google"));
    document.getElementById("btn-connect-microsoft")?.addEventListener("click", () => connectWithSignIn("microsoft"));
    document.getElementById("btn-mbx-test-all").addEventListener("click", async () => {
        try { await mbxApi("/api/mailboxes/test-all", { method: "POST" }); pollTestAll(); } catch (e) { alert(e.message); }
    });
    document.getElementById("btn-trk-sync").addEventListener("click", async () => {
        try { await mbxApi("/api/tracking/sync-now", { method: "POST" }); pollTrackingSync(); } catch (e) { alert(e.message); }
    });
    document.getElementById("trk-days").addEventListener("change", loadTrackingEvents);
    let t = null;
    document.getElementById("trk-search").addEventListener("input", () => { clearTimeout(t); t = setTimeout(loadTrackingEvents, 400); });
    document.getElementById("btn-trk-download").addEventListener("click", () => {
        const q = new URLSearchParams({ days: document.getElementById("trk-days").value, search: document.getElementById("trk-search").value });
        if (mbx.eventFilter) q.set("event", mbx.eventFilter);
        const btn = document.getElementById("btn-trk-download");
        downloadLeadsExport("/api/tracking/events.csv?" + q.toString(), btn, "Download CSV", `${mbx.eventFilter || "all"}_events.csv`);
    });
    document.getElementById("btn-trk-openers").addEventListener("click", () => {
        const days = document.getElementById("trk-days").value;
        const q = new URLSearchParams({ days, search: document.getElementById("trk-search").value });
        const btn = document.getElementById("btn-trk-openers");
        downloadLeadsExport("/api/tracking/openers.csv?" + q.toString(), btn, "⬇ Download openers", `openers_last_${days}_days.csv`);
    });
}

function testBadge(t, label) {
    if (!t) return `<span class="mbx-badge" title="Not tested yet">${label} ·</span>`;
    return `<span class="mbx-badge ${t.ok ? "ok" : "bad"}" title="${esc(t.message)} (${esc(ago(t.at))})">${label} ${t.ok ? "✓" : "✗"}</span>`;
}

function routingText(a) {
    if (a.receive_only) return "Receive-only (replies inbox)";
    if (a.reply_to && (a.is_relay || a.reply_to.toLowerCase() !== (a.email || "").toLowerCase())) return "Replies → " + esc(a.reply_to);
    if (a.is_relay) return '<span style="color:#b42318">No Reply-To: replies are lost</span>';
    if (a.provider === "microsoft") return '<span style="color:#b42318">Own inbox (not readable: set Reply-To)</span>';
    return "Own inbox";
}

async function renderMailboxesTab() {
    initMailboxesTab();
    const wrap = document.getElementById("mbx-sections");
    try {
        const d = await mbxApi("/api/mailboxes");
        mbx.boxes = d.mailboxes; mbx.tests = d.tests; mbx.providers = d.providers;
        renderTestAllStatus(d.test_all);
    } catch (e) { wrap.innerHTML = `<div class="glass-card text-muted">${esc(e.message)}</div>`; return; }
    const labels = Object.fromEntries(mbx.providers.map((p) => [p.id, p.label]));
    const html = MBX_ORDER.map((prov) => {
        const rows = mbx.boxes.filter((a) => a.provider === prov);
        if (!rows.length) return "";
        const relay = (MBX_PRESETS[prov] || {}).relay;
        return `<div class="glass-card mb-3 mbx-section">
          <div class="mbx-section-head"><h3 style="margin:0">${esc(labels[prov] || prov)}</h3>
            <span class="badge-pill info">${rows.length} mailbox${rows.length > 1 ? "es" : ""}</span>
            <span class="text-muted" style="font-size:12px">${esc((MBX_PRESETS[prov] || {}).tip || "")}</span></div>
          <div class="leads-table-container"><table class="leads-table">
            <thead><tr><th class="mbx-sel-col">${rows.some((a) => !a.is_primary) ? `<input type="checkbox" class="mbx-sel-all" data-prov="${esc(prov)}" title="Select every mailbox in this group">` : ""}</th><th>Mailbox</th><th>Daily cap</th><th>Replies</th><th>Tests</th>${relay ? "<th>Tracking (30 d)</th>" : ""}<th>Active</th><th class="actions-col">Actions</th></tr></thead>
            <tbody>${rows.map((a) => mailboxRow(a, relay)).join("")}</tbody></table></div>
        </div>`;
    }).join("");
    wrap.innerHTML = html || `<div class="glass-card text-muted">No mailboxes yet. Click <b>+ Add mailbox</b>.</div>`;
    wrap.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", () => mailboxAction(b.dataset.act, b.dataset.id, b)));
    wrap.querySelectorAll("input[data-cap]").forEach((inp) => inp.addEventListener("change", () => updateMailbox(inp.dataset.cap, { daily_cap: parseInt(inp.value, 10) || 50 })));
    wrap.querySelectorAll("input[data-active]").forEach((inp) => inp.addEventListener("change", () => updateMailbox(inp.dataset.active, { is_active: inp.checked })));
    wrap.querySelectorAll(".mbx-sel").forEach((cb) => cb.addEventListener("change", mbxBulkUpdate));
    wrap.querySelectorAll(".mbx-sel-all").forEach((all) => all.addEventListener("change", () => {
        wrap.querySelectorAll(`tr[data-prov="${CSS.escape(all.dataset.prov)}"] .mbx-sel`).forEach((cb) => { cb.checked = all.checked; });
        mbxBulkUpdate();
    }));
    mbxBulkUpdate();
}

// ---- Removing mailboxes: a few ticked ones, or every mailbox of a domain ----
function mbxSelectedIds() {
    return Array.from(document.querySelectorAll("#mbx-sections .mbx-sel:checked")).map((cb) => cb.dataset.id);
}

function mbxBulkUpdate() {
    const bar = document.getElementById("mbx-bulk");
    if (!bar) return;
    const n = mbxSelectedIds().length;
    bar.hidden = !n;
    document.getElementById("mbx-bulk-count").textContent = `${n} mailbox${n === 1 ? "" : "es"} selected`;
    document.querySelectorAll("#mbx-sections .mbx-sel-all").forEach((all) => {
        const boxes = Array.from(document.querySelectorAll(`#mbx-sections tr[data-prov="${CSS.escape(all.dataset.prov)}"] .mbx-sel`));
        all.checked = boxes.length > 0 && boxes.every((cb) => cb.checked);
        all.indeterminate = !all.checked && boxes.some((cb) => cb.checked);
    });
}

function mbxDialog() {
    let dlg = document.getElementById("mbx-remove-dialog");
    if (!dlg) {
        dlg = document.createElement("dialog");
        dlg.id = "mbx-remove-dialog";
        dlg.className = "sched-dialog";
        document.body.appendChild(dlg);
    }
    return dlg;
}

// Step 2 for both ways in: show exactly what goes and what it does to campaigns, then remove.
async function openRemoveMailboxes(target) {
    const dlg = mbxDialog();
    dlg.innerHTML = `<div class="sched-form"><h3>Remove mailboxes</h3><p class="sched-sub">Checking...</p></div>`;
    if (!dlg.open) dlg.showModal();
    let p;
    try { p = await mbxApi("/api/mailboxes/remove", { method: "POST", body: { ...target, dry_run: true } }); }
    catch (e) {
        dlg.innerHTML = `<div class="sched-form"><h3>Remove mailboxes</h3><div class="sched-err">${esc(e.message)}</div>
            <div class="sched-actions"><span></span><button type="button" class="btn btn-secondary btn-sm" onclick="this.closest('dialog').close()">Close</button></div></div>`;
        return;
    }
    const camp = (p.campaigns || []).map((c) => `<li><b>${esc(c.name)}</b>: loses ${c.removed} mailbox${c.removed === 1 ? "" : "es"}${c.paused
        ? ` <span class="rm-warn">and has none left, so it ${c.running ? "will be paused" : "stays paused"} until you pick new mailboxes</span>`
        : `, keeps ${c.left}`}</li>`).join("");
    const title = target.domains && target.domains.length ? `Remove ${target.domains.map(esc).join(", ")}` : `Remove ${p.count} mailbox${p.count === 1 ? "" : "es"}`;
    dlg.innerHTML = `
        <form method="dialog" class="sched-form">
            <h3>${title}</h3>
            <p class="sched-sub">These mailboxes are taken out of the agent: no more sending, warmup or reply checking from them. Emails already sent and their replies stay in the reports.</p>
            <div class="rs-box"><div class="rs-big"><b>${p.count}</b> mailbox${p.count === 1 ? "" : "es"}</div>
                <div class="rm-list">${p.mailboxes.map(esc).join("<br>")}</div></div>
            ${camp ? `<label class="sched-label">Campaigns using them</label><ul class="rm-camps">${camp}</ul>` : `<p class="rs-muted">No campaign has picked these mailboxes by name.</p>`}
            <div class="sched-err" id="rm-err"></div>
            <div class="sched-actions"><span class="rs-muted">This can't be undone; add a mailbox again to bring it back.</span>
                <div><button type="button" class="btn btn-secondary btn-sm" id="rm-close">Cancel</button>
                <button type="button" class="btn btn-sm mbx-danger-solid" id="rm-go">Remove ${p.count}</button></div></div>
        </form>`;
    dlg.querySelector("#rm-close").onclick = () => dlg.close();
    dlg.querySelector("#rm-go").onclick = async () => {
        const go = dlg.querySelector("#rm-go");
        go.disabled = true; go.textContent = "Removing...";
        try {
            await mbxApi("/api/mailboxes/remove", { method: "POST", body: target });
            dlg.close();
            await renderMailboxesTab();
            fetchState(true);
        } catch (e) { dlg.querySelector("#rm-err").textContent = e.message; go.disabled = false; go.textContent = `Remove ${p.count}`; }
    };
}

// Step 1 for a whole domain: pick which domains.
function openRemoveDomains() {
    const dlg = mbxDialog();
    const doms = {};
    (mbx.boxes || []).filter((a) => !a.is_primary && a.email).forEach((a) => {
        const d = a.email.split("@").pop().toLowerCase();
        (doms[d] = doms[d] || []).push(a.email);
    });
    const names = Object.keys(doms).sort();
    dlg.innerHTML = `
        <form method="dialog" class="sched-form">
            <h3>Remove a domain</h3>
            <p class="sched-sub">Removes every mailbox on the domains you tick. The domain then also leaves the Spam Monitor and warmup.</p>
            <div class="rm-doms">${names.length ? names.map((d) => `<label class="cl-check"><input type="checkbox" class="rm-dom" value="${esc(d)}">
                <span><b>${esc(d)}</b> <span class="rs-muted">${doms[d].length} mailbox${doms[d].length === 1 ? "" : "es"}</span></span></label>`).join("")
                : '<span class="rs-muted">No removable mailboxes.</span>'}</div>
            <div class="sched-actions"><span></span><div>
                <button type="button" class="btn btn-secondary btn-sm" id="rd-close">Cancel</button>
                <button type="button" class="btn btn-sm mbx-danger-solid" id="rd-next" disabled>Next</button></div></div>
        </form>`;
    const next = dlg.querySelector("#rd-next");
    const picked = () => Array.from(dlg.querySelectorAll(".rm-dom:checked")).map((cb) => cb.value);
    dlg.querySelectorAll(".rm-dom").forEach((cb) => cb.addEventListener("change", () => { next.disabled = !picked().length; }));
    dlg.querySelector("#rd-close").onclick = () => dlg.close();
    next.onclick = () => openRemoveMailboxes({ domains: picked() });
    dlg.showModal();
}

// "Sign in with Google / Microsoft" (2026-11-27): the browser goes to the provider's own sign-in
// page and comes back to Email Accounts with the mailbox added. No app passwords.
async function connectWithSignIn(provider) {
    try {
        const st = await mbxApi("/api/oauth/status");
        if (!st.providers[provider].configured) {
            if (st.platform) { alert(`Sign in with ${st.providers[provider].label} isn't available yet. Please add the mailbox with a password, or contact us.`); return; }
            openOAuthSetup(provider); return;
        }
        const r = await mbxApi(`/api/oauth/${provider}/start`);
        window.location.href = r.url;
    } catch (e) { alert(e.message); }
}

async function openOAuthSetup(focus) {
    const card = document.getElementById("mbx-form-card");
    let st;
    try { st = await mbxApi("/api/oauth/status"); } catch (e) { alert(e.message); return; }
    const block = (p) => {
        const s = st.providers[p];
        return `<div class="glass-card" style="padding:14px;margin-top:12px">
          <div style="display:flex;align-items:center;gap:8px"><b>${esc(s.label)} sign-in</b>
            <span class="badge-pill ${s.configured ? "success" : "warning"}">${s.configured ? "Ready" : "Not set up"}</span></div>
          <p class="text-muted" style="font-size:12px;margin:6px 0 8px">Register this <b>redirect URI</b> in the ${esc(s.label)} app, then paste its Client ID and secret here.</p>
          <div style="display:flex;gap:6px;align-items:center"><input class="form-control" readonly value="${esc(s.redirect_uri)}" id="oa-uri-${p}" aria-label="${esc(s.label)} redirect URI" style="font-family:monospace;font-size:12px">
            <button class="btn btn-secondary btn-sm" type="button" data-copy="oa-uri-${p}">Copy</button></div>
          <label for="oa-id-${p}" style="font-size:12px;font-weight:600;margin-top:10px;display:block">Client ID</label>
          <input class="form-control" id="oa-id-${p}" value="${esc(s.client_id)}" autocomplete="off" data-lpignore="true">
          <label for="oa-sec-${p}" style="font-size:12px;font-weight:600;margin-top:8px;display:block">Client secret</label>
          <input class="form-control" id="oa-sec-${p}" type="password" autocomplete="new-password" data-lpignore="true" placeholder="${s.has_secret ? "saved - leave empty to keep it" : "paste the secret"}">
          <div style="margin-top:10px"><button class="btn btn-primary btn-sm" type="button" data-save="${p}">Save ${esc(s.label)}</button>
            <span class="text-muted" style="font-size:12px" id="oa-msg-${p}"></span></div></div>`;
    };
    card.innerHTML = `<div style="display:flex;justify-content:space-between;align-items:center"><h3 style="margin:0">Sign-in apps (one-time setup)</h3>
        <button class="btn btn-secondary btn-sm" type="button" id="oa-close">Close</button></div>
      <p class="text-muted" style="font-size:13px;margin:6px 0 0">After this, anyone adding a mailbox just clicks <b>Connect Google</b> or <b>Connect Microsoft</b> and signs in. No app passwords.</p>
      ${block("google")}${block("microsoft")}`;
    card.style.display = "";
    card.scrollIntoView({ behavior: "smooth", block: "start" });
    card.querySelector("#oa-close").onclick = () => { card.style.display = "none"; };
    card.querySelectorAll("[data-copy]").forEach((b) => b.onclick = async () => {
        const inp = document.getElementById(b.dataset.copy); inp.select();
        try { await navigator.clipboard.writeText(inp.value); } catch (e) { document.execCommand && document.execCommand("copy"); }
        b.textContent = "Copied"; setTimeout(() => { b.textContent = "Copy"; }, 1500);
    });
    card.querySelectorAll("[data-save]").forEach((b) => b.onclick = async () => {
        const p = b.dataset.save, msg = document.getElementById("oa-msg-" + p);
        try {
            const r = await mbxApi("/api/oauth/app", { method: "POST", body: { provider: p,
                client_id: document.getElementById("oa-id-" + p).value, client_secret: document.getElementById("oa-sec-" + p).value } });
            msg.textContent = r.configured ? " Saved - ready to connect mailboxes." : " Saved. Add both the Client ID and the secret.";
            if (r.configured) openOAuthSetup(p);
        } catch (e) { msg.textContent = " " + e.message; }
    });
    if (focus) document.getElementById("oa-id-" + focus)?.focus();
}

// Back from the provider's sign-in page: say what happened, on Email Accounts.
function handleOAuthReturn() {
    const q = new URLSearchParams(window.location.search);
    const status = q.get("oauth");
    if (!status) return;
    history.replaceState(null, "", window.location.pathname + "#mailboxes");
    document.getElementById("nav-mailboxes")?.click();
    setTimeout(() => {
        const b = document.getElementById("oauth-banner");
        if (!b) { alert(q.get("msg") || ""); return; }
        b.style.display = "";
        b.innerHTML = `<div style="display:flex;justify-content:space-between;gap:12px;align-items:center">
            <span style="color:${status === "ok" ? "#0b7a0b" : "#b42318"};font-weight:600">${status === "ok" ? "✓ " : "Sign-in didn't work: "}${esc(q.get("msg") || "")}</span>
            <button class="btn btn-secondary btn-sm" type="button" id="oauth-banner-x">Dismiss</button></div>`;
        document.getElementById("oauth-banner-x").onclick = () => { b.style.display = "none"; };
    }, 400);
}

// ---------------------------------------------------------------------------
// Customers (2026-11-30): this agent's admin is the email platform's Super Admin. Shown only to
// an admin of the main Email Agent, and only when the platform is connected (PLATFORM_ADMIN_*).
// ---------------------------------------------------------------------------
const CU_STATUS = { active: ["Active", "success"], pending: ["Waiting for approval", "warning"], unverified: ["Email not confirmed", "warning"],
    rejected: ["Rejected", "danger"], suspended: ["Suspended", "danger"] };
const CU_EVENT = { signup: "signed up", email_confirmed: "confirmed their email", approved: "approved", rejected: "rejected", suspended: "suspended",
    resumed: "resumed", login: "logged in", opened_by_admin: "workspace opened by admin", password_reset_requested: "asked for a password reset",
    password_reset: "reset their password", password_reset_link: "got a password reset link" };
const cu = { accounts: [], mailOn: false, pane: "pending" };
const cuWhen = (iso) => { if (!iso) return "—"; const d = new Date(iso.endsWith("Z") ? iso : iso + "Z");
    return d.toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }); };

async function initCustomersNav() {
    if (initCustomersNav.done) return;
    initCustomersNav.done = true;
    let on = false;
    try { on = (await mbxApi("/api/platform/enabled")).enabled; } catch (e) { on = false; }   // not an admin / not connected
    if (!on) return;
    document.getElementById("nav-customers").style.display = "";
    const sec = document.getElementById("section-customers");
    if (sec) sec.style.display = "";
    document.querySelectorAll("[data-cu]").forEach((b) => b.addEventListener("click", () => cuPane(b.dataset.cu)));
    document.getElementById("cu-refresh").addEventListener("click", renderCustomers);
    document.getElementById("cu-q").addEventListener("input", cuDrawAccounts);
    document.getElementById("cu-status").addEventListener("change", cuDrawAccounts);
    document.getElementById("tab-customers").addEventListener("click", cuClick);
    cuBadge();
    setInterval(cuBadge, 5 * 60 * 1000);
}

async function cuBadge() {
    try {
        const s = await mbxApi("/api/platform/summary");
        const n = s.counts.pending || 0;
        for (const id of ["section-badge-customers", "cu-pending-count"]) {
            const b = document.getElementById(id);
            if (b) { b.textContent = n; b.style.display = n ? "" : "none"; }
        }
        return s;
    } catch (e) { return null; }
}

function cuPane(name) {
    cu.pane = name;
    document.querySelectorAll("[data-cu]").forEach((b) => b.classList.toggle("active", b.dataset.cu === name));
    for (const p of ["pending", "accounts", "activity", "pool"]) document.getElementById("cu-pane-" + p).style.display = p === name ? "" : "none";
    if (name === "activity") cuLoadActivity();
    if (name === "pool") cuLoadPool();
}

async function renderCustomers() {
    const tiles = document.getElementById("cu-tiles");
    try {
        const [s, acc] = await Promise.all([cuBadge(), mbxApi("/api/platform/accounts")]);
        cu.accounts = acc.accounts || [];
        if (s) {
            cu.mailOn = !!s.email_check;
            document.getElementById("cu-mail-warning").style.display = cu.mailOn ? "none" : "";
            const c = s.counts;
            tiles.innerHTML = [["Waiting for approval", c.pending], ["Active", c.active], ["Suspended", c.suspended],
                ["Sign-ups, 7 days", s.signups_7d], ["Logged in, 7 days", s.active_users_7d]]
                .map(([l, n]) => `<div class="glass-card cu-tile"><div class="cu-tile-l">${l}</div><div class="cu-tile-n">${Number(n || 0).toLocaleString("en-IN")}</div></div>`).join("");
        }
        cuDrawPending(); cuDrawAccounts();
        if (cu.pane === "activity") cuLoadActivity();
    } catch (e) {
        tiles.innerHTML = `<div class="glass-card" style="color:var(--color-danger)">${esc(e.message)}</div>`;
    }
}

function cuDrawPending() {
    const list = cu.accounts.filter((a) => a.status === "pending" || a.status === "unverified");
    document.getElementById("cu-pane-pending").innerHTML = list.length ? list.map((a) => `
      <div class="glass-card mb-3 cu-card">
        <div style="display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap">
          <div><b>${esc(a.name)}</b> <span class="badge-pill ${CU_STATUS[a.status][1]}">${CU_STATUS[a.status][0]}</span>
            <div class="text-muted" style="font-size:13px">${esc(a.email)}${a.company ? " · " + esc(a.company) : ""}</div></div>
          <div style="display:flex;gap:6px"><button class="btn btn-primary btn-sm" data-cuact="approve" data-id="${esc(a.id)}">Approve</button>
            <button class="btn btn-secondary btn-sm" style="color:#b42318" data-cuact="reject" data-id="${esc(a.id)}">Reject</button></div>
        </div>
        <div class="cu-meta">
          <div><span>Signed up</span>${cuWhen(a.created_at)}</div>
          <div><span>Website</span>${a.website ? `<a href="${esc(/^https?:\/\//i.test(a.website) ? a.website : "https://" + a.website)}" target="_blank" rel="noopener noreferrer">${esc(a.website)}</a>` : "—"}</div>
          <div><span>Phone</span>${esc(a.phone) || "—"}</div>
          <div><span>From IP</span>${esc(a.signup_ip) || "—"}</div>
        </div>
        ${a.use_case ? `<div class="cu-usecase">${esc(a.use_case)}</div>` : '<div class="text-muted" style="font-size:12px">No use case given.</div>'}
      </div>`).join("") : '<div class="glass-card text-muted" style="text-align:center">Nobody is waiting for approval.</div>';
}

function cuDrawAccounts() {
    const q = document.getElementById("cu-q").value.trim().toLowerCase(), st = document.getElementById("cu-status").value;
    const list = cu.accounts.filter((a) => (!st || a.status === st) && (!q || [a.name, a.email, a.company].join(" ").toLowerCase().includes(q)));
    const fmt = (n) => Number(n || 0).toLocaleString("en-IN");
    document.getElementById("cu-body").innerHTML = list.length ? list.map((a) => {
        const w = a.workspace, s = (w && w.stats) || {};
        const health = !w ? '<span class="text-muted">—</span>' : `<span class="badge-pill ${w.healthy ? "success" : w.status === "running" ? "warning" : "info"}">${w.healthy ? "Running" : w.status === "running" ? "Starting" : "Stopped"}</span><div class="text-muted" style="font-size:11px">/${esc(w.slug)}</div>`;
        const acts = [];
        if (w) acts.push(`<button class="btn btn-secondary btn-sm" data-cuact="open" data-id="${esc(a.id)}">Log in as</button>`);
        if (a.status === "active") acts.push(`<button class="btn btn-secondary btn-sm" style="color:#b42318" data-cuact="suspend" data-id="${esc(a.id)}">Suspend</button>`);
        if (a.status === "suspended") acts.push(`<button class="btn btn-secondary btn-sm" data-cuact="resume" data-id="${esc(a.id)}">Resume</button>`);
        if (["pending", "unverified", "rejected"].includes(a.status)) acts.push(`<button class="btn btn-primary btn-sm" data-cuact="approve" data-id="${esc(a.id)}">Approve</button>`);
        if (a.status !== "rejected") acts.push(`<button class="btn btn-secondary btn-sm" data-cuact="resetpw" data-id="${esc(a.id)}">Reset password</button>`);
        acts.push(`<button class="btn btn-secondary btn-sm" data-cuact="note" data-id="${esc(a.id)}">Note</button>`,
                  `<button class="btn btn-secondary btn-sm" data-cuact="history" data-id="${esc(a.id)}">Activity</button>`);
        return `<tr>
          <td><b>${esc(a.name)}</b><div class="text-muted" style="font-size:12px">${esc(a.email)}</div>${a.company ? `<div class="text-muted" style="font-size:12px">${esc(a.company)}</div>` : ""}
              ${a.admin_note ? `<div style="font-size:12px;margin-top:4px">📝 ${esc(a.admin_note)}</div>` : ""}</td>
          <td><span class="badge-pill ${CU_STATUS[a.status][1]}">${CU_STATUS[a.status][0]}</span>${a.reject_reason ? `<div class="text-muted" style="font-size:11px">${esc(a.reject_reason)}</div>` : ""}</td>
          <td style="white-space:nowrap">${health}</td>
          <td>${w ? fmt(s.mailboxes) : "—"}</td><td>${w ? fmt(s.leads) : "—"}</td>
          <td style="white-space:nowrap">${w ? fmt(s.sent_today) + " / " + fmt(s.sent_month) : "—"}</td>
          <td>${w ? fmt(s.replies) : "—"}</td>
          <td>${w ? (s.gemini_key ? "✅ Added" : '<span class="text-muted">Not yet</span>') : "—"}</td>
          <td style="white-space:nowrap;font-size:12px">${cuWhen(a.last_login_at)}</td>
          <td><div style="display:flex;gap:4px;flex-wrap:wrap">${acts.join("")}</div></td></tr>`;
    }).join("") : `<tr><td colspan="10" class="text-muted" style="text-align:center;padding:18px">${cu.accounts.length ? "No customer matches." : "No customers yet."}</td></tr>`;
}

async function cuLoadActivity(accountId) {
    const pane = document.getElementById("cu-pane-activity");
    pane.innerHTML = '<div class="text-muted">Loading...</div>';
    try {
        const r = await mbxApi("/api/platform/events?limit=300" + (accountId ? "&account_id=" + encodeURIComponent(accountId) : ""));
        const who = accountId ? cu.accounts.find((a) => a.id === accountId) : null;
        pane.innerHTML = (who ? `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px"><b>Activity of ${esc(who.name)}</b><button class="btn btn-secondary btn-sm" data-cuact="history-all">Show everyone</button></div>` : "") +
            (r.events.length ? r.events.map((ev) => `<div class="cu-feed"><time>${cuWhen(ev.at)}</time><div><b>${esc(ev.account_name || ev.account_email || "Super Admin")}</b> ${esc(CU_EVENT[ev.type] || ev.type.replace(/_/g, " "))}
              ${ev.actor && ev.actor !== ev.account_email ? `<span class="text-muted">by ${esc(ev.actor)}</span>` : ""}
              ${ev.detail ? `<div class="text-muted" style="font-size:12px">${esc(ev.detail)}</div>` : ""}</div></div>`).join("") : '<div class="text-muted">Nothing yet.</div>');
    } catch (e) { pane.innerHTML = `<div style="color:var(--color-danger)">${esc(e.message)}</div>`; }
}

// The shared warmup pool across every workspace (Phase 2): who is in, their health, remove / restore.
async function cuLoadPool() {
    const pane = document.getElementById("cu-pane-pool");
    pane.innerHTML = '<div class="glass-card text-muted">Loading...</div>';
    try {
        const r = await mbxApi("/api/platform/pool");
        const owner = (inst) => {
            if (inst === "core") return "Go4Database (our mailboxes)";
            const a = cu.accounts.find((x) => x.workspace && x.workspace.slug === inst);
            return a ? (a.company || a.name) : inst;
        };
        const label = { active: ["In pool", "success"], quarantined: ["Quarantined", "danger"], ineligible: ["Not eligible", "warning"], removed: ["Removed by you", "danger"] };
        const c = r.counts || {};
        pane.innerHTML = `<div class="cu-tiles">${[["In the pool", c.active], ["Quarantined", c.quarantined], ["Not eligible", c.ineligible], ["Pool emails, 7 days", r.sent_7d]]
              .map(([l, n]) => `<div class="glass-card cu-tile"><div class="cu-tile-l">${l}</div><div class="cu-tile-n">${Number(n || 0).toLocaleString("en-IN")}</div></div>`).join("")}</div>
          <p class="text-muted" style="font-size:12px;margin:0 0 10px">Quarantined automatically: ${esc(r.rules.quarantine)}. Trusted (may warm up with our mailboxes): ${esc(r.rules.trusted)}.</p>
          <div class="glass-card" style="padding:0;overflow-x:auto"><table class="leads-table cu-table">
          <thead><tr><th>Customer</th><th>Mailbox</th><th>Status</th><th>Health (7 d)</th><th>In / Spam / Missing</th><th>Joined</th><th></th></tr></thead><tbody>
          ${r.members.length ? r.members.map((m) => { const h = m.health || {}, [lb, cls] = label[m.status] || [m.status, "info"];
            return `<tr><td>${esc(owner(m.instance))}</td><td>${esc(m.email)}<div class="text-muted" style="font-size:11px">${esc(m.provider || "")}</div></td>
              <td><span class="badge-pill ${cls}">${lb}</span>${m.trusted ? ' <span class="badge-pill success">Trusted</span>' : ""}${m.reason ? `<div class="text-muted" style="font-size:11px">${esc(m.reason)}</div>` : ""}</td>
              <td>${h.rate == null ? "—" : Math.round(h.rate * 100) + "%"}</td><td style="white-space:nowrap">${h.inbox || 0} / ${h.spam || 0} / ${h.missing || 0}</td>
              <td style="white-space:nowrap;font-size:12px">${cuWhen(m.joined_at)}</td>
              <td>${m.status === "removed" ? `<button class="btn btn-secondary btn-sm" data-cuact="pool-restore" data-member="${esc(m.member_id)}">Restore</button>`
                   : `<button class="btn btn-secondary btn-sm" style="color:#b42318" data-cuact="pool-remove" data-member="${esc(m.member_id)}">Remove</button>`}</td></tr>`; }).join("")
            : '<tr><td colspan="7" class="text-muted" style="text-align:center;padding:18px">No mailbox has joined the pool yet. Mailboxes join when warmup is ON in their workspace.</td></tr>'}
          </tbody></table></div>`;
    } catch (e) { pane.innerHTML = `<div class="glass-card" style="color:var(--color-danger)">${esc(e.message)}</div>`; }
}

// A small form in the app's dialog style; resolves to the typed text (or "" with no field), null on cancel.
function cuAsk({ title, text, label, ok, danger, input }) {
    return new Promise((resolve) => {
        const dlg = mbxDialog();
        dlg.innerHTML = `<form class="sched-form" method="dialog"><h3>${esc(title)}</h3>${text ? `<p class="sched-sub">${esc(text)}</p>` : ""}
            ${input === false ? "" : `<label style="font-size:12px;font-weight:600" for="cu-ask-in">${esc(label || "")}</label>
            <textarea id="cu-ask-in" class="form-control" rows="3">${esc(typeof input === "string" ? input : "")}</textarea>`}
            <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px"><button type="button" class="btn btn-secondary btn-sm" id="cu-ask-no">Cancel</button>
            <button type="button" class="btn btn-primary btn-sm" id="cu-ask-ok" ${danger ? 'style="background:#b42318;border-color:#b42318"' : ""}>${esc(ok)}</button></div></form>`;
        if (!dlg.open) dlg.showModal();
        const done = (v) => { dlg.close(); resolve(v); };
        dlg.querySelector("#cu-ask-no").onclick = () => done(null);
        dlg.querySelector("#cu-ask-ok").onclick = () => done(input === false ? "" : dlg.querySelector("#cu-ask-in").value);
    });
}

async function cuResetDialog(a) {
    const dlg = mbxDialog();
    dlg.innerHTML = `<div class="sched-form"><h3>Reset password for ${esc(a.name)}</h3>
        <p class="sched-sub">They get a link where they choose a new password themselves (you never see it). It works for 24 hours; their old password keeps working until they use it.</p>
        <label style="display:flex;gap:8px;font-size:13px;align-items:center" title="${cu.mailOn ? "" : "No system mailbox is set yet"}"><input type="checkbox" id="cu-rs-email" ${cu.mailOn ? "checked" : "disabled"}> Email the link to them</label>
        <div id="cu-rs-out" style="margin-top:10px"></div>
        <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px"><button type="button" class="btn btn-secondary btn-sm" id="cu-rs-close">Close</button>
        <button type="button" class="btn btn-primary btn-sm" id="cu-rs-go">Create reset link</button></div></div>`;
    if (!dlg.open) dlg.showModal();
    dlg.querySelector("#cu-rs-close").onclick = () => dlg.close();
    dlg.querySelector("#cu-rs-go").onclick = async (ev) => {
        ev.target.disabled = true;
        const out = dlg.querySelector("#cu-rs-out");
        try {
            const r = await mbxApi(`/api/platform/accounts/${a.id}/reset-link`, { method: "POST", body: { email: dlg.querySelector("#cu-rs-email").checked } });
            out.innerHTML = r.emailed ? `<div style="color:#0b7a0b">Sent to ${esc(a.email)}. The link works for 24 hours.</div>`
                : `<p class="sched-sub">Send this link to ${esc(a.name)} (e.g. on WhatsApp). It works once, for 24 hours.</p>
                   <div style="display:flex;gap:6px"><input class="form-control" readonly id="cu-rs-link" value="${esc(r.link)}" style="font-size:12px">
                   <button type="button" class="btn btn-secondary btn-sm" id="cu-rs-copy">Copy</button></div>`;
            const c = dlg.querySelector("#cu-rs-copy");
            if (c) c.onclick = async () => { const i = dlg.querySelector("#cu-rs-link"); i.select();
                try { await navigator.clipboard.writeText(i.value); } catch (e) { document.execCommand && document.execCommand("copy"); }
                c.textContent = "Copied"; };
        } catch (e) { out.innerHTML = `<div style="color:var(--color-danger)">${esc(e.message)}</div>`; ev.target.disabled = false; }
    };
}

async function cuClick(e) {
    const b = e.target.closest("button[data-cuact]");
    if (!b) return;
    const act = b.dataset.cuact, id = b.dataset.id, a = cu.accounts.find((x) => x.id === id) || {};
    const call = (action, body) => mbxApi(`/api/platform/accounts/${id}/${action}`, { method: "POST", body: body || {} });
    try {
        if (act === "history-all") { cuLoadActivity(); return; }
        if (act === "pool-remove" || act === "pool-restore") {
            const pm = b.dataset.member;
            if (act === "pool-remove" && await cuAsk({ title: "Take this mailbox out of the pool?", text: "It keeps warming up inside its own workspace; other pool mailboxes stop exchanging warmup with it until you restore it.", ok: "Remove", danger: true, input: false }) === null) return;
            await mbxApi(`/api/platform/pool/${pm}/${act.slice(5)}`, { method: "POST" });
            cuLoadPool(); return;
        }
        if (act === "history") { cuPane("activity"); cuLoadActivity(id); return; }
        if (act === "resetpw") { cuResetDialog(a); return; }
        if (act === "open") { const r = await call("open"); window.open(r.url, "_blank", "noopener"); return; }
        if (act === "approve") {
            if (await cuAsk({ title: `Approve ${a.name}?`, text: `A workspace is created for ${a.email} and they're told it's ready. They log in with the password they chose.`, ok: "Approve", input: false }) === null) return;
            b.disabled = true; b.textContent = "Creating workspace...";
            await call("approve");
        } else if (act === "reject") {
            const reason = await cuAsk({ title: `Reject ${a.name}?`, text: "They get an email saying the account wasn't approved.", label: "Reason (optional, included in the email)", ok: "Reject", danger: true });
            if (reason === null) return;
            await call("reject", { reason });
        } else if (act === "suspend") {
            const reason = await cuAsk({ title: `Suspend ${a.name}?`, text: "Their workspace stops (campaigns, warmup, replies) and they can't log in until you resume it.", label: "Reason (for your records)", ok: "Suspend", danger: true });
            if (reason === null) return;
            await call("suspend", { reason });
        } else if (act === "resume") {
            await call("resume");
        } else if (act === "note") {
            const note = await cuAsk({ title: `Note about ${a.name}`, label: "Only admins see this", ok: "Save", input: a.admin_note || "" });
            if (note === null) return;
            await call("note", { note });
        }
        await renderCustomers();
    } catch (err) { alert(err.message); renderCustomers(); }
}

function mailboxRow(a, relay) {
    const t = mbx.tests[a.id] || {};
    const latest = ["smtp", "receive", "send", "tracking"].map((k) => t[k] ? { k, ...t[k] } : null).filter(Boolean)
        .sort((x, y) => (y.at || "").localeCompare(x.at || ""))[0];
    const ev = a.events_30d || {};
    const trk = relay ? `<td style="font-size:12px">${a.tracking_ready
        ? `${ev.delivered || 0} delivered · ${ev.opened || 0} opens<br><span style="color:#b42318">${ev.hard_bounce || 0} hard</span> · ${ev.soft_bounce || 0} soft · ${(ev.spam || 0) + (ev.unsubscribe || 0)} spam/unsub`
        : '<span class="text-muted">No API key</span>'}</td>` : "";
    return `<tr data-prov="${esc(a.provider)}">
      <td class="mbx-sel-col">${a.is_primary ? "" : `<input type="checkbox" class="mbx-sel" data-id="${esc(a.id)}" aria-label="Select ${esc(a.email || "")}">`}</td>
      <td><b>${esc(a.name || "")}</b> ${a.is_primary ? '<span class="badge-pill info">Primary</span>' : ""}
          ${a.oauth_connected ? `<span class="badge-pill success" title="Connected with ${a.oauth_provider === "microsoft" ? "Microsoft" : "Google"} sign-in: no app password">Signed in · ${a.oauth_provider === "microsoft" ? "Microsoft" : "Google"}</span>` : ""}
          <div class="text-muted" style="font-size:12px">${esc(a.email || "")}${a.smtp_user && a.smtp_user !== a.email ? " · login " + esc(a.smtp_user) : ""}</div>
          <div class="text-muted" style="font-size:11px">${esc(a.smtp_server || "")}:${esc(a.smtp_port || "")}</div></td>
      <td>${a.is_primary ? esc(a.daily_cap) : `<input type="number" min="1" class="form-control" style="width:72px;padding:4px 6px;font-size:12px" data-cap="${esc(a.id)}" value="${esc(a.daily_cap || 50)}">`}<span class="text-muted" style="font-size:11px">/day</span></td>
      <td style="font-size:12px">${routingText(a)}</td>
      <td>${testBadge(t.smtp, "Login")} ${testBadge(t.send, "Send")} ${testBadge(t.receive, "Receive")} ${relay ? testBadge(t.tracking, "Tracking") : ""}
          ${a.health_check && WN_STATUS[a.health_check.status] ? `<span class="mbx-badge wn-${WN_STATUS[a.health_check.status].cls}" title="Spam check ${esc(ago(a.health_check.started_at))}">Spam check: ${esc(WN_STATUS[a.health_check.status].label)}</span>` : ""}
          ${a.warmup_health != null ? `<span class="mbx-badge ${a.warmup_health >= 90 ? "ok" : a.warmup_health >= 75 ? "" : "bad"}" title="Share of its warmup emails that landed in the inbox (7 days)">Warmup health ${a.warmup_health}%</span>` : ""}
          ${latest ? `<div class="mbx-test-msg ${latest.ok ? "" : "bad"}">${esc(latest.message)} <span class="text-muted">· ${esc(ago(latest.at))}</span></div>` : ""}</td>
      ${trk}
      <td>${a.is_primary ? '<span class="text-muted" style="font-size:12px">always</span>' :
        `<label class="toggle-switch-label" style="display:inline-flex"><input type="checkbox" data-active="${esc(a.id)}" ${a.is_active ? "checked" : ""}><span class="toggle-switch-slider"></span></label>`}</td>
      <td class="mbx-actions">
        ${a.receive_only ? "" : `<button class="btn btn-secondary btn-sm" data-act="smtp" data-id="${esc(a.id)}">Test login</button>
        <button class="btn btn-secondary btn-sm" data-act="send" data-id="${esc(a.id)}">Send test</button>`}
        <button class="btn btn-secondary btn-sm" data-act="receive" data-id="${esc(a.id)}">Test receive</button>
        ${a.provider === "zoho" && !a.is_primary ? (a.zoho_api_connected
            ? `<button class="btn btn-secondary btn-sm" data-act="zoho-off" data-id="${esc(a.id)}" title="Replies are read through the Zoho Mail API. Click to disconnect.">Zoho API ✓</button>`
            : `<button class="btn btn-secondary btn-sm" data-act="zoho-api" data-id="${esc(a.id)}" title="Read this mailbox's replies through the Zoho Mail API (no IMAP needed)">Connect Zoho API</button>`) : ""}
        ${relay ? `<button class="btn btn-secondary btn-sm" data-act="tracking" data-id="${esc(a.id)}">Test tracking</button>` : ""}
        <button class="btn btn-secondary btn-sm" data-act="edit" data-id="${esc(a.id)}">Edit</button>
        ${a.is_primary ? "" : `<button class="btn btn-secondary btn-sm" style="color:#b42318" data-act="delete" data-id="${esc(a.id)}">Delete</button>`}
      </td></tr>`;
}

async function mailboxAction(act, id, btn) {
    if (act === "edit") {
        if (id === "primary") { document.getElementById("nav-settings").click(); return; }
        return openMailboxForm(id);
    }
    if (act === "delete") return openRemoveMailboxes({ ids: [id] });
    if (act === "zoho-api") return openZohoApiDialog(id);
    if (act === "zoho-off") {
        if (!confirm("Stop reading this mailbox through the Zoho Mail API? Replies are then only read if IMAP works.")) return;
        await mbxApi(`/api/mailboxes/${encodeURIComponent(id)}/zoho-api`, { method: "DELETE" }).catch((e) => alert(e.message));
        return renderMailboxesTab();
    }
    let body = {};
    if (act === "send") {
        const to = prompt("Send a test email to which address?", (state.currentUser && state.currentUser.email) || "");
        if (!to) return;
        body = { to };
    }
    const label = btn.textContent;
    btn.disabled = true; btn.textContent = "Testing…";
    try { await mbxApi(`/api/mailboxes/${encodeURIComponent(id)}/test/${act}`, { method: "POST", body }); }
    catch (e) { alert(e.message); }
    btn.disabled = false; btn.textContent = label;
    renderMailboxesTab();
}

const ZOHO_SCOPES = "ZohoMail.accounts.READ,ZohoMail.folders.READ,ZohoMail.messages.READ";

function openZohoApiDialog(id) {
    const a = (mbx.boxes || []).find((x) => x.id === id) || { email: id, smtp_server: "" };
    const dc = ((a.smtp_server || "").match(/zoho\.([a-z.]+)$/) || [, "in"])[1];
    const old = document.getElementById("zoho-api-dialog");
    if (old) old.remove();
    const d = document.createElement("div");
    d.id = "zoho-api-dialog";
    d.style.cssText = "position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:9999;display:flex;align-items:center;justify-content:center;padding:16px";
    d.innerHTML = `<div class="glass-card" style="max-width:560px;width:100%;max-height:90vh;overflow:auto">
      <h3 style="margin-top:0">Read ${esc(a.email)} with the Zoho Mail API</h3>
      <p class="text-muted" style="font-size:13px">For Zoho mailboxes where IMAP is switched off. Do this once per mailbox:</p>
      <ol style="font-size:13px;line-height:1.6;padding-left:18px">
        <li>Open <a href="https://api-console.zoho.${esc(dc)}/" target="_blank" rel="noopener">api-console.zoho.${esc(dc)}</a> and <b>sign in as ${esc(a.email)}</b> (not the admin).</li>
        <li>Add Client → <b>Self Client</b> → Create. Copy the <b>Client ID</b> and <b>Client Secret</b> (Client Secret tab).</li>
        <li>Generate Code tab → Scope: <code style="user-select:all;word-break:break-all">${ZOHO_SCOPES}</code><br>Time duration: <b>10 minutes</b>, any description → Create. Copy the code.</li>
        <li>Paste all three below and click Connect straight away (the code expires).</li>
      </ol>
      <div class="form-group mb-2"><label>Client ID</label><input id="zapi-id" class="form-control" autocomplete="off"></div>
      <div class="form-group mb-2"><label>Client Secret</label><input id="zapi-secret" class="form-control" type="password" autocomplete="off"></div>
      <div class="form-group mb-2"><label>Generated code</label><input id="zapi-code" class="form-control" autocomplete="off"></div>
      <div id="zapi-msg" style="font-size:13px;min-height:18px;margin:6px 0"></div>
      <div style="display:flex;gap:8px;justify-content:flex-end">
        <button class="btn btn-secondary btn-sm" id="zapi-cancel">Cancel</button>
        <button class="btn btn-primary btn-sm" id="zapi-go">Connect</button></div></div>`;
    document.body.appendChild(d);
    d.querySelector("#zapi-cancel").addEventListener("click", () => d.remove());
    d.querySelector("#zapi-go").addEventListener("click", async (ev) => {
        const msg = d.querySelector("#zapi-msg"), btn = ev.target;
        const body = { client_id: d.querySelector("#zapi-id").value.trim(), client_secret: d.querySelector("#zapi-secret").value.trim(),
                       code: d.querySelector("#zapi-code").value.trim() };
        if (!body.client_id || !body.client_secret || !body.code) { msg.textContent = "Fill in all three fields."; return; }
        btn.disabled = true; btn.textContent = "Connecting…"; msg.textContent = "";
        try {
            const r = await mbxApi(`/api/mailboxes/${encodeURIComponent(id)}/zoho-api`, { method: "POST", body });
            msg.style.color = ""; msg.textContent = "Connected. " + ((r.test && r.test.message) || "");
            setTimeout(() => { d.remove(); renderMailboxesTab(); }, 1800);
        } catch (e) {
            msg.style.color = "#b42318"; msg.textContent = e.message;
            btn.disabled = false; btn.textContent = "Connect";
        }
    });
}

async function updateMailbox(id, changes) {
    const accounts = (await mbxApi("/api/settings")).sender_accounts || [];
    const acc = accounts.find((a) => (a.id || a.smtp_user) === id);
    if (!acc) return;
    Object.assign(acc, changes);
    await mbxApi("/api/settings", { method: "POST", body: { sender_accounts: accounts } });
    renderMailboxesTab();
}

function pollTestAll() {
    const tick = async () => {
        const d = await mbxApi("/api/mailboxes").catch(() => null);
        if (!d) return;
        renderTestAllStatus(d.test_all);
        if (d.test_all.running) setTimeout(tick, 2500); else renderMailboxesTab();
    };
    tick();
}

function renderTestAllStatus(s) {
    const el = document.getElementById("mbx-testall-status");
    if (!el || !s) return;
    el.textContent = s.running ? `Testing ${s.done} of ${s.total} mailboxes…` : (s.finished_at ? `All tested ${ago(s.finished_at)}` : "");
}

function openMailboxForm(id) {
    const card = document.getElementById("mbx-form-card");
    const a = id ? mbx.boxes.find((x) => x.id === id) : null;
    mbx.editing = id;
    mbx.provider = a ? a.provider : "google";
    const provButtons = MBX_ORDER.map((p) => `<button type="button" class="mbx-prov ${p === mbx.provider ? "active" : ""}" data-prov="${p}">${esc((mbx.providers.find((x) => x.id === p) || {}).label || p)}</button>`).join("");
    const v = (k, d = "") => esc(a && a[k] != null ? a[k] : d);
    card.style.display = "";
    card.innerHTML = `<h3>${a ? "Edit mailbox" : "Add mailbox"}</h3>
      <div class="mbx-provs">${provButtons}</div>
      <p class="text-muted" style="font-size:12px;margin:8px 0 12px"><span id="mf-tip"></span>
        <a id="mf-help" href="help/mailbox-setup-guide.pdf" target="_blank" rel="noopener" style="white-space:nowrap;font-weight:600;margin-left:4px">📄 Setup help (PDF)</a></p>
      <div class="mbx-grid">
        <div><label>Sender name</label><input id="mf-name" class="form-control" value="${v("name")}"></div>
        <div><label>SMTP username</label><input id="mf-user" class="form-control" value="${v("smtp_user")}" autocomplete="off"></div>
        <div><label>Password / App password / SMTP key</label><input id="mf-pass" type="password" class="form-control" autocomplete="new-password" placeholder="${a && a.has_password ? "saved: leave empty to keep" : ""}"></div>
        <div><label>From address</label><input id="mf-from" class="form-control" value="${v("email")}" placeholder="blank = same as username"></div>
        <div><label>SMTP server</label><input id="mf-smtp" class="form-control" value="${v("smtp_server")}"></div>
        <div><label>SMTP port</label><input id="mf-smtp-port" type="number" class="form-control" value="${v("smtp_port", 587)}"></div>
        <div class="mf-imap"><label>IMAP server</label><input id="mf-imap" class="form-control" value="${v("imap_server")}" placeholder="auto"></div>
        <div class="mf-imap"><label>IMAP port</label><input id="mf-imap-port" type="number" class="form-control" value="${v("imap_port", 993)}"></div>
        <div><label>Daily cap</label><input id="mf-cap" type="number" min="1" class="form-control" value="${v("daily_cap", 50)}"></div>
        <div><label>Reply-To mailbox</label><input id="mf-replyto" class="form-control" value="${v("reply_to")}" placeholder="a mailbox added here that receives replies"></div>
        <div class="mf-zoho"><label>Zoho region</label><select id="mf-zoho-region" class="form-control">${(() => { const cur = ((a && a.smtp_server || "").match(/zoho\.([a-z.]+)$/) || [, "in"])[1]; return [["in", ".in (India - your Zoho accounts)"], ["com", ".com"], ["eu", ".eu"]].map(([k, l]) => `<option value="${k}" ${k === cur ? "selected" : ""}>${l}</option>`).join(""); })()}</select></div>
        <div style="display:flex;align-items:center;gap:8px"><input type="checkbox" id="mf-recv" style="width:auto" ${a && a.receive_only ? "checked" : ""}><label for="mf-recv" style="margin:0">Receive-only (only reads replies, never sends)</label></div>
      </div>
      <div class="mf-track" style="margin-top:14px"><h4 style="margin:0 0 6px">Tracking API</h4><div class="mbx-grid">
        <div class="mf-key"><label>API key</label><input id="mf-key" type="password" class="form-control" autocomplete="new-password" placeholder="${a && a.has_tracking_key ? "saved: leave empty to keep" : ""}"></div>
        <div class="mf-mg"><label>Mailgun sending domain</label><input id="mf-mg-domain" class="form-control" value="${v("tracking_domain")}" placeholder="mg.example.com"></div>
        <div class="mf-mg"><label>Mailgun region</label><select id="mf-mg-region" class="form-control"><option value="us">US</option><option value="eu" ${a && a.tracking_region === "eu" ? "selected" : ""}>EU</option></select></div>
        <div class="mf-ses"><label>AWS access key ID</label><input id="mf-aws-id" class="form-control" value="${v("aws_access_key_id")}"></div>
        <div class="mf-ses"><label>AWS secret access key</label><input id="mf-aws-secret" type="password" class="form-control" autocomplete="new-password" placeholder="${a && a.has_tracking_key ? "saved: leave empty to keep" : ""}"></div>
        <div class="mf-ses"><label>AWS region</label><input id="mf-aws-region" class="form-control" value="${v("aws_region", "us-east-1")}"></div>
      </div></div>
      <div style="display:flex;gap:8px;margin-top:14px"><button class="btn btn-primary" id="mf-save" type="button">${a ? "Save changes" : "Add mailbox"}</button>
        <button class="btn btn-secondary" id="mf-cancel" type="button">Cancel</button><span class="text-muted" id="mf-msg" style="font-size:12px;align-self:center"></span></div>`;
    card.querySelectorAll(".mbx-prov").forEach((b) => b.addEventListener("click", () => { mbx.provider = b.dataset.prov; applyProviderPreset(!a); }));
    document.getElementById("mf-zoho-region").addEventListener("change", () => applyProviderPreset(true));
    document.getElementById("mf-aws-region").addEventListener("change", () => { if (mbx.provider === "ses") document.getElementById("mf-smtp").value = `email-smtp.${document.getElementById("mf-aws-region").value.trim()}.amazonaws.com`; });
    document.getElementById("mf-mg-region").addEventListener("change", () => { if (mbx.provider === "mailgun") document.getElementById("mf-smtp").value = document.getElementById("mf-mg-region").value === "eu" ? "smtp.eu.mailgun.org" : "smtp.mailgun.org"; });
    document.getElementById("mf-cancel").addEventListener("click", () => { card.style.display = "none"; });
    document.getElementById("mf-save").addEventListener("click", saveMailboxForm);
    applyProviderPreset(!a);
    card.scrollIntoView({ behavior: "smooth", block: "start" });
}

function applyProviderPreset(fillServers) {
    const p = mbx.provider, pre = MBX_PRESETS[p] || MBX_PRESETS.other;
    document.querySelectorAll(".mbx-prov").forEach((b) => b.classList.toggle("active", b.dataset.prov === p));
    document.getElementById("mf-tip").textContent = pre.tip || "";
    // the setup guide opens at this provider's page
    const helpPage = { google: 2, zoho: 3, microsoft: 5, smtp2go: 6, sendgrid: 6, brevo: 6, mailgun: 6, ses: 6 }[p] || 1;
    const help = document.getElementById("mf-help");
    if (help) help.href = `help/mailbox-setup-guide.pdf?v=1#page=${helpPage}`;
    const show = (sel, on) => document.querySelectorAll(sel).forEach((el) => { el.style.display = on ? "" : "none"; });
    show(".mf-imap", !pre.relay);
    show(".mf-zoho", p === "zoho");
    show(".mf-track", !!pre.relay);
    show(".mf-key", pre.relay && p !== "ses");
    show(".mf-mg", p === "mailgun");
    show(".mf-ses", p === "ses");
    if (!fillServers) return;
    let smtp = pre.smtp_server, imap = pre.imap_server;
    if (p === "zoho") { const r = document.getElementById("mf-zoho-region").value; smtp = `smtp.zoho.${r}`; imap = `imap.zoho.${r}`; }
    if (p === "ses") smtp = `email-smtp.${document.getElementById("mf-aws-region").value.trim() || "us-east-1"}.amazonaws.com`;
    document.getElementById("mf-smtp").value = smtp;
    document.getElementById("mf-smtp-port").value = pre.smtp_port;
    document.getElementById("mf-imap").value = imap;
    document.getElementById("mf-imap-port").value = pre.imap_port;
    if (pre.smtp_user && !document.getElementById("mf-user").value) document.getElementById("mf-user").value = pre.smtp_user;
}

async function saveMailboxForm() {
    const g = (id) => document.getElementById(id).value.trim();
    const msg = document.getElementById("mf-msg");
    const p = mbx.provider, pre = MBX_PRESETS[p] || {};
    if (!g("mf-name") || !g("mf-user")) { msg.textContent = "Sender name and SMTP username are required."; return; }
    const accounts = (await mbxApi("/api/settings")).sender_accounts || [];
    const existing = mbx.editing ? accounts.find((x) => (x.id || x.smtp_user) === mbx.editing) : null;
    if (!existing && !g("mf-pass")) { msg.textContent = "Enter the password."; return; }
    const acc = Object.assign(existing || { id: "rot_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7), is_active: true }, {
        provider: p, name: g("mf-name"), smtp_user: g("mf-user"), email: g("mf-from") || g("mf-user"),
        smtp_server: g("mf-smtp"), smtp_port: parseInt(g("mf-smtp-port"), 10) || 587,
        imap_server: pre.relay ? "" : g("mf-imap"), imap_port: parseInt(g("mf-imap-port"), 10) || 993,
        daily_cap: parseInt(g("mf-cap"), 10) || 50, reply_to: g("mf-replyto"), receive_only: document.getElementById("mf-recv").checked,
        tracking_domain: g("mf-mg-domain"), tracking_region: document.getElementById("mf-mg-region").value,
        aws_access_key_id: g("mf-aws-id"), aws_region: g("mf-aws-region"),
    });
    acc.smtp_password = g("mf-pass") || (existing ? (existing.smtp_password || SECRET) : "");
    acc.tracking_api_key = g("mf-key") || (existing ? (existing.tracking_api_key || "") : "");
    acc.aws_secret_access_key = g("mf-aws-secret") || (existing ? (existing.aws_secret_access_key || "") : "");
    if (!existing) accounts.push(acc);
    msg.textContent = "Saving…";
    try {
        await mbxApi("/api/settings", { method: "POST", body: { sender_accounts: accounts } });
        document.getElementById("mbx-form-card").style.display = "none";
        await renderMailboxesTab();
        // check the new / changed mailbox straight away
        mbxApi(`/api/mailboxes/${encodeURIComponent(acc.id)}/test/smtp`, { method: "POST" }).then(renderMailboxesTab).catch(() => {});
    } catch (e) { msg.textContent = e.message; }
}

// ---------------- Tracking ----------------
const EVENT_LABELS = { delivered: "Delivered", opened: "Opened", clicked: "Clicked", hard_bounce: "Hard bounce", soft_bounce: "Soft bounce",
    spam: "Spam complaint", unsubscribe: "Unsubscribed", rejected: "Rejected", deferred: "Deferred" };
const EVENT_CLASS = { delivered: "success", opened: "success", clicked: "success", hard_bounce: "danger", rejected: "danger",
    spam: "danger", soft_bounce: "warning", unsubscribe: "warning", deferred: "warning" };

async function loadTracking() {
    initMailboxesTab();
    loadTrackingReport();
    const wrap = document.getElementById("trk-accounts");
    if (!wrap.innerHTML.trim()) wrap.innerHTML = '<p class="text-muted">Loading numbers from your relays…</p>';
    try {
        const d = await mbxApi("/api/tracking/overview");
        renderSyncStatus(d.sync);
        wrap.innerHTML = d.accounts.map(trackingCard).join("") ||
            '<p class="text-muted">No relay mailboxes (SMTP2GO, SendGrid, Brevo, Mailgun, Amazon SES) yet. Google / Microsoft / Zoho mailboxes have no delivery-tracking API.</p>';
        wrap.querySelectorAll("[data-trk-edit]").forEach((b) => b.addEventListener("click", async () => {
            document.querySelector('.mbx-subtab[data-mbx="boxes"]').click();
            await renderMailboxesTab(); openMailboxForm(b.dataset.trkEdit);
        }));
    } catch (e) { wrap.innerHTML = `<p class="text-muted">${esc(e.message)}</p>`; }
    loadTrackingEvents();
}

function stat(n, label, cls = "") {
    return `<div class="mbx-stat ${cls}"><div class="n">${n == null ? "–" : esc(n)}</div><div class="l">${esc(label)}</div></div>`;
}

function trackingCard(r) {
    const a = r.mailbox, s = r.summary ? Object.assign({}, r.summary) : null;
    const lc = r.local_counts || {};
    if (s) {   // numbers the provider's summary lacks come from the synced events
        if (s.delivered == null && lc.delivered != null) s.delivered = lc.delivered;
        if (s.opens == null && lc.opened != null) s.opens = lc.opened;
        if (s.clicks == null && lc.clicked != null) s.clicks = lc.clicked;
        if (s.soft_bounces == null && lc.soft_bounce != null) s.soft_bounces = lc.soft_bounce;
        if (s.unsubscribes == null && lc.unsubscribe != null) s.unsubscribes = lc.unsubscribe;
    }
    const head = `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><b>${esc(a.provider_label)}</b><span class="text-muted">${esc(a.email)}</span>
        ${s && s.period ? `<span class="text-muted" style="font-size:12px">· ${esc(s.period)}</span>` : ""}</div>`;
    if (!s) return `<div class="mbx-trk-card">${head}<p class="text-muted" style="margin:6px 0 0">${esc(r.error || "")}
        <button class="btn btn-secondary btn-sm" data-trk-edit="${esc(a.id)}">Edit mailbox</button></p></div>`;
    const sent = s.sent || 0, bounces = (s.hard_bounces || 0) + (s.soft_bounces || 0);
    const rate = sent ? (100 * bounces / sent).toFixed(1) + "%" : "–";
    const quota = s.quota_max ? stat(`${s.quota_used} / ${s.quota_max}`, "Quota used") : "";
    const doms = (s.domains || []).map((x) => `<span class="mbx-badge ${x.dkim && x.return_path ? "ok" : "bad"}">${esc(x.domain)}: DKIM ${x.dkim ? "✓" : "✗"} · Return-path ${x.return_path ? "✓" : "✗"}${x.tracking == null ? "" : " · Link tracking " + (x.tracking ? "✓" : "✗")}</span>`).join(" ");
    return `<div class="mbx-trk-card">${head}<div class="mbx-stats">
        ${quota}${stat(s.sent, "Sent")}${stat(s.delivered, "Delivered", "ok")}${stat(s.opens, "Opens", "ok")}${stat(s.clicks, "Clicks", "ok")}
        ${stat(s.hard_bounces, "Hard bounces", s.hard_bounces ? "bad" : "")}${stat(s.soft_bounces, "Soft bounces", s.soft_bounces ? "warn" : "")}
        ${stat(rate, "Bounce rate", sent && bounces / sent > 0.02 ? "bad" : "")}${stat(s.spam, "Spam complaints", s.spam ? "bad" : "")}
        ${stat(s.unsubscribes, "Unsubscribes")}${stat(s.rejects, "Rejected", s.rejects ? "bad" : "")}</div>
        ${doms ? `<div style="margin-top:8px">${doms}</div>` : ""}</div>`;
}

async function loadTrackingEvents() {
    const body = document.getElementById("trk-events-body");
    const q = new URLSearchParams({ days: document.getElementById("trk-days").value, search: document.getElementById("trk-search").value });
    try { mbx.events = await mbxApi("/api/tracking/events?" + q.toString()); }
    catch (e) { body.innerHTML = `<tr><td colspan="7" class="text-muted">${esc(e.message)}</td></tr>`; return; }
    const counts = {};
    mbx.events.forEach((e) => { counts[e.event] = (counts[e.event] || 0) + 1; });
    document.getElementById("trk-chips").innerHTML = [["", "All", mbx.events.length], ...Object.keys(EVENT_LABELS).filter((k) => counts[k]).map((k) => [k, EVENT_LABELS[k], counts[k]])]
        .map(([k, l, n]) => `<button type="button" class="mbx-chip ${mbx.eventFilter === k ? "active" : ""} ${EVENT_CLASS[k] || ""}" data-ev="${k}">${esc(l)} <b>${n}</b></button>`).join("");
    document.querySelectorAll("#trk-chips .mbx-chip").forEach((b) => b.addEventListener("click", () => { mbx.eventFilter = b.dataset.ev; loadTrackingEvents(); }));
    const rows = mbx.events.filter((e) => !mbx.eventFilter || e.event === mbx.eventFilter).slice(0, 500);
    body.innerHTML = rows.map((e) => `<tr><td style="font-size:12px;white-space:nowrap">${esc((e.ts || "").replace("T", " "))}</td>
        <td><span class="badge-pill ${EVENT_CLASS[e.event] || "info"}">${esc(EVENT_LABELS[e.event] || e.event)}</span></td>
        <td>${esc(e.recipient)}</td>
        <td style="font-size:12px">${e.lead_name ? `<b>${esc(e.lead_name)}</b>${e.lead_company ? " · " + esc(e.lead_company) : ""}<br>` : ""}${esc(e.campaign_name || "")}${e.lead_status ? ` <span class="text-muted">(${esc(e.lead_status)})</span>` : ""}</td>
        <td style="font-size:12px">${esc(e.subject || "")}</td><td style="font-size:12px;max-width:320px">${esc(e.detail || "")}</td>
        <td style="font-size:12px">${esc(e.mailbox || "")}</td></tr>`).join("") ||
        '<tr><td colspan="7" class="text-muted" style="padding:16px">No events in this period. Press <b>Sync now</b> to fetch the latest.</td></tr>';
}

function renderSyncStatus(s) {
    const el = document.getElementById("trk-sync-status");
    if (!el || !s) return;
    const errs = Object.entries(s.errors || {}).map(([k, v]) => `${k}: ${v}`).join(" · ");
    el.textContent = s.running ? "Syncing…" : (s.last_finished ? `Last synced ${ago(s.last_finished)}: ${s.new_events} new events, ${s.leads_stopped} leads stopped` : "Not synced yet");
    if (errs) el.textContent += " · " + errs;
}

function pollTrackingSync() {
    const tick = async () => {
        const s = await mbxApi("/api/tracking/status").catch(() => null);
        if (!s) return;
        renderSyncStatus(s);
        if (s.running) setTimeout(tick, 2000); else loadTracking();
    };
    tick();
}

// ---------------- Replies: Check now ----------------
function renderReplyCheckStatus(s) {
    const el = document.getElementById("lbl-replies-check");
    const btn = document.getElementById("btn-replies-check-now");
    if (!el || !s) return;
    if (btn) { btn.disabled = !!s.running; btn.textContent = s.running ? "Checking…" : "Check now"; }
    el.textContent = s.running ? "Reading every inbox…" : (s.last_finished
        ? `Last checked ${ago(s.last_finished)}: ${s.last_found || 0} new repl${(s.last_found || 0) === 1 ? "y" : "ies"} / bounces` : "");
    if (s.error) el.textContent += " · " + s.error;
}

(function initReplyCheckNow() {
    const btn = document.getElementById("btn-replies-check-now");
    if (!btn) return;
    const poll = async () => {
        const s = await mbxApi("/api/replies/check-status").catch(() => null);
        if (!s) return;
        renderReplyCheckStatus(s);
        if (s.running) setTimeout(poll, 2500);
        else if (poll.waiting) {
            poll.waiting = false;
            if (typeof fetchState === "function") { try { await fetchState(); } catch (e) {} }
            if (typeof renderRepliesTable === "function") renderRepliesTable();
        }
    };
    btn.addEventListener("click", async () => {
        try {
            const r = await mbxApi("/api/replies/check-now", { method: "POST" });
            poll.waiting = true;
            renderReplyCheckStatus(r.state || { running: true });
            setTimeout(poll, 1500);
        } catch (e) { alert(e.message); }
    });
    document.getElementById("nav-replies") && document.getElementById("nav-replies").addEventListener("click", poll);
})();


// ===========================================================================
// Warmup tab: mailbox-to-mailbox warmup network + per-mailbox health checks
// ===========================================================================
const WN_STATUS = {
    healthy: { label: "Healthy", cls: "good", icon: "✓" }, warning: { label: "Warning", cls: "warn", icon: "!" },
    in_spam: { label: "In spam", cls: "bad", icon: "✗" }, not_working: { label: "Not working", cls: "bad", icon: "✗" },
};
const wn = { data: null, detail: null, polling: false };

function wnHealthCell(h) {
    if (h == null) return '<span class="text-muted" style="font-size:12px">Not enough data yet</span>';
    const cls = h >= 90 ? "good" : h >= 75 ? "warn" : "bad";
    const label = h >= 90 ? "Good" : h >= 75 ? "Fair" : "Poor";
    return `<div class="wn-health"><div class="wn-bar"><div class="wn-bar-fill ${cls}" style="width:${Math.max(4, h)}%"></div></div>
        <span class="wn-health-txt">${h}% <span class="text-muted">${label}</span></span></div>`;
}

function wnCheckBadge(c) {
    if (!c || !c.status) return '<span class="mbx-badge" title="No health check yet">Not checked</span>';
    const s = WN_STATUS[c.status] || { label: c.status, cls: "", icon: "" };
    return `<span class="mbx-badge wn-${s.cls}" title="${esc((c.reasons || []).join(" · "))}">${s.icon} ${esc(s.label)}</span>
        <div class="text-muted" style="font-size:11px">${esc(ago(c.started_at))}</div>`;
}

async function renderWarmupNetwork(silent) {
    initWarmupNetwork();
    let d;
    try { d = await mbxApi("/api/warmup/overview"); } catch (e) { if (!silent) document.getElementById("wn-sections").innerHTML = `<p class="text-muted">${esc(e.message)}</p>`; return; }
    wn.data = d;
    const s = d.settings, t = d.totals, st = d.state;
    const on = !!s.master_enabled;
    document.getElementById("wn-master").checked = on;
    document.getElementById("wn-master-label").textContent = on ? "Warmup is ON" : "Warmup is OFF";
    const sender = on ? (st.sender === "running" ? "sending through the day" : st.sender) : "off";
    document.getElementById("wn-status-line").textContent =
        `Now ${d.local_time} (${s.timezone}) · sender: ${sender} · engagement: ${st.engage.running ? "running…" : (st.engage.last_finished ? "last run " + ago(st.engage.last_finished) : "not run yet")}`;
    const warming = d.mailboxes.filter((m) => m.enabled).length;
    document.getElementById("wn-tiles").innerHTML = [
        stat(warming, "Mailboxes warming"), stat(t.sent_today, "Warmup emails today"),
        stat(t.inbox_rate == null ? "–" : t.inbox_rate + "%", "Inbox placement (7 d)", t.inbox_rate == null ? "" : t.inbox_rate >= 90 ? "ok" : t.inbox_rate >= 75 ? "warn" : "bad"),
        stat(t.rescued, "Saved from spam (7 d)", "ok"), stat(t.replies, "Replies (7 d)"), stat(t.missing, "Missing (7 d)", t.missing ? "warn" : ""),
    ].join("");
    const ck = st.check, banner = document.getElementById("wn-check-banner");
    banner.style.display = ck.running ? "" : "none";
    if (ck.running) banner.innerHTML = `<b>Health check running</b>: ${esc(ck.phase)} · ${ck.done} of ${ck.total} done. Test emails need a couple of minutes to arrive.`;
    document.getElementById("btn-wn-check-all").disabled = ck.running;
    if (!document.getElementById("wn-window-start").dataset.filled) {
        document.getElementById("wn-window-start").value = s.window_start;
        document.getElementById("wn-window-end").value = s.window_end;
        document.getElementById("wn-timezone").value = s.timezone;
        document.getElementById("wn-weekend").value = String(s.weekend_factor);
        document.getElementById("wn-seeds").value = (s.seeds || []).map((sd) => sd.email + (sd.has_password ? " | (saved)" : "")
            + (sd.imap_server && !/gmail|yahoo|aol|me\.com|zoho|gmx|office365/.test(sd.imap_server) ? " | " + sd.imap_server : "")).join("\n");
        document.getElementById("wn-window-start").dataset.filled = "1";
        if (d.pool && d.pool.configured) {   // part of the email platform: the shared warmup pool
            document.getElementById("wn-pool-settings").style.display = "";
            document.getElementById("wn-pool-on").checked = s.pool_enabled !== false;
            document.getElementById("wn-pool-share").value = String(s.pool_share || 50);
        }
    }
    if (d.pool && d.pool.configured) {
        const p = d.pool, inPool = d.mailboxes.filter((m) => m.pool && m.pool.status === "active").length;
        document.getElementById("wn-pool-status").textContent = !p.joined ? (s.master_enabled ? "Not joined." : "Starts when warmup is ON.")
            : `${inPool} of your mailboxes in the pool · ${p.directory_size} pool mailboxes to warm up with` +
              (p.last_sync ? ` · last sync ${ago(p.last_sync)}` : " · first sync within 2 minutes") + (p.last_error ? ` · problem: ${p.last_error}` : "");
    }
    document.getElementById("wn-tag").textContent = s.tag;
    const order = ["google", "zoho", "microsoft", "other", "smtp2go", "sendgrid", "brevo", "mailgun", "ses"];
    document.getElementById("wn-sections").innerHTML = order.map((prov) => {
        const rows = d.mailboxes.filter((m) => m.provider === prov);
        if (!rows.length) return "";
        return `<div class="wn-group"><div class="mbx-section-head"><b>${esc(rows[0].provider_label)}</b>
            <span class="badge-pill info">${rows.length}</span><span class="text-muted" style="font-size:12px">${esc(rows[0].role_label)}</span></div>
          <div class="leads-table-container"><table class="leads-table">
          <thead><tr><th>Mailbox</th><th>Warmup</th><th>Today</th><th>Health (7 d)</th><th>Inbox / Spam / Missing</th><th>Spam check</th><th class="actions-col"></th></tr></thead>
          <tbody>${rows.map(wnRow).join("")}</tbody></table></div></div>`;
    }).join("");
    document.querySelectorAll("#wn-sections input[data-wn-toggle]").forEach((el) => el.addEventListener("change", async () => {
        await mbxApi(`/api/warmup/mailboxes/${encodeURIComponent(el.dataset.wnToggle)}`, { method: "POST", body: { enabled: el.checked } });
        renderWarmupNetwork(true);
    }));
    document.querySelectorAll("#wn-sections [data-wn-act]").forEach((b) => b.addEventListener("click", () => wnAction(b.dataset.wnAct, b.dataset.id, b)));
    if (wn.detail) wnShowDetail(wn.detail, true);
    if ((ck.running || st.engage.running) && !wn.polling) {
        wn.polling = true;
        setTimeout(() => { wn.polling = false; if (document.getElementById("tab-warmup").classList.contains("active")) renderWarmupNetwork(true); }, 5000);
    }
}

function wnRow(m) {
    const excluded = m.role === "excluded" || m.role === "no_login";
    const problem = m.paused_reason || m.engage_error || m.last_error;
    const pl = m.pool;
    const poolBadge = !pl ? "" : pl.status === "active"
        ? `<span class="badge-pill ${pl.trusted ? "success" : "info"}" title="${pl.trusted ? "Trusted: may warm up with core mailboxes" : "In the shared warmup pool"}">Pool${pl.trusted ? " · trusted" : ""}</span>`
        : `<span class="badge-pill ${pl.status === "ineligible" ? "warning" : "danger"}" title="${esc(pl.reason || "")}">${pl.status === "ineligible" ? "Not in pool" : pl.status === "quarantined" ? "Pool: quarantined" : "Pool: removed"}</span>`;
    return `<tr>
      <td><b>${esc(m.name || "")}</b> ${poolBadge}<div class="text-muted" style="font-size:12px">${esc(m.email || "")}</div>
          ${pl && pl.status !== "active" && pl.reason ? `<div class="text-muted" style="font-size:11px">${esc(pl.reason)}</div>` : ""}
          ${problem ? `<div class="mbx-test-msg bad">${esc(m.paused_reason ? "Paused: " + m.paused_reason : problem)}</div>` : ""}</td>
      <td>${excluded ? `<span class="text-muted" style="font-size:12px">${m.role === "no_login" ? "No login saved: not warmed" : "Relay: not warmed"}</span>` :
        `<label class="toggle-switch-label" style="display:inline-flex"><input type="checkbox" data-wn-toggle="${esc(m.id)}" ${m.enabled ? "checked" : ""}><span class="toggle-switch-slider"></span></label>
         <div class="text-muted" style="font-size:11px">${m.role === "send_only" ? "sends only" : m.role === "receive_only" ? "receives only" : "Day " + esc(m.ramp_day)}</div>`}</td>
      <td style="font-size:12px">${m.enabled && m.role !== "receive_only" ? `${m.sent_today} / ${m.target_today}<div class="text-muted">max ${esc(m.max_daily)}/day</div>` : "–"}</td>
      <td>${wnHealthCell(m.health)}</td>
      <td style="font-size:12px"><span style="color:#0b7a0b">${m.inbox}</span> / <span style="color:#b42318">${m.spam}</span> / <span style="color:#a15c07">${m.missing}</span>
          ${m.rescued ? `<div class="text-muted">${m.rescued} saved from spam</div>` : ""}</td>
      <td>${excluded ? "" : wnCheckBadge(m.check)}</td>
      <td class="mbx-actions">${excluded || m.role === "receive_only" ? "" : `<button class="btn btn-secondary btn-sm" data-wn-act="check" data-id="${esc(m.id)}">Check health</button>`}
          <button class="btn btn-secondary btn-sm" data-wn-act="detail" data-id="${esc(m.id)}">Details</button></td></tr>`;
}

async function wnAction(act, id, btn) {
    if (act === "detail") return wnShowDetail(id);
    if (act === "check") {
        btn.disabled = true;
        try {
            const r = await mbxApi(`/api/warmup/health-check/${encodeURIComponent(id)}`, { method: "POST" });
            if (!r.started) alert("A health check is already running. This one can start when it's done.");
        } catch (e) { alert(e.message); }
        renderWarmupNetwork(true);
    }
}

function initWarmupNetwork() {
    if (initWarmupNetwork.done) return;
    initWarmupNetwork.done = true;
    document.getElementById("wn-master").addEventListener("change", async (e) => {
        const turnOn = e.target.checked;
        if (turnOn) {
            const n = (wn.data ? wn.data.mailboxes.filter((m) => m.enabled && m.role !== "receive_only").length : 0);
            if (!confirm(`Start warmup? ${n} mailboxes will begin sending a few warmup emails to each other today (2 each on day 1), rising slowly every day.`)) { e.target.checked = false; return; }
        }
        await mbxApi("/api/warmup/settings", { method: "POST", body: { master_enabled: turnOn } });
        renderWarmupNetwork();
    });
    document.getElementById("btn-wn-engage").addEventListener("click", async () => {
        const r = await mbxApi("/api/warmup/engage-now", { method: "POST" }).catch((e) => alert(e.message));
        if (r && !r.started) alert("Engagement is already running.");
        renderWarmupNetwork(true);
    });
    document.getElementById("btn-wn-check-all").addEventListener("click", async () => {
        if (!confirm("Check every mailbox? Each one sends a test email to a few of your other mailboxes, then the agent looks where it landed (about 3-5 minutes).")) return;
        await mbxApi("/api/warmup/health-check-all", { method: "POST" }).catch((e) => alert(e.message));
        renderWarmupNetwork(true);
    });
    document.querySelectorAll("[data-wn-bulk]").forEach((b) => b.addEventListener("click", async () => {
        const body = b.dataset.wnBulk === "enable" ? { action: "enable", providers: ["google", "zoho"] } : { action: "disable" };
        await mbxApi("/api/warmup/bulk", { method: "POST", body });
        renderWarmupNetwork(true);
    }));
    document.getElementById("btn-wn-save-settings").addEventListener("click", async () => {
        const msg = document.getElementById("wn-settings-msg");
        try {
            await mbxApi("/api/warmup/settings", { method: "POST", body: {
                window_start: document.getElementById("wn-window-start").value.trim(), window_end: document.getElementById("wn-window-end").value.trim(),
                timezone: document.getElementById("wn-timezone").value.trim() || "Asia/Kolkata",
                weekend_factor: parseFloat(document.getElementById("wn-weekend").value),
                ...(document.getElementById("wn-pool-settings").style.display === "none" ? {} : {
                    pool_enabled: document.getElementById("wn-pool-on").checked,
                    pool_share: parseInt(document.getElementById("wn-pool-share").value, 10) }),
                seeds: document.getElementById("wn-seeds").value.split("\n").map((ln) => ln.split("|").map((x) => x.trim()))
                    .filter((p) => p[0] && p[0].includes("@"))
                    .map((p) => ({ email: p[0], password: p[1] && p[1] !== "(saved)" ? p[1] : "", imap_server: p[2] || "" })) } });
            msg.textContent = "Saved.";
        } catch (e) { msg.textContent = e.message; }
    });
}

async function wnShowDetail(id, quiet) {
    wn.detail = id;
    const box = document.getElementById("wn-detail");
    const m = wn.data && wn.data.mailboxes.find((x) => x.id === id);
    if (!m) return;
    const [hist, checks] = await Promise.all([
        mbxApi(`/api/warmup/mailboxes/${encodeURIComponent(id)}/history?days=14`).catch(() => ({ daily: [], recent: [] })),
        mbxApi(`/api/warmup/health-check/${encodeURIComponent(id)}`).catch(() => []),
    ]);
    box.style.display = "";
    box.innerHTML = `<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <h3 style="margin:0">${esc(m.name || "")} <span class="text-muted" style="font-weight:400">${esc(m.email)}</span></h3>
          <span style="flex:1"></span><button class="btn btn-secondary btn-sm" id="wn-detail-close" type="button">Close</button></div>
        ${m.role === "excluded" ? "" : `<div class="mbx-grid" style="margin-top:10px">
          <div><label>Start (emails/day)</label><input id="wd-start" type="number" class="form-control" value="${esc(m.start_daily)}"></div>
          <div><label>Increase per day</label><input id="wd-inc" type="number" class="form-control" value="${esc(m.increment)}"></div>
          <div><label>Max per day</label><input id="wd-max" type="number" class="form-control" value="${esc(m.max_daily)}"></div>
          <div><label>Reply rate %</label><input id="wd-reply" type="number" class="form-control" value="${esc(m.reply_rate)}"></div></div>
          <button class="btn btn-secondary btn-sm" id="wd-save" type="button" style="margin-top:8px">Save limits</button>`}
        <h4 style="margin:18px 0 6px">Last 14 days: where its warmup emails landed</h4>
        ${wnChart(hist.daily)}
        <h4 style="margin:18px 0 6px">Spam check</h4>${wnCheckReport(checks[0])}
        <h4 style="margin:18px 0 6px">Recent warmup emails</h4>${wnRecent(hist.recent, id)}`;
    document.getElementById("wn-detail-close").addEventListener("click", () => { wn.detail = null; box.style.display = "none"; });
    const save = document.getElementById("wd-save");
    if (save) save.addEventListener("click", async () => {
        await mbxApi(`/api/warmup/mailboxes/${encodeURIComponent(id)}`, { method: "POST", body: {
            start_daily: +document.getElementById("wd-start").value, increment: +document.getElementById("wd-inc").value,
            max_daily: +document.getElementById("wd-max").value, reply_rate: +document.getElementById("wd-reply").value } });
        renderWarmupNetwork(true);
    });
    wnBindChartTips(box);
    if (!quiet) box.scrollIntoView({ behavior: "smooth", block: "start" });
}

const WN_SEGS = [["inbox", "Inbox", "#0ca30c"], ["spam", "Spam", "#d03b3b"], ["missing", "Missing", "#fab219"], ["pending", "Not seen yet", "#c4c7cc"]];

function wnChart(daily) {
    const byDay = Object.fromEntries((daily || []).map((d) => [d.day, d]));
    const days = [];
    for (let i = 13; i >= 0; i--) { const d = new Date(Date.now() - i * 86400000); days.push(d.toISOString().slice(0, 10)); }
    const rows = days.map((day) => {
        const d = byDay[day] || {};
        const sent = d.sent || 0, inbox = d.inbox || 0, spam = d.spam || 0, missing = d.missing || 0;
        return { day, sent, inbox, spam, missing, pending: Math.max(0, sent - inbox - spam - missing), received: d.received || 0, replies: d.replies || 0 };
    });
    const max = Math.max(4, ...rows.map((r) => r.sent));
    const nice = Math.ceil(max / 4) * 4;
    const cols = rows.map((r) => {
        const segs = WN_SEGS.filter(([k]) => r[k] > 0).map(([k, , c]) =>
            `<div class="wn-seg" style="height:${(100 * r[k] / nice).toFixed(2)}%;background:${c}"></div>`).join("");
        const tip = `${r.day}: sent ${r.sent} · inbox ${r.inbox} · spam ${r.spam} · missing ${r.missing} · not seen yet ${r.pending} · received ${r.received} · replies ${r.replies}`;
        return `<div class="wn-col" data-tip="${esc(tip)}" tabindex="0" aria-label="${esc(tip)}"><div class="wn-stack">${segs}</div><div class="wn-xl">${r.day.slice(8)}</div></div>`;
    }).join("");
    const ticks = [nice, nice / 2, 0].map((v) => `<div class="wn-tick"><span>${v}</span></div>`).join("");
    const legend = WN_SEGS.map(([, l, c]) => `<span class="wn-leg"><i style="background:${c}"></i>${l}</span>`).join("");
    const table = `<details style="margin-top:6px"><summary class="text-muted" style="font-size:12px;cursor:pointer">Show as table</summary>
        <table class="leads-table" style="margin-top:6px"><thead><tr><th>Day</th><th>Sent</th><th>Inbox</th><th>Spam</th><th>Missing</th><th>Not seen yet</th><th>Received</th><th>Replies</th></tr></thead>
        <tbody>${rows.filter((r) => r.sent || r.received).map((r) => `<tr><td>${r.day}</td><td>${r.sent}</td><td>${r.inbox}</td><td>${r.spam}</td><td>${r.missing}</td><td>${r.pending}</td><td>${r.received}</td><td>${r.replies}</td></tr>`).join("") || '<tr><td colspan="8" class="text-muted">No warmup activity yet.</td></tr>'}</tbody></table></details>`;
    return `<div class="wn-legend">${legend}</div><div class="wn-chart"><div class="wn-ticks">${ticks}</div><div class="wn-cols">${cols}</div></div>
        <div class="wn-tip" style="display:none"></div>${table}`;
}

function wnBindChartTips(root) {
    const tip = root.querySelector(".wn-tip");
    if (!tip) return;
    root.querySelectorAll(".wn-col").forEach((c) => {
        const show = () => {
            tip.textContent = c.dataset.tip; tip.style.display = "";
            const r = c.getBoundingClientRect(), pr = root.getBoundingClientRect();
            tip.style.left = Math.min(r.left - pr.left, pr.width - 280) + "px"; tip.style.top = (r.top - pr.top - 34) + "px";
        };
        c.addEventListener("mouseenter", show); c.addEventListener("focus", show);
        c.addEventListener("mouseleave", () => { tip.style.display = "none"; }); c.addEventListener("blur", () => { tip.style.display = "none"; });
    });
}

function wnCheckReport(c) {
    if (!c) return '<p class="text-muted" style="font-size:13px">Not checked yet. Press <b>Check health</b>: it sends a test email to a few of your other mailboxes and shows where it landed.</p>';
    const s = WN_STATUS[c.status] || { label: c.status, cls: "" };
    const places = (c.targets || []).map((t) => {
        const p = t.placement;
        const cls = p === "inbox" ? "ok" : p === "spam" ? "bad" : "";
        const txt = p === "inbox" ? "Inbox ✓" : p === "spam" ? "Spam ✗" : p === "not_found" ? "Not arrived" : p === "unreadable" ? "Couldn't check" : "…";
        return `<span class="mbx-badge ${cls}" title="${esc(t.email)}${t.detail ? " · " + esc(t.detail) : ""}">${esc(t.label || t.email)}: ${txt}</span>`;
    }).join(" ");
    const d = c.dns || {};
    const auth = [["SPF", d.spf], ["DKIM", d.dkim_selector ? "selector " + d.dkim_selector : ""], ["DMARC", d.dmarc ? (d.dmarc_policy ? "p=" + d.dmarc_policy : "set") : ""]]
        .map(([k, v]) => `<span class="mbx-badge ${v ? "ok" : "bad"}" title="${esc(v || "not found")}">${k} ${v ? "✓" : "✗"}</span>`).join(" ");
    const bl = (d.blocklists || []).map((b) => `<span class="mbx-badge ${b.status === "listed" ? "bad" : b.status === "clean" ? "ok" : ""}" title="${esc(b.detail || "")}">${esc(b.list)}: ${b.status === "listed" ? "LISTED ✗" : b.status === "clean" ? "clean ✓" : "couldn't check"}</span>`).join(" ");
    return `<div style="font-size:13px"><div><span class="mbx-badge wn-${s.cls}">${esc(s.label)}</span> <span class="text-muted">checked ${esc(ago(c.started_at))}</span></div>
        <ul style="margin:6px 0 8px 18px;padding:0">${(c.reasons || []).map((r) => `<li>${esc(r)}</li>`).join("")}</ul>
        <div><b>Where the test email landed:</b> ${places || '<span class="text-muted">' + esc((c.send || {}).message || "") + "</span>"}</div>
        <div style="margin-top:6px"><b>${esc(d.domain || "")} authentication:</b> ${auth}</div>
        <div style="margin-top:6px"><b>Blocklists:</b> ${bl}</div></div>`;
}

function wnRecent(rows, id) {
    if (!rows || !rows.length) return '<p class="text-muted" style="font-size:13px">No warmup emails yet.</p>';
    const name = (aid) => { const m = wn.data.mailboxes.find((x) => x.id === aid); return m ? m.email : aid; };
    const pl = { inbox: ["Inbox", "ok"], spam: ["Spam", "bad"], missing: ["Missing", "bad"] };
    return `<div class="leads-table-container"><table class="leads-table"><thead><tr><th>When (UTC)</th><th>Direction</th><th>Subject</th><th>Landed</th><th>Engaged</th></tr></thead><tbody>${
        rows.map((r) => `<tr><td style="font-size:12px;white-space:nowrap">${esc((r.sent_at || "").replace("T", " "))}</td>
          <td style="font-size:12px">${r.sender_id === id ? "→ " + esc(name(r.recipient_id)) : "← " + esc(name(r.sender_id))}${r.kind === "check" ? ' <span class="mbx-badge">spam check</span>' : r.depth ? ' <span class="mbx-badge">reply</span>' : ""}</td>
          <td style="font-size:12px">${esc(r.subject || "")}</td>
          <td>${r.status === "failed" ? '<span class="mbx-badge bad">Send failed</span>' : r.placement ? `<span class="mbx-badge ${pl[r.placement][1]}">${pl[r.placement][0]}${r.rescued ? " → rescued" : ""}</span>` : '<span class="mbx-badge">Not seen yet</span>'}</td>
          <td style="font-size:12px">${[r.opened ? "opened" : "", r.important ? "important" : "", r.replied === 1 ? "replied" : "", r.filed ? "filed" : ""].filter(Boolean).join(" · ")}</td></tr>`).join("")}</tbody></table></div>`;
}


// ---------------------------------------------------------------- Spam Monitor
const SM_LABELS = { spammed: "Spammed", not_working: "Not working", warning: "Warning", healthy: "Healthy", not_checked: "Not checked" };
const SM_ORDER = ["spammed", "not_working", "warning", "healthy", "not_checked"];
const sm = { data: null, inited: false, polling: false };
const smBadge = (s) => `<span class="sm-badge ${s}">${SM_LABELS[s] || s}</span>`;

function initSpamMonitor() {
    if (sm.inited) return;
    sm.inited = true;
    const opts = (all) => `<option value="">${all}</option>` + SM_ORDER.map((s) => `<option value="${s}">${SM_LABELS[s]}</option>`).join("");
    document.getElementById("sm-dom-filter").innerHTML = opts("All domains");
    document.getElementById("sm-box-filter").innerHTML = opts("All mailboxes");
    ["sm-dom-filter", "sm-box-filter"].forEach((id) => document.getElementById(id).addEventListener("change", drawSpamMonitor));
    document.getElementById("sm-box-search").addEventListener("input", drawSpamMonitor);
    document.getElementById("btn-sm-domains").addEventListener("click", async () => {
        await mbxApi("/api/spam-monitor/check-domains", { method: "POST" }).catch((e) => alert(e.message));
        pollSpamMonitor();
    });
    document.getElementById("btn-sm-mailboxes").addEventListener("click", async () => {
        if (!confirm("Send one test email from every mailbox to a few of your own inboxes and check whether it lands in Inbox or Spam? Takes a few minutes.")) return;
        const r = await mbxApi("/api/spam-monitor/check-mailboxes", { method: "POST" }).catch((e) => { alert(e.message); return null; });
        if (r && r.started === false) alert("A mailbox check is already running.");
        pollSpamMonitor();
    });
    document.getElementById("btn-sm-xlsx").addEventListener("click", downloadSpamReport);
}

async function downloadSpamReport() {
    const btn = document.getElementById("btn-sm-xlsx");
    const label = btn.textContent;
    btn.disabled = true; btn.textContent = "Preparing…";
    try {
        const res = await fetch("/api/spam-monitor/report.xlsx");
        if (!res.ok) throw new Error(`Error ${res.status}`);
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `spam-report-${new Date().toISOString().slice(0, 10)}.xlsx`;
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 2000);
    } catch (e) { alert("Download failed: " + e.message); }
    btn.disabled = false; btn.textContent = label;
}

async function renderSpamMonitor() {
    initSpamMonitor();
    try {
        sm.data = await mbxApi("/api/spam-monitor");
    } catch (e) {
        document.getElementById("sm-summary").innerHTML = `<p class="text-muted">${esc(e.message)}</p>`;
        return;
    }
    drawSpamMonitor();
    const st = sm.data.state || {};
    if ((st.domains && st.domains.running) || (st.mailboxes && st.mailboxes.running)) pollSpamMonitor();
}

function pollSpamMonitor() {
    if (sm.polling) return;
    sm.polling = true;
    const tick = async () => {
        const st = await mbxApi("/api/spam-monitor/status").catch(() => null);
        if (!st) { sm.polling = false; return; }
        showSpamStatus(st);
        if (st.domains.running || st.mailboxes.running) setTimeout(tick, 3000);
        else { sm.polling = false; renderSpamMonitor(); }
    };
    tick();
}

function showSpamStatus(st) {
    const parts = [];
    if (st.domains && st.domains.running) parts.push(`Checking domains ${st.domains.done}/${st.domains.total}…`);
    if (st.mailboxes && st.mailboxes.running) parts.push(`Checking mailboxes: ${st.mailboxes.phase || "working"} (${st.mailboxes.done}/${st.mailboxes.total})…`);
    document.getElementById("sm-status").textContent = parts.join(" · ");
    document.getElementById("btn-sm-domains").disabled = !!(st.domains && st.domains.running);
    document.getElementById("btn-sm-mailboxes").disabled = !!(st.mailboxes && st.mailboxes.running);
}

function drawSpamMonitor() {
    const d = sm.data;
    if (!d) return;
    showSpamStatus(d.state || {});
    const row = (label, s, last) => `<tr><td><b>${label}</b></td><td class="big">${s.total}</td>
        <td class="big spam">${s.spammed}</td><td>${s.spam_rate == null ? "–" : s.spam_rate + "%"}</td>
        <td>${s.not_working}</td><td>${s.warning}</td><td>${s.healthy}</td><td>${s.not_checked}</td>
        <td class="text-muted">${last ? esc(ago(last)) : "never"}</td></tr>`;
    document.getElementById("sm-summary").innerHTML = `<table class="sm-summary">
        <thead><tr><th></th><th>Total</th><th>Spammed</th><th>Spam rate</th><th>Not working</th><th>Warning</th><th>Healthy</th><th>Not checked</th><th>Last checked</th></tr></thead>
        <tbody>${row("Domains", d.summary.domains, d.last_checked.domains)}${row("Mailboxes", d.summary.mailboxes, d.last_checked.mailboxes)}</tbody></table>`;

    document.getElementById("sm-dom-last").textContent = d.last_checked.domains ? "checked " + ago(d.last_checked.domains) : "not checked yet";
    document.getElementById("sm-box-last").textContent = d.last_checked.mailboxes ? "last test " + ago(d.last_checked.mailboxes) : "not tested yet";

    const yn = (v, checked) => !checked ? '<span class="text-muted">–</span>' : (v ? '<span class="sm-ok">✓</span>' : '<span class="sm-no">✗</span>');
    const df = document.getElementById("sm-dom-filter").value;
    const doms = d.domains.filter((r) => !df || r.status === df);
    document.getElementById("sm-domains").innerHTML = `<thead><tr><th>Domain</th><th>Status</th><th>Mailboxes</th><th>Blocklist</th><th>SPF</th><th>DKIM</th><th>DMARC</th><th>MX</th><th>Problems</th><th>Checked</th></tr></thead><tbody>` +
        (doms.map((r) => {
            const c = !!r.checked_at;
            const listed = (r.blocklists || []).filter((b) => b.status === "listed").map((b) => b.list);
            const spf = !c ? yn(0, 0) : r.spf_count === 1 ? yn(1, 1) : r.spf_count > 1 ? `<span class="sm-no">✗ ${r.spf_count}</span>` : yn(0, 1);
            return `<tr><td><b>${esc(r.domain)}</b><div class="text-muted" style="font-size:11px">${esc(r.providers.join(", "))}</div></td>
              <td>${smBadge(r.status)}</td><td>${r.mailbox_count}</td>
              <td>${!c ? "–" : listed.length ? `<span class="sm-no">${esc(listed.join(", "))}</span>` : '<span class="sm-ok">Clean</span>'}</td>
              <td>${spf}</td><td>${yn(r.dkim, c)}</td><td>${!c ? "–" : r.dmarc ? esc(r.dmarc) : '<span class="sm-no">✗</span>'}</td><td>${yn(r.mx, c)}</td>
              <td>${r.issues.length ? `<ul class="sm-issues">${r.issues.map((i) => `<li>${esc(i)}</li>`).join("")}</ul>` : (c ? '<span class="text-muted">None</span>' : "")}</td>
              <td class="text-muted" style="white-space:nowrap">${c ? esc(ago(r.checked_at)) : "never"}</td></tr>`;
        }).join("") || '<tr><td colspan="10" class="text-muted">No domains match.</td></tr>') + "</tbody>";

    const bf = document.getElementById("sm-box-filter").value;
    const q = document.getElementById("sm-box-search").value.trim().toLowerCase();
    const boxes = d.mailboxes.filter((r) => (!bf || r.status === bf) && (!q || (r.email || "").toLowerCase().includes(q) || (r.domain || "").includes(q)));
    document.getElementById("sm-mailboxes").innerHTML = `<thead><tr><th>Mailbox</th><th>Status</th><th>Inbox test</th><th>Domain</th><th>Where the test email landed</th><th>Warmup health</th><th>Why</th><th>Tested</th></tr></thead><tbody>` +
        (boxes.map((r) => `<tr${r.active === false ? ' class="sm-off"' : ""}><td><b>${esc(r.email)}</b><div class="text-muted" style="font-size:11px">${esc(r.name || "")} · ${esc(r.provider || "")}${r.active === false ? ' · <span class="sm-off-tag">switched off (not in summary)</span>' : ""}</div></td>
              <td>${smBadge(r.status)}</td><td>${smBadge(r.test_status)}</td><td>${smBadge(r.domain_status)}</td>
              <td>${r.placements.length ? r.placements.map((p) => `<span class="sm-pl ${esc(p.placement)}">${esc(p.to)}: ${esc(p.placement)}</span>`).join("") : '<span class="text-muted">–</span>'}</td>
              <td>${r.warmup_health == null ? '<span class="text-muted">–</span>' : r.warmup_health + "%"}</td>
              <td><ul class="sm-issues">${r.reasons.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></td>
              <td class="text-muted" style="white-space:nowrap">${r.checked_at ? esc(ago(r.checked_at)) : "never"}</td></tr>`).join("")
         || '<tr><td colspan="8" class="text-muted">No mailboxes match.</td></tr>') + "</tbody>";
}


// ===========================================================================
// Replies & Alerts: every reply / auto-reply / bounce across all campaigns, plus
// a pop-up (and optional desktop notification) the moment a new one is detected.
// ===========================================================================
const RC_KIND = { reply: ["Reply", "rc-k-reply"], auto_reply: ["Auto-reply", "rc-k-auto"], bounce: ["Bounce", "rc-k-bounce"] };
const RC_SOURCE = { live: "Live check", deep_scan: "Check every campaign", history: "Earlier" };
const rc = { timer: null, lastId: null, data: null, inited: false, deepPolling: false, searchTimer: null };
const rcLastKey = () => "rc_last_id:" + (window.API_BASE || "");

function rcWhen(iso) {
    if (!iso) return "";
    const d = new Date(iso.endsWith("Z") || iso.includes("+") ? iso : iso + "Z");
    if (isNaN(d)) return escapeHtml(iso);
    return `${d.toLocaleString([], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" })}<div class="text-muted" style="font-size:11px">${ago(d.toISOString())}</div>`;
}

function rcStatusPill(r) {
    const k = RC_KIND[r.kind] || [r.kind, ""];
    const st = r.lead_status ? `<span class="status-pill ${escapeHtml(r.lead_status.toLowerCase())}">${escapeHtml(r.lead_status.replace(/_/g, " "))}</span>` : "";
    return `<span class="rc-kind ${k[1]}">${k[0]}</span> ${st}`;
}

function rcSetBadge(counts) {
    const b = document.getElementById("rc-nav-badge");
    if (!b || !counts) return;
    b.textContent = counts.unseen > 99 ? "99+" : String(counts.unseen || 0);
    b.style.display = counts.unseen ? "" : "none";
    // the browser tab shows unread replies too, so they're noticed from another tab
    document.title = (counts.unseen ? `(${counts.unseen > 99 ? "99+" : counts.unseen}) ` : "") + "Go4Database AI Outreach";
}

function rcToast(ev) {
    const box = document.getElementById("rc-toasts");
    if (!box) return;
    const kind = (RC_KIND[ev.kind] || ["Reply"])[0];
    const t = document.createElement("div");
    t.className = "rc-toast " + (ev.kind === "auto_reply" ? "auto" : "");
    t.innerHTML = `<button class="rc-toast-x" title="Dismiss">&times;</button>
        <div class="rc-toast-title">New ${kind.toLowerCase()}: ${escapeHtml(ev.lead_name || ev.lead_email)}${ev.company ? ` <span class="text-muted">(${escapeHtml(ev.company)})</span>` : ""}</div>
        <div class="rc-toast-line"><b>Campaign:</b> ${escapeHtml(ev.campaign_name || "-")}${ev.campaign_running ? "" : " <span class='text-muted'>(paused / stopped)</span>"}</div>
        <div class="rc-toast-line"><b>To mailbox:</b> ${escapeHtml(ev.mailbox || "-")}</div>
        <div class="rc-toast-line"><b>Subject:</b> ${escapeHtml(ev.subject || "")}</div>
        <div class="rc-toast-body">${ev.body_en ? `<span class="text-muted">[${escapeHtml(LANG_LABEL(ev.lang))}, translated]</span> ` : ""}${escapeHtml((ev.body_en || ev.body || "").slice(0, 160))}</div>`;
    t.querySelector(".rc-toast-x").addEventListener("click", (e) => { e.stopPropagation(); t.remove(); });
    t.addEventListener("click", () => { t.remove(); const n = document.getElementById("nav-reply-center"); if (n) n.click(); });
    box.prepend(t);
    while (box.children.length > 4) box.lastChild.remove();
    setTimeout(() => t.remove(), 20000);
    try {
        if (window.Notification && Notification.permission === "granted" && document.hidden) {
            new Notification(`New ${kind.toLowerCase()} from ${ev.lead_name || ev.lead_email}`,
                { body: `${ev.campaign_name || ""} · ${ev.subject || ""}`.slice(0, 180), tag: "reply-" + ev.id });
        }
    } catch (e) {}
}

async function rcPoll() {
    if (!state.currentUser) return;
    try {
        let after = rc.lastId;
        if (after == null) {
            try { const v = localStorage.getItem(rcLastKey()); after = v == null ? -1 : parseInt(v, 10); } catch (e) { after = -1; }
        }
        const r = await mbxApi(`/api/reply-feed/new?after_id=${after}`);
        if (after >= 0) (r.events || []).forEach(rcToast);
        rc.lastId = r.max_id;
        try { localStorage.setItem(rcLastKey(), String(r.max_id)); } catch (e) {}
        rcSetBadge(r.counts);
        const onTab = document.getElementById("tab-reply-center");
        if ((r.events || []).length && onTab && onTab.classList.contains("active")) renderReplyCenter();
    } catch (e) { /* offline or logged out: try again next round */ }
}

function rcStartPoller() {
    if (rc.timer) return;
    rcPoll();
    rc.timer = setInterval(rcPoll, 20000);
}

function rcInit() {
    if (rc.inited) return;
    rc.inited = true;
    const rtBtn = document.getElementById("rt-btn");
    if (rtBtn) rtBtn.addEventListener("click", async () => {
        if (!confirm("Send one test email to every inbox that receives replies, then check each one?\n\nTakes about 5 minutes.")) return;
        try {
            const r = await mbxApi("/api/reply-test/start", { method: "POST" });
            if (!r.started) alert("A reply delivery test is already running.");
        } catch (e) { alert(e.message); return; }
        rtPoll();
    });
    rtPoll();
    ["rc-kind", "rc-campaign", "rc-days", "rc-unseen"].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.addEventListener("change", renderReplyCenter);
    });
    const search = document.getElementById("rc-search");
    if (search) search.addEventListener("input", () => { clearTimeout(rc.searchTimer); rc.searchTimer = setTimeout(renderReplyCenter, 350); });
    document.getElementById("rc-mark-all").addEventListener("click", async () => {
        const r = await mbxApi("/api/reply-feed/seen", { method: "POST", body: { all: true, kind: document.getElementById("rc-kind").value } });
        rcSetBadge(r.counts);
        renderReplyCenter();
    });
    const desk = document.getElementById("rc-desktop");
    const deskLabel = () => {
        if (!window.Notification) { desk.textContent = "Desktop alerts not supported"; desk.disabled = true; return; }
        desk.textContent = Notification.permission === "granted" ? "Desktop alerts on" : Notification.permission === "denied" ? "Desktop alerts blocked" : "Enable desktop alerts";
        desk.disabled = Notification.permission !== "default";
    };
    deskLabel();
    desk.addEventListener("click", async () => { try { await Notification.requestPermission(); } catch (e) {} deskLabel(); });
    document.getElementById("rc-deep-btn").addEventListener("click", async () => {
        const days = parseInt(document.getElementById("rc-deep-days").value, 10) || 14;
        try {
            const r = await mbxApi("/api/reply-feed/deep-scan", { method: "POST", body: { days } });
            if (!r.started) alert("A full check is already running.");
            rcPollDeep();
        } catch (e) { alert(e.message); }
    });
    document.getElementById("ir-btn").addEventListener("click", async () => {
        try {
            const r = await mbxApi("/api/replies/intent-recheck", { method: "POST" });
            if (!r.started) alert("A check is already running.");
            irPoll();
        } catch (e) { alert(e.message); }
    });
    irPoll();
    document.getElementById("rc-quick-btn").addEventListener("click", async () => {
        try { await mbxApi("/api/replies/check-now", { method: "POST" }); } catch (e) { alert(e.message); return; }
        const btn = document.getElementById("rc-quick-btn");
        btn.disabled = true; btn.textContent = "Checking…";
        const wait = async () => {
            const s = await mbxApi("/api/replies/check-status").catch(() => null);
            if (s && s.running) return setTimeout(wait, 2500);
            btn.disabled = false; btn.textContent = "Quick check";
            rcPoll(); renderReplyCenter();
        };
        setTimeout(wait, 1500);
    });
}


// ---------------- Replies in other languages: show the English, original one click away ----------------
const TR_EN_WORDS = new Set("the an and or but is are was were be been you we they he she it this that to of on for with at by from as not yes please thanks thank your our my us will would can could have has had do does did am out office until back email message regards best hello dear".split(" "));

function trLooksEnglish(text) {
    const words = (text || "").toLowerCase().match(/[a-z']+/g) || [];
    const letters = (text || "").replace(/[\W\d_]/g, "");
    if (letters.length < 12 || words.length < 3) return true;
    const ascii = [...letters].filter(ch => ch.charCodeAt(0) < 128).length / letters.length;
    if (ascii < 0.85) return false;
    return words.filter(w => TR_EN_WORDS.has(w)).length / words.length >= 0.18;
}

// body: original text; en: stored English (or ""); langName: e.g. "German"
function replyBodyHtml(body, en, langName, checkedEnglish) {
    const orig = escapeHtml(body || "").replace(/\n/g, "<br>");
    if (en) {
        return `<div class="tr-wrap"><div class="tr-note">Translated from ${escapeHtml(langName || "another language")} ·
            <a href="#" class="tr-toggle">show original</a></div>
            <div class="tr-en">${escapeHtml(en).replace(/\n/g, "<br>")}</div><div class="tr-orig" hidden>${orig}</div></div>`;
    }
    if (checkedEnglish || trLooksEnglish(body)) return orig;
    return `<div class="tr-wrap"><div class="tr-orig">${orig}</div>
        <div class="tr-note"><a href="#" class="tr-do">Translate to English</a></div></div>`;
}

document.addEventListener("click", async (e) => {
    const toggle = e.target.closest(".tr-toggle");
    if (toggle) {
        e.preventDefault(); e.stopPropagation();
        const w = toggle.closest(".tr-wrap");
        const showOrig = w.querySelector(".tr-orig").hidden;
        w.querySelector(".tr-orig").hidden = !showOrig;
        w.querySelector(".tr-en").hidden = showOrig;
        toggle.textContent = showOrig ? "show English" : "show original";
        return;
    }
    const doIt = e.target.closest(".tr-do");
    if (!doIt) return;
    e.preventDefault(); e.stopPropagation();
    const w = doIt.closest(".tr-wrap");
    const orig = w.querySelector(".tr-orig");
    doIt.textContent = "Translating…";
    try {
        const r = await mbxApi("/api/replies/translate", { method: "POST", body: { text: orig.innerText } });
        if (!r.text_en) { doIt.closest(".tr-note").textContent = "This reply is already in English."; return; }
        const en = document.createElement("div");
        en.className = "tr-en";
        en.innerHTML = escapeHtml(r.text_en).replace(/\n/g, "<br>");
        orig.hidden = true;
        w.insertBefore(en, orig);
        doIt.closest(".tr-note").innerHTML = `Translated from ${escapeHtml(r.lang_name || r.lang)} · <a href="#" class="tr-toggle">show original</a>`;
        w.insertBefore(w.querySelector(".tr-note"), en);
    } catch (err) {
        doIt.textContent = "Translate to English";
        alert(err.message);
    }
});

const LANG_NAMES_JS = { de: "German", fr: "French", es: "Spanish", it: "Italian", nl: "Dutch", pt: "Portuguese", sv: "Swedish",
    da: "Danish", no: "Norwegian", fi: "Finnish", pl: "Polish", cs: "Czech", tr: "Turkish", ru: "Russian", ja: "Japanese",
    ko: "Korean", "zh-cn": "Chinese", "zh-tw": "Chinese", ar: "Arabic", ro: "Romanian", hu: "Hungarian", el: "Greek" };
const LANG_LABEL = (code) => LANG_NAMES_JS[code] || code || "another language";

const IR_LABEL = { Interested: "Interested", Sample_Approval: "Sample request", Replied: "Question / replied",
    Not_Interested: "Not interested", Wrong_Contact: "Wrong contact", OOO: "Out of office" };

function irRender(d) {
    const el = document.getElementById("ir-status");
    const btn = document.getElementById("ir-btn");
    if (!el || !d) return;
    if (btn) { btn.disabled = !!d.running; btn.textContent = d.running ? "Checking…" : "Check all replies"; }
    if (d.running) {
        const pct = d.total ? Math.round(100 * d.done / d.total) : 0;
        el.innerHTML = `<div class="rc-progress"><div style="width:${pct}%"></div></div>
            <div style="font-size:12px">Reading reply ${d.done} of ${d.total || "?"} · ${d.changes.length} would change so far</div>`;
        return;
    }
    if (!d.finished_at) { el.innerHTML = ""; return; }
    const err = d.error ? `<div class="ir-error">${escapeHtml(d.error)}</div>` : "";
    const failed = d.errors && !d.error ? `<div class="ir-error">${d.errors} repl${d.errors === 1 ? "y was" : "ies were"} checked with the keyword rules, not AI${d.last_ai_error ? ` (Gemini: ${escapeHtml(d.last_ai_error)})` : ""}. Review those rows before applying.</div>` : "";
    const open = d.changes.filter(c => !c.applied);
    if (!open.length) {
        el.innerHTML = err + failed + `<div style="font-size:12px"><b>Last check</b> (${ago(d.finished_at)}): ${d.total} repl${d.total === 1 ? "y" : "ies"} checked.
            ${d.applied ? `<b>${d.applied}</b> status(es) corrected.` : (d.used_ai ? "Every status is already right." : "")}</div>`;
        return;
    }
    el.innerHTML = err + failed + `<div style="font-size:12px;margin-bottom:6px"><b>${open.length}</b> of ${d.total} replies look misclassified.
            Untick any you don't agree with, then apply.</div>
        <div class="ir-table-wrap"><table class="ir-table"><thead><tr><th><input type="checkbox" id="ir-all" checked></th>
            <th>Lead</th><th>Now</th><th>Should be</th><th>Their reply / why</th></tr></thead><tbody>
        ${open.map(c => `<tr><td><input type="checkbox" class="ir-pick" value="${escapeHtml(c.lead_id)}" checked></td>
            <td><b>${escapeHtml(c.name || "")}</b><div class="text-muted">${escapeHtml(c.email || "")}</div><div class="text-muted">${escapeHtml(c.campaign || "")}</div></td>
            <td>${escapeHtml(IR_LABEL[c.from] || c.from)}</td><td><b>${escapeHtml(IR_LABEL[c.to] || c.to)}</b><div class="text-muted">${c.by === "ai" ? "by AI" : "by keyword rules"}</div></td>
            <td><div class="ir-reply">${c.reply_en ? `<span class="text-muted">[${escapeHtml(c.lang_name)}, translated]</span> ${escapeHtml(c.reply_en)}` : escapeHtml(c.reply || "")}</div><div class="text-muted">${escapeHtml(c.reason || "")}${c.redirect_to ? ` · points to ${escapeHtml(c.redirect_to)}` : ""}</div></td></tr>`).join("")}
        </tbody></table></div>
        <button class="btn btn-primary btn-sm" id="ir-apply" type="button" style="margin-top:8px">Apply selected changes</button>`;
    document.getElementById("ir-all").addEventListener("change", e => {
        el.querySelectorAll(".ir-pick").forEach(cb => { cb.checked = e.target.checked; });
    });
    document.getElementById("ir-apply").addEventListener("click", async () => {
        const ids = [...el.querySelectorAll(".ir-pick:checked")].map(cb => cb.value);
        if (!ids.length) return alert("Nothing selected.");
        try {
            const r = await mbxApi("/api/replies/intent-recheck/apply", { method: "POST", body: { lead_ids: ids } });
            irRender(await mbxApi("/api/replies/intent-recheck"));
            if (typeof fetchState === "function") fetchState(true);
            alert(`${r.applied} lead status(es) corrected.`);
        } catch (e) { alert(e.message); }
    });
}

async function irPoll() {
    if (rc.irPolling) return;
    rc.irPolling = true;
    try {
        while (true) {
            const d = await mbxApi("/api/replies/intent-recheck").catch(() => null);
            irRender(d);
            if (!d || !d.running) break;
            await new Promise(r => setTimeout(r, 2500));
        }
    } finally {
        rc.irPolling = false;
    }
}

function rcRenderDeep(d) {
    const el = document.getElementById("rc-deep-status");
    const btn = document.getElementById("rc-deep-btn");
    if (!el || !d) return;
    if (btn) { btn.disabled = !!d.running; btn.textContent = d.running ? "Checking…" : "Check every campaign"; }
    // the Tools fold opens by itself while a full check runs, so its progress is seen
    if (d.running) { const tools = document.getElementById("rc-tools"); if (tools) tools.open = true; }
    if (d.running) {
        const pct = d.total ? Math.round(100 * d.done / d.total) : 0;
        el.innerHTML = `<div class="rc-progress"><div style="width:${pct}%"></div></div>
            <div style="font-size:12px">Reading mailbox ${d.done + (d.total > d.done ? 1 : 0)} of ${d.total || "?"}${d.current ? `: <b>${escapeHtml(d.current)}</b>` : ""}
            · ${d.found} message(s) from leads so far · recovered: ${d.new_replies} repl${d.new_replies === 1 ? "y" : "ies"}, ${d.new_bounces} bounce(s)</div>`;
    } else if (d.finished_at) {
        el.innerHTML = `<div style="font-size:12px"><b>Last full check</b> (${d.days} days, ${ago(d.finished_at)}): read ${d.total} mailboxes,
            recovered <b>${d.new_replies}</b> missed repl${d.new_replies === 1 ? "y" : "ies"} and <b>${d.new_bounces}</b> missed bounce(s).
            ${d.new_replies || d.new_bounces ? "" : "Nothing was missed."}</div>
            ${(d.errors || []).length ? `<details style="font-size:12px;margin-top:4px"><summary>${d.errors.length} mailbox(es) couldn't be read</summary>
            <ul style="margin:4px 0 0 16px">${d.errors.map(e => `<li>${escapeHtml(e)}</li>`).join("")}</ul></details>` : ""}`;
    } else {
        el.innerHTML = "";
    }
}

async function rcPollDeep() {
    if (rc.deepPolling) return;
    rc.deepPolling = true;
    try {
        while (true) {
            const d = await mbxApi("/api/reply-feed/deep-scan").catch(() => null);
            rcRenderDeep(d);
            if (!d || !d.running) break;
            await new Promise(r => setTimeout(r, 3000));
        }
    } finally {
        rc.deepPolling = false;
    }
    rcPoll();
    const onTab = document.getElementById("tab-reply-center");
    if (onTab && onTab.classList.contains("active")) renderReplyCenter();
}

// Unibox > Reply Center, filtered to one campaign. The campaign list in the
// filter is filled by the first load, so the campaign is added to it here
// if it isn't there yet.
function openCampaignReplies(campaignId) {
    if (!campaignId) return;
    const sel = document.getElementById("rc-campaign");
    if (sel) {
        if (![...sel.options].some(o => o.value === campaignId)) {
            const camp = (state.campaigns || []).find(c => c.id === campaignId);
            sel.add(new Option(camp ? camp.name : campaignId, campaignId));
        }
        sel.value = campaignId;
    }
    const kind = document.getElementById("rc-kind");
    if (kind && kind.value === "bounce") kind.value = "replies";
    const nav = document.getElementById("nav-reply-center");
    if (nav) nav.click();
    // Straight to the filter and the replies, past the tool panels above them.
    setTimeout(() => document.querySelector("#tab-reply-center .rc-toolbar")?.scrollIntoView({ block: "start", behavior: "smooth" }), 150);
}

async function renderReplyCenter() {
    rcInit();
    const tbody = document.getElementById("rc-tbody");
    const params = new URLSearchParams({
        kind: document.getElementById("rc-kind").value,
        campaign_id: document.getElementById("rc-campaign").value,
        days: document.getElementById("rc-days").value,
        unseen: document.getElementById("rc-unseen").checked ? "true" : "false",
        q: document.getElementById("rc-search").value || "",
    });
    let data;
    try {
        data = await mbxApi("/api/reply-feed?" + params.toString());
    } catch (e) {
        tbody.innerHTML = `<tr><td colspan="7" style="color:var(--color-danger)">Couldn't load replies: ${escapeHtml(e.message)}</td></tr>`;
        return;
    }
    rc.data = data;
    const c = data.counts || {};
    rcSetBadge(c);
    const tile = (cls, label, value, sub) => `<div class="rc-tile ${cls}"><div class="rc-tile-label">${label}</div><div class="rc-tile-value">${value}</div><div class="rc-tile-sub">${sub}</div></div>`;
    document.getElementById("rc-tiles").innerHTML =
        tile("new", "New (unread)", c.unseen || 0, "replies + auto-replies not opened yet") +
        tile("", "Replies tonight", c.replies_today || 0, "people who replied since 6:30 PM") +
        tile("", "Replies, 7 nights", c.replies_7d || 0, "people who replied, all campaigns") +
        tile("", "Auto-replies, 7 days", c.auto_7d || 0, "out of office / automatic") +
        tile("bad", "Bounces, 7 days", c.bounces_7d || 0, "leads marked Junk");

    const sel = document.getElementById("rc-campaign");
    const cur = sel.value;
    sel.innerHTML = `<option value="">All campaigns</option>` + (data.campaigns || []).map(x =>
        `<option value="${escapeHtml(x.id)}">${escapeHtml(x.name || x.id)}${x.is_running ? "" : " (paused / stopped)"}</option>`).join("");
    sel.value = cur;

    rcRenderDeep(data.deep);
    if (data.deep && data.deep.running) rcPollDeep();
    const live = data.live || {};
    const ev = data.events || [];
    document.getElementById("rc-count").innerHTML = `${ev.length}${ev.length >= 300 ? "+" : ""} shown` +
        (live.last_finished ? ` · quick check runs automatically, last ${ago(live.last_finished)}` : "");

    if (!ev.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="text-muted" style="padding:20px">Nothing here yet for these filters.</td></tr>`;
        return;
    }
    tbody.innerHTML = ev.map(r => `
        <tr class="${r.seen ? "" : "rc-new"}" data-id="${r.id}">
            <td style="white-space:nowrap">${r.seen ? "" : '<span class="rc-dot" title="New"></span>'}${rcWhen(r.received_at)}</td>
            <td><div style="font-weight:600">${escapeHtml(r.lead_name || "")}</div>
                <div style="font-size:11.5px">${escapeHtml(r.lead_email)}</div>
                <div class="text-muted" style="font-size:11px">${escapeHtml([r.lead_title, r.company].filter(Boolean).join(" at "))}</div></td>
            <td><div>${escapeHtml(r.campaign_name || "-")}</div>
                <div class="text-muted" style="font-size:11px">${!r.campaign_exists ? "campaign deleted" : r.campaign_running ? "running" : "paused / stopped"}</div></td>
            <td style="font-size:12px">${escapeHtml(r.mailbox || "-")}${r.folder && /spam|junk/i.test(r.folder) ? '<div class="rc-kind rc-k-bounce" style="margin-top:3px">found in Spam</div>' : ""}</td>
            <td>${rcStatusPill(r)}<div class="text-muted" style="font-size:11px;margin-top:3px">${RC_SOURCE[r.source] || escapeHtml(r.source || "")}</div></td>
            <td class="rc-msg"><div class="rc-subject">${escapeHtml(r.subject || "")}</div>
                <div class="rc-body">${replyBodyHtml(r.body, r.body_en, LANG_LABEL(r.lang), r.lang === "en")}</div></td>
            <td class="rc-actions">
                <button class="btn btn-secondary btn-mini rc-expand" type="button">Full text</button>
                ${r.seen ? "" : '<button class="btn btn-secondary btn-mini rc-read" type="button">Mark read</button>'}
                <button class="btn btn-secondary btn-mini rc-copy" type="button" data-email="${escapeHtml(r.lead_email)}">Copy email</button>
            </td>
        </tr>`).join("");
    tbody.querySelectorAll(".rc-expand").forEach(b => b.addEventListener("click", () => {
        const tr = b.closest("tr");
        tr.classList.toggle("rc-open");
        b.textContent = tr.classList.contains("rc-open") ? "Less" : "Full text";
        if (tr.classList.contains("rc-new")) rcMarkRead(tr);
    }));
    tbody.querySelectorAll(".rc-read").forEach(b => b.addEventListener("click", () => rcMarkRead(b.closest("tr"))));
    tbody.querySelectorAll(".rc-copy").forEach(b => b.addEventListener("click", () => {
        navigator.clipboard.writeText(b.dataset.email).then(() => { b.textContent = "Copied"; setTimeout(() => b.textContent = "Copy email", 1500); });
    }));
}

async function rcMarkRead(tr) {
    if (!tr) return;
    try {
        const r = await mbxApi("/api/reply-feed/seen", { method: "POST", body: { ids: [parseInt(tr.dataset.id, 10)] } });
        rcSetBadge(r.counts);
        tr.classList.remove("rc-new");
        const dot = tr.querySelector(".rc-dot"); if (dot) dot.remove();
        const btn = tr.querySelector(".rc-read"); if (btn) btn.remove();
    } catch (e) {}
}


// ---- Reply delivery test ----
const RT_CLS = { inbox: "good", spam: "warn", not_arriving: "bad", unreadable: "bad", not_routed: "bad", send_failed: "warn" };
let rtPolling = false;

async function rtPoll() {
    if (rtPolling) return;
    rtPolling = true;
    try {
        while (true) {
            const d = await mbxApi("/api/reply-test").catch(() => null);
            if (!d) break;
            rtRender(d);
            if (!d.state.running) break;
            await new Promise(r => setTimeout(r, 4000));
        }
    } finally { rtPolling = false; }
}

function rtRender(d) {
    const st = document.getElementById("rt-status"), out = document.getElementById("rt-result"), btn = document.getElementById("rt-btn");
    if (!st || !out) return;
    const s = d.state || {};
    if (btn) { btn.disabled = !!s.running; btn.textContent = s.running ? "Testing…" : "Test every mailbox"; }
    st.innerHTML = s.running ? `<div class="rc-progress"><div style="width:${s.total ? Math.round(100 * s.done / s.total) : 5}%"></div></div>
        <div style="font-size:12px">${escapeHtml(s.phase || "")} · ${s.done}/${s.total || "?"} inboxes done</div>` : "";
    const last = d.last;
    if (!last) { out.innerHTML = ""; return; }
    const labels = last.labels || {};
    const order = ["not_arriving", "unreadable", "not_routed", "send_failed", "spam", "inbox"];
    const rows = (last.rows || []).slice().sort((a, b) => order.indexOf(a.result) - order.indexOf(b.result) || (a.email || "").localeCompare(b.email || ""));
    const sum = last.summary || {};
    out.innerHTML = `
        <div style="font-size:12px;margin:10px 0 8px"><b>Last test</b> ${ago(last.finished_at)} · ${rows.length} mailboxes:
            ${order.filter(k => sum[k]).map(k => `<span class="rt-pill ${RT_CLS[k]}">${sum[k]} ${escapeHtml(labels[k] || k)}</span>`).join(" ")}</div>
        <div style="overflow-x:auto"><table class="leads-table rc-table"><thead><tr>
            <th>Mailbox</th><th>Replies land in</th><th>Test sent from</th><th>Result</th><th>What it means</th></tr></thead><tbody>
            ${rows.map(r => `<tr>
                <td><div style="font-weight:600">${escapeHtml(r.email || "")}</div><div class="text-muted" style="font-size:11px">${escapeHtml(r.provider || "")}${r.active ? "" : " · switched off"}</div></td>
                <td style="font-size:12px">${escapeHtml(r.replies_to || "-")}</td>
                <td style="font-size:12px">${escapeHtml(r.sent_from || "-")}</td>
                <td><span class="rt-pill ${RT_CLS[r.result] || ""}">${escapeHtml(labels[r.result] || r.result || "-")}</span></td>
                <td style="font-size:12px;max-width:420px">${escapeHtml(r.detail || "")}</td></tr>`).join("")}
        </tbody></table></div>`;
}


// ===========================================================================
// Send Report: emails sent per day / campaign / mailbox / stage
// ===========================================================================
const SR_STAGES = [["initial", "First email"], ["fu1", "Follow-up 1"], ["fu2", "Follow-up 2"], ["fu3", "Follow-up 3"], ["other", "Other"]];
const SR_PROVIDER = { google: "Google", zoho: "Zoho", microsoft: "Microsoft 365", brevo: "Brevo", sendgrid: "SendGrid",
    mailgun: "Mailgun", smtp2go: "SMTP2GO", ses: "Amazon SES", hostinger: "Hostinger", other: "Other" };
const sr = { inited: false, data: null, groups: [], sortKey: null, sortDir: -1 };

function srIsoDaysAgo(base, n) {
    const d = new Date(base + "T12:00:00");
    d.setDate(d.getDate() - n);
    return d.toISOString().slice(0, 10);
}

function srInit() {
    if (sr.inited) return;
    sr.inited = true;
    document.getElementById("sr-apply").addEventListener("click", srLoad);
    ["sr-campaign", "sr-provider", "sr-mode"].forEach(id => document.getElementById(id).addEventListener("change", srLoad));
    ["sr-from", "sr-to"].forEach(id => document.getElementById(id).addEventListener("change", () => {
        document.querySelectorAll("[data-sr-range]").forEach(x => x.classList.remove("active"));
        srLoad();
    }));
    document.getElementById("sr-mailbox").addEventListener("change", srLoad);
    document.getElementById("sr-group").addEventListener("change", srRender);
    document.getElementById("sr-table-search").addEventListener("input", srRenderTable);
    document.getElementById("sr-grid-search").addEventListener("input", srGrid);
    document.getElementById("sr-grid-zero").addEventListener("change", srGrid);
    document.getElementById("sr-csv").addEventListener("click", srCsv);
    document.querySelectorAll("[data-sr-range]").forEach(b => b.addEventListener("click", () => {
        const n = parseInt(b.dataset.srRange, 10);
        document.querySelectorAll("[data-sr-range]").forEach(x => x.classList.toggle("active", x === b));
        const today = (sr.data && sr.data.today) || new Date().toISOString().slice(0, 10);
        if (n === 1) {
            document.getElementById("sr-from").value = srIsoDaysAgo(today, 1);
            document.getElementById("sr-to").value = srIsoDaysAgo(today, 1);
        } else {
            document.getElementById("sr-from").value = n === 0 ? today : srIsoDaysAgo(today, n - 1);
            document.getElementById("sr-to").value = today;
        }
        srLoad();
    }));
}

async function renderSendReport() {
    srInit();
    await srLoad();
}

async function srLoad() {
    const note = document.getElementById("sr-note");
    note.textContent = "Loading...";
    const params = new URLSearchParams({
        date_from: document.getElementById("sr-from").value || "",
        date_to: document.getElementById("sr-to").value || "",
        campaign_id: document.getElementById("sr-campaign").value || "",
        mailbox: (document.getElementById("sr-mailbox").value || "").trim(),
        provider: document.getElementById("sr-provider").value || "",
        mode: document.getElementById("sr-mode").value || "night",
    });
    try {
        sr.data = await mbxApi("/api/send-report?" + params.toString());
    } catch (e) {
        note.textContent = "Couldn't load the report: " + e.message;
        return;
    }
    const d = sr.data;
    document.getElementById("sr-from").value = d.date_from;
    document.getElementById("sr-to").value = d.date_to;
    // campaign / provider / mailbox pickers (keep the current choice)
    const cSel = document.getElementById("sr-campaign"), cCur = cSel.value;
    const camps = Object.entries(d.campaigns || {}).sort((a, b) => (a[1].name || "").localeCompare(b[1].name || ""));
    cSel.innerHTML = `<option value="">All campaigns</option>` + camps.map(([id, c]) =>
        `<option value="${escapeHtml(id)}">${escapeHtml(c.name)}${c.state && c.state !== "running" ? ` (${c.state})` : ""}</option>`).join("");
    cSel.value = cCur;
    const pSel = document.getElementById("sr-provider"), pCur = pSel.value;
    const provs = [...new Set(Object.values(d.mailboxes || {}).map(m => m.provider || "other"))].sort();
    pSel.innerHTML = `<option value="">All providers</option>` + provs.map(p => `<option value="${escapeHtml(p)}">${escapeHtml(SR_PROVIDER[p] || p)}</option>`).join("");
    pSel.value = pCur;
    document.getElementById("sr-mailbox-list").innerHTML = Object.keys(d.mailboxes || {}).sort()
        .map(e => `<option value="${escapeHtml(e)}">${escapeHtml((d.mailboxes[e].name || "") + " · " + (SR_PROVIDER[d.mailboxes[e].provider] || d.mailboxes[e].provider))}</option>`).join("");
    note.textContent = d.mode === "night"
        ? "A day = one sending night (e.g. 22 Oct = 22 Oct 6:30 PM to 23 Oct 6:30 PM IST), the same way daily caps are counted."
        : "A day = calendar date in India time (sends after midnight count on the next date).";
    srRender();
}

function srAgg(keys) {
    const d = sr.data, out = new Map();
    for (const r of d.rows) {
        const k = keys.map(x => x === "day" ? r.day : x === "campaign" ? r.campaign_id : r.mailbox).join("\u0001");
        let g = out.get(k);
        if (!g) {
            g = { day: r.day, campaign_id: r.campaign_id, mailbox: r.mailbox, total: 0 };
            SR_STAGES.forEach(([s]) => g[s] = 0);
            out.set(k, g);
        }
        g[r.stage] = (g[r.stage] || 0) + r.count;
        g.total += r.count;
    }
    return [...out.values()];
}

function srRender() {
    const d = sr.data;
    if (!d) return;
    const rows = d.rows;
    const total = rows.reduce((n, r) => n + r.count, 0);
    const first = rows.filter(r => r.stage === "initial").reduce((n, r) => n + r.count, 0);
    const mailboxes = new Set(rows.map(r => r.mailbox)).size;
    const camps = new Set(rows.map(r => r.campaign_id)).size;
    const days = Math.max(1, Math.round((new Date(d.date_to) - new Date(d.date_from)) / 86400000) + 1);
    const fmt = n => Number(n).toLocaleString();
    const tile = (cls, label, value, sub) => `<div class="db-kpi ${cls}"><div class="db-kpi-label">${label}</div><div class="db-kpi-value">${value}</div><div class="db-kpi-sub">${sub}</div></div>`;
    document.getElementById("sr-tiles").innerHTML =
        tile("", "Emails sent", fmt(total), `${d.date_from === d.date_to ? dashDay(d.date_from) : dashDay(d.date_from) + " to " + dashDay(d.date_to)}`) +
        tile("", "First emails", fmt(first), `${fmt(total - first)} follow-ups`) +
        tile("", "Average per day", fmt(Math.round(total / days)), `over ${days} day${days === 1 ? "" : "s"}`) +
        tile("", "Mailboxes used", fmt(mailboxes), "sent at least one email") +
        tile("", "Campaigns", fmt(camps), "sent at least one email");
    srChart();
    srGrid();
    srRenderTable();
}

// Mailbox x day grid: rows = every SMTP mailbox, columns = days; cell = emails sent that day
function srGrid() {
    const d = sr.data, el = document.getElementById("sr-grid");
    if (!d || !el) return;
    const days = [];
    for (let t = new Date(d.date_from + "T12:00:00"); t <= new Date(d.date_to + "T12:00:00"); t.setDate(t.getDate() + 1)) days.push(t.toISOString().slice(0, 10));
    if (days.length > 62) { el.innerHTML = '<div class="text-muted" style="font-size:12px">Pick 62 days or fewer to see the grid.</div>'; return; }
    const cells = new Map(), rowTot = new Map(), colTot = new Map();      // "mailbox|day" -> {n, camps}
    d.rows.forEach(r => {
        const k = r.mailbox + "|" + r.day;
        let c = cells.get(k);
        if (!c) { c = { n: 0, camps: new Map() }; cells.set(k, c); }
        c.n += r.count;
        c.camps.set(r.campaign_id, (c.camps.get(r.campaign_id) || 0) + r.count);
        rowTot.set(r.mailbox, (rowTot.get(r.mailbox) || 0) + r.count);
        colTot.set(r.day, (colTot.get(r.day) || 0) + r.count);
    });
    const showZero = document.getElementById("sr-grid-zero").checked;
    const q = (document.getElementById("sr-grid-search").value || "").toLowerCase().trim();
    let boxes = showZero ? Object.keys(d.mailboxes || {}) : [...rowTot.keys()];
    boxes = [...new Set(boxes.concat([...rowTot.keys()]))].filter(m => {
        const meta = d.mailboxes[m] || {};
        return !q || (m + " " + (meta.name || "") + " " + (SR_PROVIDER[meta.provider] || meta.provider || "")).toLowerCase().includes(q);
    }).sort((a, b) => (rowTot.get(b) || 0) - (rowTot.get(a) || 0) || a.localeCompare(b));
    const max = Math.max(1, ...[...cells.values()].map(c => c.n));
    const shade = n => n ? `background: rgba(37, 99, 235, ${(0.12 + 0.78 * n / max).toFixed(2)}); color: ${n / max > 0.55 ? "#fff" : "inherit"};` : "";
    const fmt = n => Number(n).toLocaleString();
    const head = `<tr><th class="sr-gm">Mailbox</th>${days.map(x => `<th class="sr-gd" title="${x}">${x.slice(8)}<div>${new Date(x + "T12:00:00").toLocaleDateString([], { month: "short" })}</div></th>`).join("")}<th class="sr-gd">Total</th></tr>`;
    const body = boxes.map(m => {
        const meta = d.mailboxes[m] || {};
        return `<tr><td class="sr-gm"><div>${escapeHtml(m)}</div><div class="text-muted" style="font-size:10.5px">${escapeHtml([meta.name, SR_PROVIDER[meta.provider] || meta.provider, meta.active === false ? "off" : ""].filter(Boolean).join(" · "))}</div></td>
            ${days.map(day => {
                const c = cells.get(m + "|" + day);
                if (!c) return `<td class="sr-gc"></td>`;
                const tip = day + " · " + m + "\n" + [...c.camps.entries()].sort((a, b) => b[1] - a[1]).map(([cid, n]) => `${(d.campaigns[cid] || {}).name || cid}: ${n}`).join("\n");
                return `<td class="sr-gc has" style="${shade(c.n)}" title="${escapeHtml(tip)}" data-m="${escapeHtml(m)}" data-day="${day}">${fmt(c.n)}</td>`;
            }).join("")}<td class="sr-gc tot">${fmt(rowTot.get(m) || 0)}</td></tr>`;
    }).join("");
    const foot = `<tr class="cap-total"><td class="sr-gm"><b>All mailboxes</b></td>${days.map(day => `<td class="sr-gc tot">${colTot.get(day) ? fmt(colTot.get(day)) : ""}</td>`).join("")}<td class="sr-gc tot">${fmt([...colTot.values()].reduce((a, b) => a + b, 0))}</td></tr>`;
    el.innerHTML = boxes.length ? `<table class="sr-gtable"><thead>${head}</thead><tbody>${body}${foot}</tbody></table>`
        : '<div class="text-muted" style="font-size:12px;padding:8px">No emails were sent for these filters.</div>';
    el.querySelectorAll(".sr-gc.has").forEach(td => td.addEventListener("click", () => {
        // drill down: that mailbox on that day, split by campaign
        document.getElementById("sr-mailbox").value = td.dataset.m;
        document.getElementById("sr-from").value = td.dataset.day;
        document.getElementById("sr-to").value = td.dataset.day;
        document.getElementById("sr-group").value = "campaign,mailbox";
        srLoad().then(() => document.getElementById("sr-table").scrollIntoView({ behavior: "smooth", block: "start" }));
    }));
}

function srChart() {
    const d = sr.data, el = document.getElementById("sr-chart");
    const byDay = new Map();
    for (let t = new Date(d.date_from + "T12:00:00"); t <= new Date(d.date_to + "T12:00:00"); t.setDate(t.getDate() + 1)) {
        const day = t.toISOString().slice(0, 10);
        byDay.set(day, { day, first: 0, followups: 0 });
    }
    d.rows.forEach(r => { const x = byDay.get(r.day); if (x) x[r.stage === "initial" ? "first" : "followups"] += r.count; });
    const rows = [...byDay.values()];
    if (rows.length > 120) { el.innerHTML = '<div class="db-empty">Pick 120 days or fewer to see the chart.</div>'; return; }
    // Same chart as the Overview; click a day to see just that day
    drawDashColumns("sr-chart", rows, [
        { key: "first", label: "First emails", color: "var(--db-s1)" },
        { key: "followups", label: "Follow-ups", color: "var(--db-s2)" }], false, d.today);
    el.querySelectorAll(".db-hit").forEach(hit => hit.addEventListener("click", () => {
        const day = rows[Number(hit.dataset.i)].day;
        document.getElementById("sr-from").value = day;
        document.getElementById("sr-to").value = day;
        srLoad();
    }));
}

function srTableRows() {
    const d = sr.data;
    const keys = document.getElementById("sr-group").value.split(",");
    let rows = srAgg(keys).map(g => {
        const m = d.mailboxes[g.mailbox] || {};
        const c = d.campaigns[g.campaign_id] || {};
        return Object.assign(g, { campaign: c.name || g.campaign_id, campaign_state: c.state || "", mailbox_name: m.name || "",
            provider: SR_PROVIDER[m.provider] || m.provider || "", mailbox_active: m.active });
    });
    const q = (document.getElementById("sr-table-search").value || "").toLowerCase().trim();
    if (q) {
        const words = q.split(/\s+/);
        rows = rows.filter(r => { const t = keys.map(k => k === "day" ? r.day : k === "campaign" ? r.campaign + " " + r.campaign_state : r.mailbox + " " + r.mailbox_name + " " + r.provider).join(" ").toLowerCase();
            return words.every(w => t.includes(w)); });
    }
    const sk = sr.sortKey || (keys[0] === "day" ? "day" : "total");
    rows.sort((a, b) => { const x = a[sk], y = b[sk]; return (typeof x === "number" ? x - y : String(x).localeCompare(String(y))) * (sr.sortKey ? sr.sortDir : (sk === "day" ? -1 : -1)); });
    return { keys, rows };
}

function srRenderTable() {
    if (!sr.data) return;
    const { keys, rows } = srTableRows();
    const used = SR_STAGES.filter(([s]) => s !== "other" || rows.some(r => r.other));
    const head = keys.map(k => k === "day" ? ["day", "Day"] : k === "campaign" ? ["campaign", "Campaign"] : ["mailbox", "Mailbox"])
        .concat(used.map(([s, l]) => [s, l])).concat([["total", "Total"]]);
    const fmt = n => n ? Number(n).toLocaleString() : '<span class="text-muted">0</span>';
    const tot = {}; used.concat([["total"]]).forEach(([s]) => tot[s] = rows.reduce((n, r) => n + (r[s] || 0), 0));
    document.getElementById("sr-count").textContent = `${rows.length} row${rows.length === 1 ? "" : "s"}`;
    document.getElementById("sr-table").innerHTML = `<thead><tr>${head.map(([k, l]) => `<th data-k="${k}" class="sr-sort">${l}${sr.sortKey === k ? (sr.sortDir > 0 ? " ▲" : " ▼") : ""}</th>`).join("")}</tr></thead>
        <tbody>${rows.length ? rows.map(r => `<tr>${keys.map(k => k === "day" ? `<td style="white-space:nowrap">${r.day}</td>`
            : k === "campaign" ? `<td>${escapeHtml(r.campaign)}${r.campaign_state && r.campaign_state !== "running" ? ` <span class="text-muted" style="font-size:11px">(${escapeHtml(r.campaign_state)})</span>` : ""}</td>`
            : `<td><div>${escapeHtml(r.mailbox)}</div><div class="text-muted" style="font-size:11px">${escapeHtml([r.mailbox_name, r.provider, r.mailbox_active === false ? "switched off" : ""].filter(Boolean).join(" · "))}</div></td>`).join("")}
            ${used.map(([s]) => `<td>${fmt(r[s])}</td>`).join("")}<td><b>${Number(r.total).toLocaleString()}</b></td></tr>`).join("")
            : `<tr><td colspan="${head.length}" class="text-muted" style="padding:16px">No emails were sent for these filters.</td></tr>`}
        ${rows.length ? `<tr class="cap-total"><td colspan="${keys.length}"><b>Total</b></td>${used.map(([s]) => `<td><b>${Number(tot[s]).toLocaleString()}</b></td>`).join("")}<td><b>${Number(tot.total).toLocaleString()}</b></td></tr>` : ""}</tbody>`;
    document.querySelectorAll("#sr-table .sr-sort").forEach(th => th.addEventListener("click", () => {
        const k = th.dataset.k;
        sr.sortDir = sr.sortKey === k ? -sr.sortDir : (["day", "campaign", "mailbox"].includes(k) ? 1 : -1);
        sr.sortKey = k;
        srRenderTable();
    }));
}

function srCsv() {
    if (!sr.data) return;
    const { keys, rows } = srTableRows();
    const cols = keys.concat(keys.includes("mailbox") ? ["mailbox_name", "provider"] : []).concat(SR_STAGES.map(([s]) => s)).concat(["total"]);
    const label = { day: "day", campaign: "campaign", mailbox: "mailbox", mailbox_name: "mailbox_name", provider: "provider",
        initial: "first_email", fu1: "follow_up_1", fu2: "follow_up_2", fu3: "follow_up_3", other: "other", total: "total" };
    const esc = v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
    const csv = [cols.map(c => label[c]).join(",")].concat(rows.map(r => cols.map(c => esc(r[c] == null ? 0 : r[c])).join(","))).join("\n");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
    a.download = `send-report_${sr.data.date_from}_to_${sr.data.date_to}.csv`;
    document.body.appendChild(a); a.click(); a.remove();
}


// ===========================================================================
// Today: per campaign, what goes out today (first emails, follow-ups due, window, capacity)
// ===========================================================================
const TD_STATUS = {
    sending: ["Sending now", "good"], waiting_for_window: ["Starts later today", "info"], no_mailbox: ["No usable mailbox", "bad"],
    window_closed: ["Done for today", "muted"], nothing_due: ["Nothing due today", "muted"], not_a_sending_day: ["Not a sending day", "muted"],
    paused: ["Paused", "warn"], stopped: ["Stopped", "muted"],
    followups_on_hold: ["Follow-ups on hold", "warn"], global_limit: ["Daily limit reached", "bad"],
    due_later: ["Due later tonight", "info"], mailboxes_full: ["Mailboxes at today's limit", "bad"],
};
const td = { timer: null, inited: false, open: new Set() };

function tdTime(iso) {
    if (!iso) return "-";
    const d = new Date(iso);
    return d.toLocaleString([], { weekday: "short", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}

// Today's sending budget: what all mailboxes can still send, how much the campaigns already
// sending will use (first emails + follow-ups due), and what is free for a new campaign;
// then the same per mailbox.
function drawTodayBudget(d, fresh) {
    const s = d.summary, fmt = n => Number(n || 0).toLocaleString();
    const box = document.getElementById("td-budget");
    if (box && s.can_send != null) {
        const total = Math.max(1, s.can_send + (fresh ? 0 : s.sent_today));
        const pct = n => Math.max(0, Math.min(100, 100 * n / total)).toFixed(1);
        const planned = Math.min(s.planned, s.can_send), over = Math.max(0, s.planned - s.can_send);
        box.innerHTML = `
            <div class="td-bud-head">
                <div><div class="td-bud-label">${fresh ? "Can send tonight (from 6:30 PM)" : "Can still send today"}</div>
                    <div class="td-bud-big">${fmt(s.can_send)}</div>
                    <div class="db-muted">${fmt(s.mailboxes_with_room)} mailbox${s.mailboxes_with_room === 1 ? "" : "es"} with free room${d.global_limit ? ` · global daily limit ${fmt(d.global_limit)}` : ""}</div></div>
                <div class="td-bud-stat"><span class="td-dot planned"></span><div><b>${fmt(s.planned)}</b> already planned
                    <div class="db-muted">${fmt(s.first_emails_today)} first emails · ${fmt(s.followups_today)} follow-ups, in running campaigns</div></div></div>
                <div class="td-bud-stat"><span class="td-dot free"></span><div><b>${fmt(s.free)}</b> free for a new campaign
                    <div class="db-muted">${over ? `<span class="db-warn-text">${fmt(over)} planned emails won't fit today</span>` : "after everything planned goes out"}</div></div></div>
                ${fresh ? "" : `<div class="td-bud-stat"><span class="td-dot sent"></span><div><b>${fmt(s.sent_today)}</b> sent so far<div class="db-muted">this sending day</div></div></div>`}
            </div>
            ${fresh && s.can_send_now != null ? `<div class="td-now-row"><b>Right now (until 6:30 PM):</b> ${fmt(s.can_send_now)} can still go out from last night's limits,
                <b>${fmt(s.free_now)}</b> free for a new campaign on ${fmt(s.mailboxes_free_now)} mailbox${s.mailboxes_free_now === 1 ? "" : "es"}. At 6:30 PM every mailbox gets its full limit again.</div>` : ""}
            <div class="td-bar" role="img" aria-label="${fmt(s.sent_today)} sent, ${fmt(planned)} planned, ${fmt(s.free)} free">
                ${fresh ? "" : `<span class="sent" style="width:${pct(s.sent_today)}%"></span>`}<span class="planned" style="width:${pct(planned)}%"></span><span class="free" style="width:${pct(s.free)}%"></span>
            </div>`;
    }
    const table = document.getElementById("td-mailboxes");
    if (!table || !d.mailboxes) return;
    const q = document.getElementById("td-mb-q"), only = document.getElementById("td-mb-free");
    if (q && !q.dataset.wired) {
        q.dataset.wired = "1";
        q.addEventListener("input", () => drawTodayBudget(td.last || d, td.lastFresh));
        only.addEventListener("change", () => drawTodayBudget(td.last || d, td.lastFresh));
    }
    td.last = d; td.lastFresh = fresh;
    const words = (q && q.value || "").toLowerCase().split(/\s+/).filter(Boolean);
    const rows = d.mailboxes.filter(m => (!only || !only.checked || m.free > 0 || m.free_now > 0) && words.every(w =>
        [m.email, m.name, OPP_PROVIDER[m.provider] || m.provider, (m.campaigns || []).join(" "), m.why].join(" ").toLowerCase().includes(w)));
    const tag = p => p ? `<span class="opp-prov opp-prov-${escapeHtml(p)}">${escapeHtml(OPP_PROVIDER[p] || p)}</span>` : "";
    const nowCols = fresh && d.mailboxes.some(m => m.left_now != null);
    table.innerHTML = `<thead><tr><th>Mailbox</th><th class="num">Daily limit</th><th class="num">Sent</th>${nowCols ? '<th class="num">Left now</th><th class="num">Free now</th>' : ""}<th class="num">${fresh ? "From 6:30 PM" : "Left"}</th><th class="num">Planned</th><th class="num">Free${fresh ? " tonight" : ""}</th><th>Used by</th></tr></thead><tbody>` +
        (rows.length ? rows.map(m => `<tr class="${m.usable || m.usable_now ? "" : "td-mb-off"}">
            <td><div style="word-break:break-all">${escapeHtml(m.email)}</div>${tag(m.provider)}${m.usable ? "" : ` <span class="db-muted">${escapeHtml(m.why)}</span>`}</td>
            <td class="num">${fmt(m.daily_cap)}</td><td class="num">${fmt(m.sent_today)}</td>${nowCols ? `<td class="num">${fmt(m.left_now)}</td><td class="num"><b class="${m.free_now ? "td-free" : ""}">${fmt(m.free_now)}</b></td>` : ""}<td class="num">${fmt(m.left)}</td>
            <td class="num">${fmt(m.planned)}</td><td class="num"><b class="${m.free ? "td-free" : ""}">${fmt(m.free)}</b></td>
            <td class="db-muted" style="font-size:12px">${(m.campaigns || []).length ? escapeHtml(m.campaigns.slice(0, 3).join(", ")) + (m.campaigns.length > 3 ? ` +${m.campaigns.length - 3} more` : "") : "No campaign"}</td>
        </tr>`).join("") : `<tr><td colspan="${nowCols ? 9 : 7}" class="db-empty">No mailbox matches.</td></tr>`) + "</tbody>";
}

// Delete a campaign: shows what goes (leads, sends, replies, hot leads), offers the leads
// download first, and asks for the campaign's name. People who replied or bounced there
// stay protected in every other campaign (remembered_contacts on the server).
async function openDeleteCampaign(campaignId) {
    let p;
    try { p = await mbxApi(`/api/campaigns/${encodeURIComponent(campaignId)}/delete-preview`); }
    catch (e) { alert("Couldn't load the campaign: " + e.message); return; }
    const fmt = n => Number(n || 0).toLocaleString();
    document.getElementById("del-modal")?.remove();
    const ov = document.createElement("div");
    ov.id = "del-modal";
    ov.className = "sched-overlay";
    ov.innerHTML = `<div class="sched-box glass-card del-box" role="dialog" aria-modal="true" aria-labelledby="del-title">
        <h3 id="del-title" style="margin:0 0 4px;">Delete “${escapeHtml(p.name)}”?</h3>
        <div class="text-muted" style="font-size:12.5px;margin-bottom:12px">This can't be undone.</div>
        ${p.running ? `<div class="del-warn">It is running now: it stops at once.</div>` : ""}
        <ul class="del-list">
            <li><b>${fmt(p.leads)}</b> leads and their emails, history and drafts are deleted${p.waiting ? ` (${fmt(p.waiting)} not emailed yet)` : ""}</li>
            <li><b>${fmt(p.sent)}</b> emails sent: they still count in the Overview totals</li>
            ${p.replied ? `<li><b>${fmt(p.replied)}</b> people replied${p.hot ? `, <b>${fmt(p.hot)}</b> of them hot leads` : ""}: they leave Opportunities and the lead lists</li>` : ""}
            <li><b>${fmt(p.remembered)}</b> who replied, bounced or unsubscribed are kept on a do-not-email list, so no other campaign emails them again</li>
        </ul>
        <button type="button" class="btn btn-secondary btn-sm" id="del-download">⬇ Download its leads first (CSV)</button>
        <label class="sched-label" style="margin-top:14px">Type the campaign's name to delete it
            <input type="text" id="del-name" class="form-control" autocomplete="off" placeholder="${escapeHtml(p.name)}"></label>
        <div class="sched-msg" id="del-msg" role="alert"></div>
        <div style="display:flex;justify-content:flex-end;gap:8px">
            <button type="button" class="btn btn-secondary btn-sm" id="del-cancel">Cancel</button>
            <button type="button" class="btn btn-danger btn-sm" id="del-go" disabled>Delete campaign</button>
        </div></div>`;
    document.body.appendChild(ov);
    const $ = id => document.getElementById(id);
    const before = document.activeElement;
    const close = () => { ov.remove(); document.removeEventListener("keydown", onKey); if (before && before.focus) before.focus(); };
    const onKey = e => { if (e.key === "Escape") close(); };
    document.addEventListener("keydown", onKey);
    ov.addEventListener("click", e => { if (e.target === ov) close(); });
    $("del-cancel").addEventListener("click", close);
    $("del-name").addEventListener("input", () => { $("del-go").disabled = $("del-name").value.trim() !== p.name.trim(); });
    $("del-name").focus();
    $("del-download").addEventListener("click", () => downloadLeadsExport(
        `/api/leads/export?campaign_id=${encodeURIComponent(campaignId)}&include_junk=true`, $("del-download"),
        "⬇ Download its leads first (CSV)", `${p.name.replace(/[^\w.-]+/g, "_")}_leads.csv`));
    $("del-go").addEventListener("click", async () => {
        $("del-go").disabled = true;
        $("del-msg").textContent = "";
        try {
            await mbxApi(`/api/campaigns/delete/${encodeURIComponent(campaignId)}`, { method: "POST", body: { confirm_name: $("del-name").value.trim() } });
            close();
            state.selectedLeadId = null;
            const workspace = document.getElementById("email-editor-workspace");
            const emptyState = document.getElementById("email-editor-empty-state");
            if (workspace) workspace.style.display = "none";
            if (emptyState) emptyState.style.display = "block";
            await fetchCampaigns();
            await fetchState();
        } catch (e) { $("del-msg").textContent = e.message; $("del-go").disabled = false; }
    });
}

async function renderToday() {
    if (!td.inited) {
        td.inited = true;
        document.getElementById("td-refresh").addEventListener("click", renderToday);
        td.timer = setInterval(() => {
            const pane = document.getElementById("tab-today");
            if (pane && pane.classList.contains("active") && !document.hidden) renderToday();
        }, 60000);
    }
    let d;
    try { d = await mbxApi("/api/today-plan"); }
    catch (e) { document.getElementById("td-table").innerHTML = `<tr><td style="color:var(--color-danger)">Couldn't load today's plan: ${escapeHtml(e.message)}</td></tr>`; return; }
    const fmt = n => Number(n || 0).toLocaleString();
    const s = d.summary;
    document.getElementById("td-now").innerHTML = `<b>${escapeHtml(tdTime(d.now))}</b> India time · sending night of ${escapeHtml(dashDay(d.today))} ·
        <span class="td-pill ${d.automation_mode ? "good" : "warn"}">${d.automation_mode ? "Auto mode on: first emails go without approval" : "Auto mode off: first emails need approval"}</span>`;
    document.getElementById("td-alert").innerHTML =
        (d.global_limit_hit ? `<div class="td-alert bad">⛔ <b>Global daily limit reached:</b> ${fmt(d.global_sent_today)} emails sent today against a limit of ${fmt(d.global_limit)} (Settings → daily limit). Nothing more goes out from any campaign until tomorrow. Raise the limit in Settings to keep sending.</div>`
            : d.global_limit ? `<div class="td-note">Global daily limit: ${fmt(d.global_sent_today)} of ${fmt(d.global_limit)} used today (Settings → daily limit).</div>` : "")
        + (d.followups_held ? `<div class="td-alert">⚠ <b>Follow-ups are on hold in every campaign:</b> ${escapeHtml((d.held_by || []).join(", "))} still ${(d.held_by || []).length === 1 ? "has" : "have"} first emails waiting, and the engine sends all first emails before any follow-up. Follow-ups start once those are out (or pause ${(d.held_by || []).length === 1 ? "that campaign" : "those campaigns"}).</div>` : "");
    const tile = (cls, label, value, sub) => `<div class="db-kpi ${cls}"><div class="db-kpi-label">${label}</div><div class="db-kpi-value">${value}</div><div class="db-kpi-sub">${sub}</div></div>`;
    // Before 6:30 PM the mailboxes still show last night's leftovers; what matters is
    // tonight, when every mailbox gets its full daily limit back.
    const fresh = !!d.reset_pending;
    const room = fresh ? s.capacity_tonight : s.capacity_left;
    const capByGlobal = d.global_limit && d.global_limit < room;
    const tight = room < s.first_emails_today + s.followups_today;
    document.getElementById("td-tiles").innerHTML =
        tile("", "Campaigns sending", fmt(s.campaigns_sending_today), "running and inside their hours tonight") +
        tile("", "First emails to send", fmt(s.first_emails_today), "new leads waiting for their first email") +
        tile("", "Follow-ups due", fmt(s.followups_today), "their wait is over by the end of tonight") +
        tile("", "Sent so far", fmt(s.sent_today), "tonight, all campaigns together") +
        (fresh
            ? tile("td-tonight " + (tight ? "warn" : ""), "Can send tonight", fmt(room),
                `from 6:30 PM: ${fmt(s.mailboxes_tonight)} mailboxes at their full daily limit` +
                (capByGlobal ? `<br><span class="db-warn-text">The global daily limit (${fmt(d.global_limit)}) stops it sooner</span>` : "") +
                `<br><span class="db-muted">left now from last night: ${fmt(s.capacity_left)}</span>`)
            : tile(tight ? "warn" : "", "Room left", fmt(room), (tight ? `<span class="db-warn-text">Not enough room for everything due</span>` : "emails the mailboxes can still send tonight") +
                (capByGlobal ? `<br><span class="db-warn-text">The global daily limit (${fmt(d.global_limit)}) stops it sooner</span>` : "")));
    drawTodayBudget(d, fresh);
    const delays = document.getElementById("td-delays");
    if (delays && d.delays_hours) delays.textContent = `follow-up 1 after ${d.delays_hours.fu1}h, follow-up 2 after ${d.delays_hours.fu2}h, follow-up 3 after ${d.delays_hours.fu3}h, set in Settings`;
    const rows = d.campaigns;
    document.getElementById("td-table").innerHTML = `<thead><tr><th></th><th>Campaign</th><th>Tonight</th><th class="num">First emails</th><th class="num">Follow-ups due</th><th class="num">Sent</th><th>Mailboxes</th></tr></thead><tbody>` +
        (rows.length ? rows.map(r => {
            td.rows = td.rows || {}; td.rows[r.id] = r;
            const st = TD_STATUS[r.status] || [r.status, "muted"];
            const fu = r.followups_due;
            const shortBy = fresh ? Math.max(0, r.planned - r.capacity_tonight) : r.short_by;
            const short = shortBy > 0 && ["sending", "waiting_for_window", "no_mailbox"].includes(r.status);
            const open = td.open.has(r.id);
            const hm = iso => tdTime(iso).split(", ").pop();
            const note = r.status === "due_later" && r.first_due_tonight ? `first follow-up due ${hm(r.first_due_tonight)}`
                : r.status === "sending" && r.first_due_tonight && !r.first_ready ? `${fmt(r.overdue)} due now, more from ${hm(r.first_due_tonight)}` : "";
            return `<tr class="td-row${open ? " open" : ""}" data-id="${escapeHtml(r.id)}" title="Click for this campaign's mailboxes and upcoming follow-ups">
                <td class="td-caret">${open ? "▾" : "▸"}</td>
                <td><div class="db-name">${escapeHtml(r.name)}</div>
                    <span class="td-pill ${st[1]}">${st[0]}</span>
                    ${r.start_date ? `<div class="td-sched">⏰ Starts ${escapeHtml(fmtStartAt(r.start_date))}</div>` : ""}${note ? `<div class="db-muted">${note}</div>` : ""}${short ? `<div class="td-short">${fmt(shortBy)} won't fit tonight</div>` : ""}</td>
                <td style="white-space:nowrap">${r.sending_day ? `${hm(r.window_start)} – ${hm(r.window_end)}` : "Not a sending day"}
                    <div class="db-muted">${tdStarts(r)}</div>
                    <button type="button" class="db-linkbtn td-edit-window" data-id="${escapeHtml(r.id)}">Change hours</button></td>
                <td class="num">${fmt(r.first_ready)}${r.first_unapproved ? `<div class="db-muted">+${fmt(r.first_unapproved)} need approval</div>` : ""}${r.drafting ? `<div class="db-muted">+${fmt(r.drafting)} being written</div>` : ""}</td>
                <td class="num"><b>${fmt(r.followups_due_total)}</b><div class="db-muted">1st ${fmt(fu.fu1)} · 2nd ${fmt(fu.fu2)} · 3rd ${fmt(fu.fu3)}</div>${r.overdue ? `<div class="db-muted">${fmt(r.overdue)} overdue</div>` : ""}</td>
                <td class="num">${fmt(r.sent_today)}</td>
                <td>${r.mailboxes_usable} of ${r.mailboxes} usable<div class="db-muted">${fmt(fresh ? r.capacity_tonight : r.capacity_left)} emails ${fresh ? "tonight" : "of room"}</div></td></tr>
                ${open ? `<tr class="td-detail"><td></td><td colspan="6">${tdDetail(r)}</td></tr>` : ""}`;
        }).join("") : `<tr><td colspan="7" class="db-empty">No campaigns yet.</td></tr>`) + "</tbody>";
    document.querySelectorAll("#td-table .td-edit-window").forEach(b => b.addEventListener("click", ev => {
        ev.stopPropagation();
        const r = td.rows[b.dataset.id];
        openScheduleEditor(r.id, r.name, r.schedule, renderToday);
    }));
    document.querySelectorAll("#td-table .td-row").forEach(tr => tr.addEventListener("click", () => {
        const id = tr.dataset.id;
        td.open.has(id) ? td.open.delete(id) : td.open.add(id);
        renderToday();
    }));
}

function tdStarts(r) {
    const hm = iso => tdTime(iso).split(", ").pop();
    if (r.starts_now) return "sending now";
    if (r.starts_at) return `starts ${hm(r.starts_at)}`;
    if (r.starts_note) return `<span class="text-muted">${escapeHtml(r.starts_note)}</span>`;
    if (r.next_window) return `<span class="text-muted">next window ${escapeHtml(tdTime(r.next_window))}</span>`;
    return "";
}

// ---- Edit a campaign's sending window (timezone, from / to, days, all day) ----
let _tzCache = null;
const SCHED_DAYS = [["mon", "Mon"], ["tue", "Tue"], ["wed", "Wed"], ["thu", "Thu"], ["fri", "Fri"], ["sat", "Sat"], ["sun", "Sun"]];
const _hhmm = m => `${String(Math.floor((m || 0) / 60) % 24).padStart(2, "0")}:${String((m || 0) % 60).padStart(2, "0")}`;

async function openScheduleEditor(campaignId, name, sched, onSaved) {
    sched = sched || {};
    if (!_tzCache) {
        try { _tzCache = (await mbxApi("/api/timezones")).timezones; } catch (e) { _tzCache = [{ value: "Asia/Kolkata", label: "India (IST)" }]; }
    }
    const from = sched.from_minutes == null ? 1110 : sched.from_minutes;
    const to = sched.to_minutes == null ? 30 : sched.to_minutes;
    const instant = from === 0 && to >= 1440;
    const days = sched.days || ["mon", "tue", "wed", "thu", "fri", "sat"];
    const tz = sched.timezone || "Asia/Kolkata";
    let ov = document.getElementById("sched-modal");
    if (ov) ov.remove();
    ov = document.createElement("div");
    ov.id = "sched-modal";
    ov.className = "sched-overlay";
    ov.innerHTML = `<div class="sched-box glass-card" role="dialog" aria-label="Edit sending window">
        <h3 style="margin:0 0 4px;">Sending window</h3>
        <div class="text-muted" style="font-size:12px;margin-bottom:12px;">${escapeHtml(name || "")}</div>
        <label class="sched-label">Timezone
            <select id="sched-tz" class="form-control">${_tzCache.map(t => `<option value="${escapeHtml(t.value)}" ${t.value === tz ? "selected" : ""}>${escapeHtml(t.label)}</option>`).join("")}
            ${_tzCache.some(t => t.value === tz) ? "" : `<option value="${escapeHtml(tz)}" selected>${escapeHtml(tz)}</option>`}</select></label>
        <label class="sched-check"><input type="checkbox" id="sched-instant" ${instant ? "checked" : ""}> Send all day (no time window)</label>
        <button type="button" class="btn btn-secondary btn-sm" id="sched-anytime" style="margin:0 0 10px;">Any time, every day (send now)</button>
        <div class="sched-times" id="sched-times">
            <label class="sched-label">From<input type="time" id="sched-from" class="form-control" value="${_hhmm(from)}"></label>
            <label class="sched-label">To<input type="time" id="sched-to" class="form-control" value="${_hhmm(to)}"></label>
        </div>
        <div class="sched-days">${SCHED_DAYS.map(([k, l]) => `<label><input type="checkbox" class="sched-day" value="${k}" ${days.includes(k) ? "checked" : ""}> ${l}</label>`).join("")}</div>
        <div class="text-muted" id="sched-preview" style="font-size:12px;margin:10px 0;"></div>
        <div class="sched-msg" id="sched-msg"></div>
        <div style="display:flex;gap:8px;justify-content:flex-end;">
            <button type="button" class="btn btn-secondary btn-sm" id="sched-cancel">Cancel</button>
            <button type="button" class="btn btn-primary btn-sm" id="sched-save">Save window</button>
        </div></div>`;
    document.body.appendChild(ov);
    const $ = id => document.getElementById(id);
    const preview = () => {
        const inst = $("sched-instant").checked;
        $("sched-times").style.opacity = inst ? .4 : 1;
        $("sched-from").disabled = $("sched-to").disabled = inst;
        const f = $("sched-from").value, t = $("sched-to").value;
        const d = [...document.querySelectorAll(".sched-day:checked")].map(x => x.nextSibling.textContent.trim());
        $("sched-preview").textContent = inst ? `Sends at any time on ${d.join(", ") || "no days"}.`
            : `Sends ${f} to ${t}${t <= f ? " (crosses midnight: ends the next morning)" : ""} on ${d.join(", ") || "no days"}. Takes effect within a minute; it never sends outside this window.`;
    };
    ov.querySelectorAll("input,select").forEach(el => el.addEventListener("change", preview));
    ov.querySelectorAll("input[type=time]").forEach(el => el.addEventListener("input", preview));
    $("sched-anytime").addEventListener("click", () => {
        $("sched-instant").checked = true;
        document.querySelectorAll(".sched-day").forEach(cb => { cb.checked = true; });
        preview();
    });
    preview();
    const close = () => ov.remove();
    $("sched-cancel").addEventListener("click", close);
    ov.addEventListener("click", e => { if (e.target === ov) close(); });
    $("sched-save").addEventListener("click", async () => {
        const body = { timezone: $("sched-tz").value, from_time: $("sched-from").value || "18:30", to_time: $("sched-to").value || "00:30",
                       days: [...document.querySelectorAll(".sched-day:checked")].map(x => x.value), instant: $("sched-instant").checked };
        if (!body.days.length) { $("sched-msg").textContent = "Pick at least one day."; return; }
        if (!body.instant && body.from_time === body.to_time) { $("sched-msg").textContent = "From and To can't be the same time (tick 'Send all day' instead)."; return; }
        $("sched-save").disabled = true;
        try {
            await mbxApi(`/api/campaigns/${encodeURIComponent(campaignId)}/schedule`, { method: "POST", body });
            close();
            if (typeof fetchCampaigns === "function") await fetchCampaigns();
            if (onSaved) onSaved();
        } catch (e) { $("sched-msg").textContent = e.message; $("sched-save").disabled = false; }
    });
}

function tdDetail(r) {
    const up = Object.entries(r.upcoming || {});
    return `<div class="td-detail-grid">
        <div><div class="td-detail-title">Mailboxes of this campaign</div>
            ${r.mailbox_list.length ? r.mailbox_list.map(m => `<div class="td-mb ${m.usable ? "" : "off"}">${escapeHtml(m.email)} <span class="text-muted">· ${m.usable ? `${m.left} left today` : escapeHtml(m.why)}</span></div>`).join("")
                : '<div class="text-muted">Uses every mailbox (no restriction).</div>'}</div>
        <div><div class="td-detail-title">Next follow-up</div><div>${r.next_followup ? escapeHtml(tdTime(r.next_followup)) : '<span class="text-muted">None scheduled.</span>'}</div>
            <div class="td-detail-title" style="margin-top:10px">Follow-ups coming up (next days)</div>
            ${up.length ? up.map(([day, n]) => `<div>${escapeHtml(day)}: <b>${n}</b></div>`).join("") : '<div class="text-muted">None scheduled.</div>'}</div>
    </div>`;
}


// ===========================================================================
// Tracking report: who opened / clicked / bounced / complained / unsubscribed / became junk
// ===========================================================================
const TR_EVENTS = [["opened", "Opened", "good"], ["clicked", "Clicked", "good"], ["hard_bounce", "Hard bounced", "bad"],
    ["soft_bounce", "Soft bounced", "warn"], ["spam", "Spam complaints", "bad"], ["unsubscribe", "Unsubscribed", "warn"],
    ["invalid", "Invalid address", "warn"], ["junk", "Junk", "bad"]];
const TR_SOURCE = { relay: "relay report", inbox: "bounce notice in inbox", smtp: "refused at send", import: "invalid at import", status: "lead status" };
const tr = { data: null, inited: false, sel: null };

async function loadTrackingReport() {
    if (!tr.inited) {
        tr.inited = true;
        document.getElementById("tr-days").addEventListener("change", loadTrackingReport);
        ["tr-group", "tr-campaign"].forEach(id => document.getElementById(id).addEventListener("change", () => { tr.sel = null; renderTrackingReport(); }));
        document.getElementById("tr-search").addEventListener("input", renderTrackingReport);
    }
    try {
        tr.data = await mbxApi("/api/tracking/report?days=" + document.getElementById("tr-days").value);
    } catch (e) {
        document.getElementById("tr-table").innerHTML = `<tr><td style="color:var(--color-danger)">Couldn't load the tracking report: ${escapeHtml(e.message)}</td></tr>`;
        return;
    }
    const sel = document.getElementById("tr-campaign"), cur = sel.value;
    sel.innerHTML = `<option value="">All campaigns</option>` + Object.entries(tr.data.campaigns || {})
        .sort((a, b) => (a[1].name || "").localeCompare(b[1].name || ""))
        .map(([id, c]) => `<option value="${escapeHtml(id)}">${escapeHtml(c.name)}</option>`).join("");
    sel.value = cur;
    tr.sel = null;
    renderTrackingReport();
}

function trKey(keys, r) { return keys.map(k => k === "day" ? r.day : k === "campaign" ? r.campaign_id : r.mailbox).join("\u0001"); }

function renderTrackingReport() {
    const d = tr.data;
    if (!d) return;
    const keys = document.getElementById("tr-group").value.split(",");
    const camp = document.getElementById("tr-campaign").value;
    const q = (document.getElementById("tr-search").value || "").toLowerCase().trim();
    const facts = d.facts.filter(f => !camp || f.campaign_id === camp);
    const sent = d.sent.filter(r => !camp || r.campaign_id === camp);
    const groups = new Map();
    const grp = (r) => {
        const k = trKey(keys, r);
        let g = groups.get(k);
        if (!g) { g = { key: k, day: r.day, campaign_id: r.campaign_id, mailbox: r.mailbox, sent: 0, relaySent: 0, ev: {} }; groups.set(k, g); }
        return g;
    };
    sent.forEach(r => { const g = grp(r); g.sent += r.count; if ((d.mailboxes[r.mailbox] || {}).relay) g.relaySent += r.count; });
    facts.forEach(f => { const g = grp(f); (g.ev[f.event] = g.ev[f.event] || new Set()).add(f.email || f.ts); });
    let rows = [...groups.values()].map(g => {
        const m = d.mailboxes[g.mailbox] || {};
        const c = d.campaigns[g.campaign_id] || {};
        return Object.assign(g, { mname: m.name || "", provider: m.provider || "", relay: !!m.relay, cname: c.name || (g.campaign_id ? g.campaign_id : "(no campaign)") });
    });
    if (q) rows = rows.filter(r => keys.map(k => k === "day" ? r.day : k === "campaign" ? r.cname : `${r.mailbox} ${r.mname} ${r.provider}`).join(" ").toLowerCase().includes(q));
    rows.sort((a, b) => keys[0] === "day" ? b.day.localeCompare(a.day) : (b.sent - a.sent) || a.key.localeCompare(b.key));
    const n = (r, e) => r.ev[e] ? r.ev[e].size : 0;
    const fmt = x => Number(x || 0).toLocaleString();
    const pct = (a, b) => b ? (100 * a / b).toFixed(1) + "%" : "–";
    // tiles over everything shown
    const uniq = e => new Set(facts.filter(f => f.event === e && rows.some(r => r.key === trKey(keys, f))).map(f => f.email)).size;
    const totSent = rows.reduce((x, r) => x + r.sent, 0), relaySent = rows.reduce((x, r) => x + r.relaySent, 0);
    const tile = (cls, label, value, sub) => `<div class="rc-tile ${cls}"><div class="rc-tile-label">${label}</div><div class="rc-tile-value">${value}</div><div class="rc-tile-sub">${sub}</div></div>`;
    document.getElementById("tr-tiles").innerHTML =
        tile("", "Emails sent", fmt(totSent), `${d.since} to ${d.today}`) +
        tile("new", "Opened", fmt(uniq("opened")), relaySent ? `${pct(uniq("opened"), relaySent)} of ${fmt(relaySent)} relay sends` : "no relay sends in range") +
        tile("", "Clicked", fmt(uniq("clicked")), "people who clicked a link") +
        tile("bad", "Hard bounced", fmt(uniq("hard_bounce")), `${pct(uniq("hard_bounce"), totSent)} of sends`) +
        tile("bad", "Spam complaints", fmt(uniq("spam")), `${fmt(uniq("unsubscribe"))} unsubscribed`) +
        tile("bad", "Junk", fmt(uniq("junk")), "leads marked junk / bounced / unsubscribed");
    const head = keys.map(k => k === "day" ? "Day" : k === "campaign" ? "Campaign" : "Mailbox")
        .concat(["Sent", "Opened", "Open %", "Clicked", "Hard bounced", "Bounce %", "Soft bounced", "Spam", "Unsub", "Invalid", "Junk"]);
    const cell = (r, e, cls) => { const v = n(r, e); if ((e === "opened" || e === "clicked") && !r.relay && keys.includes("mailbox") && !v) return '<td class="text-muted">–</td>';
        return v ? `<td><a href="#" class="tr-num ${cls}" data-k="${escapeHtml(r.key)}" data-e="${e}">${fmt(v)}</a></td>` : '<td class="text-muted">0</td>'; };
    document.getElementById("tr-table").innerHTML = `<thead><tr>${head.map(h => `<th>${h}</th>`).join("")}</tr></thead><tbody>` +
        (rows.length ? rows.map(r => `<tr>${keys.map(k => k === "day" ? `<td style="white-space:nowrap">${r.day}</td>`
                : k === "campaign" ? `<td>${escapeHtml(r.cname)}</td>`
                : `<td><div>${escapeHtml(r.mailbox)}</div><div class="text-muted" style="font-size:11px">${escapeHtml([r.mname, SR_PROVIDER[r.provider] || r.provider].filter(Boolean).join(" · "))}</div></td>`).join("")}
            <td><b>${fmt(r.sent)}</b></td>${cell(r, "opened", "good")}
            <td>${keys.includes("mailbox") && !r.relay ? '<span class="text-muted">–</span>' : pct(n(r, "opened"), r.relaySent)}</td>
            ${cell(r, "clicked", "good")}${cell(r, "hard_bounce", "bad")}<td>${pct(n(r, "hard_bounce"), r.sent)}</td>
            ${cell(r, "soft_bounce", "warn")}${cell(r, "spam", "bad")}${cell(r, "unsubscribe", "warn")}${cell(r, "invalid", "warn")}${cell(r, "junk", "bad")}</tr>`).join("")
            : `<tr><td colspan="${head.length}" class="text-muted" style="padding:14px">Nothing sent or tracked in this period.</td></tr>`) + "</tbody>";
    document.querySelectorAll("#tr-table .tr-num").forEach(a => a.addEventListener("click", ev => {
        ev.preventDefault();
        tr.sel = { key: a.dataset.k, event: a.dataset.e };
        renderTrPeople(keys, facts, rows);
    }));
    renderTrPeople(keys, facts, rows);
}

function renderTrPeople(keys, facts, rows) {
    const box = document.getElementById("tr-people");
    if (!tr.sel) { box.innerHTML = ""; return; }
    const d = tr.data;
    const row = rows.find(r => r.key === tr.sel.key);
    const label = (TR_EVENTS.find(x => x[0] === tr.sel.event) || [0, tr.sel.event])[1];
    const seen = new Set();
    const list = facts.filter(f => f.event === tr.sel.event && trKey(keys, f) === tr.sel.key)
        .sort((a, b) => String(b.ts).localeCompare(String(a.ts)))
        .filter(f => { const k = f.email || f.ts; if (seen.has(k)) return false; seen.add(k); return true; });
    const title = row ? keys.map(k => k === "day" ? row.day : k === "campaign" ? row.cname : row.mailbox).join(" · ") : "";
    box.innerHTML = `<div class="tr-people">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px;">
            <b>${escapeHtml(label)}: ${list.length} ${list.length === 1 ? "person" : "people"}</b><span class="text-muted">${escapeHtml(title)}</span>
            <span style="flex:1"></span>
            <button class="btn btn-secondary btn-mini" id="tr-people-csv" type="button">Download CSV</button>
            <button class="btn btn-secondary btn-mini" id="tr-people-close" type="button">Close</button>
        </div>
        <div style="overflow-x:auto;max-height:420px;"><table class="leads-table"><thead><tr><th>Email</th><th>Name / company</th><th>Campaign</th><th>Mailbox</th><th>When</th><th>Source / detail</th></tr></thead><tbody>
        ${list.map(f => `<tr><td>${escapeHtml(f.email)}</td><td>${escapeHtml(f.name)}<div class="text-muted" style="font-size:11px">${escapeHtml(f.company)}</div></td>
            <td>${escapeHtml((d.campaigns[f.campaign_id] || {}).name || "")}</td><td style="font-size:12px">${escapeHtml(f.mailbox)}</td>
            <td style="white-space:nowrap;font-size:12px">${escapeHtml(String(f.ts || "").replace("T", " ").slice(0, 16))}</td>
            <td style="font-size:12px">${escapeHtml(TR_SOURCE[f.source] || f.source)}${f.detail ? `<div class="text-muted">${escapeHtml(f.detail)}</div>` : ""}</td></tr>`).join("")}
        </tbody></table></div></div>`;
    document.getElementById("tr-people-close").addEventListener("click", () => { tr.sel = null; box.innerHTML = ""; });
    document.getElementById("tr-people-csv").addEventListener("click", () => {
        const esc = v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
        const csv = ["event,email,name,company,campaign,mailbox,when,source,detail"].concat(list.map(f => [label, f.email, f.name, f.company,
            (d.campaigns[f.campaign_id] || {}).name || "", f.mailbox, f.ts, TR_SOURCE[f.source] || f.source, f.detail].map(esc).join(","))).join("\n");
        const a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
        a.download = `${tr.sel.event}_${(title || "all").replace(/[^a-z0-9@._-]+/gi, "_")}.csv`;
        document.body.appendChild(a); a.click(); a.remove();
    });
    box.scrollIntoView({ behavior: "smooth", block: "nearest" });
}


// ---- Mailbox Availability: bulk daily limits (e.g. "50 from every healthy mailbox") ----
(function initDailyCaps() {
    const btn = document.getElementById("btn-daily-caps");
    if (!btn) return;
    btn.addEventListener("click", openDailyCaps);
})();

function openDailyCaps() {
    const accs = window._availAccounts || [];
    let ov = document.getElementById("caps-modal");
    if (ov) ov.remove();
    ov = document.createElement("div");
    ov.id = "caps-modal";
    ov.className = "sched-overlay";
    ov.innerHTML = `<div class="sched-box glass-card" style="width:620px;">
        <h3 style="margin:0 0 4px;">Set daily limits</h3>
        <div class="text-muted" style="font-size:12px;margin-bottom:12px;">The daily limit is how many campaign emails a mailbox may send per sending night. It never lowers a higher limit unless you choose "exactly".</div>
        <div class="caps-row">
            <label class="sched-label" style="flex:0 0 120px;">Emails per day<input type="number" id="caps-n" class="form-control" value="50" min="1" max="2000"></label>
            <label class="sched-label" style="flex:1;">Which mailboxes
                <select id="caps-who" class="form-control">
                    <option value="healthy" selected>Healthy (inboxing) only</option>
                    <option value="healthy_unchecked">Healthy + not tested yet (not spam / not broken)</option>
                    <option value="active">Every active mailbox (incl. spam / warning)</option>
                </select></label>
        </div>
        <div class="caps-modes">
            <label><input type="radio" name="caps-mode" value="at_least" checked> <b>Daily limit at least this</b>: mailboxes below it are raised (e.g. 30 → 50); higher ones stay</label>
            <label><input type="radio" name="caps-mode" value="left_today"> <b>This many left today</b>: limit = sent today + this (e.g. sent 20 → limit 70). The higher limit stays until you change it</label>
            <label><input type="radio" name="caps-mode" value="exact"> <b>Exactly this</b> for every chosen mailbox (can lower limits)</label>
        </div>
        <div id="caps-preview" class="caps-preview"></div>
        <div class="sched-msg" id="caps-msg"></div>
        <div style="display:flex;gap:8px;justify-content:flex-end;">
            <button type="button" class="btn btn-secondary btn-sm" id="caps-cancel">Cancel</button>
            <button type="button" class="btn btn-primary btn-sm" id="caps-apply">Apply</button>
        </div></div>`;
    document.body.appendChild(ov);
    const $ = id => document.getElementById(id);
    const plan = () => {
        const n = parseInt($("caps-n").value, 10) || 0;
        const who = $("caps-who").value;
        const mode = (document.querySelector('input[name="caps-mode"]:checked') || {}).value || "at_least";
        const pick = accs.filter(a => {
            if (!a.is_active) return false;
            const h = (a.health || {}).status || "not_checked";
            if (who === "healthy") return h === "healthy";
            if (who === "healthy_unchecked") return h !== "spammed" && h !== "not_working";
            return true;
        });
        return { n, mode, rows: pick.map(a => {
            const old = a.daily_cap || 50, sent = a.sent_today || 0;
            const nw = mode === "exact" ? n : mode === "left_today" ? Math.max(old, sent + n) : Math.max(old, n);
            return { a, old, nw, sent, left: Math.max(0, nw - sent) };
        }) };
    };
    const preview = () => {
        const p = plan();
        const ch = p.rows.filter(r => r.nw !== r.old);
        const totLeft = p.rows.reduce((x, r) => x + r.left, 0);
        $("caps-preview").innerHTML = !p.rows.length ? '<div class="text-muted">No mailbox matches. (Health comes from Spam Monitor → Check mailboxes; untested ones are "not tested yet".)</div>'
            : `<div style="margin-bottom:6px;"><b>${ch.length}</b> of ${p.rows.length} mailbox(es) change · after this they can send <b>${totLeft.toLocaleString()}</b> more today in total</div>
               <div style="max-height:260px;overflow:auto;"><table class="leads-table"><thead><tr><th>Mailbox</th><th>Health</th><th>Sent today</th><th>Limit</th><th>Left today</th></tr></thead><tbody>
               ${p.rows.map(r => `<tr${r.nw !== r.old ? ' class="caps-chg"' : ""}><td>${escapeHtml(r.a.email)}</td><td>${availabilityHealthCell(r.a.health || {})}</td><td>${r.sent}</td>
                    <td>${r.nw !== r.old ? `${r.old} → <b>${r.nw}</b>` : r.old}</td><td>${r.left}</td></tr>`).join("")}</tbody></table></div>`;
    };
    ov.querySelectorAll("input,select").forEach(el => el.addEventListener("input", preview));
    ov.querySelectorAll("input,select").forEach(el => el.addEventListener("change", preview));
    preview();
    const close = () => ov.remove();
    $("caps-cancel").addEventListener("click", close);
    ov.addEventListener("click", e => { if (e.target === ov) close(); });
    $("caps-apply").addEventListener("click", async () => {
        const p = plan();
        if (!(p.n >= 1 && p.n <= 2000)) { $("caps-msg").textContent = "Enter a number between 1 and 2000."; return; }
        const ids = p.rows.filter(r => r.nw !== r.old).map(r => r.a.id);
        if (!ids.length) { $("caps-msg").textContent = "Nothing to change: every chosen mailbox already has that limit."; return; }
        $("caps-apply").disabled = true;
        try {
            const r = await mbxApi("/api/mailboxes/daily-caps", { method: "POST", body: { ids, cap: p.n, mode: p.mode } });
            close();
            await renderMailboxAvailability();
            if (typeof loadImportCapacity === "function") loadImportCapacity();   // Import Leads shows the new quota too
            alert(`Daily limit changed for ${r.changed.length} mailbox(es).`);
        } catch (e) { $("caps-msg").textContent = e.message; $("caps-apply").disabled = false; }
    });
}

// ---------------- Dashboard (Overview): headline numbers, the trend, every campaign ----------------
const dashState = { days: 7, data: null, filter: "", q: "", wired: false };

async function renderDashboard() {
    wireDashboard();
    const kpis = document.getElementById("db-kpis");
    if (kpis && !dashState.data) kpis.innerHTML = Array(5).fill('<div class="db-kpi db-skel"><span></span><span></span><span></span></div>').join("");
    try {
        const res = await fetch(`/api/dashboard?days=${dashState.days}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        dashState.data = await res.json();
    } catch (e) {
        const k = document.getElementById("db-kpis");
        if (k) k.innerHTML = `<div class="db-card db-empty">The dashboard couldn't load (${escapeHtml(String(e.message || e))}). Try Refresh.</div>`;
        return;
    }
    // The period before this one, for the "vs previous" chips and the insights
    dashState.prev = null;
    if (dashState.days > 0 && dashState.days <= 45) {
        try {
            const r2 = await fetch(`/api/dashboard?days=${dashState.days * 2}`);
            if (r2.ok) {
                const rows = (await r2.json()).trend.slice(0, dashState.days);
                const sum = k => rows.reduce((a, r) => a + (r[k] || 0), 0);
                const first = sum("first"), sent = first + sum("followups"), replies = sum("replies"), bounces = sum("bounces");
                dashState.prev = { sent, first, replies, bounces,
                    reply_rate: first ? 100 * replies / first : 0, bounce_rate: sent ? 100 * bounces / sent : 0 };
            }
        } catch (e) { /* the chips just don't show */ }
    }
    dashState.updatedAt = Date.now();
    dashTickUpdated();
    drawDashGreeting();
    drawDashKpis();
    countUp(document.querySelectorAll("#db-kpis .db-kpi-value"));
    drawDashInsights();
    drawDashColumns("db-chart-sent", dashState.data.trend, [
        { key: "first", label: "First emails", color: "var(--db-s1)" },
        { key: "followups", label: "Follow-ups", color: "var(--db-s2)" }]);
    drawDashColumns("db-chart-replies", dashState.data.trend, [
        { key: "replies", label: "Replies", color: "var(--db-s3)" }], true);
    drawDashCampaigns();
}

function wireDashboard() {
    if (dashState.wired) return;
    dashState.wired = true;
    document.querySelectorAll("#db-range button").forEach(b => b.onclick = () => {
        document.querySelectorAll("#db-range button").forEach(x => x.classList.toggle("active", x === b));
        dashState.days = Number(b.dataset.days);
        renderDashboard();
    });
    document.querySelectorAll("#db-filter button").forEach(b => b.onclick = () => {
        document.querySelectorAll("#db-filter button").forEach(x => x.classList.toggle("active", x === b));
        dashState.filter = b.dataset.state;
        drawDashCampaigns();
    });
    const search = document.getElementById("db-search");
    if (search) search.oninput = () => { dashState.q = search.value.trim().toLowerCase(); drawDashCampaigns(); };
    const refresh = document.getElementById("db-refresh");
    if (refresh) refresh.onclick = renderDashboard;
    // Charts are drawn to the card's width: redraw when the window changes size
    let t;
    window.addEventListener("resize", () => { clearTimeout(t); t = setTimeout(() => {
        if (document.getElementById("tab-overview").classList.contains("active") && dashState.data) renderDashboard();
    }, 200); });
}

const dashFmt = n => Number(n || 0).toLocaleString("en-IN");
const dashDay = d => { const [, m, day] = d.split("-").map(Number); return `${day} ${["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"][m - 1]}`; };

function drawDashKpis() {
    const t = dashState.data.totals;
    const span = dashState.days === 0 ? "all time" : dashState.days === 1 ? "tonight" : `last ${dashState.days} nights`;
    
    const trend = dashState.data.trend || [];
    const prev = dashState.prev;
    const prevLabel = dashState.days === 1 ? "last night" : `previous ${dashState.days} nights`;
    // A change chip: arrow + words, coloured by whether the change is good (never colour alone)
    const delta = (now, before, isRate, upIsGood) => {
        if (!prev || before == null) return "";
        const diff = isRate ? now - before : (before ? 100 * (now - before) / before : (now ? 100 : 0));
        if (Math.abs(diff) < (isRate ? 0.05 : 0.5)) return `<span class="db-delta flat" title="vs ${prevLabel}">→ same as ${prevLabel}</span>`;
        const up = diff > 0, good = upIsGood == null ? "neutral" : (up === upIsGood ? "good" : "bad");
        const txt = isRate ? `${up ? "+" : "−"}${Math.abs(diff).toFixed(1)} pts` : `${up ? "+" : "−"}${Math.abs(diff).toFixed(0)}%`;
        return `<span class="db-delta ${good}" title="vs ${prevLabel}">${up ? "▲" : "▼"} ${txt}</span>`;
    };
    // A tiny line of the last nights (2px line, light area under it)
    const spark = (vals, cls) => {
        if (!vals.length || vals.every(v => !v)) return "";
        const W = 120, H = 30, max = Math.max(...vals) || 1, n = vals.length;
        const pts = vals.map((v, i) => [n === 1 ? W : (W * i / (n - 1)), H - 3 - (H - 6) * v / max]);
        const line = pts.map((p, i) => `${i ? "L" : "M"}${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ");
        const last = pts[pts.length - 1];
        return `<svg class="db-spark ${cls}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
            <path d="${line} L${W} ${H} L0 ${H} Z" class="area"/><path d="${line}" class="line"/>
            <circle cx="${last[0]}" cy="${last[1]}" r="2.6" class="dot"/></svg>`;
    };
    const per = k => trend.map(r => r[k] || 0);
    const sentDaily = trend.map(r => (r.first || 0) + (r.followups || 0));
    const rateDaily = trend.map(r => r.first ? 100 * (r.replies || 0) / r.first : 0);
    const bounceDaily = trend.map(r => { const n = (r.first || 0) + (r.followups || 0); return n ? 100 * (r.bounces || 0) / n : 0; });
    const extras = {
        "Emails Sent": [delta(t.sent, prev && prev.sent, false, null), spark(sentDaily, "sent")],
        "Replies": [delta(t.replies, prev && prev.replies, false, true), spark(per("replies"), "reply")],
        "Reply Rate": [delta(t.reply_rate, prev && prev.reply_rate, true, true), spark(rateDaily, "rate")],
        "Opportunities": ["", ""],
        "Nurture": ["", ""],
        "Bounce Rate": [delta(t.bounce_rate, prev && prev.bounce_rate, true, false), spark(bounceDaily, "bounce")],
    };
    const tile = (label, value, sub, iconSvg, iconClass, badgeHtml) => `
        <div class="db-kpi${["Opportunities", "Nurture", "Replies"].includes(label) ? " db-kpi-open" : ""}" ${label === "Replies"
            ? 'id="db-kpi-replies" role="button" tabindex="0" title="See who replied: campaign, mailbox and their reply"'
            : label === "Opportunities"
            ? 'id="db-kpi-opps" role="button" tabindex="0" title="See these hot leads: campaign, mailbox and provider"'
            : label === "Nurture" ? 'id="db-kpi-nurture" role="button" tabindex="0" title="See the leads to nurture: campaign, mailbox and their reply"' : ""}>
            <div class="db-kpi-top">
                <span class="db-kpi-label">${label}</span>
                <div class="db-kpi-icon ${iconClass}">${iconSvg}</div>
            </div>
            <div class="db-kpi-row"><div class="db-kpi-value">${value}</div>${(extras[label] || [])[1] || ""}</div>
            ${(extras[label] || [])[0] ? `<div class="db-kpi-deltas">${extras[label][0]}</div>` : ""}
            <div class="db-kpi-footer">
                ${badgeHtml ? `<span class="db-kpi-badge ${iconClass}">${badgeHtml}</span>` : ""}
                <span class="db-kpi-sub">${sub}</span>
            </div>
        </div>`;

    const sentSvg = `<svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M22 2L11 13M22 2l-7 20-4-9-9-4 20-7z"/></svg>`;
    const replySvg = `<svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M3 10h10a8 8 0 018 8v2M3 10l6 6m-6-6l6-6"/></svg>`;
    const rateSvg = `<svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M13 7h8m0 0v8m0-8l-8 8-4-4-6 6"/></svg>`;
    const positiveSvg = `<svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>`;
    const nurtureSvg = `<svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M12 21V11m0 0C12 7 9 4 5 4c0 4 3 7 7 7zm0 0c0-4 3-7 7-7 0 4-3 7-7 7z"/></svg>`;
    const bounceSvg = `<svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z"/></svg>`;

    document.getElementById("db-kpis").innerHTML =
        tile("Emails Sent", dashFmt(t.sent), `${dashFmt(t.first)} first · ${dashFmt(t.followups)} follow-ups, ${span}`, sentSvg, "sent", "") +
        tile("Replies", dashFmt(t.replies), `people who replied, ${span}`, replySvg, "reply", "") +
        tile("Reply Rate", `${t.reply_rate}%`, "replies per first email", rateSvg, "rate", `${t.reply_rate}%`) +
        tile("Opportunities", dashFmt(t.positive), `hot leads (interested, sample, MQL / SQL), ${dashState.days === 0 ? "all time" : dashState.days === 1 ? "since 6:30 PM tonight" : `last ${dashState.days} days`}`, positiveSvg, "positive", "⭐ Hot Leads") +
        tile("Nurture", dashFmt(t.nurture || 0), `want to know more / later ("tell me more", "maybe later"), ${dashState.days === 0 ? "all time" : dashState.days === 1 ? "since 6:30 PM tonight" : `last ${dashState.days} days`}`, nurtureSvg, "nurture", "🌱 Nurture") +
        tile("Bounce Rate", `${t.bounce_rate}%`, `${dashFmt(t.bounces)} bounced, ${span}`, bounceSvg, "bounce", "");
    [["db-kpi-replies", "replies"], ["db-kpi-opps", "hot"], ["db-kpi-nurture", "nurture"]].forEach(([id, kind]) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.addEventListener("click", () => openOpportunities(dashState.days, kind));
        el.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openOpportunities(dashState.days, kind); } });
    });
}

// The Opportunities tile, opened: every hot lead in the tile's period -- the campaign it came
// from, the mailbox that emailed it and that mailbox's provider (Google, Zoho, Brevo ...).
const OPP_PROVIDER = { google: "Google Workspace", zoho: "Zoho", microsoft: "Microsoft 365", brevo: "Brevo", sendgrid: "SendGrid",
    mailgun: "Mailgun", smtp2go: "SMTP2GO", ses: "Amazon SES", hostinger: "Hostinger", other: "Other" };
const OPP_STATUS = { Interested: "Interested", Sample_Approval: "Sample request", "Sample Approval": "Sample request",
    MQL: "MQL", SQL: "SQL", Handed_to_Sales: "With Sales", Nurture: "Nurture", Replied: "Replied",
    Not_Interested: "Not interested", Wrong_Contact: "Wrong contact", OOO: "Out of office" };

async function openOpportunities(days, kind = "hot") {
    const nurture = kind === "nurture", replies = kind === "replies";
    let ov = document.getElementById("opp-modal");
    if (ov) ov.remove();
    const span = days === 0 ? "all time" : days === 1 ? "today" : `last ${days} days`;
    ov = document.createElement("div");
    ov.id = "opp-modal";
    ov.className = "sched-overlay";
    ov.innerHTML = `<div class="opp-box glass-card" role="dialog" aria-modal="true" aria-labelledby="opp-title">
        <div class="opp-head">
            <div><h3 id="opp-title" style="margin:0">${replies ? "Replies" : nurture ? "Nurture" : "Opportunities"}</h3>
                <div class="text-muted" style="font-size:12px" id="opp-sub">${replies ? "Everyone who replied, dated by their first reply" : nurture ? "Want to know more or be contacted later; they got the nurture auto-reply with your sales team in CC" : "Hot leads (interested, sample, MQL / SQL)"}, ${escapeHtml(span)}</div></div>
            <button type="button" class="btn btn-secondary btn-sm" id="opp-close" aria-label="Close">Close</button>
        </div>
        <div class="opp-tools">
            <input type="search" id="opp-q" class="form-control" placeholder="Search name, email, company, mailbox..." aria-label="Search">
            <select id="opp-camp" class="form-control" aria-label="Campaign"></select>
            <select id="opp-prov" class="form-control" aria-label="Provider"></select>
        </div>
        <div id="opp-summary" class="opp-summary"></div>
        <div class="opp-scroll"><table class="opp-table">
            <thead><tr><th>Lead</th><th>Status</th><th>Campaign</th><th>Emailed from</th><th>${replies ? "Replied" : "Turned hot"}</th><th>Their reply</th><th></th></tr></thead>
            <tbody id="opp-body"><tr><td colspan="7" class="text-muted" style="padding:18px">Loading...</td></tr></tbody>
        </table></div>
    </div>`;
    document.body.appendChild(ov);
    const before = document.activeElement;
    const close = () => { ov.remove(); document.removeEventListener("keydown", onKey); if (before && before.focus) before.focus(); };
    const onKey = e => { if (e.key === "Escape") close(); };
    document.addEventListener("keydown", onKey);
    ov.addEventListener("click", e => { if (e.target === ov) close(); });
    document.getElementById("opp-close").addEventListener("click", close);
    document.getElementById("opp-q").focus();

    let rows;
    try { rows = (await mbxApi(`/api/opportunities?days=${encodeURIComponent(days)}&kind=${replies ? "replies" : nurture ? "nurture" : "hot"}`)).leads || []; }
    catch (e) { document.getElementById("opp-body").innerHTML = `<tr><td colspan="7" style="color:var(--color-danger);padding:18px">Couldn't load them: ${escapeHtml(e.message)}</td></tr>`; return; }

    const camps = [...new Set(rows.map(r => r.campaign_name))].sort((a, b) => a.localeCompare(b));
    const provs = [...new Set(rows.map(r => r.provider).filter(Boolean))].sort();
    document.getElementById("opp-camp").innerHTML = `<option value="">All campaigns (${camps.length})</option>` + camps.map(c => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
    document.getElementById("opp-prov").innerHTML = `<option value="">All providers</option>` + provs.map(p => `<option value="${escapeHtml(p)}">${escapeHtml(OPP_PROVIDER[p] || p)}</option>`).join("");

    const tag = p => p ? `<span class="opp-prov opp-prov-${escapeHtml(p)}">${escapeHtml(OPP_PROVIDER[p] || p)}</span>` : "";
    const draw = () => {
        const q = document.getElementById("opp-q").value.trim().toLowerCase();
        const camp = document.getElementById("opp-camp").value, prov = document.getElementById("opp-prov").value;
        const shown = rows.filter(r => (!camp || r.campaign_name === camp) && (!prov || r.provider === prov)
            && (!q || [r.name, r.email, r.company, r.title, r.mailbox, r.campaign_name, OPP_PROVIDER[r.provider] || r.provider].join(" ").toLowerCase().includes(q)));
        const byProv = {};
        shown.forEach(r => { const k = r.provider || "unknown"; byProv[k] = (byProv[k] || 0) + 1; });
        document.getElementById("opp-summary").innerHTML = `<b>${shown.length}</b> of ${rows.length} ${replies ? "repl" + (rows.length === 1 ? "y" : "ies") : (nurture ? "lead" : "hot lead") + (rows.length === 1 ? "" : "s")}${nurture ? " to nurture" : ""}`
            + (Object.keys(byProv).length ? " · " + Object.entries(byProv).sort((a, b) => b[1] - a[1]).map(([p, n]) => `${tag(p === "unknown" ? "" : p) || "No mailbox"} ${n}`).join(" ") : "");
        document.getElementById("opp-body").innerHTML = shown.length ? shown.map(r => `<tr>
            <td><div class="opp-name">${escapeHtml(r.name || r.email)}</div>
                <div class="text-muted opp-small">${escapeHtml(r.email)}</div>
                ${(r.title || r.company) ? `<div class="text-muted opp-small">${escapeHtml([r.title, r.company].filter(Boolean).join(" · "))}</div>` : ""}</td>
            <td><span class="opp-status">${escapeHtml(OPP_STATUS[r.status] || r.status)}</span>${r.assigned_to ? `<div class="text-muted opp-small">to ${escapeHtml(r.assigned_to)}</div>` : ""}</td>
            <td>${escapeHtml(r.campaign_name)}</td>
            <td>${r.mailbox ? `<div class="opp-small" style="word-break:break-all">${escapeHtml(r.mailbox)}</div>${tag(r.provider)}` : '<span class="text-muted">Not recorded</span>'}</td>
            <td style="white-space:nowrap">${escapeHtml(r.hot_at)}<div class="text-muted opp-small">IST</div></td>
            <td class="opp-reply">${r.reply ? escapeHtml(r.reply) : '<span class="text-muted">—</span>'}</td>
            <td><button type="button" class="btn btn-secondary btn-mini opp-open" data-email="${escapeHtml(r.email)}">History</button></td>
        </tr>`).join("") : `<tr><td colspan="7" class="text-muted" style="padding:18px">${rows.length ? "Nothing matches these filters." : replies ? "No replies in this period." : nurture ? "No leads to nurture in this period." : "No hot leads in this period."}</td></tr>`;
    };
    ["opp-q", "opp-camp", "opp-prov"].forEach(id => document.getElementById(id).addEventListener(id === "opp-q" ? "input" : "change", draw));
    document.getElementById("opp-body").addEventListener("click", e => {
        const b = e.target.closest(".opp-open");
        if (!b) return;
        close();
        const nav = document.getElementById("nav-lead-lookup");
        if (nav) nav.click();
        setTimeout(() => {
            const input = document.getElementById("ll-search");
            if (input) { input.value = b.getAttribute("data-email"); runLeadLookup(input.value); }
        }, 50);
    });
    draw();
}

// "Updated just now" -> "Updated 3 min ago": kept current every half minute.
function dashTickUpdated() {
    const upd = document.getElementById("db-updated");
    if (!upd || !dashState.updatedAt) return;
    const m = Math.floor((Date.now() - dashState.updatedAt) / 60000);
    upd.textContent = m < 1 ? "Updated just now" : m < 60 ? `Updated ${m} min ago` : "Updated " + new Date(dashState.updatedAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (!dashState.tick) dashState.tick = setInterval(dashTickUpdated, 30000);
}

// A short personal line: good morning / evening, and how many more people replied
// since this browser last opened the Overview (kept in this browser only).
function drawDashGreeting() {
    const box = document.getElementById("db-greeting");
    if (!box) return;
    const h = Number(new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Kolkata", hour: "numeric", hour12: false }).format(new Date())) % 24;
    const part = h < 5 ? "Working late" : h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
    const name = ((state.currentUser && (state.currentUser.name || state.currentUser.email)) || "").split(/[\s@]/)[0];
    const replies = (state.campaigns || []).reduce((a, c) => a + (c.total_replies || 0), 0);
    let since = "";
    try {
        const last = JSON.parse(localStorage.getItem("g4d_last_visit") || "null");
        if (last && replies > last.replies) {
            const n = replies - last.replies;
            since = ` Since your last visit, <b>${n.toLocaleString("en-IN")}</b> more ${n === 1 ? "person" : "people"} replied.`;
        } else if (last) {
            since = " No new replies since your last visit.";
        }
        // remembered once per visit, a few minutes in, so a refresh doesn't reset it
        if (!dashState.visitSaved) {
            dashState.visitSaved = true;
            setTimeout(() => { try { localStorage.setItem("g4d_last_visit", JSON.stringify({ at: Date.now(), replies })); } catch (e) {} }, 120000);
        }
    } catch (e) { /* no storage: just the greeting */ }
    box.innerHTML = `${part}${name ? ", " + escapeHtml(name.charAt(0).toUpperCase() + name.slice(1)) : ""}.${since}`;
    box.hidden = false;
}

// Numbers count up briefly when they appear (not with reduced motion).
function countUp(nodes) {
    if (window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    nodes.forEach(el => {
        const text = el.textContent.trim();
        const m = text.match(/^([\d,]+(?:\.\d+)?)(.*)$/);
        if (!m) return;
        const target = parseFloat(m[1].replace(/,/g, "")), decimals = (m[1].split(".")[1] || "").length, rest = m[2];
        if (!target) return;
        const t0 = performance.now(), dur = 650;
        const step = now => {
            const p = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - p, 3);
            el.textContent = (target * e).toLocaleString("en-IN", { minimumFractionDigits: decimals, maximumFractionDigits: decimals }) + rest;
            if (p < 1) requestAnimationFrame(step); else el.textContent = text;
        };
        requestAnimationFrame(step);
    });
}

// "What stands out": a few plain-English observations worked out from the numbers on
// screen (no AI, no cost) - what changed, the best night, campaigns that need a look.
function drawDashInsights() {
    const box = document.getElementById("db-insights");
    if (!box || !dashState.data) return;
    const d = dashState.data, t = d.totals, prev = dashState.prev, out = [];
    const span = dashState.days === 0 ? "overall" : dashState.days === 1 ? "tonight" : `over the last ${dashState.days} nights`;
    const add = (tone, icon, html) => out.push(`<div class="db-insight ${tone}"><span class="db-insight-icon" aria-hidden="true">${icon}</span><div>${html}</div></div>`);

    if (prev && prev.first && t.first) {
        const diff = t.reply_rate - prev.reply_rate;
        if (Math.abs(diff) >= 0.3)
            add(diff > 0 ? "good" : "warn", diff > 0 ? "📈" : "📉", `Reply rate is <b>${t.reply_rate}%</b>, ${diff > 0 ? "up" : "down"} <b>${Math.abs(diff).toFixed(1)} pts</b> on the previous period.`);
    }
    const best = (d.trend || []).reduce((b, r) => (r.replies || 0) > (b ? b.replies : 0) ? r : b, null);
    if (best && best.replies && (d.trend || []).length > 1)
        add("info", "⭐", `Best night ${span}: <b>${dashDay(best.day)}</b>, ${dashFmt(best.replies)} people replied${best.first ? ` to ${dashFmt(best.first)} first emails` : ""}.`);

    // people who ever got email 1: a restarted campaign's leads are waiting for it again,
    // so the Overview's own "contacted" would make its rates look far too high
    const everContacted = Object.fromEntries((state.campaigns || []).map(c => [c.id, c.total_contacted || 0]));
    const camps = (d.campaigns || []).map(c => ({ ...c, contacted: Math.max(c.contacted || 0, everContacted[c.id] || 0) }))
        .filter(c => c.contacted > 0);
    const rate = c => c.contacted ? 100 * c.replied / c.contacted : 0;
    const top = camps.filter(c => c.contacted >= 200).sort((a, b) => rate(b) - rate(a))[0];
    if (top && top.replied)
        add("good", "🏆", `<b>${escapeHtml(top.name)}</b> has the best reply rate: <b>${rate(top).toFixed(1)}%</b> (${dashFmt(top.replied)} of ${dashFmt(top.contacted)} people).`);
    camps.filter(c => c.sent >= 200 && 100 * c.bounced / Math.max(1, c.contacted) >= 3)
        .sort((a, b) => b.bounced / b.contacted - a.bounced / a.contacted).slice(0, 2)
        .forEach(c => add("bad", "⚠️", `<b>${escapeHtml(c.name)}</b> bounces <b>${(100 * c.bounced / c.contacted).toFixed(1)}%</b> of its leads. Check its list, or remove bad mailboxes.`));
    camps.filter(c => c.contacted >= 300 && !c.replied).slice(0, 1)
        .forEach(c => add("warn", "💤", `No replies yet from <b>${escapeHtml(c.name)}</b> after ${dashFmt(c.contacted)} people. New emails may help: <b>↻ Restart</b> with other templates.`));
    if (!t.running && (d.campaigns || []).some(c => c.state !== "stopped" && c.leads > c.contacted))
        add("warn", "⏸", `No campaign is running, but some still have leads waiting. Start one in <b>Campaigns</b>.`);

    box.hidden = !out.length;
    box.innerHTML = out.length ? `<div class="db-insights-head">What stands out</div><div class="db-insights-list">${out.slice(0, 5).join("")}</div>` : "";
}

// Stacked columns, one per night, with a hover tooltip. Each series keeps its colour.
function drawDashColumns(id, rows, series, valueLabels, today) {
    today = today || (dashState.data && dashState.data.today);
    const box = document.getElementById(id);
    if (!box) return;
    const W = Math.max(280, box.clientWidth), H = 220, L = 44, R = 10, T = 12, B = 26;
    const total = r => series.reduce((s, x) => s + (r[x.key] || 0), 0);
    const peak = Math.max(0, ...rows.map(total));
    if (!peak) { box.innerHTML = `<div class="db-empty db-chart-empty">Nothing in this period yet.</div>`; return; }
    const step = niceStep(peak / 4), top = Math.ceil(peak * (valueLabels ? 1.12 : 1) / step) * step;
    const y = v => T + (H - T - B) * (1 - v / top);
    const band = (W - L - R) / rows.length, bw = Math.max(3, Math.min(28, band * 0.62));
    const every = Math.ceil(rows.length / Math.floor((W - L - R) / 48));
    let svg = `<svg width="${W}" height="${H}" role="img" aria-label="${escapeHtml(series.map(s => s.label).join(" and "))} per night">`;
    for (let v = 0; v <= top; v += step) {
        svg += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" class="db-grid${v === 0 ? " db-base" : ""}"/>
            <text x="${L - 8}" y="${y(v) + 4}" class="db-tick" text-anchor="end">${dashFmt(v)}</text>`;
    }
    rows.forEach((r, i) => {
        const cx = L + band * i + band / 2;
        let base = 0;
        const parts = series.map(s => ({ s, v: r[s.key] || 0 })).filter(p => p.v > 0);
        parts.forEach((p, k) => {
            const y0 = y(base), y1 = y(base + p.v), last = k === parts.length - 1;
            const h = Math.max(1, y0 - y1 - (k > 0 ? 2 : 0));   // 2px surface gap between stacked parts
            const yTop = y0 - (k > 0 ? 2 : 0) - h;
            svg += last ? `<path d="${roundTopRect(cx - bw / 2, yTop, bw, h, Math.min(4, h, bw / 2))}" fill="${p.s.color}"/>`
                        : `<rect x="${cx - bw / 2}" y="${yTop}" width="${bw}" height="${h}" fill="${p.s.color}"/>`;
            base += p.v;
        });
        // The replies green is light on white: its counts are printed on the bars too
        if (valueLabels && base > 0 && band >= 22) svg += `<text x="${cx}" y="${y(base) - 5}" class="db-val" text-anchor="middle">${dashFmt(base)}</text>`;
        if (i % every === 0 || i === rows.length - 1) svg += `<text x="${cx}" y="${H - 8}" class="db-tick" text-anchor="middle">${dashDay(r.day)}</text>`;
        svg += `<rect x="${L + band * i}" y="${T}" width="${band}" height="${H - T - B}" class="db-hit" data-i="${i}"/>`;
    });
    box.innerHTML = svg + `</svg><div class="db-tip" hidden></div>`;
    const tip = box.querySelector(".db-tip");
    box.querySelectorAll(".db-hit").forEach(hit => {
        hit.addEventListener("mouseenter", () => {
            const r = rows[Number(hit.dataset.i)];
            tip.innerHTML = `<b>${dashDay(r.day)}${r.day === today ? " (tonight)" : ""}</b>` +
                series.map(s => `<div><i style="background:${s.color}"></i>${s.label}<span>${dashFmt(r[s.key])}</span></div>`).join("") +
                (series.length > 1 ? `<div class="db-tip-total">Total<span>${dashFmt(total(r))}</span></div>` : "");
            tip.hidden = false;
            const x = Number(hit.getAttribute("x")) + band / 2;
            tip.style.left = `${Math.min(Math.max(x - tip.offsetWidth / 2, 0), W - tip.offsetWidth)}px`;
            hit.classList.add("on");
        });
        hit.addEventListener("mouseleave", () => { tip.hidden = true; hit.classList.remove("on"); });
    });
}

function niceStep(raw) {
    const p = Math.pow(10, Math.floor(Math.log10(Math.max(raw, 1))));
    return [1, 2, 2.5, 5, 10].map(m => m * p).find(s => s >= raw) || 10 * p;
}

function roundTopRect(x, y, w, h, r) {
    return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}

function drawDashCampaigns() {
    const tbody = document.getElementById("db-campaigns");
    if (!tbody || !dashState.data) return;
    const rows = dashState.data.campaigns.filter(c => (!dashState.filter || c.state === dashState.filter)
        && (!dashState.q || c.name.toLowerCase().includes(dashState.q)));
    const counts = dashState.data.campaigns.reduce((m, c) => (m[c.state] = (m[c.state] || 0) + 1, m), {});
    document.querySelectorAll("#db-filter button").forEach(b => {
        const n = b.dataset.state ? (counts[b.dataset.state] || 0) : dashState.data.campaigns.length;
        b.innerHTML = `${b.textContent.replace(/\s*\d+$/, "")} <span class="filter-count">${n}</span>`;
    });
    if (!rows.length) { tbody.innerHTML = `<tr><td colspan="6" class="db-empty">No campaigns found.</td></tr>`; return; }
    const pct = (a, b) => b ? (100 * a / b) : 0;
    const label = { running: "Active", paused: "Paused", stopped: "Stopped" };
    tbody.innerHTML = rows.map(c => {
        const prog = pct(c.contacted, c.leads);
        const replyRate = pct(c.replied, c.contacted);
        const bounceRate = pct(c.bounced, c.contacted);
        return `<tr class="db-row" data-id="${escapeHtml(c.id)}" title="Click to view campaign replies">
            <td>
                <div class="db-campaign-cell">
                    <div class="db-name">${escapeHtml(c.name)}</div>
                    <div class="db-meta-row">
                        <span class="db-pill ${c.state}"><i class="pulse-dot"></i>${label[c.state] || c.state}</span>
                        <span class="db-muted">${c.created_at ? dashDay(c.created_at.slice(0, 10)) : ""}</span>
                    </div>
                </div>
            </td>
            <td>
                <div class="db-meter-wrap">
                    <div class="db-meter"><div style="width:${prog.toFixed(1)}%"></div></div>
                    <div class="db-meter-sub">${dashFmt(c.contacted)} / ${dashFmt(c.leads)} (${prog.toFixed(0)}%)</div>
                </div>
            </td>
            <td class="num font-semibold">${dashFmt(c.sent)}</td>
            <td class="num">
                <div class="db-reply-col">
                    <span class="db-reply-count">${dashFmt(c.replied)}</span>
                    <span class="db-rate-pill ${replyRate > 0 ? 'good' : ''}">${replyRate.toFixed(1)}%</span>
                </div>
                ${c.replied || c.auto_replies ? '<div class="db-link">View replies <svg width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M9 5l7 7-7 7"/></svg></div>' : ""}
            </td>
            <td class="num">
                ${c.positive ? `<span class="db-opp-pill"><svg width="12" height="12" fill="currentColor" viewBox="0 0 24 24"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg> ${dashFmt(c.positive)}</span>` : '<span class="text-muted">0</span>'}
            </td>
            <td class="num">
                <div class="db-bounce-col">
                    <span>${dashFmt(c.bounced)}</span>
                    <span class="db-muted">${bounceRate.toFixed(1)}%</span>
                </div>
            </td>
        </tr>`;
    }).join("");
    tbody.querySelectorAll(".db-row").forEach(tr => tr.onclick = () => openDashReplies(tr.dataset.id));
}

// ---- One campaign's replies, in a side panel opened from the dashboard's Campaigns table ----
const DB_REPLY_GROUPS = [
    { key: "", label: "All" },
    { key: "positive", label: "Positive", statuses: ["Interested", "Sample_Approval", "Handed_to_Sales"] },
    { key: "nurture", label: "Nurture", statuses: ["Nurture"] },
    { key: "replied", label: "Other replies", statuses: ["Replied"] },
    { key: "no", label: "Not interested", statuses: ["Not_Interested"] },
    { key: "wrong", label: "Wrong contact", statuses: ["Wrong_Contact"] },
    { key: "auto", label: "Auto-replies", statuses: ["OOO"], kind: "auto_reply" },
];
const DB_STATUS_LABEL = { Interested: "Interested", Sample_Approval: "Wants a sample", Handed_to_Sales: "With sales",
    Replied: "Replied", Nurture: "Nurture", Not_Interested: "Not interested", Wrong_Contact: "Wrong contact", OOO: "Out of office" };
const dashReplies = { events: [], group: "", campaign: null };

function dashReplyGroup(ev) {
    if (ev.kind === "auto_reply") return "auto";
    const g = DB_REPLY_GROUPS.find(x => x.statuses && x.statuses.includes(ev.lead_status));
    return g ? g.key : "replied";
}

async function openDashReplies(campaignId) {
    const camp = (dashState.data.campaigns || []).find(c => c.id === campaignId);
    if (!camp) return;
    dashReplies.campaign = camp;
    dashReplies.group = "";
    document.getElementById("db-drawer-title").textContent = camp.name;
    document.getElementById("db-drawer-sub").textContent = "Loading replies...";
    document.getElementById("db-drawer-tabs").innerHTML = "";
    document.getElementById("db-drawer-list").innerHTML = "";
    document.getElementById("db-drawer").hidden = false;
    document.getElementById("db-drawer-bg").hidden = false;
    const close = () => { document.getElementById("db-drawer").hidden = true; document.getElementById("db-drawer-bg").hidden = true; };
    document.getElementById("db-drawer-close").onclick = close;
    document.getElementById("db-drawer-bg").onclick = close;
    document.onkeydown = e => { if (e.key === "Escape") close(); };
    try {
        const res = await fetch(`/api/reply-feed?kind=replies&limit=2000&campaign_id=${encodeURIComponent(campaignId)}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        dashReplies.events = (await res.json()).events || [];
    } catch (e) {
        document.getElementById("db-drawer-sub").textContent = "Replies couldn't load: " + (e.message || e);
        return;
    }
    drawDashReplies();
}

function drawDashReplies() {
    const evs = dashReplies.events;
    const counts = evs.reduce((m, ev) => (m[dashReplyGroup(ev)] = (m[dashReplyGroup(ev)] || 0) + 1, m), {});
    // people, the same rule as the campaign's Replies number: a person wrote (not automatic,
    // not a wrong-contact notice), each person once however many messages they sent
    const real = new Set(evs.map(ev => (ev.lead_email || ev.lead_id || "").toLowerCase())).size;
    document.getElementById("db-drawer-sub").innerHTML =
        `<span class="badge-sub-stat">${dashFmt(real)} ${real === 1 ? "person" : "people"} replied</span> · <span class="badge-sub-stat">${dashFmt(evs.length)} messages</span> · <span class="badge-sub-stat positive">${dashFmt(counts.positive || 0)} positive</span> · <span class="badge-sub-stat neutral">${dashFmt(counts.auto || 0)} auto-replies</span>`;
    const tabs = document.getElementById("db-drawer-tabs");
    tabs.innerHTML = DB_REPLY_GROUPS.filter(g => !g.key || counts[g.key]).map(g =>
        `<button type="button" data-g="${g.key}" class="${g.key === dashReplies.group ? "active" : ""}">${g.label} <span class="tab-count">${g.key ? counts[g.key] : evs.length}</span></button>`).join("");
    tabs.querySelectorAll("button").forEach(b => b.onclick = () => { dashReplies.group = b.dataset.g; drawDashReplies(); });
    const list = evs.filter(ev => !dashReplies.group || dashReplyGroup(ev) === dashReplies.group);
    const box = document.getElementById("db-drawer-list");
    if (!list.length) { box.innerHTML = `<div class="db-empty">No replies match this filter.</div>`; return; }
    
    // Instantly pastel avatar palette
    const avatarColors = ["#6366f1", "#8b5cf6", "#ec4899", "#10b981", "#f59e0b", "#06b6d4"];
    
    box.innerHTML = list.map((ev, i) => {
        const text = dashReplyText(ev.body_en || ev.body || "");
        const g = dashReplyGroup(ev);
        const tag = ev.kind === "auto_reply" ? "Auto-reply" : (DB_STATUS_LABEL[ev.lead_status] || "Replied");
        const displayName = ev.lead_name || ev.lead_email || "Lead";
        const initials = displayName.split(/[\s@._-]+/).filter(Boolean).slice(0, 2).map(x => x[0].toUpperCase()).join("") || "L";
        const colorIdx = (displayName.charCodeAt(0) + (displayName.charCodeAt(1) || 0)) % avatarColors.length;
        const color = avatarColors[colorIdx];
        
        return `<div class="db-reply-card">
            <div class="db-reply-header">
                <div class="db-reply-user">
                    <div class="db-avatar" style="background:${color}">${initials}</div>
                    <div class="db-user-details">
                        <div class="db-user-name">${escapeHtml(displayName)}</div>
                        <div class="db-user-meta">${escapeHtml([ev.lead_title, ev.company].filter(Boolean).join(" · "))}</div>
                    </div>
                </div>
                <span class="db-tag ${g}">${tag}</span>
            </div>
            <div class="db-reply-meta-line">
                <span>${escapeHtml(ev.lead_email || "")}</span>
                <span>·</span>
                <span>${dashWhen(ev.received_at)}</span>
                ${ev.mailbox ? `<span>·</span><span>to <strong>${escapeHtml(ev.mailbox)}</strong></span>` : ""}
            </div>
            <div class="db-reply-text${text.length > 260 ? " clip" : ""}" data-i="${i}">${escapeHtml(text) || '<span class="db-muted">(no body text)</span>'}</div>
            ${text.length > 260 ? `<button type="button" class="db-more-btn" data-i="${i}">Show full email</button>` : ""}
        </div>`;
    }).join("");
    box.querySelectorAll(".db-more-btn").forEach(b => b.onclick = () => {
        const t = box.querySelector(`.db-reply-text[data-i="${b.dataset.i}"]`);
        t.classList.toggle("clip");
        b.textContent = t.classList.contains("clip") ? "Show full email" : "Show less";
    });
}

// The reply itself, without the quoted email below it
function dashReplyText(body) {
    const cut = body.search(/\n\s*(On .{6,120}wrote:|-{2,}\s*Original Message|From:\s.+\n\s*Sent:|>\s)/i);
    return (cut > 0 ? body.slice(0, cut) : body).replace(/\n{3,}/g, "\n\n").trim();
}

function dashWhen(iso) {
    if (!iso) return "";
    const d = new Date(String(iso).endsWith("Z") ? iso : iso + "Z");
    return d.toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}


// ===========================================================================
// Find a Lead: one person across every campaign -- campaign, content, sends, replies
// ===========================================================================
const llState = { timer: null, seq: 0 };

function initLeadLookup() {
    const input = document.getElementById("ll-search");
    if (!input) return;
    if (!input.dataset.wired) {
        input.dataset.wired = "1";
        input.addEventListener("input", () => {
            clearTimeout(llState.timer);
            llState.timer = setTimeout(() => runLeadLookup(input.value), 350);
        });
        input.addEventListener("keydown", e => { if (e.key === "Enter") { clearTimeout(llState.timer); runLeadLookup(input.value); } });
    }
    input.focus();
}

// Lead history times are India time (sometimes with "+05:30"): show them as written, never shifted
function llWhen(ts) {
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(String(ts || ""));
    if (!m) return "";
    const mon = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"][Number(m[2]) - 1];
    const h = Number(m[4]), h12 = h % 12 || 12;
    return `${Number(m[3])} ${mon} ${m[1]}, ${h12}:${m[5]} ${h < 12 ? "AM" : "PM"}`;
}

async function runLeadLookup(raw) {
    const q = String(raw || "").trim();
    const box = document.getElementById("ll-results");
    const count = document.getElementById("ll-count");
    if (q.length < 3) {
        count.textContent = q ? "Type at least 3 letters" : "";
        return;
    }
    const seq = ++llState.seq;
    count.textContent = "Searching…";
    let d;
    try { d = await mbxApi(`/api/lead-lookup?q=${encodeURIComponent(q)}`); }
    catch (e) {
        if (seq !== llState.seq) return;
        count.textContent = "";
        box.innerHTML = `<div class="db-card" style="color:var(--color-danger)">Couldn't search: ${escapeHtml(e.message)}</div>`;
        return;
    }
    if (seq !== llState.seq) return;   // a newer search finished first
    const res = d.results || [];
    count.textContent = d.total > res.length ? `Showing ${res.length} of ${d.total.toLocaleString("en-IN")} matches; type more to narrow it down`
        : `${d.total} match${d.total === 1 ? "" : "es"}`;
    if (!res.length) {
        box.innerHTML = `<div class="db-card ll-empty db-muted">Nobody matching “${escapeHtml(q)}” in any campaign.</div>`;
        return;
    }
    box.innerHTML = res.map((r, i) => llCard(r, i === 0 && res.length <= 3)).join("");
}

function llCard(r, open) {
    const e = escapeHtml;
    const c = r.campaign || {};
    const status = String(r.status || "").replace(/_/g, " ");
    const mode = { generic: "Template", customized: "AI personalised", intent: "Intent-based (AI)" }[c.content_mode] || c.content_mode || "";
    const sub = [r.title, r.company, r.location].filter(Boolean).map(e).join(" · ");
    const links = [r.linkedin_url && `<a href="${e(r.linkedin_url)}" target="_blank" rel="noopener">LinkedIn</a>`,
                   r.company_website && `<a href="${e(/^https?:/.test(r.company_website) ? r.company_website : "https://" + r.company_website)}" target="_blank" rel="noopener">Website</a>`].filter(Boolean).join(" · ");
    const fact = (k, v) => v ? `<div class="ll-fact"><span>${k}</span><b>${v}</b></div>` : "";

    const sends = (r.sends || []).length ? `<div class="ll-table-wrap"><table class="db-table ll-table"><thead><tr><th>Email</th><th>Sent</th><th>From mailbox</th><th>Subject</th></tr></thead><tbody>` +
        r.sends.map(s => `<tr><td style="white-space:nowrap">${e(s.stage)}${s.simulated ? ' <span class="db-muted">(test, not really sent)</span>' : ""}</td>
            <td style="white-space:nowrap">${e(llWhen(s.at))}</td><td>${e(s.mailbox || "—")}</td><td>${e(s.subject || "—")}</td></tr>`).join("") +
        `</tbody></table></div>` : `<div class="db-muted">No email has been sent to this person yet.</div>`;

    const replies = (r.replies || []).length ? r.replies.map(x => `<div class="ll-reply"><div class="db-muted">${e(llWhen(x.at))}${x.classification ? " · " + e(x.classification) : ""}</div>
        <div class="ll-body">${e(x.body || "(empty)")}</div></div>`).join("") : `<div class="db-muted">No replies.</div>`;

    const emailsNow = (r.emails_now || []).map(m => `<div class="ll-email"><div class="ll-stage">${e(m.stage)}</div>
        <div class="ll-subj">${e(m.subject || "(no subject)")}</div><div class="ll-body">${e(m.body || "")}</div></div>`).join("")
        || `<div class="db-muted">No emails written for this person.</div>`;

    const events = (r.events || []).slice().reverse().map(ev => `<li><span class="db-muted">${e(llWhen(ev.at))}</span> <b>${e(ev.action)}</b>
        ${ev.details ? `<div class="ll-ev-details">${e(ev.details)}</div>` : ""}</li>`).join("");

    return `<details class="db-card ll-card"${open ? " open" : ""}>
        <summary class="ll-head">
            <div class="ll-who"><div class="db-name">${e(r.name || r.email || "Unknown")} <span class="ll-email-addr">${e(r.email || "")}</span></div>
                <div class="db-muted">${sub}</div></div>
            <div class="ll-tags"><span class="ll-pill">${e(status || "—")}</span><span class="ll-pill ll-camp">${e(c.name || "")}</span></div>
        </summary>
        <div class="ll-facts">
            ${fact("Campaign", `${e(c.name || "")} <span class="db-muted">(${e(c.state || "")})</span>`)}
            ${fact("Content", e(mode))}
            ${fact("Template / offer", e(r.content && r.content.template))}
            ${fact("Mailbox", e(r.mailbox))}
            ${fact("Emails sent", String((r.sends || []).filter(s => !s.simulated).length))}
            ${fact("Last email", e(llWhen(r.last_sent_time)))}
            ${fact("Industry", e(r.industry))}
            ${links ? fact("Links", links) : ""}
        </div>
        ${r.content && r.content.pain_point && r.content.pain_point !== "N/A" ? `<div class="ll-why db-muted"><b>Why we emailed them:</b> ${e(r.content.pain_point)}</div>` : ""}
        <h4 class="ll-h">Emails sent</h4>${sends}
        <h4 class="ll-h">Replies (${(r.replies || []).length})</h4>${replies}
        <details class="ll-more"><summary>The emails as they are now (${(r.emails_now || []).length})</summary>
            <div class="db-muted ll-note">Subjects above are exactly what went out. The text here is this person's current emails; after a restart with new templates it can differ from what earlier sends said.</div>${emailsNow}</details>
        <details class="ll-more"><summary>Full history (${r.events_total || 0} events${r.events_total > (r.events || []).length ? `, latest ${(r.events || []).length} shown` : ""})</summary>
            <ul class="ll-events">${events}</ul></details>
    </details>`;
}


// ===========================================================================
// The campaign's state on a Restarted row, with the buttons that change it.
function rrControls(r) {
    const st = r.campaign_state || "paused";
    const btn = (act, label) => `<button type="button" class="rr-act rr-${act}" data-act="${act}" data-id="${escapeHtml(r.campaign_id)}"
        data-name="${escapeHtml(r.campaign)}">${label}</button>`;
    return `<div class="rr-pill ${st}">${CAMPAIGN_STATE_LABEL[st] || st}</div><div class="rr-btns">` +
        (st === "running" ? btn("pause", "⏸ Pause") + btn("stop", "⏹ Stop")
            : st === "paused" ? btn("start", "▶ Start") + btn("stop", "⏹ Stop")
            : btn("start", "▶ Resume")) + `</div>`;
}

// Restarted: one row per campaign restart, and how it is doing since
// ===========================================================================
async function renderRestarts() {
    const btn = document.getElementById("rr-refresh");
    if (btn && !btn.dataset.wired) { btn.dataset.wired = "1"; btn.addEventListener("click", renderRestarts); }
    const table = document.getElementById("rr-table");
    const tiles = document.getElementById("rr-tiles");
    let d;
    try { d = await mbxApi("/api/restarts"); }
    catch (e) { table.innerHTML = `<tr><td style="color:var(--color-danger)">Couldn't load restarts: ${escapeHtml(e.message)}</td></tr>`; return; }
    const rows = d.restarts || [];
    const f = dashFmt;
    const sum = k => rows.reduce((a, r) => a + (r[k] || 0), 0);
    const tile = (label, value, sub) => `<div class="db-kpi"><div class="db-kpi-label">${label}</div><div class="db-kpi-value">${value}</div><div class="db-kpi-sub">${sub}</div></div>`;
    const first = sum("first_sent"), replied = sum("replied");
    tiles.innerHTML = rows.length ? (
        tile("Restarts", f(rows.length), `${f(sum("leads"))} leads sent again`) +
        tile("Emails sent since", f(first + sum("followups_sent")), `${f(first)} first · ${f(sum("followups_sent"))} follow-ups`) +
        tile("New replies", f(replied), `${first ? (100 * replied / first).toFixed(1) : "0.0"}% of first emails`) +
        tile("Positive", f(sum("positive")), "interested, sample, MQL / SQL") +
        tile("Bounced", f(sum("bounced")), "marked junk after the restart")) : "";
    if (!rows.length) {
        table.innerHTML = `<tr><td class="db-muted" style="padding:22px">No campaign has been restarted yet. Use <b>↻ Restart</b> on a campaign in Campaigns.</td></tr>`;
        return;
    }
    const when = iso => new Date(iso).toLocaleString("en-GB", { timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "numeric", minute: "2-digit", hour12: true });
    const emails = t => /new emails from: (.*)\.$/.test(t || "") ? `New: ${escapeHtml(t.match(/new emails from: (.*)\.$/)[1])}` : "Same emails as before";
    table.innerHTML = `<thead><tr><th>Campaign</th><th>Status</th><th>Restarted</th><th class="num">Leads</th><th>First emails</th><th class="num">Follow-ups</th>
        <th class="num">Replies</th><th class="num">Positive</th><th class="num">Bounced</th></tr></thead><tbody>` +
        rows.map(r => {
            const pct = r.leads ? Math.round(100 * r.first_sent / r.leads) : 0;
            return `<tr class="rr-row" data-id="${escapeHtml(r.campaign_id)}" title="Open this campaign's replies">
                <td><div class="db-name">${escapeHtml(r.campaign)}</div><div class="db-muted rr-emails">${emails(r.emails)}</div></td>
                <td class="rr-state">${rrControls(r)}</td>
                <td style="white-space:nowrap">${escapeHtml(when(r.at))}</td>
                <td class="num">${f(r.leads)}</td>
                <td><div class="rr-bar"><span style="width:${pct}%"></span></div>
                    <div class="db-muted">${f(r.first_sent)} of ${f(r.leads)} sent${r.waiting ? ` · ${f(r.waiting)} waiting` : ""}</div></td>
                <td class="num">${f(r.followups_sent)}${r.finished ? `<div class="db-muted">${f(r.finished)} finished</div>` : ""}</td>
                <td class="num"><b>${f(r.replied)}</b><div class="db-muted">${r.reply_rate}%</div></td>
                <td class="num">${f(r.positive)}</td>
                <td class="num">${r.bounced ? `<button type="button" class="rr-dl" data-id="${escapeHtml(r.campaign_id)}" data-key="${escapeHtml(r.key || "")}"
                    title="Download these ${f(r.bounced)} bounced leads (CSV)">${f(r.bounced)} <span aria-hidden="true">⬇</span></button>` : "0"}</td></tr>`;
        }).join("") + "</tbody>";
    table.querySelectorAll(".rr-row").forEach(tr => tr.addEventListener("click", () => openCampaignReplies(tr.dataset.id)));
    // Pause / Stop / Start right here, without going back to Campaigns
    table.querySelectorAll(".rr-act").forEach(b => b.addEventListener("click", async (e) => {
        e.stopPropagation();
        const id = b.dataset.id, act = b.dataset.act, name = b.dataset.name;
        b.disabled = true;
        try {
            if (act === "stop") {
                if (!(await stopCampaignById(id, name))) { b.disabled = false; return; }
            } else {
                const res = await fetch(`/api/campaign/${act}?campaign_id=${encodeURIComponent(id)}`, { method: "POST" });
                if (!res.ok) throw new Error(`Server responded with ${res.status}`);
            }
            if (typeof fetchCampaigns === "function") await fetchCampaigns();
            await renderRestarts();
        } catch (err) { alert(`Couldn't ${act} the campaign: ${err.message}`); b.disabled = false; }
    }));
    // Bounced: download that restart's bounced leads instead of opening the replies
    table.querySelectorAll(".rr-dl").forEach(b => b.addEventListener("click", async (e) => {
        e.stopPropagation();
        const label = b.innerHTML;
        b.disabled = true; b.textContent = "…";
        try {
            const res = await fetch(`/api/restarts/bounced.csv?campaign_id=${encodeURIComponent(b.dataset.id)}&key=${encodeURIComponent(b.dataset.key)}`);
            if (!res.ok) throw new Error(`Server responded with ${res.status}`);
            const blob = await res.blob();
            const name = ((res.headers.get("Content-Disposition") || "").match(/filename="?([^"]+)"?/) || [])[1] || "restart_bounced.csv";
            const a = document.createElement("a");
            a.href = URL.createObjectURL(blob); a.download = name;
            document.body.appendChild(a); a.click(); a.remove();
            URL.revokeObjectURL(a.href);
        } catch (err) { alert("Couldn't download the bounced list: " + err.message); }
        b.disabled = false; b.innerHTML = label;
    }));
}

// ===========================================================================
// Live pulse in the header: is anything sending, how much went out tonight,
// how many people replied - or when sending starts. Refreshed every minute.
// ===========================================================================
const pulse = { started: false };
async function refreshPulse() {
    const pill = document.getElementById("pulse-pill");
    const text = document.getElementById("pulse-text");
    if (!pill || document.hidden) return;
    let plan, counts = {};
    try { plan = await mbxApi("/api/today-plan"); } catch (e) { return; }
    try { counts = (await mbxApi("/api/reply-feed?kind=replies&limit=1")).counts || {}; } catch (e) { /* replies part left out */ }
    const s = plan.summary || {}, rows = plan.campaigns || [];
    const sending = rows.filter(r => r.status === "sending").length;
    const next = rows.filter(r => r.status === "waiting_for_window" && r.starts_at).map(r => new Date(r.starts_at)).sort((a, b) => a - b)[0];
    const f = n => Number(n || 0).toLocaleString("en-IN");
    const replies = counts.replies_today ? ` · ${f(counts.replies_today)} replied` : "";
    let state, msg;
    if (sending) {
        state = "live"; msg = `Sending · ${f(s.sent_today)} sent tonight${replies}`;
    } else if (next) {
        const mins = Math.max(0, Math.round((next - new Date()) / 60000));
        state = "wait"; msg = `Next sending ${next.toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "numeric", minute: "2-digit" })} · in ${mins >= 60 ? Math.floor(mins / 60) + " h " : ""}${mins % 60} m`;
    } else {
        state = "idle"; msg = `${f(s.sent_today)} sent tonight${replies}`;
    }
    pill.dataset.state = state;
    text.textContent = msg;
    pill.hidden = false;
}
function startPulse() {
    if (pulse.started) return;
    pulse.started = true;
    const pill = document.getElementById("pulse-pill");
    if (pill) pill.addEventListener("click", () => document.getElementById("nav-today")?.click());
    refreshPulse();
    setInterval(refreshPulse, 60000);
}

// ===========================================================================
// ⌘K / Ctrl+K: one box to jump to any page or campaign, or run an action.
// ===========================================================================
const cmdk = { open: false, items: [], shown: [], sel: 0 };

function cmdkItems() {
    const items = [];
    document.querySelectorAll(".section-tabs .nav-item[data-tab]").forEach(n => {
        if (getComputedStyle(n).display === "none") return;
        const sec = document.querySelector(`.nav-section[data-section="${n.dataset.section}"]`);
        items.push({ group: "Pages", label: n.textContent.replace(/\s+/g, " ").replace(/\b\d+\+?$/, "").trim(),
            hint: sec ? sec.textContent.replace(/\s+/g, " ").replace(/\b\d+\+?$/, "").trim() : "", run: () => n.click() });
    });
    const act = (label, hint, run) => items.push({ group: "Actions", label, hint, run });
    act("New campaign", "Campaigns", () => document.getElementById("nav-import")?.click());
    act("Check every campaign for missed replies", "Unibox · Tools", () => {
        document.getElementById("nav-reply-center")?.click();
        setTimeout(() => { const t = document.getElementById("rc-tools"); if (t) { t.open = true; t.scrollIntoView({ block: "start", behavior: "smooth" }); } }, 150);
    });
    act("Add a mailbox", "Email Accounts", () => { document.getElementById("nav-mailboxes")?.click(); setTimeout(() => document.getElementById("btn-mbx-add")?.click(), 300); });
    act("Remove a domain", "Email Accounts", () => { document.getElementById("nav-mailboxes")?.click(); setTimeout(() => openRemoveDomains(), 500); });
    act("Switch light / dark mode", "", () => document.getElementById("btn-theme-toggle")?.click());
    (state.campaigns || []).forEach(c => {
        const st = c.is_running ? "running" : c.stopped ? "stopped" : "paused";
        items.push({ group: "Campaigns", label: c.name, hint: `${st} · ${Number(c.total_replies || 0).toLocaleString("en-IN")} replies · see replies`, run: () => openCampaignReplies(c.id) });
        if (!c.is_running && c.total_sent > 0) items.push({ group: "Campaigns", label: `Restart ${c.name}`, hint: "send again from email 1", run: () => openRestartDialog(c.id) });
        if (!c.is_running) items.push({ group: "Campaigns", label: `Schedule ${c.name}`, hint: "pick a start time", run: () => openScheduleDialog(c.id) });
    });
    return items;
}

// letters of the query in order, closer together and at word starts score higher
function cmdkScore(q, text) {
    if (!q) return 1;
    const t = text.toLowerCase();
    if (t.includes(q)) return 100 - t.indexOf(q);
    let i = 0, score = 0, last = -1;
    for (const ch of q) {
        const j = t.indexOf(ch, i);
        if (j < 0) return 0;
        score += j === last + 1 ? 3 : (j === 0 || t[j - 1] === " ") ? 2 : 1;
        last = j; i = j + 1;
    }
    return score;
}

function cmdkRender() {
    const list = document.getElementById("cmdk-list");
    const q = document.getElementById("cmdk-input").value.trim().toLowerCase();
    cmdk.shown = cmdk.items.map(it => ({ it, s: cmdkScore(q, it.label + " " + it.hint) })).filter(x => x.s > 0)
        .sort((a, b) => b.s - a.s).slice(0, 40).map(x => x.it);
    if (!q) cmdk.shown = cmdk.items.filter(i => i.group !== "Campaigns" || !/^(Restart|Schedule) /.test(i.label)).slice(0, 30);
    cmdk.sel = Math.min(cmdk.sel, Math.max(0, cmdk.shown.length - 1));
    let group = "";
    list.innerHTML = cmdk.shown.length ? cmdk.shown.map((it, i) => {
        const head = it.group !== group ? `<div class="cmdk-group">${escapeHtml(it.group)}</div>` : "";
        group = it.group;
        return `${head}<button type="button" class="cmdk-item${i === cmdk.sel ? " sel" : ""}" data-i="${i}">
            <span class="cmdk-label">${escapeHtml(it.label)}</span>${it.hint ? `<span class="cmdk-hint">${escapeHtml(it.hint)}</span>` : ""}</button>`;
    }).join("") : `<div class="cmdk-empty">Nothing matches “${escapeHtml(q)}”.</div>`;
    list.querySelectorAll(".cmdk-item").forEach(b => {
        b.addEventListener("mousemove", () => { if (cmdk.sel !== +b.dataset.i) { cmdk.sel = +b.dataset.i; cmdkRender(); } });
        b.addEventListener("click", () => cmdkRun(+b.dataset.i));
    });
    list.querySelector(".cmdk-item.sel")?.scrollIntoView({ block: "nearest" });
}

function cmdkRun(i) {
    const it = cmdk.shown[i];
    if (!it) return;
    cmdkClose();
    it.run();
}

function cmdkOpen() {
    let el = document.getElementById("cmdk");
    if (!el) {
        el = document.createElement("div");
        el.id = "cmdk";
        el.className = "cmdk-overlay";
        el.innerHTML = `<div class="cmdk-box" role="dialog" aria-label="Search">
            <div class="cmdk-search"><svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/></svg>
                <input id="cmdk-input" placeholder="Go to a page, a campaign, or do something…" autocomplete="off" spellcheck="false"><kbd>esc</kbd></div>
            <div class="cmdk-list" id="cmdk-list"></div>
            <div class="cmdk-foot"><span><kbd>↑</kbd><kbd>↓</kbd> move</span><span><kbd>↵</kbd> open</span><span><kbd>esc</kbd> close</span></div></div>`;
        document.body.appendChild(el);
        el.addEventListener("mousedown", e => { if (e.target === el) cmdkClose(); });
        const input = el.querySelector("#cmdk-input");
        input.addEventListener("input", () => { cmdk.sel = 0; cmdkRender(); });
        input.addEventListener("keydown", e => {
            if (e.key === "ArrowDown") { e.preventDefault(); cmdk.sel = Math.min(cmdk.sel + 1, cmdk.shown.length - 1); cmdkRender(); }
            else if (e.key === "ArrowUp") { e.preventDefault(); cmdk.sel = Math.max(cmdk.sel - 1, 0); cmdkRender(); }
            else if (e.key === "Enter") { e.preventDefault(); cmdkRun(cmdk.sel); }
            else if (e.key === "Escape") { e.preventDefault(); cmdkClose(); }
        });
    }
    cmdk.items = cmdkItems();
    cmdk.sel = 0;
    el.classList.add("open");
    cmdk.open = true;
    const input = el.querySelector("#cmdk-input");
    input.value = "";
    cmdkRender();
    setTimeout(() => input.focus(), 10);
}

function cmdkClose() {
    document.getElementById("cmdk")?.classList.remove("open");
    cmdk.open = false;
}

(() => {
    const mac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
    const kbd = document.getElementById("cmdk-kbd");
    if (kbd) kbd.textContent = mac ? "⌘K" : "Ctrl K";
    document.getElementById("cmdk-trigger")?.addEventListener("click", cmdkOpen);
    document.addEventListener("keydown", e => {
        if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); cmdk.open ? cmdkClose() : cmdkOpen(); }
    });
    // the pulse starts once someone is logged in and the app is on screen
    const tryStart = () => {
        const app = document.getElementById("app-container");
        if (app && app.style.display !== "none") startPulse(); else setTimeout(tryStart, 1500);
    };
    tryStart();
})();


// ===========================================================================
// Messages slide in at the corner instead of blocking browser pop-ups.
// Errors stay longer and are red; a click dismisses one.
// ===========================================================================
function uiToast(message, tone) {
    let box = document.getElementById("ui-toasts");
    if (!box) {
        box = document.createElement("div");
        box.id = "ui-toasts";
        box.className = "ui-toasts";
        document.body.appendChild(box);
    }
    const msg = String(message == null ? "" : message);
    tone = tone || (/error|couldn't|could not|failed|fail|not found|invalid|refused|denied/i.test(msg) ? "bad" : "good");
    const t = document.createElement("div");
    t.className = `ui-toast ${tone}`;
    t.setAttribute("role", tone === "bad" ? "alert" : "status");
    t.innerHTML = `<span class="ui-toast-icon" aria-hidden="true">${tone === "bad" ? "!" : "✓"}</span><div class="ui-toast-msg"></div><button type="button" class="ui-toast-x" aria-label="Dismiss">×</button>`;
    t.querySelector(".ui-toast-msg").textContent = msg;
    const close = () => { t.classList.add("out"); setTimeout(() => t.remove(), 220); };
    t.querySelector(".ui-toast-x").onclick = close;
    box.appendChild(t);
    setTimeout(close, tone === "bad" ? 9000 : Math.min(9000, 3500 + msg.length * 25));
}
window.alert = msg => uiToast(msg);

// ===========================================================================
// Inbox test (Warmup page): every mailbox sends one email to each OUTSIDE test
// inbox the owner uploads; the report shows Inbox / Promotions / Spam per
// mailbox and test inbox. Test inboxes with an app password are read by the
// agent, which also moves any test email it finds in Spam back to the inbox.
// Backend: backend/inbox_test.py, /api/inbox-test/*.
// ===========================================================================
const it = { data: null, report: null, runId: null, timer: null, providers: null, custom: false };
const IT_PLACE = {
    inbox: ["Inbox", "it-inbox"], promotions: ["Promotions", "it-promo"], spam: ["Spam", "it-spam"],
    not_found: ["Not arrived", "it-none"], failed: ["Not sent", "it-none"], sent: ["Check by hand", "it-sent"],
    unreadable: ["Couldn't read", "it-none"],
};

function initInboxTest() {
    if (initInboxTest.done) return;
    initInboxTest.done = true;
    document.getElementById("it-file").addEventListener("change", async (e) => {
        const f = e.target.files[0];
        e.target.value = "";
        if (!f) return;
        const fd = new FormData();
        fd.append("file", f);
        const st = document.getElementById("it-status");
        st.textContent = "Reading the file…";
        try {
            const res = await fetch("/api/inbox-test/seeds/upload", { method: "POST", body: fd });
            const d = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(d.detail || `Error ${res.status}`);
            st.textContent = `${d.found} addresses in the file: ${d.added} added, ${d.updated} updated.`;
        } catch (err) { st.textContent = ""; alert(err.message); }
        renderInboxTest();
    });
    document.getElementById("btn-it-run").addEventListener("click", startInboxTest);
    document.getElementById("btn-it-stop").addEventListener("click", async () => {
        await mbxApi("/api/inbox-test/stop", { method: "POST" }).catch((e) => alert(e.message));
        renderInboxTest();
    });
}

async function renderInboxTest() {
    initInboxTest();
    try { it.data = await mbxApi("/api/inbox-test"); }
    catch (e) { document.getElementById("it-status").textContent = e.message; return; }
    const st = it.data.state || {};
    if (st.running && st.run_id) it.runId = st.run_id;
    if (!it.runId && it.data.runs.length) it.runId = it.data.runs[0].id;
    drawItSeeds();
    drawItOptions();
    if (it.runId) await loadItReport(it.runId); else drawItReport();
    drawItProgress(st);
}

function drawItSeeds() {
    const seeds = it.data.seeds || [];
    const rows = seeds.map((s) => `<tr>
        <td><b>${esc(s.email)}</b> <span class="text-muted" style="font-size:11.5px">${esc(s.label)}</span></td>
        <td style="font-size:12px">${s.auto ? '<span style="color:#067647;font-weight:600">✓ Agent checks it & rescues from spam</span>'
            : s.has_password ? '<span style="color:#b54708">Password saved, unknown provider</span>' : '<span class="text-muted">You check it yourself</span>'}</td>
        <td style="white-space:nowrap;text-align:right">
            ${s.has_password ? `<button class="btn btn-secondary btn-mini" data-it-check="${esc(s.email)}" type="button">Test login</button>` : ""}
            <button class="btn btn-secondary btn-mini" data-it-remove="${esc(s.email)}" type="button">Remove</button></td></tr>`).join("");
    document.getElementById("it-seeds").innerHTML = `
        ${seeds.length ? `<div class="leads-table-container"><table class="leads-table"><thead><tr><th>Test inbox (${seeds.length})</th><th>How the result is found</th><th></th></tr></thead>
            <tbody>${rows}</tbody></table></div>` : '<p class="text-muted" style="font-size:13px;margin:0 0 6px">No test inboxes yet: upload an Excel / CSV, or add one below.</p>'}
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;align-items:center">
            <input id="it-add-email" class="form-control" placeholder="test inbox, e.g. myname.test@gmail.com" style="width:260px">
            <input id="it-add-pass" class="form-control" type="password" autocomplete="new-password" placeholder="app password (optional)" style="width:200px">
            <button class="btn btn-secondary btn-sm" id="btn-it-add" type="button">Add</button>
            <span class="text-muted" id="it-seed-msg" style="font-size:12px"></span></div>`;
    document.getElementById("btn-it-add").onclick = async () => {
        const email = document.getElementById("it-add-email").value.trim();
        if (!email) return;
        try {
            await mbxApi("/api/inbox-test/seeds", { method: "POST", body: { email, password: document.getElementById("it-add-pass").value } });
            renderInboxTest();
        } catch (e) { alert(e.message); }
    };
    document.querySelectorAll("[data-it-remove]").forEach((b) => b.onclick = async () => {
        if (!confirm(`Remove ${b.dataset.itRemove} from the test inboxes?`)) return;
        await mbxApi(`/api/inbox-test/seeds/${encodeURIComponent(b.dataset.itRemove)}`, { method: "DELETE" }).catch((e) => alert(e.message));
        renderInboxTest();
    });
    document.querySelectorAll("[data-it-check]").forEach((b) => b.onclick = async () => {
        b.disabled = true; b.textContent = "Checking…";
        const r = await mbxApi(`/api/inbox-test/seeds/${encodeURIComponent(b.dataset.itCheck)}/check`, { method: "POST" }).catch((e) => ({ ok: false, message: e.message }));
        document.getElementById("it-seed-msg").textContent = `${b.dataset.itCheck}: ${r.message}`;
        document.getElementById("it-seed-msg").style.color = r.ok ? "#067647" : (r.ok === false ? "#b42318" : "");
        b.disabled = false; b.textContent = "Test login";
    });
}

function drawItOptions() {
    const groups = {};
    (it.data.mailboxes || []).forEach((m) => { (groups[m.provider_label] = groups[m.provider_label] || []).push(m); });
    if (!it.providers) it.providers = new Set(Object.keys(groups));
    const body = document.getElementById("it-options-body");
    const keep = { subject: document.getElementById("it-subject")?.value || "", text: document.getElementById("it-body")?.value || "",
                   rescue: document.getElementById("it-rescue") ? document.getElementById("it-rescue").checked : true };
    body.innerHTML = `
        <div style="font-size:12.5px;margin-bottom:4px"><b>Send from</b> (switched-off and receive-only mailboxes are left out):</div>
        <div style="display:flex;gap:12px;flex-wrap:wrap">${Object.entries(groups).map(([label, list]) => `
            <label style="font-size:13px;display:flex;gap:5px;align-items:center;margin:0"><input type="checkbox" class="it-prov" value="${esc(label)}" style="width:auto"
                ${it.providers.has(label) ? "checked" : ""}> ${esc(label)} (${list.length})</label>`).join("")}</div>
        <div style="font-size:12.5px;margin:12px 0 4px"><b>The email</b></div>
        <label style="font-size:13px;margin:0 12px 0 0"><input type="radio" name="it-content" value="natural" style="width:auto" ${it.custom ? "" : "checked"}> A natural business email (changes each time)</label>
        <label style="font-size:13px;margin:0"><input type="radio" name="it-content" value="custom" style="width:auto" ${it.custom ? "checked" : ""}> My own subject and text (e.g. your campaign email)</label>
        <div id="it-custom" style="display:${it.custom ? "block" : "none"};margin-top:6px">
            <input id="it-subject" class="form-control" placeholder="Subject" value="${esc(keep.subject)}" style="margin-bottom:6px">
            <textarea id="it-body" class="form-control" rows="5" placeholder="Hi there,&#10;&#10;…&#10;&#10;{sender_name} is replaced by each mailbox's name">${esc(keep.text)}</textarea></div>
        <label style="font-size:13px;display:flex;gap:6px;align-items:center;margin:10px 0 0"><input type="checkbox" id="it-rescue" style="width:auto" ${keep.rescue ? "checked" : ""}>
            In test inboxes the agent can read: move test emails out of Spam ("Not spam") and mark them read + important</label>`;
    body.querySelectorAll(".it-prov").forEach((cb) => cb.onchange = () => { cb.checked ? it.providers.add(cb.value) : it.providers.delete(cb.value); drawItRunLabel(); });
    body.querySelectorAll('input[name="it-content"]').forEach((r) => r.onchange = () => {
        it.custom = r.value === "custom" && r.checked;
        document.getElementById("it-custom").style.display = it.custom ? "block" : "none";
    });
    drawItRunLabel();
}

function itChosenMailboxes() {
    return (it.data.mailboxes || []).filter((m) => it.providers.has(m.provider_label));
}

function drawItRunLabel() {
    const n = itChosenMailboxes().length, s = (it.data.seeds || []).length;
    document.getElementById("btn-it-run").textContent = `▶ Send test from ${n} mailbox${n === 1 ? "" : "es"}`;
    document.getElementById("btn-it-run").disabled = !n || !s || (it.data.state || {}).running;
}

async function startInboxTest() {
    const boxes = itChosenMailboxes(), seeds = it.data.seeds || [];
    const total = boxes.length * seeds.length;
    const body = { mailbox_ids: boxes.map((m) => m.id), seeds: seeds.map((s) => s.email), rescue: document.getElementById("it-rescue").checked };
    if (it.custom) {
        body.subject = document.getElementById("it-subject").value.trim();
        body.body = document.getElementById("it-body").value.trim();
        if (!body.subject || !body.body) { alert("Write the subject and the text, or choose the natural business email."); return; }
    }
    const mins = Math.max(1, Math.round(total * 5 / 60));
    if (!confirm(`Send ${total} test emails: ${boxes.length} mailboxes × ${seeds.length} test inbox${seeds.length === 1 ? "" : "es"}?\n\nThey go out a few seconds apart (about ${mins} min), then the agent reads the test inboxes it can log in to for about 20 minutes.`)) return;
    try {
        const r = await mbxApi("/api/inbox-test/run", { method: "POST", body });
        it.runId = r.run_id;
        renderInboxTest();
    } catch (e) { alert(e.message); }
}

async function loadItReport(runId) {
    try { it.report = await mbxApi(`/api/inbox-test/runs/${encodeURIComponent(runId)}`); }
    catch (e) { it.report = null; }
    drawItReport();
}

function drawItProgress(st) {
    const box = document.getElementById("it-progress");
    document.getElementById("btn-it-stop").style.display = st.running ? "" : "none";
    drawItRunLabel();
    clearTimeout(it.timer);
    if (!st.running) { box.innerHTML = ""; return; }
    const pct = st.total ? Math.round(st.sent * 100 / st.total) : 0;
    box.innerHTML = `<div style="font-size:13px"><b>${st.phase === "sending" ? `Sending ${st.sent} of ${st.total} test emails…` : esc(st.phase)}</b>
        ${st.phase !== "sending" && st.to_check ? ` · found ${st.checked} of ${st.to_check}` : ""}</div>
        <div class="mq-bar" style="height:6px;background:rgba(148,163,184,.25);border-radius:4px;margin-top:4px;overflow:hidden">
        <span style="display:block;height:100%;width:${st.phase === "sending" ? pct : 100}%;background:#2f9e57"></span></div>`;
    it.timer = setTimeout(async () => {
        if (!document.getElementById("tab-warmup").classList.contains("active")) return;
        const r = it.runId ? await mbxApi(`/api/inbox-test/runs/${encodeURIComponent(it.runId)}`).catch(() => null) : null;
        if (r) { it.report = r; drawItReport(); drawItProgress(r.state || {}); }
        if (r && !(r.state || {}).running) renderInboxTest();
    }, 4000);
}

function drawItReport() {
    const box = document.getElementById("it-report");
    const runs = (it.data && it.data.runs) || [];
    const rep = it.report;
    if (!rep || !rep.run) { box.innerHTML = runs.length ? "" : '<p class="text-muted" style="font-size:13px;margin:0">No test run yet.</p>'; return; }
    const t = rep.total, f = (n) => Number(n || 0).toLocaleString();
    const when = new Date(rep.run.created_at).toLocaleString([], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
    const tile = (label, n, cls, note) => `<div class="mbx-stat"><div style="font-size:11px" class="text-muted">${label}</div>
        <div style="font-size:20px;font-weight:700" class="${cls || ""}">${n}</div>${note ? `<div class="text-muted" style="font-size:11px">${note}</div>` : ""}</div>`;
    const cell = (c) => {
        if (!c) return '<td class="text-muted">–</td>';
        const [label, cls] = IT_PLACE[c.placement] || [c.placement, "it-none"];
        const title = [c.folder, c.detail, c.rescued ? "moved out of Spam (Not spam)" : "", c.by_hand ? "marked by hand" : ""].filter(Boolean).join(" · ");
        const pick = ["sent", "inbox", "promotions", "spam", "not_found"].includes(c.placement)
            ? ` data-it-mark="${c.id}"` : "";
        return `<td><span class="it-cell ${cls}" title="${esc(title)}"${pick}>${label}${c.rescued ? " ↺" : ""}${c.by_hand ? " ✎" : ""}</span></td>`;
    };
    box.innerHTML = `
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <b style="font-size:14px">Result</b>
            <select id="it-run-pick" class="form-control" style="width:auto">${runs.map((r) => `<option value="${esc(r.id)}" ${r.id === rep.run.id ? "selected" : ""}>
                ${esc(new Date(r.created_at).toLocaleString([], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }))} · ${r.mailboxes} mailboxes × ${r.seeds} · ${esc(r.status)}</option>`).join("")}</select>
            <span style="flex:1"></span>
            <button class="btn btn-secondary btn-sm" id="btn-it-xlsx" type="button">⬇ Download Excel</button></div>
        <div class="mbx-stats" style="grid-template-columns:repeat(auto-fill,minmax(120px,1fr))">
            ${tile("Landed in the inbox", t.inbox_pct == null ? "–" : t.inbox_pct + "%", t.inbox_pct >= 80 ? "it-good" : (t.inbox_pct == null ? "" : "it-bad"), "inbox + other tabs")}
            ${tile("Inbox", f(t.inbox), "it-good")}${tile("Promotions / other tab", f(t.promotions))}
            ${tile("Spam", f(t.spam), t.spam ? "it-bad" : "", t.rescued ? `${f(t.rescued)} moved out (Not spam)` : "")}
            ${tile("Not arrived", f(t.not_found), "", "after ~20 min")}${tile("Not sent", f(t.failed))}
            ${t.sent ? tile("Check by hand", f(t.sent), "", "click a cell to set it") : ""}</div>
        <div class="text-muted" style="font-size:11.5px;margin:8px 0 4px">${esc(when)} · worst mailboxes first · ↺ = moved out of Spam by the agent · ✎ = marked by hand.
            Click a result to change it.</div>
        <div class="leads-table-container"><table class="leads-table it-table"><thead><tr><th>Mailbox</th><th>In inbox</th>
            ${rep.seeds.map((s) => `<th title="${esc(rep.labels[s] || "")}">${esc(s)}</th>`).join("")}</tr></thead>
            <tbody>${rep.mailboxes.map((mb) => `<tr><td><b>${esc(mb.email)}</b><div class="text-muted" style="font-size:11px">${esc(mb.provider)}</div></td>
                <td>${mb.total.inbox_pct == null ? "–" : mb.total.inbox_pct + "%"}</td>${rep.seeds.map((s) => cell(mb.cells[s])).join("")}</tr>`).join("")}</tbody></table></div>`;
    document.getElementById("it-run-pick").onchange = (e) => { it.runId = e.target.value; loadItReport(it.runId); };
    document.getElementById("btn-it-xlsx").onclick = (e) => downloadLeadsExport(`/api/inbox-test/runs/${encodeURIComponent(rep.run.id)}/export.xlsx`,
        e.target, "⬇ Download Excel", `inbox_test_${rep.run.id}.xlsx`);
    box.querySelectorAll("[data-it-mark]").forEach((el) => el.onclick = async () => {
        const choice = prompt("Where did this email land? Type: inbox, promotions, spam or not_found", "inbox");
        if (!choice) return;
        try {
            await mbxApi(`/api/inbox-test/results/${el.dataset.itMark}`, { method: "POST", body: { placement: choice.trim().toLowerCase() } });
            loadItReport(rep.run.id);
        } catch (err) { alert(err.message); }
    });
}
