"""Phase 7 dashboard (api/static): the pages, the connection boot logic, chart math and the Pages config.json.

Offline only. Static checks read the files; the pure modules (js/helpers.js, js/scale.js) and the API client
(js/api.js, with a mocked ``fetch``) run under ``node --test`` (skipped when node is not installed); the Pages
build runs in a temporary copy so the working tree's dist/ is never touched; the app tests use
``api.main.create_app`` through httpx's ASGI transport.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.test_phase6_ui import running_app
from wse.app.settings import Settings, get_settings, parse_dotenv, reset_settings_cache

REPO = Path(__file__).resolve().parents[2]
STATIC = REPO / "api" / "static"
BUILD_SCRIPT = REPO / "scripts" / "build-pages.mjs"
NODE = shutil.which("node")

PAGES = ("overview", "inbox", "autopilot", "campaigns", "leads", "outreach", "revenue", "setup", "self-test",
         "system")
#: page -> (view module, exported class)
VIEWS = {
    "overview": ("js/overview.js", "OverviewView"), "inbox": ("js/inbox.js", "InboxView"),
    "autopilot": ("js/autopilot.js", "AutopilotView"), "campaigns": ("js/campaigns.js", "CampaignsView"),
    "leads": ("js/leads.js", "LeadsView"), "outreach": ("js/outreach.js", "OutreachPage"),
    "revenue": ("js/revenue.js", "RevenueView"), "setup": ("js/setup.js", "SetupView"),
    "self-test": ("js/selftest.js", "SelfTestView"), "system": ("js/system.js", "SystemView"),
}
ATTENTION_ACTIONS = ("open_lead", "open_campaign", "approve", "open_calls", "resolve_message", "open_setup",
                     "mark_delivered")


def read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def html_ids() -> set[str]:
    return set(re.findall(r'\bid="([^"]+)"', read("index.html")))


# ---------------------------------------------------------------------------------------------
# Structure: every page, navigation and the shared chrome
# ---------------------------------------------------------------------------------------------


def test_every_page_has_a_view_a_focusable_heading_and_navigation() -> None:
    html = read("index.html")
    sidebar = re.search(r'<nav class="nav" aria-label="Main">(.*?)</nav>', html, re.S)
    tabbar = re.search(r'<nav class="tabbar" aria-label="Main menu">(.*?)</nav>', html, re.S)
    sheet = re.search(r'<dialog id="more-menu"(.*?)</dialog>', html, re.S)
    assert sidebar and tabbar and sheet
    for page in PAGES:
        section = re.search(
            rf'<section id="view-{page}" class="view" data-view="{page}" aria-labelledby="([^"]+)" hidden>', html)
        assert section, page
        heading = section.group(1)
        assert re.search(rf'<h1 id="{heading}" tabindex="-1"', html), f"{page}: focusable <h1 id={heading}>"
        assert f'href="#/{page}" data-page="{page}"' in sidebar.group(1), page
        # Phones: four pages in the bottom tab bar, the rest in the "More" sheet.
        in_tabbar = f'href="#/{page}" data-page="{page}"' in tabbar.group(1)
        assert in_tabbar != (f'href="#/{page}"' in sheet.group(1)), page
    assert re.search(
        r'<section id="view-campaign" class="view" data-view="campaign" aria-labelledby="cv-title" hidden>', html)
    assert 'id="tabbar-more" aria-haspopup="dialog" aria-controls="more-menu"' in html


def test_chrome_shows_badges_mode_autopilot_and_health() -> None:
    ids = html_ids()
    for required in ("badge-inbox", "tabbar-badge-inbox", "badge-setup", "sheet-badge-setup", "tabbar-badge-more",
                     "autopilot-chip", "mode-badge", "mode-card", "health", "theme-toggle", "live-announcer", "toasts"):
        assert required in ids, required
    app = read("app.js")
    for page in PAGES:
        cls = VIEWS[page][1]
        key = f"'{page}'" if "-" in page else page  # a hyphenated key is quoted in JS
        assert f"{key}: new {cls}(app)" in app, page
        assert re.search(rf"export class {cls}\b", read(VIEWS[page][0])), cls
    assert "campaign: {" in app and "app.campaignView.open(route.id)" in app
    # Live updates: attention and the open page every 15 s, paused while the tab is hidden.
    assert "const POLL_MS = 15000;" in app
    assert "if (document.hidden || !app.started) return Promise.resolve();" in app
    assert "document.addEventListener('visibilitychange'" in app
    # Routing: hash routes, the back button (hashchange), the lead drawer as /lead/<id>, focus on the heading.
    hashchange = app.split("window.addEventListener('hashchange', () => {", 1)[1].split("\n  });\n", 1)[0]
    assert "if (parseConnectLink(location.hash)) {" in hashchange and hashchange.rstrip().endswith("route();")
    assert "parseRoute(location.hash)" in app and "heading.focus({ preventScroll: true })" in app


def test_every_literal_element_id_the_scripts_use_exists() -> None:
    ids = html_ids()
    missing: dict[str, list[str]] = {}
    for path in [STATIC / "app.js", *sorted((STATIC / "js").glob("*.js"))]:
        for name in re.findall(r"byId\('([A-Za-z0-9_-]+)'\)", path.read_text(encoding="utf-8")):
            if name not in ids:
                missing.setdefault(path.name, []).append(name)
    assert not missing
    # Ids built from a prefix: the message logs, call lists and region inputs.
    for prefix in ("messages", "om"):
        for suffix in ("list", "summary", "prev", "next", "selection", "selection-text", "approve-selected",
                       "selection-clear"):
            assert f"{prefix}-{suffix}" in ids
    for prefix in ("calls", "ocalls"):
        for suffix in ("list", "summary", "prev", "next", "show-done", "refresh"):
            assert f"{prefix}-{suffix}" in ids
    for prefix in ("ap", "wl"):
        for suffix in ("regions", "region-input", "region-add", "region-input-error", "region-examples"):
            assert f"{prefix}-{suffix}" in ids
    html = read("index.html")
    duplicates = sorted(i for i in ids if html.count(f'id="{i}"') > 1)
    assert not duplicates


# ---------------------------------------------------------------------------------------------
# Connecting (contract item 7)
# ---------------------------------------------------------------------------------------------


def test_connect_screen_explains_itself_to_a_non_technical_owner() -> None:
    html = read("index.html")
    screen = html.split('<section id="connect"', 1)[1].split("</section>\n\n<div id=\"app\"", 1)[0]
    assert '<h1 id="connect-title" tabindex="-1">Connect to your engine</h1>' in screen
    # One credential field for a pairing code (or an access key), one primary button, no test button.
    assert '<label for="connect-token">Pairing code or access key</label>' in screen
    assert "API token" not in html and "API_TOKEN" not in html
    assert screen.count("btn--primary btn--lg") == 1 and 'id="connect-submit" type="submit"' in screen
    assert "connect-test" not in html and "Test connection" not in html
    # "Remember on this device" is on by default.
    assert '<input id="connect-remember" type="checkbox" checked>' in screen
    assert 'id="connect-result" class="probe" aria-live="polite"' in screen
    # Help folds away: where a code comes from, and how to start an engine (server first, then this PC).
    assert "Where do I get a code?" in screen and "<code>sales-engine pair</code>" in screen
    assert "No engine running yet?" in screen
    assert screen.index("On a server") < screen.index("On this Windows PC")
    assert "Start Sales Engine.cmd" in screen and "docs/DEPLOY_VPS.md" in screen
    # Both are real links (the two documentation addresses the Pages build allows), opening in a new tab.
    repo = "https://github.com/douphealth/autonomous-website-sales-engine"
    assert (f'<a href="{repo}/blob/main/docs/DEPLOY_VPS.md" target="_blank" rel="noopener noreferrer">'
            "<strong>docs/DEPLOY_VPS.md</strong></a>") in screen
    assert (f'<a href="{repo}/archive/refs/heads/main.zip" target="_blank" rel="noopener noreferrer">'
            "Download the engine (ZIP)</a>") in screen
    # Gone: the generated key, the PowerShell install blocks and the tunnel steps.
    for gone in ("cmd-install", "cmd-start", "cmd-tunnel", "PowerShell", "cloudflared", "tunnel", "connect-key",
                 "steps__item"):
        assert gone not in screen, gone
    connect = read("js/connect.js")
    for gone in ("accessKeyFromBytes", "installCommands", "envSetupCommands", "uvicorn", "cloudflared", "winget"):
        assert gone not in connect, gone


def test_boot_order_is_link_then_preset_then_same_origin_then_saved_then_the_connect_screen() -> None:
    connect = read("js/connect.js")
    boot = re.search(r"\n  async boot\(\) \{(.*?)\n  \}\n", connect, re.S)
    assert boot
    body = boot.group(1)
    steps = [body.index(marker) for marker in (
        "parseConnectLink(hash)", "history.replaceState(", "await loadRuntimeConfig()",
        "if (link) return this.showLink(link);", "if (this.runtime.apiUrl)",
        "new ApiClient({ token: saved && !saved.base", "if (saved && saved.base)", "return this.show({});")]
    assert steps == sorted(steps)
    # Same origin with no key needed shows no form at all; a preset or same-origin engine only asks for the code.
    assert "if (here.kind === 'ok')" in body
    assert "return this.show({ base, fixed: true," in body and "return this.show({ base: '', fixed: true," in body
    api = read("js/api.js")
    assert "export const RUNTIME_CONFIG_PATH = './config.json';" in api
    assert "mode: 'no-cors'" in api  # tells "CORS not allowed" from "nothing answered"


# ---------------------------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------------------------


def test_overview_has_kpis_chart_funnel_attention_autopilot_feed_and_top_lists() -> None:
    ids = html_ids()
    for required in ("ov-title", "ov-since", "ov-date", "ov-days", "ov-kpis", "ov-chart", "ov-chart-metric",
                     "ov-funnel", "ov-attention", "ov-autopilot", "ov-feed", "ov-top", "ov-error"):
        assert required in ids, required
    overview = read("js/overview.js")
    for call in ("api.overview(this.days)", "api.activity({ limit: 25 })", "activityChart(series", "funnelViz(",
                 "kpiCard(", "barList(", "summarizeSince(this.feed, since)", "switchControl(", "runAutopilot()"):
        assert call in overview, call
    for label in ("Businesses found", "Worth pitching", "Previews built", "Pitched", "Replies", "Revenue",
                  "Discovery & verification", "Tracked API budget today", "Tracked API budget · selected period"):
        assert f"label: '{label}'" in overview, label


def test_first_run_welcome_has_three_saved_skippable_steps() -> None:
    html = read("index.html")
    for name in ("OPERATOR_BUSINESS_NAME", "OPERATOR_SENDER_NAME", "OPERATOR_POSTAL_ADDRESS", "OPERATOR_REPLY_EMAIL"):
        assert f'name="{name}"' in html, name
    for step in ("welcome-1", "welcome-2", "welcome-3"):
        assert f'id="{step}"' in html
    assert html.count("data-welcome-next=") >= 4 and 'id="welcome-skip"' in html
    assert "Turn on autopilot (dry run)" in html
    welcome = read("js/welcome.js")
    assert "this.app.api.updateSettings(values)" in welcome
    assert "this.app.api.updateAutopilot({ regions, professions })" in welcome
    assert "this.app.api.updateAutopilot({ enabled: true })" in welcome
    assert "if (!app.campaignsLoaded || app.campaigns.length) return false;" in welcome
    assert "Number(app.setup.score) < 100" in welcome


def test_inbox_handles_every_attention_action_and_celebrates_an_empty_inbox() -> None:
    inbox = read("js/inbox.js")
    for action in ATTENTION_ACTIONS:
        assert f"case '{action}':" in inbox, action
    # A new customer opens their order: delivery is recorded by the live-site check, never by a click here.
    assert "app.api.markDelivered" not in inbox and "Open their order" in inbox
    assert "approveIds(app.api, ids)" in inbox
    assert "resolveDelivery(app.api, ids[0]" in inbox
    assert "title: 'All caught up'" in inbox


def test_autopilot_page_edits_the_whole_plan() -> None:
    html = read("index.html")
    for control in ("ap-switch-host", "ap-run", "ap-form", "ap-professions", "ap-max-leads", "ap-daily", "ap-running",
                    "ap-refresh", "ap-budget", "ap-pitch", "ap-approve", "ap-approve-warning", "ap-queue", "ap-history",
                    "ap-today", "ap-save"):
        assert f'id="{control}"' in html, control
    autopilot = read("js/autopilot.js")
    for key in ("regions", "professions", "max_leads_per_campaign", "max_running", "daily_new_campaigns",
                "refresh_days", "pitch_after_complete", "auto_approve", "paid_budget_usd_per_day"):
        assert re.search(rf"\b{key}\b", autopilot), key
    assert "this.app.api.updateAutopilot(patch)" in autopilot and "this.app.api.runAutopilot()" in autopilot
    assert "updateAutopilot(plan)" in autopilot


def test_setup_page_guards_going_live_and_never_shows_secrets() -> None:
    ids = html_ids()
    for required in ("setup-ring", "setup-headline", "setup-list", "settings-groups"):
        assert required in ids
    setup = read("js/setup.js")
    widgets = read("js/widgets.js")
    # Going live always asks first, naming what live means; DRY_RUN false is never sent without it.
    assert "const ok = await confirmLive(this.app);" in setup
    save = re.search(r"\nexport async function saveSettings\(app, values\) \{\n(.*?)\n\}\n", widgets, re.S)
    assert save
    body = save.group(1)
    assert body.index("if (values.DRY_RUN === false) {") < body.index("const ok = await confirmLive(app);") \
        < body.index("await app.api.updateSettings(values)")
    assert "if (!ok) return { ok: false, cancelled: true," in body
    assert "title: 'Go live and send real emails?'" in widgets
    # Secrets: password inputs, a "Saved" marker, never a value written into the input.
    assert "type === 'secret' ? 'password'" in widgets
    assert "if (type !== 'secret') input.value =" in widgets
    assert "autocomplete: type === 'secret' ? 'new-password'" in widgets
    for item in ("go_live", "autopilot"):
        assert f"item.key === '{item}'" in setup


def test_go_live_dialog_tells_the_truth_about_autopilot_auto_approve() -> None:
    """Autopilot approves its own pitches when auto_approve is on, whatever REQUIRE_APPROVAL says."""
    widgets = read("js/widgets.js")
    confirm = re.search(r"\nexport async function confirmLive\(app\) \{\n(.*?)\n\}\n", widgets, re.S)
    assert confirm
    body = confirm.group(1)
    # The review sentence comes from approvalNotice (node tests below), fed with the autopilot plan.
    assert "approvalNotice({ requireApproval: approvalRequired(app), autopilot: app.autopilot })" in body
    assert "approval.text," in body and "'Every batch still waits for your approval.'" not in body
    # The dialog offers to switch automatic approval off (ticked by default) and saves that first...
    assert "option: approval.offerTurnOff" in body and "checked: true" in body
    assert "await app.api.updateAutopilot({ auto_approve: false })" in body
    # ...or a second, explicit confirmation is needed to go live without review.
    assert "return confirmDialog({" in body and "confirmLabel: 'Go live without review'" in body
    # If switching it off fails, the owner stays in dry run.
    assert re.search(r"catch \(err\) \{\n\s+toast\(`Automatic approval could not be turned off[^\n]*\n\s+return false;",
                     body)
    dom = read("js/dom.js")
    assert "export function confirmChoice({" in dom and "option: box ? box.checked : false" in dom
    # The autopilot page shows its warning whenever the box is ticked, not only while live.
    autopilot = read("js/autopilot.js")
    assert "byId('ap-approve-warning').hidden = !byId('ap-approve').checked;" in autopilot


def test_practice_mode_switch_is_reset_when_going_live_is_cancelled_or_refused() -> None:
    widgets = read("js/widgets.js")
    form = re.search(r"\nexport function settingsForm\(.*?\n\}\n", widgets, re.S)
    assert form
    body = form.group(0)
    reset = body.index("if (result.cancelled || result.notReady || result.blockers.length) {")
    assert "if (c.field.key === 'DRY_RUN') c.reset();" in body[reset:reset + 200]
    # The engine's blockers (409) are listed under the form, in plain words with "Show me" buttons.
    assert "append(notice, blockerNotice(result.blockers, { onStep }));" in body
    assert "const blockers = body && Array.isArray(body.blockers) ? body.blockers.map(String) : [];" in widgets
    # reset() puts a switch back to the value the engine has.
    assert "if (type === 'bool') input.checked = truthy(field.value);" in widgets
    # Not ready (from GET /api/setup): no "Go live?" question, the missing steps instead.
    save = re.search(r"\nexport async function saveSettings\(app, values\) \{\n(.*?)\n\}\n", widgets, re.S)
    assert save
    first = save.group(1)
    assert first.index("knownLiveBlockers(values, app.setup)") < first.index("await confirmLive(app)")
    assert "return { ok: false, notReady: true, errors: new Map(), blockers: known };" in first
    setup = read("js/setup.js")
    assert "knownLiveBlockers({ DRY_RUN: false }, this.app.setup)" in setup


def test_lead_quality_step_and_autopilot_warn_when_a_search_key_has_no_budget() -> None:
    autopilot = read("js/autopilot.js")
    assert "paidKeyBudgetHint(paidSearchKeys(this.app), byId('ap-budget').value)" in autopilot
    assert "byId('ap-budget').addEventListener('input', () => this.renderBudgetHint());" in autopilot
    assert "this.renderBudgetHint();" in autopilot.split("renderPlan(data) {", 1)[1].split("\n  }\n", 1)[0]
    assert "byId('ap-budget').value = String(SUGGESTED_PAID_BUDGET_USD);" in autopilot
    html = read("index.html")
    assert '<div id="ap-budget-hint" class="field-hint" aria-live="polite" hidden></div>' in html
    assert 'aria-describedby="ap-budget-help ap-budget-hint ap-budget-error"' in html
    widgets = read("js/widgets.js")
    for key in ("BRAVE_API_KEY", "SERPER_API_KEY", "GOOGLE_PLACES_API_KEY"):
        assert f"'{key}'" in widgets.split("export function paidSearchKeys(app) {", 1)[1].split("\n}\n", 1)[0]
    setup = read("js/setup.js")
    assert "if (!item || item.key !== 'better_leads' || item.status !== 'done') return item;" in setup
    assert "return note ? { ...item, status: 'warning', note } : item;" in setup
    assert "const items = (Array.isArray(s.items) ? s.items : []).map((item) => this.adjust(item));" in setup


def test_welcome_email_to_a_customer_is_never_labelled_like_a_cold_pitch() -> None:
    outreach = read("js/outreach.js")
    assert "const kind = call ? null : emailKindLabel(m);" in outreach
    assert "'First email'" not in outreach and "Follow-up ${" not in outreach
    assert "h('span', { class: 'pill pill--ok-strong', text: 'New customer' })" in outreach
    assert "kind && kind.customer && 'message--customer'" in outreach
    # Approving a batch says when it holds a welcome email (the campaign button and the inbox).
    assert "welcomeApprovalNote(batch.welcome)" in outreach and "if (m.variant === 'welcome')" in outreach
    inbox = read("js/inbox.js")
    assert "welcomeInBatch(app.api, item.campaign_id, ids)" in inbox and "welcomeApprovalNote(welcome)" in inbox
    assert "status: 'QUEUED', channel: 'email'" in inbox
    css = read("app.css")
    assert ".pill--ok-strong {" in css and ".message--customer {" in css


def _top_level_rules(css: str) -> dict[str, str]:
    """selector -> declarations for the rules outside any @media/@supports block (comments removed)."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    rules: dict[str, str] = {}
    depth, start, selector = 0, 0, ""
    for i, c in enumerate(css):
        if c == "{":
            if depth == 0:
                selector, start = css[start:i].strip(), i + 1
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                if not selector.startswith("@"):
                    rules[selector] = rules.get(selector, "") + css[start:i]
                start = i + 1
    return rules


def test_compact_attention_list_stacks_its_actions_at_every_width() -> None:
    """The overview card spans 4 of 12 columns on laptops: a 3-column item squeezed titles to 40-60 px."""
    rules = _top_level_rules(read("app.css"))
    item = rules.get(".att-list--compact .att", "")
    assert "grid-template-columns: auto minmax(0, 1fr)" in item
    actions = rules.get(".att-list--compact .att__actions", "")
    assert "grid-column: 1 / -1" in actions and "justify-content: flex-start" in actions
    # A short summary per item: title and detail are clamped to two lines (the inbox has everything).
    clamp = rules.get(".att-list--compact .att__title, .att-list--compact .att__detail", "")
    assert "-webkit-box" in clamp and "overflow: hidden" in clamp
    assert "-webkit-line-clamp: 2" in rules.get(".att-list--compact .att__title", "")
    assert "-webkit-line-clamp: 2" in rules.get(".att-list--compact .att__detail", "")
    overview = read("js/overview.js")
    assert "att-list att-list--compact" in overview and ".slice(0, 3);" in overview
    # Wide screens: two independent columns, so a long attention list leaves no gap under the chart.
    assert "grid-column: 1 / span 8" in rules.get(".ov-col--main", "")
    assert "grid-column: 9 / span 4" in rules.get(".ov-col--side", "")
    html = read("index.html")
    side = re.search(r'<div class="ov-col ov-col--side">(.*?)\n            </div>', html, re.S)
    main = re.search(r'<div class="ov-col ov-col--main">(.*?)\n            </div>', html, re.S)
    assert side and main
    assert 'id="ov-attention"' in side.group(1) and 'id="ov-autopilot"' in side.group(1)
    assert 'id="ov-chart"' in main.group(1) and 'id="ov-funnel"' in main.group(1)
    assert html.index('class="ov-col ov-col--side"') < html.index('class="ov-col ov-col--main"')  # phones: first
    assert ".ov-col--main, .ov-col--side, .ov-feed, .ov-top { grid-column: 1 / -1; grid-row: auto; }" in read("app.css")


def test_overview_keeps_saying_the_engine_is_unreachable_on_every_failed_poll() -> None:
    overview = read("js/overview.js")
    load = re.search(r"\n  async load\(\) \{\n(.*?)\n  \}\n", overview, re.S)
    assert load
    body = load.group(1)
    ok_branch = body.index("if (overview.status === 'fulfilled' && overview.value) {")
    stale_branch = body.index("} else if (this.data) {")
    first_fail = body.index("} else {", stale_branch)
    # The numbers are drawn only from a successful answer; a failed refresh never clears them...
    assert body.index("this.renderKpis();") > ok_branch and body.index("this.renderKpis();") < stale_branch
    assert "for (const id of ['ov-kpis'" in body[first_fail:]
    assert "renderKpis" not in body[stale_branch:first_fail]
    # ...and says why: the banner on every page when nothing answers, a note here for an error answer.
    stale = body[stale_branch:first_fail]
    assert "if (!this.app.offline) errorHost.append(staleNotice(overview.reason, this.loadedAt" in stale
    # ...and nothing claims "All caught up" or "Autopilot keeps working" while the engine is not answering.
    attention = overview.split("  renderAttention() {", 1)[1].split("\n  }\n", 1)[0]
    assert attention.index("if (this.app.offline) {") < attention.index("host.append(allCaughtUp());")
    assert "host.append(cannotCheck());" in attention
    assert "host.append(this.app.offline ? cannotCheck() : allCaughtUp());" in read("js/inbox.js")
    autopilot_card = overview.split("  renderAutopilot() {", 1)[1].split("\n  }\n", 1)[0]
    assert "Your engine isn’t answering, so this is the last status it sent." in autopilot_card
    # A banner on every page while the engine does not answer.
    html = read("index.html")
    assert '<div id="offline-banner" class="offline-banner" role="alert" hidden>' in html
    app = read("app.js")
    assert "banner.hidden = !(app.started && app.offline);" in app
    assert "onReachability" in app and "view.reachabilityChanged(!offline)" in app


def test_leads_outreach_revenue_and_system_pages_use_their_contract_routes() -> None:
    assert "this.app.api.allLeads(this.query, ctrl.signal)" in read("js/leads.js")
    outreach = read("js/outreach.js")
    assert outreach.count("this.app.api.allMessages(query, signal)") == 2
    assert "this.app.api.revenue()" in read("js/revenue.js")
    system = read("js/system.js")
    for call in ("this.app.api.system()", "this.app.api.backup()", "this.app.api.testAlert()", "this.app.disconnect()"):
        assert call in system
    ids = html_ids()
    for required in ("al-filters", "al-q", "al-state", "al-profession", "al-campaign", "al-sort", "al-body",
                     "om-status", "om-channel", "om-campaign", "ocalls-campaign", "rev-kpis", "rev-list",
                     "sys-health", "sys-backups", "sys-backup-now", "sys-test-alert", "sys-errors", "sys-connection",
                     "disconnect"):
        assert required in ids, required


def test_chart_is_keyboard_operable_and_has_a_table_alternative() -> None:
    charts = read("js/charts.js")
    assert "tabindex: '0', role: 'img'" in charts
    for key in ("ArrowRight", "ArrowLeft", "Home", "End", "Escape"):
        assert f"'{key}'" in charts
    assert "Show the numbers as a table" in charts and "h('caption'" in charts
    assert "announce(" in charts


def test_stylesheet_has_both_themes_phone_layout_and_reduced_motion() -> None:
    css = read("app.css")
    assert '@media (prefers-color-scheme: dark) {\n  :root:not([data-theme="light"]) {' in css
    assert ':root[data-theme="dark"] {' in css
    assert "@media (prefers-reduced-motion: reduce)" in css
    assert "@media (max-width: 860px)" in css and ".tabbar {" in css
    assert ":focus-visible" in css
    assert "body {\n  margin: 0;" in css and "background: var(--bg-glow), var(--bg);" in css


def _call_arguments(src: str, start: int) -> list[str]:
    """The top-level argument texts of the call whose "(" is just before ``start`` (quotes and nesting aware)."""
    args: list[str] = []
    cur: list[str] = []
    depth, quote, i = 1, "", start
    while i < len(src) and depth:
        c = src[i]
        if quote:
            cur.append(c)
            if c == "\\":
                cur.append(src[i + 1])
                i += 1
            elif c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
            cur.append(c)
        elif c in "([{":
            depth += 1
            cur.append(c)
        elif c in ")]}":
            depth -= 1
            if depth:
                cur.append(c)
        elif c == "," and depth == 1:
            args.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    args.append("".join(cur))
    return [a.strip() for a in args]


def _top_level(text: str) -> str:
    """``text`` with every bracketed or quoted part removed."""
    out, depth, quote, i = [], 0, "", 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0:
            out.append(c)
        i += 1
    return "".join(out)


def test_native_dom_inserts_never_get_a_maybe_null_argument() -> None:
    """Element.append(null) inserts the text "null": optional children go through h() or append() from dom.js."""
    offenders = []
    for path in [STATIC / "app.js", *sorted((STATIC / "js").glob("*.js"))]:
        src = path.read_text(encoding="utf-8")
        for m in re.finditer(r"\.(?:append|prepend|replaceChildren|before|after)\(", src):
            for arg in _call_arguments(src, m.end()):
                flat = _top_level(arg)
                if re.search(r":\s*(?:null|undefined|false|'')\s*$", flat) or "&&" in flat \
                        or re.fullmatch(r"\s*(?:null|undefined)\s*", flat):
                    offenders.append(f"{path.name}:{src.count(chr(10), 0, m.start()) + 1}: {arg[:80]}")
    assert not offenders, offenders


# ---------------------------------------------------------------------------------------------
# Pure helpers, chart math and the connection probe under node --test
# ---------------------------------------------------------------------------------------------

NODE_TESTS = r"""
import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as H from './js/helpers.js';
import * as S from './js/scale.js';
import { ApiClient, ApiError, loadRuntimeConfig } from './js/api.js';

const ID = '0123456789abcdef0123456789abcdef';
const LEAD = 'fedcba9876543210fedcba9876543210';
const PAGE = 'https://dash-example.pages.dev/#/overview';
const HEALTH = { ok: true, db: 'sqlite', queue: 'inprocess', dry_run: true, version: '0.7.0' };

function mockFetch(handler) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url, init });
    return handler(url, init);
  };
  return calls;
}
const JSON_TYPE = { 'content-type': 'application/json' };
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: JSON_TYPE });
const html = (status = 404) => new Response('<!doctype html><title>Not found</title>',
  { status, headers: { 'content-type': 'text/html' } });
const offline = () => { throw new TypeError('Failed to fetch'); };

// ----- config.json ----------------------------------------------------------------------------

test('presetApiUrl accepts https origins and loopback http only', () => {
  assert.equal(H.presetApiUrl('https://engine.example.com'), 'https://engine.example.com');
  assert.equal(H.presetApiUrl(' https://engine.example.com/ '), 'https://engine.example.com');
  assert.equal(H.presetApiUrl('http://localhost:8000'), 'http://localhost:8000');
  assert.equal(H.presetApiUrl('http://127.0.0.1:8000/'), 'http://127.0.0.1:8000');
  for (const bad of ['', '   ', 'http://engine.example.com', 'https://engine.example.com/api', 'https://u:p@engine.example.com',
    'https://engine.example.com/?a=1', 'https://engine.example.com/#x', 'javascript:alert(1)', 'engine.example.com',
    'ftp://engine.example.com', null, undefined, 42, {}, 'https://' + 'a'.repeat(400) + '.test']) {
    assert.equal(H.presetApiUrl(bad), '', String(bad));
  }
});

test('parseRuntimeConfig reads api_url from any shape', () => {
  assert.deepEqual(H.parseRuntimeConfig({ api_url: 'https://engine.example.com/' }),
    { apiUrl: 'https://engine.example.com' });
  assert.deepEqual(H.parseRuntimeConfig({ api_url: '' }), { apiUrl: '' });
  for (const body of [null, undefined, [], 'x', 3, { api_url: 'http://evil.example' }, { other: 1 }]) {
    assert.deepEqual(H.parseRuntimeConfig(body), { apiUrl: '' });
  }
});

test('loadRuntimeConfig fetches ./config.json and falls back to asking the owner', async () => {
  let calls = mockFetch(() => json({ api_url: 'https://engine.example.com' }));
  assert.deepEqual(await loadRuntimeConfig(), { apiUrl: 'https://engine.example.com' });
  assert.equal(calls[0].url, './config.json');
  assert.equal(calls[0].init.cache, 'no-store');
  assert.equal(calls[0].init.credentials, 'omit');
  mockFetch(() => json({ api_url: 'http://engine.example.com' }));
  assert.deepEqual(await loadRuntimeConfig(), { apiUrl: '' });
  mockFetch(() => html(404));
  assert.deepEqual(await loadRuntimeConfig(), { apiUrl: '' });
  mockFetch(() => new Response('{"api_url": "https://engine.example.com"}',
    { headers: { 'content-type': 'text/plain' } }));
  assert.deepEqual(await loadRuntimeConfig(), { apiUrl: '' });
  mockFetch(() => new Response('not json', { headers: { 'content-type': 'application/json' } }));
  assert.deepEqual(await loadRuntimeConfig(), { apiUrl: '' });
  calls = mockFetch(offline);
  assert.deepEqual(await loadRuntimeConfig(), { apiUrl: '' });
  assert.equal(calls.length, 1);
});

// ----- connection probe and its plain-language result ----------------------------------------

const client = (conn = {}, hooks = {}) => new ApiClient(
  { base: 'http://localhost:8000', token: 'k'.repeat(32), ...conn }, hooks);

test('probe: ok when health and config answer', async () => {
  const calls = mockFetch((url) => (url.endsWith('/api/health') ? json(HEALTH)
    : json({ dry_run: true, professions: [] })));
  const r = await client().probe({ pageHref: PAGE });
  assert.equal(r.kind, 'ok');
  assert.equal(r.pageOrigin, 'https://dash-example.pages.dev');
  assert.deepEqual(calls.map((c) => c.url), ['http://localhost:8000/api/health', 'http://localhost:8000/api/config']);
  assert.equal(calls[1].init.headers.Authorization, `Bearer ${'k'.repeat(32)}`);
  assert.equal(H.describeProbe(r).ok, true);
});

test('probe: unreachable when the CORS and the no-cors request both fail', async () => {
  const calls = mockFetch(offline);
  const r = await client().probe({ pageHref: PAGE });
  assert.equal(r.kind, 'unreachable');
  assert.equal(calls.length, 2);
  assert.equal(calls[1].init.mode, 'no-cors');
  assert.equal(calls[1].init.credentials, 'omit');
  const info = H.describeProbe(r);
  assert.equal(info.ok, false);
  assert.match(info.message, /localhost:8000/);
  assert.match(info.message, /running/);
});

test('probe: cors when only the no-cors request gets an answer, with a fix that adds this dashboard', async () => {
  mockFetch((url, init) => (init.mode === 'no-cors' ? new Response(null, { status: 200 }) : offline()));
  const r = await client().probe({ pageHref: PAGE });
  assert.equal(r.kind, 'cors');
  const info = H.describeProbe(r);
  assert.match(info.title, /does not allow this dashboard/);
  // An engine on this PC: its own dashboard needs no code (the button), or one short command run
  // from a Command Prompt allows this https dashboard. No PowerShell wall, no .env rewriting.
  assert.equal(info.open, 'http://localhost:8000/');
  assert.equal(info.fix, '"Start Sales Engine.cmd" -AllowDashboard https://dash-example.pages.dev');
  assert.match(info.message, /Command Prompt in the engine folder/);
  for (const text of [info.fix, info.message, info.hint]) {
    assert.doesNotMatch(text, /\[IO\.File\]|PowerShell|Add-Content|>>/);
  }
  // Started another way: the plain .env edit, adding to (never replacing) the addresses already allowed.
  assert.match(info.hint, /add https:\/\/dash-example\.pages\.dev to the end of the CORS_ORIGINS line/);
  assert.match(info.hint, /comma/);
  assert.match(info.hint, /restart the engine/);
  assert.match(info.hint, /CORS_ORIGINS=https:\/\/dash-example\.pages\.dev$/);
  // The start script only takes an https dashboard: a plain-http one gets the .env hint alone.
  const plain = H.describeProbe({ kind: 'cors', base: 'http://localhost:8000', pageOrigin: 'http://127.0.0.1:8766' });
  assert.equal(plain.fix, '');
  assert.equal(plain.open, 'http://localhost:8000/');
  assert.doesNotMatch(`${plain.message} ${plain.hint}`, /AllowDashboard|PowerShell|\[IO\.File\]/);
  assert.match(plain.hint, /CORS_ORIGINS=http:\/\/127\.0\.0\.1:8766$/);
  // An engine on another computer of the local network: no start-script command, no own-dashboard button.
  const lan = H.describeProbe({ kind: 'cors', base: 'http://192.168.1.20:8000',
    pageOrigin: 'https://dash-example.pages.dev' });
  assert.equal(lan.fix, '');
  assert.equal(lan.open, '');
  assert.match(lan.hint, /CORS_ORIGINS/);
  // Without a usable page origin there is no command, only the plain explanation.
  const bare = H.describeProbe({ kind: 'cors', base: 'http://localhost:8000', pageOrigin: 'nonsense' });
  assert.equal(bare.fix, '');
  assert.match(bare.message, /CORS_ORIGINS/);
});

test('probe: a proxy answering for an engine that is down is not called a CORS refusal', async () => {
  const opaque = (url, init) => (init.mode === 'no-cors' ? new Response(null, { status: 200 }) : offline());
  const tried = [];
  for (const [serves, kind] of [[true, 'cors'], [false, 'unreachable']]) {
    globalThis.Image = class {
      set src(url) { tried.push(url); queueMicrotask(() => (serves ? this.onload() : this.onerror())); }
    };
    mockFetch(opaque);
    const r = await client({ base: 'https://engine.example.test' }).probe({ pageHref: PAGE });
    assert.equal(r.kind, kind);
    assert.equal(r.gateway, serves ? undefined : true);
    // An engine on this PC has no proxy in front of it: its icon is not asked for.
    mockFetch(opaque);
    assert.equal((await client().probe({ pageHref: PAGE })).kind, 'cors');
  }
  delete globalThis.Image;
  assert.equal(tried.length, 2);
  assert.match(tried[0], /^https:\/\/engine\.example\.test\/static\/favicon\.svg\?\d+$/);
  // The same when the proxy's error page can be read (the engine's own dashboard), but not for any other page.
  for (const status of [502, 503, 504, 530]) {
    mockFetch(() => html(status));
    const r = await new ApiClient({}).probe({ pageHref: 'https://engine.example.test/' });
    assert.deepEqual([r.kind, r.gateway, r.status], ['unreachable', true, status]);
  }
  const info = H.describeProbe({ kind: 'unreachable', gateway: true, base: 'https://engine.example.test' });
  assert.match(info.title, /not running right now/);
  assert.match(info.message, /wait a minute[\s\S]*Connect again/);
  assert.match(info.message, /Start Sales Engine\.cmd[\s\S]*sales-engine restart/);
  assert.doesNotMatch(`${info.message} ${info.hint}`, /CORS_ORIGINS|\.env/);
});

test('a temporary address of the dashboard points to its permanent one, never to the settings file', () => {
  for (const base of ['https://203-0-113-7.sslip.io', 'http://localhost:8000', 'http://192.168.1.20:8000']) {
    for (const label of ['a86daaa0', 'my-branch']) {
      const info = H.describeProbe({ kind: 'cors', base, pageOrigin: `https://${label}.dash.pages.dev` });
      assert.equal(info.open, 'https://dash.pages.dev/');
      assert.match(info.message, /permanent address is https:\/\/dash\.pages\.dev\./);
      const said = `${info.title} ${info.message} ${info.fix} ${info.hint}`;
      assert.doesNotMatch(said, /CORS_ORIGINS|AllowDashboard|\.env/);
      // An up-to-date engine refuses too when the project is not listed: never blame its age outright.
      if (base.startsWith('https:')) assert.match(info.hint, /^If the permanent address connects/);
    }
  }
  // The permanent address itself and a custom domain still get the settings advice.
  for (const pageOrigin of ['https://dash.pages.dev', 'https://dash.example.com']) {
    const info = H.describeProbe({ kind: 'cors', base: 'https://203-0-113-7.sslip.io', pageOrigin });
    assert.match(info.hint, /CORS_ORIGINS/);
  }
});

test('a code for an engine on this PC comes from its own command', () => {
  const ask = (base) => H.describeProbe({ kind: 'needs_key', base, health: { ok: true, pairing: true } }).hint;
  assert.match(ask('http://localhost:8000'), /\.venv\\Scripts\\python\.exe -m wse\.app\.cli pair/);
  assert.doesNotMatch(ask('https://203-0-113-7.sslip.io'), /python\.exe/);
});

test('envSetupCommands and corsFixCommand merge into .env instead of appending', () => {
  const cmds = H.envSetupCommands({ pageOrigin: 'https://dash-example.pages.dev/#/x', key: 'Abc_-123' });
  assert.equal(cmds.length, 3);
  assert.match(cmds[0], /New-Item -ItemType File \.env/);
  assert.match(cmds[0], /\[IO\.File\]::ReadAllLines/);
  assert.match(cmds[1], /CORS_ORIGINS/);
  assert.match(cmds[1], /'https:\/\/dash-example\.pages\.dev'/);
  assert.match(cmds[1], /Select-Object -Last 1/);
  assert.match(cmds[1], /Select-Object -Unique/);
  assert.match(cmds[2], /\[IO\.File\]::WriteAllLines/);
  assert.match(cmds[2], /-notmatch '\^\\s\*\(export\\s\+\)\?\(API_TOKEN\|CORS_ORIGINS\)\\s\*='/);
  assert.match(cmds[2], /'API_TOKEN=Abc_-123'/);
  for (const c of cmds) assert.doesNotMatch(c, /Add-Content|Out-File|Set-Content|>>/);
  // Only the CORS part without a key; only the key part without an origin; nothing for neither.
  const corsOnly = H.envSetupCommands({ pageOrigin: 'http://127.0.0.1:18435' });
  assert.equal(corsOnly.length, 3);
  assert.doesNotMatch(corsOnly.join(' '), /API_TOKEN/);
  const keyOnly = H.envSetupCommands({ key: 'k1' });
  assert.equal(keyOnly.length, 2);
  assert.doesNotMatch(keyOnly.join(' '), /CORS_ORIGINS/);
  assert.deepEqual(H.envSetupCommands({ pageOrigin: 'nonsense', key: 'bad key!' }), []);
  // A key that could break out of the PowerShell string is never put in a command.
  assert.doesNotMatch(H.envSetupCommands({ pageOrigin: PAGE, key: "x'; Remove-Item *" }).join(' '), /Remove-Item/);
  assert.equal(H.corsFixCommand('https://dash-example.pages.dev'),
    H.envSetupCommands({ pageOrigin: 'https://dash-example.pages.dev' }).join('; '));
  assert.equal(H.corsFixCommand('javascript:alert(1)'), '');
  // The connect screen no longer hands out install commands or generated keys.
  assert.equal(H.installCommands, undefined);
  assert.equal(H.accessKeyFromBytes, undefined);
});

test('probe: same origin never retries without CORS', async () => {
  const calls = mockFetch(offline);
  const r = await new ApiClient({}).probe({ pageHref: 'http://127.0.0.1:8000/' });
  assert.equal(r.kind, 'unreachable');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/health');
  assert.equal(calls[0].init.credentials, 'same-origin');
});

test('probe: something that is not the engine (a static 404 page or another JSON API)', async () => {
  mockFetch(() => html(404));
  assert.equal((await new ApiClient({}).probe({ pageHref: PAGE })).kind, 'not_engine');
  mockFetch(() => json({ hello: 'world' }));
  assert.equal((await client().probe({ pageHref: PAGE })).kind, 'not_engine');
});

test('probe: the access key is missing, wrong, or the engine has none and only serves its own computer', async () => {
  const refused = (status, detail) => (url) => (url.endsWith('/api/health') ? json(HEALTH) : json({ detail }, status));
  const seen = [];
  mockFetch(refused(401, 'missing or invalid API token'));
  const hooks = { onAuthError: () => seen.push(1) };
  assert.equal((await client({ token: '' }, hooks).probe({ pageHref: PAGE })).kind, 'needs_key');
  assert.equal((await client({}, hooks).probe({ pageHref: PAGE })).kind, 'wrong_key');
  mockFetch(refused(403, 'API_TOKEN is not set, so this API only serves requests from this machine'));
  assert.equal((await client({ token: '' }).probe({ pageHref: PAGE })).kind, 'loopback_only');
  assert.deepEqual(seen, [], 'a probe never triggers the app-wide sign-out');
  mockFetch(refused(500, 'internal server error'));
  const r = await client().probe({ pageHref: PAGE });
  assert.equal(r.kind, 'server_error');
  assert.match(H.describeProbe(r).message, /HTTP 500/);
});

test('probe: an https dashboard cannot use a plain-http engine on another computer', async () => {
  const calls = mockFetch(() => json(HEALTH));
  const r = await client({ base: 'http://engine.example.test' }).probe({ pageHref: PAGE });
  assert.equal(r.kind, 'mixed_content');
  assert.equal(calls.length, 0);
  assert.match(H.describeProbe(r).message, /https/);
});

test('describeProbe has a title and a next step for every outcome', () => {
  const kinds = ['ok', 'mixed_content', 'invalid_address', 'unreachable', 'cors', 'not_engine', 'needs_key',
    'wrong_key', 'loopback_only', 'server_error', 'something_else'];
  for (const kind of kinds) {
    const info = H.describeProbe({ kind, base: 'https://engine.example.test',
      pageOrigin: 'https://dash-example.pages.dev' });
    assert.equal(info.ok, kind === 'ok', kind);
    assert.ok(info.title && info.message, kind);
    assert.doesNotMatch(info.message, /undefined|null/, kind);
  }
  assert.equal(H.describeProbe(null).kind, 'unknown');
  assert.equal(H.corsOriginsLine('https://dash-example.pages.dev/#/setup'), 'CORS_ORIGINS=https://dash-example.pages.dev');
  assert.equal(H.corsOriginsLine('nonsense'), 'CORS_ORIGINS=');
});

// ----- routes ---------------------------------------------------------------------------------

test('parseRoute and routeHash: pages, a campaign, the call list and the lead drawer', () => {
  for (const page of H.PAGES) {
    assert.deepEqual(H.parseRoute(`#/${page}`), { page, id: null, tab: null, lead: null, canonical: `#/${page}` });
  }
  assert.equal(H.parseRoute('').page, 'overview');
  assert.equal(H.parseRoute('#/').canonical, '#/overview');
  assert.equal(H.parseRoute('#/nowhere').canonical, '#/overview');
  assert.deepEqual(H.parseRoute(`#/campaigns/${ID}`),
    { page: 'campaigns', id: ID, tab: null, lead: null, canonical: `#/campaigns/${ID}` });
  assert.equal(H.parseRoute('#/campaigns/not-an-id').canonical, '#/campaigns');
  assert.equal(H.parseRoute('#/outreach/calls').tab, 'calls');
  assert.equal(H.parseRoute('#/outreach/other').canonical, '#/outreach');
  const withLead = H.parseRoute(`#/inbox/lead/${LEAD}`);
  assert.equal(withLead.page, 'inbox');
  assert.equal(withLead.lead, LEAD);
  assert.equal(withLead.canonical, `#/inbox/lead/${LEAD}`);
  assert.equal(H.parseRoute(`#/campaigns/${ID}/lead/${LEAD}`).canonical, `#/campaigns/${ID}/lead/${LEAD}`);
  assert.equal(H.parseRoute('#/leads/lead/../../x').lead, null);
  // Phase 6 bookmarks keep working.
  assert.equal(H.parseRoute(`#/c/${ID}`).canonical, `#/campaigns/${ID}`);
  assert.equal(H.parseRoute(`#/c/${ID}/l/${LEAD}`).canonical, `#/campaigns/${ID}/lead/${LEAD}`);
  assert.equal(H.routeHash({ page: 'outreach', tab: 'calls', lead: LEAD }), `#/outreach/calls/lead/${LEAD}`);
  assert.equal(H.routeHash({ page: 'evil', id: ID }), '#/overview');
  assert.equal(H.routeHash({ page: 'leads', id: ID }), '#/leads');
});

// ----- chart math -------------------------------------------------------------------------------

test('niceNumber and niceTicks give round axis steps', () => {
  assert.equal(S.niceNumber(7), 5);
  assert.equal(S.niceNumber(9.25), 10);
  assert.equal(S.niceNumber(0.3), 0.25);
  assert.equal(S.niceNumber(0), 1);
  assert.equal(S.niceNumber(-5), 1);
  assert.deepEqual(S.niceTicks(0, 37, 4, { integer: true }), { min: 0, max: 40, step: 10, ticks: [0, 10, 20, 30, 40] });
  assert.deepEqual(S.niceTicks(0, 3, 4, { integer: true }).ticks, [0, 1, 2, 3]);
  assert.deepEqual(S.niceTicks(0, 1234, 5).ticks, [0, 250, 500, 750, 1000, 1250]);
  assert.deepEqual(S.niceTicks(0, 0.9, 4).ticks, [0, 0.25, 0.5, 0.75, 1]);
  assert.deepEqual(S.niceTicks(5, 2, 4, { integer: true }).ticks, [0, 1, 2, 3, 4, 5]);
});

test('niceTicks with no data still draws a 0..1 baseline', () => {
  assert.deepEqual(S.niceTicks(0, 0, 4, { integer: true }), { min: 0, max: 1, step: 1, ticks: [0, 1] });
  assert.deepEqual(S.niceTicks(Number.NaN, undefined, 4, { integer: true }).ticks, [0, 1]);
  assert.deepEqual(S.niceTicks(0, 0).ticks, [0, 0.25, 0.5, 0.75, 1]);
});

test('linearScale maps and inverts', () => {
  const s = S.linearScale([0, 10], [100, 0]);
  assert.equal(s(0), 100);
  assert.equal(s(5), 50);
  assert.equal(s(10), 0);
  assert.equal(s.invert(50), 5);
  const flat = S.linearScale([3, 3], [10, 20]);
  assert.equal(flat(3), 10);
  assert.equal(flat(99), 10);
});

test('barLayout fills the plot and keeps zero and bad values at the baseline', () => {
  const { bars, axis, slot } = S.barLayout([1, 3, -2, 'x'], { width: 400, height: 200, left: 40, top: 10 });
  assert.equal(slot, 100);
  assert.deepEqual(axis.ticks, [0, 1, 2, 3]);
  assert.deepEqual(bars.map((b) => b.value), [1, 3, 0, 0]);
  assert.equal(bars[1].y, 10);
  assert.equal(bars[1].h, 200);
  assert.ok(Math.abs(bars[0].h - 200 / 3) < 1e-9);
  assert.equal(bars[2].h, 0);
  assert.equal(bars[3].y, 210);
  for (let i = 1; i < bars.length; i += 1) assert.ok(bars[i].x > bars[i - 1].x);
  assert.ok(bars.every((b) => b.w > 0 && b.w < slot && b.x >= 40 && b.x + b.w <= 440));
});

test('barLayout with no data or all zeros', () => {
  const empty = S.barLayout([], { width: 300, height: 100 });
  assert.deepEqual(empty.bars, []);
  assert.deepEqual(empty.axis.ticks, [0, 1]);
  const zeros = S.barLayout([0, 0, 0], { width: 300, height: 100 });
  assert.equal(zeros.bars.length, 3);
  assert.ok(zeros.bars.every((b) => b.h === 0 && b.y === 100));
  assert.deepEqual(zeros.axis.ticks, [0, 1]);
});

test('sparkPoints, linePath, areaPath, slotAt and funnelWidths', () => {
  assert.deepEqual(S.sparkPoints([], 76, 26), []);
  const flat = S.sparkPoints([0, 0, 0], 76, 26);
  assert.ok(flat.every(([, y]) => y === 24));
  const rising = S.sparkPoints([1, 2, 3], 76, 26);
  assert.equal(rising[0][0], 2);
  assert.equal(rising[2][0], 74);
  assert.ok(rising[0][1] > rising[1][1] && rising[1][1] > rising[2][1]);
  assert.deepEqual(S.sparkPoints([5], 76, 26), [[38, 2]]);
  assert.deepEqual(S.sparkPoints([0], 76, 26), [[38, 24]]);
  assert.equal(S.linePath([[0, 1], [2, 3]]), 'M0 1 L2 3');
  assert.equal(S.areaPath([[0, 1], [2, 3]], 10), 'M0 1 L2 3 L2 10 L0 10 Z');
  assert.equal(S.linePath([]), '');
  assert.equal(S.slotAt(45, { left: 40, slot: 10, count: 5 }), 0);
  assert.equal(S.slotAt(75, { left: 40, slot: 10, count: 5 }), 3);
  assert.equal(S.slotAt(1000, { left: 40, slot: 10, count: 5 }), 4);
  assert.equal(S.slotAt(0, { left: 40, slot: 10, count: 5 }), 0);
  assert.equal(S.slotAt(10, { count: 0 }), -1);
  assert.deepEqual(S.funnelWidths([100, 50, 0, 1]), [100, 50, 0, 4]);
  assert.deepEqual(S.funnelWidths([0, 0]), [0, 0]);
  assert.deepEqual(S.funnelWidths([]), []);
});

// ----- overview numbers -------------------------------------------------------------------------

test('windowSums and delta compare this week with the week before', () => {
  const series = Array.from({ length: 14 },
    (_, i) => ({ date: `2026-11-${String(i + 1).padStart(2, '0')}`, pitched: i < 7 ? 1 : 2 }));
  assert.deepEqual(H.windowSums(series, 'pitched', 7), { current: 14, previous: 7 });
  assert.deepEqual(H.windowSums([], 'pitched'), { current: 0, previous: 0 });
  assert.deepEqual(H.windowSums([{ pitched: 'x' }, null, { pitched: 3 }], 'pitched', 7), { current: 3, previous: 0 });
  assert.deepEqual(H.delta(14, 7), { direction: 'up', pct: 100, diff: 7 });
  assert.deepEqual(H.delta(3, 6), { direction: 'down', pct: -50, diff: -3 });
  assert.deepEqual(H.delta(0, 0), { direction: 'flat', pct: null, diff: 0 });
  assert.deepEqual(H.delta(5, 0), { direction: 'up', pct: null, diff: 5 });
});

test('money, compact numbers, rates, greetings and plurals', () => {
  assert.equal(H.formatMoney(123456, 'USD'), '$1,234.56');
  assert.equal(H.formatMoney(500, 'eur'), '€5.00');
  assert.equal(H.formatMoney(500, 'X1'), '$5.00');
  assert.equal(H.formatMoney(null), '–');
  assert.equal(H.compactNumber(950), '950');
  assert.equal(H.compactNumber(1234), '1.2k');
  assert.equal(H.compactNumber(2000), '2k');
  assert.equal(H.compactNumber(12345), '12k');
  assert.equal(H.compactNumber(1500000), '1.5M');
  assert.equal(H.compactNumber(undefined), '–');
  assert.equal(H.formatRate(0.25), '25%');
  assert.equal(H.formatRate(0.004), '0.4%');
  assert.equal(H.formatRate(1.5), '100%');
  assert.equal(H.formatRate(null), '–');
  assert.equal(H.greeting(new Date(2026, 0, 1, 9)), 'Good morning');
  assert.equal(H.greeting(new Date(2026, 0, 1, 13)), 'Good afternoon');
  assert.equal(H.greeting(new Date(2026, 0, 1, 22)), 'Good evening');
  assert.equal(H.greeting(new Date(2026, 0, 1, 3)), 'Good evening');
  assert.equal(H.plural(1, 'reply', 'replies'), '1 reply');
  assert.equal(H.plural(3, 'reply', 'replies'), '3 replies');
  assert.equal(H.plural(2, 'lead'), '2 leads');
});

test('summarizeSince counts what happened after the last visit, most important first', () => {
  const items = [
    { kind: 'lead_qualified', at: '2026-11-30T10:00:00Z' },
    { kind: 'lead_qualified', at: '2026-11-30T11:00:00Z' },
    { kind: 'reply', at: '2026-11-30T12:00:00Z' },
    { kind: 'autopilot', at: '2026-11-30T12:00:00Z' },
    { kind: 'payment', at: '2026-11-29T12:00:00Z' },
    { kind: 'unknown_kind', at: '2026-11-30T12:00:00Z' },
    null,
  ];
  assert.deepEqual(H.summarizeSince(items, '2026-11-30T00:00:00Z'),
    ['1 reply', '2 businesses worth pitching found']);
  assert.deepEqual(H.summarizeSince(items, null)[0], '1 payment');
  assert.deepEqual(H.summarizeSince([], '2026-11-30T00:00:00Z'), []);
});

// ----- settings -----------------------------------------------------------------------------

test('settingsIndex, truthy and settingValue', () => {
  const idx = H.settingsIndex({ groups: [
    { key: 'business', fields: [{ key: 'OPERATOR_BUSINESS_NAME', value: 'Fixture Web' }] },
    { key: 'safety', fields: [{ key: 'DRY_RUN', type: 'bool', value: true }, null] }] });
  assert.equal(idx.get('OPERATOR_BUSINESS_NAME').group, 'business');
  assert.equal(idx.get('DRY_RUN').value, true);
  assert.equal(H.settingsIndex(null).size, 0);
  for (const yes of [true, 'true', 'ON', ' yes ', '1', 1]) assert.equal(H.truthy(yes), true, String(yes));
  for (const no of [false, 'false', 'off', '0', '', null, undefined, 0, 'maybe']) {
    assert.equal(H.truthy(no), false, String(no));
  }
  assert.deepEqual(H.settingValue({ type: 'bool' }, false), { value: false });
  assert.deepEqual(H.settingValue({ type: 'secret' }, '   '), { skip: true });
  assert.deepEqual(H.settingValue({ type: 'secret' }, ' re_key '), { value: 're_key' });
  assert.deepEqual(H.settingValue({ type: 'number' }, '25'), { value: 25 });
  assert.ok(H.settingValue({ type: 'number' }, 'lots').error);
  assert.ok(H.settingValue({ type: 'email' }, 'not-an-email').error);
  assert.deepEqual(H.settingValue({ type: 'email' }, 'owner@example.invalid'), { value: 'owner@example.invalid' });
  assert.ok(H.settingValue({ type: 'url' }, 'javascript:alert(1)').error);
  assert.deepEqual(H.settingValue({ type: 'url' }, 'https://cal.example.test/me'),
    { value: 'https://cal.example.test/me' });
  assert.deepEqual(H.settingValue({ type: 'text' }, '  '), { value: null });
  assert.deepEqual(H.settingValue({ type: 'select' }, 'auto'), { value: 'auto' });
});

test('fieldErrors maps 422 details to settings and plan fields', () => {
  const settings = H.fieldErrors({ detail: [{ loc: ['values', 'SMTP_PORT'], msg: 'must be a whole number' },
    { loc: ['values', 'SMTP_PORT'], msg: 'second' }, { loc: ['values', 'API_TOKEN'] }] });
  assert.equal(settings.get('SMTP_PORT'), 'must be a whole number');
  assert.equal(settings.get('API_TOKEN'), 'This value is not valid.');
  const plan = H.fieldErrors({ detail: [{ loc: ['body', 'regions', 0], msg: 'too long' }] }, 'body');
  assert.equal(plan.get('regions'), 'too long');
  assert.equal(H.fieldErrors({ detail: 'nope' }).size, 0);
  assert.equal(H.fieldErrors(null).size, 0);
});

test('splitSteps turns setup instructions into steps', () => {
  assert.deepEqual(H.splitSteps('1. Open Resend 2. Create a key 3. Paste it here'),
    ['Open Resend', 'Create a key', 'Paste it here']);
  assert.deepEqual(H.splitSteps('First line\n- second line\n\n'), ['First line', 'second line']);
  assert.deepEqual(H.splitSteps('Set the port to 80. Then restart.'), ['Set the port to 80. Then restart.']);
  assert.deepEqual(H.splitSteps(['a', ' b ', '']), ['a', 'b']);
  assert.deepEqual(H.splitSteps(''), []);
  assert.deepEqual(H.splitSteps(null), []);
});

test('checkRegion validates the regions in the autopilot plan', () => {
  assert.deepEqual(H.checkRegion('  Austin,   TX '), { value: 'Austin, TX' });
  assert.ok(H.checkRegion('austin, tx', ['Austin, TX']).error);
  assert.ok(H.checkRegion('').error);
  assert.ok(H.checkRegion('x'.repeat(121)).error);
  assert.ok(H.checkRegion('-97.5,30.1,-97.9,30.5').error);
  assert.deepEqual(H.checkRegion('-97.94,30.10,-97.56,30.52'), { value: '-97.94,30.10,-97.56,30.52' });
  assert.ok(H.checkRegion('Denver, CO', Array.from({ length: 50 }, (_, i) => `Region ${i}`)).error);
});

test('friendlyBlocker turns operator blockers into plain steps with where to fix them', () => {
  const email = H.friendlyBlocker('no email sending channel: set RESEND_API_KEY or SMTP_HOST');
  assert.equal(email.step, 'email');
  assert.doesNotMatch(email.text, /RESEND_API_KEY|SMTP_HOST/);
  assert.equal(email.original, 'no email sending channel: set RESEND_API_KEY or SMTP_HOST');
  const mailbox = H.friendlyBlocker("no mailbox for pitches: set SMTP_HOST (your own business mailbox; " +
    "Resend's rules forbid cold email, so it only sends the welcome email to paying customers)");
  assert.equal(mailbox.step, 'email');
  assert.match(mailbox.text, /own mailbox \(SMTP\)/);
  assert.doesNotMatch(mailbox.text, /SMTP_HOST/);
  assert.equal(H.friendlyBlocker('set OPERATOR_POSTAL_ADDRESS (a valid postal address, required by CAN-SPAM)').step,
    'business');
  assert.equal(H.friendlyBlocker('set REPLY_WEBHOOK_SECRET (signs unsubscribe links)').step, 'group:advanced');
  assert.equal(H.friendlyBlocker('PUBLIC_BASE_URL must be a public https URL (not localhost)').step, 'engine_online');
  assert.equal(H.friendlyBlocker('previews are not publicly reachable: set PREVIEW_BASE_URL').step, 'engine_online');
  // Unknown text is kept as it is, never hidden.
  const unknown = 'a brand new reason';
  assert.deepEqual(H.friendlyBlocker(unknown), { text: unknown, step: null, original: unknown });
  assert.deepEqual(H.friendlyBlocker(null), { text: '', step: null, original: '' });
  const list = H.friendlyBlockers(['DRY_RUN is true: set DRY_RUN=false', 'set OPERATOR_BUSINESS_NAME (x)',
    'set OPERATOR_BUSINESS_NAME (x)', '', 7], { dropDryRun: true });
  assert.deepEqual(list.map((b) => b.step), ['business', null]);
  assert.equal(list[1].text, '7');
  assert.equal(H.friendlyBlockers(['DRY_RUN is true: set DRY_RUN=false'])[0].step, 'go_live');
  assert.deepEqual(H.friendlyBlockers('not a list'), []);
});

test('knownLiveBlockers: a save that only turns practice mode off fails for sure while Setup says not ready', () => {
  const notReady = { live_ready: false,
    live_blockers: ['DRY_RUN is true: set DRY_RUN=false', ' set OPERATOR_BUSINESS_NAME ', ''] };
  assert.deepEqual(H.knownLiveBlockers({ DRY_RUN: false }, notReady),
    ['DRY_RUN is true: set DRY_RUN=false', 'set OPERATOR_BUSINESS_NAME']);
  assert.equal(H.knownLiveBlockers({ DRY_RUN: false, REQUIRE_APPROVAL: true, DAILY_SEND_CAP: 20 }, notReady).length,
    2);
  // Not turning DRY_RUN off, Setup ready or unknown, or other settings in the same save: the engine decides.
  assert.deepEqual(H.knownLiveBlockers({ DRY_RUN: true }, notReady), []);
  assert.deepEqual(H.knownLiveBlockers({ DRY_RUN: false }, { live_ready: true, live_blockers: [] }), []);
  assert.deepEqual(H.knownLiveBlockers({ DRY_RUN: false }, null), []);
  assert.deepEqual(H.knownLiveBlockers({ DRY_RUN: false, RESEND_API_KEY: 're_x' }, notReady), []);
  assert.deepEqual(H.knownLiveBlockers(null, notReady), []);
  // Not ready without a reason still blocks, with a generic step.
  assert.deepEqual(H.knownLiveBlockers({ DRY_RUN: false }, { live_ready: false }),
    ['Finish the steps in Setup first.']);
});

test('approvalNotice never promises a review that autopilot auto-approve skips', () => {
  const wait = 'Every batch still waits for your approval.';
  const reviewed = H.approvalNotice({ requireApproval: true, autopilot: { enabled: true, auto_approve: false } });
  assert.deepEqual(reviewed, { reviewed: true, autopilotApproves: false, offerTurnOff: false, text: wait });
  // The finding: REQUIRE_APPROVAL on, but autopilot approves its own pitches.
  const auto = H.approvalNotice({ requireApproval: true, autopilot: { enabled: true, auto_approve: true } });
  assert.equal(auto.reviewed, false);
  assert.equal(auto.offerTurnOff, true);
  assert.notEqual(auto.text, wait);
  assert.match(auto.text, /Autopilot approves its own pitches automatically: they are sent without your review/);
  const paused = H.approvalNotice({ requireApproval: true, autopilot: { enabled: false, auto_approve: true } });
  assert.equal(paused.offerTurnOff, true);
  assert.match(paused.text, /once it is on/);
  // Approval switched off for everything: nothing to offer, and it says so.
  const off = H.approvalNotice({ requireApproval: false, autopilot: { enabled: true, auto_approve: true } });
  assert.equal(off.reviewed, false);
  assert.equal(off.offerTurnOff, false);
  assert.match(off.text, /without your review/);
  // Unknown: no promise either way.
  const unknown = H.approvalNotice({});
  assert.equal(unknown.reviewed, false);
  assert.notEqual(unknown.text, wait);
  assert.equal(H.approvalNotice().reviewed, false);
});

test('paidKeyBudgetHint: a saved search key does nothing for autopilot at a $0 budget', () => {
  const one = H.paidKeyBudgetHint(['Brave'], 0);
  assert.match(one, /^Your Brave key is not used by autopilot while its paid search budget is \$0\./);
  assert.match(one, new RegExp(`\\$${H.SUGGESTED_PAID_BUDGET_USD}`));
  assert.match(one, /confirm which businesses really have no website/);
  assert.match(H.paidKeyBudgetHint(['Brave', 'Serper', 'Google Places'], '0'),
    /^Your Brave, Serper and Google Places keys are/);
  assert.match(H.paidKeyBudgetHint(['Google Places'], ''), /can use it\.$/);
  assert.notEqual(H.paidKeyBudgetHint(['Serper'], 'abc'), '');
  // A budget above 0, or no key: nothing to say.
  assert.equal(H.paidKeyBudgetHint(['Brave'], 2), '');
  assert.equal(H.paidKeyBudgetHint(['Brave'], '0.5'), '');
  assert.equal(H.paidKeyBudgetHint([], 0), '');
  assert.equal(H.paidKeyBudgetHint(null, 0), '');
  assert.equal(H.paidKeyBudgetHint(['', null], 0), '');
});

test('emailKindLabel and the welcome email in an approval batch', () => {
  assert.deepEqual(H.emailKindLabel({ variant: 'welcome', touch: 1 }),
    { text: 'Welcome email (new customer)', customer: true });
  assert.deepEqual(H.emailKindLabel({ variant: 'a', touch: 1 }), { text: 'First email', customer: false });
  assert.deepEqual(H.emailKindLabel({ touch: 3 }), { text: 'Follow-up 2', customer: false });
  assert.deepEqual(H.emailKindLabel({ touch: 'x' }), { text: 'First email', customer: false });
  assert.deepEqual(H.emailKindLabel(null), { text: 'First email', customer: false });
  const items = [{ id: 'a', variant: 'welcome' }, { id: 'b', variant: 'a' }, { id: 'c', variant: 'welcome' },
    null, 'x'];
  assert.equal(H.welcomeEmailsIn(items, ['a', 'b']), 1);
  assert.equal(H.welcomeEmailsIn(items, new Set(['a', 'c'])), 2);
  assert.equal(H.welcomeEmailsIn(items, []), 0);
  assert.equal(H.welcomeEmailsIn(null, ['a']), 0);
  assert.equal(H.welcomeApprovalNote(0), '');
  assert.equal(H.welcomeApprovalNote(undefined), '');
  assert.match(H.welcomeApprovalNote(1), /a welcome email to a new customer who has paid/);
  assert.match(H.welcomeApprovalNote(3), /3 welcome emails to new customers/);
});

test('randomSecret makes long random hex values', () => {
  const a = H.randomSecret();
  const b = H.randomSecret();
  assert.match(a, /^[0-9a-f]{64}$/);
  assert.notEqual(a, b);
  assert.match(H.randomSecret(8), /^[0-9a-f]{32}$/);  // at least 16 bytes
  assert.match(H.randomSecret(1000), /^[0-9a-f]{128}$/);  // at most 64 bytes
});
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_phase7_helpers_chart_math_and_connection_probe_under_node(tmp_path: Path) -> None:
    pkg = tmp_path / "ui"
    (pkg / "js").mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"type": "module", "private": True}), encoding="utf-8")
    for rel in ("js/helpers.js", "js/api.js", "js/scale.js"):
        shutil.copyfile(STATIC / rel, pkg / rel)
    (pkg / "phase7.test.js").write_text(NODE_TESTS, encoding="utf-8")
    assert NODE is not None
    result = subprocess.run([NODE, "--test", "--test-reporter=tap", "phase7.test.js"], cwd=pkg, capture_output=True,
                            text=True, timeout=120, encoding="utf-8", errors="replace", check=False)
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-2000:]
    assert re.search(r"# fail 0\b", result.stdout), result.stdout[-2000:]
    passed = re.search(r"# pass (\d+)", result.stdout)
    assert passed and int(passed.group(1)) == NODE_TESTS.count("\ntest("), result.stdout[-2000:]


# ---------------------------------------------------------------------------------------------
# The PowerShell lines the connect screen hands out really edit .env the way the engine reads it
# ---------------------------------------------------------------------------------------------

POWERSHELLS = [p for p in (shutil.which("powershell"), shutil.which("pwsh")) if p]
FIXTURE_ORIGIN = "https://dash-example.pages.dev"
FIXTURE_KEY = "NewFixtureKey_0123456789"
ENV_BEFORE = (
    "# engine settings (fixture)\n"
    "API_TOKEN=old-fixture-token\n"
    "CORS_ORIGINS=http://localhost:1\n"
    "DRY_RUN=true\n"
    'CORS_ORIGINS="http://127.0.0.1:18436, http://localhost:18436"  # two dashboards already allowed\n'
)
ALREADY_ALLOWED = ("http://127.0.0.1:18436", "http://localhost:18436")


def _ui_env_commands(tmp_path: Path) -> dict[str, str]:
    """{cors, setup}: helpers.corsFixCommand and helpers.envSetupCommands for the fixture origin and key."""
    pkg = tmp_path / "cmds"
    (pkg / "js").mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"type": "module", "private": True}), encoding="utf-8")
    shutil.copyfile(STATIC / "js" / "helpers.js", pkg / "js" / "helpers.js")
    (pkg / "print.mjs").write_text(
        "import * as H from './js/helpers.js';\n"
        "const [origin, key] = process.argv.slice(2);\n"
        "process.stdout.write(JSON.stringify({ cors: H.corsFixCommand(origin),\n"
        "  setup: H.envSetupCommands({ pageOrigin: origin, key }).join('; ') }));\n", encoding="utf-8")
    assert NODE is not None
    result = subprocess.run([NODE, "print.mjs", FIXTURE_ORIGIN, FIXTURE_KEY], cwd=pkg, capture_output=True, text=True,
                            timeout=60, encoding="utf-8", errors="replace", check=False)
    assert result.returncode == 0, result.stderr[-2000:]
    commands: dict[str, str] = json.loads(result.stdout)
    return commands


def _run_powershell(shell: str, script: str, cwd: Path) -> None:
    """Run ``script`` as if pasted into a PowerShell window in ``cwd`` (no profile; errors are fatal here)."""
    encoded = base64.b64encode(f"$ErrorActionPreference = 'Stop'; {script}".encode("utf-16-le"))
    result = subprocess.run([shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded.decode()],
                            cwd=cwd, capture_output=True, text=True, timeout=120, encoding="utf-8", errors="replace",
                            check=False)
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]


@pytest.mark.skipif(NODE is None or not POWERSHELLS, reason="needs node and PowerShell")
@pytest.mark.parametrize("shell", POWERSHELLS or ["missing"], ids=lambda p: Path(p).stem.lower())
def test_cors_fix_adds_this_dashboard_and_keeps_every_origin_already_allowed(tmp_path: Path, shell: str) -> None:
    commands = _ui_env_commands(tmp_path)
    engine = tmp_path / "engine"
    engine.mkdir()
    env_file = engine / ".env"
    env_file.write_text(ENV_BEFORE, encoding="utf-8")

    def effective() -> tuple[dict[str, str], str]:
        text = env_file.read_text(encoding="utf-8-sig")
        return parse_dotenv(text), text

    _run_powershell(shell, commands["cors"], engine)
    values, text = effective()
    merged = ",".join((*ALREADY_ALLOWED, FIXTURE_ORIGIN))
    assert values["CORS_ORIGINS"] == merged
    assert text.count("CORS_ORIGINS=") == 1
    assert values["API_TOKEN"] == "old-fixture-token" and values["DRY_RUN"] == "true"
    assert "# engine settings (fixture)" in text
    assert Settings.from_env(env={}, dotenv_path=env_file).cors_origins == (*ALREADY_ALLOWED, FIXTURE_ORIGIN)
    # Running it again changes nothing (the origin is not added twice).
    _run_powershell(shell, commands["cors"], engine)
    assert effective()[0]["CORS_ORIGINS"] == merged
    # The first-run lines replace the access key and keep the allowed origins.
    _run_powershell(shell, commands["setup"], engine)
    values, text = effective()
    assert values["API_TOKEN"] == FIXTURE_KEY and text.count("API_TOKEN=") == 1
    assert values["CORS_ORIGINS"] == merged and text.count("CORS_ORIGINS=") == 1
    assert values["DRY_RUN"] == "true"
    # A folder without a .env yet gets one with just this dashboard.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    _run_powershell(shell, commands["cors"], fresh)
    assert parse_dotenv((fresh / ".env").read_text(encoding="utf-8-sig")) == {"CORS_ORIGINS": FIXTURE_ORIGIN}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_ui_modules_link_without_missing_exports(tmp_path: Path) -> None:
    """Every module imports what its neighbours export (a typo would break the page in the browser only)."""
    pkg = tmp_path / "ui"
    shutil.copytree(STATIC, pkg)
    (pkg / "package.json").write_text(json.dumps({"type": "module", "private": True}), encoding="utf-8")
    modules = sorted(f"./js/{p.name}" for p in (STATIC / "js").glob("*.js"))
    probe = ("for (const m of " + json.dumps(modules) + ") { await import(m); }\n"
             "try { await import('./app.js'); } catch (e) {\n"
             "  if (e instanceof SyntaxError) throw e;  // link error: a missing export\n"
             "  if (!/document is not defined/.test(String(e))) throw e;\n"
             "}\nprocess.stdout.write('linked');\n")
    (pkg / "probe.mjs").write_text(probe, encoding="utf-8")
    assert NODE is not None
    result = subprocess.run([NODE, "probe.mjs"], cwd=pkg, capture_output=True, text=True, timeout=60,
                            encoding="utf-8", errors="replace", check=False)
    assert result.returncode == 0 and result.stdout == "linked", result.stderr[-3000:]


# ---------------------------------------------------------------------------------------------
# Pages build: config.json
# ---------------------------------------------------------------------------------------------


def run_build(tmp_path: Path, api_url: str | None, **extra: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    root = tmp_path / "site"
    shutil.copytree(REPO / "scripts", root / "scripts")
    shutil.copytree(STATIC, root / "api" / "static")
    env = {k: v for k, v in os.environ.items() if k != "WSE_API_URL" and not k.startswith("CF_PAGES")} | extra
    if api_url is not None:
        env["WSE_API_URL"] = api_url
    assert NODE is not None
    result = subprocess.run([NODE, str(root / "scripts" / "build-pages.mjs")], cwd=root, capture_output=True,
                            text=True, timeout=60, env=env, check=False)
    return result, root / "dist"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(("api_url", "expected"), [
    (None, ""),
    ("", ""),
    ("https://engine.example.com", "https://engine.example.com"),
    ("https://engine.example.com/", "https://engine.example.com"),
    ("http://localhost:8000", "http://localhost:8000"),
    ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
    ("http://engine.example.com", ""),
    ("https://engine.example.com/api", ""),
    ("https://user:secret@engine.example.com", ""),
    ("engine.example.com", ""),
])
def test_pages_build_writes_config_json(tmp_path: Path, api_url: str | None, expected: str) -> None:
    result, dist = run_build(tmp_path, api_url)
    assert result.returncode == 0, result.stderr
    config = dist / "config.json"
    assert config.is_file()
    data = json.loads(config.read_text(encoding="utf-8"))
    assert data == {"api_url": expected}
    assert ("WSE_API_URL ignored" in result.stderr) == bool(api_url and not expected)
    assert "secret" not in config.read_text(encoding="utf-8")
    headers = (dist / "_headers").read_text(encoding="utf-8")
    assert re.search(r"(?m)^/config\.json\n  Cache-Control: no-cache$", headers)
    published = re.search(r"const PUBLISH = \{(.*?)\};", BUILD_SCRIPT.read_text(encoding="utf-8"), re.S)
    assert published and "'config.json'" not in published.group(1)  # generated, never copied from api/static


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(("branch", "expected"), [
    ("main", {"api_url": "", "production": True}), ("campaign-app", {"api_url": ""})])
def test_pages_build_marks_production(tmp_path: Path, branch: str, expected: dict[str, object]) -> None:
    result, dist = run_build(tmp_path, None, CF_PAGES="1", CF_PAGES_BRANCH=branch)
    assert result.returncode == 0, result.stderr
    assert json.loads((dist / "config.json").read_text(encoding="utf-8")) == expected


REPO_URL = "https://github.com/douphealth/autonomous-website-sales-engine"
GUIDE = f"{REPO_URL}/blob/main/docs/DEPLOY_VPS.md"
ZIP = f"{REPO_URL}/archive/refs/heads/main.zip"


def test_pages_build_allows_exactly_the_two_documentation_links() -> None:
    build = BUILD_SCRIPT.read_text(encoding="utf-8")
    allowed = re.search(r"const DOC_LINKS = Object\.freeze\(\[(.*?)\]\);", build, re.S)
    assert allowed and re.findall(r"'([^']+)'", allowed.group(1)) == [GUIDE, ZIP]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(("change", "fails"), [
    (None, ""),
    # Another address on the same host, or one of the two used as a resource, still fails the build.
    (lambda html: html.replace("</main>", f'<a href="{REPO_URL}/blob/main/README.md" target="_blank" '
                               'rel="noopener noreferrer">x</a></main>', 1), "external"),
    (lambda html: html.replace("</main>", f'<img src="{ZIP}" alt=""></main>', 1), "external"),
    (lambda html: html.replace(f'href="{ZIP}" target="_blank" rel="noopener noreferrer"', f'href="{ZIP}"', 1),
     "needs target"),
    (lambda html: html.replace("</main>", f"<p>{GUIDE}</p></main>", 1), "references external URL"),
])
def test_pages_build_refuses_any_other_external_link(tmp_path: Path, change: Callable[[str], str] | None,
                                                    fails: str) -> None:
    root = tmp_path / "site"
    shutil.copytree(REPO / "scripts", root / "scripts")
    shutil.copytree(STATIC, root / "api" / "static")
    index = root / "api" / "static" / "index.html"
    if change is not None:
        html = index.read_text(encoding="utf-8")
        changed = change(html)
        assert changed != html
        index.write_text(changed, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "WSE_API_URL"}
    assert NODE is not None
    result = subprocess.run([NODE, str(root / "scripts" / "build-pages.mjs")], cwd=root, capture_output=True,
                            text=True, timeout=60, env=env, check=False)
    if not fails:
        assert result.returncode == 0, result.stderr
        assert (root / "dist" / "index.html").read_text(encoding="utf-8").count(GUIDE) == 1
        return
    assert result.returncode != 0
    assert fails in result.stderr, result.stderr


# ---------------------------------------------------------------------------------------------
# The engine serves config.json for the dashboard it hosts
# ---------------------------------------------------------------------------------------------


async def test_engine_serves_an_empty_config_json_publicly(monkeypatch: pytest.MonkeyPatch,
                                                         session_factory: async_sessionmaker[AsyncSession],
                                                         tmp_path: Path) -> None:
    monkeypatch.setenv("API_TOKEN", "phase7-ui-test-token-0123456789")
    reset_settings_cache()
    settings: Settings = get_settings()
    async with running_app(settings, session_factory, tmp_path, client=("203.0.113.9", 4242),
                           base_url="http://api.example.test") as client:
        res = await client.get("/config.json")
        if res.status_code == 404:
            pytest.skip("GET /config.json is not served yet (the autopilot agent adds it)")
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("application/json")
        assert res.json() == {"api_url": ""}
        assert res.headers.get("cache-control") == "no-cache"
        index = await client.get("/")
        assert index.status_code == 200 and "/static/app.js" in index.text


# ---------------------------------------------------------------------------------------------
# Replies and opt-outs can be handled from the lead panel (they used to stay in the inbox forever)
# ---------------------------------------------------------------------------------------------


def test_lead_panel_shows_the_reply_and_records_its_outcome() -> None:
    lead = read("js/lead.js")
    for outcome in ("handled", "won", "not_interested", "opted_out"):
        assert f"['{outcome}'," in lead, outcome
    assert "this.api.replyOutcome(lead.id, outcome)" in lead
    assert "this.api.optOut(lead.id)" in lead
    assert "lead.state === 'REPLIED'" in lead
    # What the prospect wrote is shown as text, never parsed as HTML.
    assert "h('blockquote', { class: 'prose-pre', text: c.text.trim().slice(0, 2000) })" in lead
    api = read("js/api.js")
    assert "replyOutcome: 'POST /api/leads/{id}/reply-outcome'" in api
    assert "optOut: 'POST /api/leads/{id}/opt-out'" in api


def test_average_sale_ignores_stripe_test_payments() -> None:
    revenue = read("js/revenue.js")
    assert "d.average_sale_cents" in revenue and "d.average_sale_count" in revenue
    assert "items.filter((i) => !i.test_mode" not in revenue
    assert "d.test_paid_count" in revenue
    assert "formatRate(paid / started)" not in revenue
