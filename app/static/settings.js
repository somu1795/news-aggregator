// The page's settings, each kept in the browser: theme, sort order, paywall bypass, site icons, snap, auto refresh and
// back action, with their buttons; and the advanced row they're in, with the install button. Used by the page (retro.js).
(function (root) {
    "use strict";

    // options: { onChange(): the list must be drawn again, onAutoRefresh(): the auto refresh period changed }
    function create(options) {
        var themeBtn = document.getElementById("theme");
        var sortBtn = document.getElementById("sort");
        var advancedEl = document.getElementById("advanced");
        var advancedBtn = document.getElementById("advanced-toggle");
        var advancedNote = document.getElementById("advanced-note");
        var installBtn = document.getElementById("install");
        var siteIconsBtn = document.getElementById("site-icons");
        var snapBtn = document.getElementById("snap-toggle");
        var autoRefreshBtn = document.getElementById("auto-refresh");
        var backActionBtn = document.getElementById("back-action");
        var bypassEl = document.getElementById("bypass");

        // --- Storage (may be unavailable in private windows) ---
        function read(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
        function write(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* ignore */ } }
        function forget(key) { try { localStorage.removeItem(key); } catch (e) { /* ignore */ } }

        // --- Theme: the server's DEFAULT_THEME until toggled ---
        var DEFAULT_THEME = document.documentElement.getAttribute("data-theme");
        function isDark() {
            return document.documentElement.getAttribute("data-theme") === "dark";
        }
        function applyTheme(theme) {
            if (theme) document.documentElement.setAttribute("data-theme", theme);
            themeBtn.classList.toggle("on", isDark());
        }
        function toggleTheme() {
            var next = isDark() ? "light" : "dark";
            write("retroTheme", next);
            applyTheme(next);
        }
        applyTheme(read("retroTheme"));

        // archive.ph/newest/<url> opens the latest snapshot directly (or archive.today's
        // search page if there is none); unwall.app/<url without https://> opens the article in its
        // reader, for the sites it supports. 12ft.io was removed: the service is shut down.
        function hostsIn(id) { return JSON.parse(document.getElementById(id).textContent); }
        var BYPASS_SERVICES = [
            { id: "none", name: "off", hosts: [] },
            { id: "archive", name: "archive", hosts: hostsIn("paywalled-data"),
                via: function (href) { return "https://archive.ph/newest/" + href; } },
            { id: "unwall", name: "unwall", hosts: hostsIn("unwall-data"),
                via: function (href) { return "https://unwall.app/" + href.replace(/^https?:\/\//i, ""); } }
        ];
        // Paywall bypass for links to paywalled sites (each service's hosts, from site.yaml), off by default
        var bypass = read("bypassService") || "none";
        if (!BYPASS_SERVICES.some(function (s) { return s.id === bypass; })) bypass = "none";  // e.g. a saved "12ft"
        function bypassService() {
            return BYPASS_SERVICES.filter(function (s) { return s.id === bypass; })[0];
        }

        // --- Bypass selector ---
        function renderBypass() {
            while (bypassEl.childNodes.length > 1) bypassEl.removeChild(bypassEl.lastChild);
            BYPASS_SERVICES.forEach(function (service) {
                var b = document.createElement("button");
                b.type = "button";
                b.textContent = service.id === bypass ? "[" + service.name + "]" : service.name;
                if (service.id === bypass) b.className = "on";
                b.setAttribute("aria-pressed", service.id === bypass ? "true" : "false");
                b.style.marginLeft = "1ch";
                b.addEventListener("click", function () {
                    bypass = service.id;
                    write("bypassService", bypass);
                    renderBypass();
                    options.onChange();
                });
                bypassEl.appendChild(b);
            });
        }

        // --- Sort ---
        // Order of the list. "mix" is the server's: each feed's own ranking, interleaved by weight,
        // its top headlines giving their places up after a while there.
        var SORTS = ["mix", "newest", "oldest", "random"];
        var sortMode = SORTS.indexOf(read("retroSort")) >= 0 ? read("retroSort") : SORTS[0];
        var shuffleKeys = Object.create(null);  // Story (or link) -> random number; kept while "random" stays selected, so refreshes don't reshuffle

        function shuffleKey(item) {  // By story: a headline's link changes when it's decoded
            var id = item.story != null ? "story:" + item.story : item.link;
            if (!(id in shuffleKeys)) shuffleKeys[id] = Math.random();
            return shuffleKeys[id];
        }

        function sorted(items) {
            var copy = items.slice();
            if (sortMode === "newest") copy.sort(function (a, b) { return b.published - a.published; });
            else if (sortMode === "oldest") copy.sort(function (a, b) { return a.published - b.published; });
            else if (sortMode === "random") copy.sort(function (a, b) { return shuffleKey(a) - shuffleKey(b); });
            return copy;
        }

        function cycleSort() {
            sortMode = SORTS[(SORTS.indexOf(sortMode) + 1) % SORTS.length];
            if (sortMode === "random") shuffleKeys = Object.create(null);  // A fresh shuffle each time it's chosen
            write("retroSort", sortMode);
            renderSort();
            options.onChange();
        }

        function renderSort() {
            document.getElementById("sort-mode").textContent = sortMode;
            sortBtn.classList.toggle("on", sortMode !== SORTS[0]);
        }

        // --- Advanced: reset, install, site icons ---
        function toggleAdvanced() {
            advancedEl.hidden = !advancedEl.hidden;
            advancedBtn.classList.toggle("on", !advancedEl.hidden);
            advancedBtn.setAttribute("aria-expanded", String(!advancedEl.hidden));
            showNote("");
        }

        // A short message in the advanced row, cleared after `seconds`
        var noteTimer = null;
        function showNote(text, seconds) {
            clearTimeout(noteTimer);
            advancedNote.textContent = text;
            if (text) noteTimer = setTimeout(function () { advancedNote.textContent = ""; }, seconds * 1000);
        }

        // Each website's icon before its headlines, served from our own domain (/site-icon/<domain>)
        var siteIcons = read("retroSiteIcons") !== "off";  // On unless turned off
        function renderSiteIcons() {
            siteIconsBtn.textContent = "site icons: " + (siteIcons ? "on" : "off");
            siteIconsBtn.classList.toggle("on", siteIcons);
            siteIconsBtn.setAttribute("aria-pressed", String(siteIcons));
        }
        function toggleSiteIcons() {
            siteIcons = !siteIcons;
            write("retroSiteIcons", siteIcons ? "on" : "off");
            renderSiteIcons();
            options.onChange();
        }

        // A "snap" button under each open summary, which saves the headline and summary as an image (snap.js), and
        // with it, by mode: the headline's link copied (image), the link given to the share sheet as the caption (url),
        // or the headline and its link both copied and as the caption (text). Or no snap button (off). Kept under its
        // first name, retroSnippet ("on", from before the modes, is the default)
        var SNAP_MODES = ["image", "url", "text", "off"];
        var snapMode = SNAP_MODES.indexOf(read("retroSnippet")) >= 0 ? read("retroSnippet") : SNAP_MODES[0];
        function renderSnapSetting() {
            snapBtn.textContent = "snap: " + snapMode.padEnd(5, " ");  // Same width for every mode, so the row doesn't reflow
            snapBtn.classList.toggle("on", snapMode !== "off");
        }
        function cycleSnapMode() {
            snapMode = SNAP_MODES[(SNAP_MODES.indexOf(snapMode) + 1) % SNAP_MODES.length];
            write("retroSnippet", snapMode);
            renderSnapSetting();
            options.onChange();
        }

        // Auto refresh: re-fetch the open view once it's older than the chosen period, only while the page is visible
        var AUTO_REFRESH = [{ id: "off", ms: 0 }, { id: "5m", ms: 300000 }, { id: "15m", ms: 900000 },
            { id: "30m", ms: 1800000 }, { id: "1h", ms: 3600000 }];
        var autoRefresh = AUTO_REFRESH.filter(function (p) { return p.id === read("retroAutoRefresh"); })[0] || AUTO_REFRESH[0];
        function renderAutoRefresh() {
            autoRefreshBtn.textContent = "auto refresh: " + autoRefresh.id.padEnd(3, " ");  // Same width for every period, so the row doesn't reflow
            autoRefreshBtn.classList.toggle("on", autoRefresh.ms > 0);
        }
        function cycleAutoRefresh() {
            autoRefresh = AUTO_REFRESH[(AUTO_REFRESH.indexOf(autoRefresh) + 1) % AUTO_REFRESH.length];
            write("retroAutoRefresh", autoRefresh.id);
            renderAutoRefresh();
            options.onAutoRefresh();
        }
        // Back action: "exit" (the default) updates the address in place when switching tabs, so Back
        // leaves the site (as an installed app should); "last tab" adds a history entry per switch
        var backToLastTab = read("retroBackAction") === "last tab";
        function renderBackAction() {
            backActionBtn.textContent = "back action: " + (backToLastTab ? "last tab" : "exit".padEnd(8, "\u00a0"));  // Same width either way
            backActionBtn.classList.toggle("on", backToLastTab);
        }
        function toggleBackAction() {
            backToLastTab = !backToLastTab;
            write("retroBackAction", backToLastTab ? "last tab" : "exit");
            renderBackAction();
        }

        // The browser offers installing (beforeinstallprompt) only when it can and the app isn't installed yet
        var installPrompt = null;
        function isInstalled() {
            return window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
        }
        function renderInstall() {
            installBtn.textContent = isInstalled() ? "installed" : "install";
            installBtn.disabled = isInstalled();
        }
        function install() {
            if (!installPrompt) {
                showNote("This browser isn't offering to install right now (it may already be installed). " +
                    "Use its menu instead: Install app, or Share \u2192 Add to Home Screen on iPhone.", 12);
                return;
            }
            installPrompt.prompt();
            installPrompt.userChoice.then(function () { installPrompt = null; renderInstall(); });
        }
        window.addEventListener("beforeinstallprompt", function (event) {
            event.preventDefault();  // Shown from the install button instead
            installPrompt = event;
            renderInstall();
        });
        window.addEventListener("appinstalled", function () {
            installPrompt = null;
            showNote("Installed.", 4);
            renderInstall();
        });

        // Every setting back to its default; the page redraws the list itself
        function reset() {
            ["retroSort", "retroTheme", "bypassService", "retroSiteIcons", "retroSnippet", "retroAutoRefresh", "retroBackAction"].forEach(forget);  // bypassService: shared with the old classic page
            sortMode = SORTS[0];
            shuffleKeys = Object.create(null);
            siteIcons = true;
            snapMode = SNAP_MODES[0];
            autoRefresh = AUTO_REFRESH[0];
            backToLastTab = false;
            bypass = "none";
            applyTheme(DEFAULT_THEME);
            renderAll();
        }
        function renderAll() {
            renderBypass();
            renderSort();
            renderSiteIcons();
            renderSnapSetting();
            renderAutoRefresh();
            renderBackAction();
        }

        themeBtn.addEventListener("click", toggleTheme);
        sortBtn.addEventListener("click", cycleSort);
        advancedBtn.addEventListener("click", toggleAdvanced);
        installBtn.addEventListener("click", install);
        siteIconsBtn.addEventListener("click", toggleSiteIcons);
        snapBtn.addEventListener("click", cycleSnapMode);
        autoRefreshBtn.addEventListener("click", cycleAutoRefresh);
        backActionBtn.addEventListener("click", toggleBackAction);
        renderAll();
        renderInstall();

        return {
            write: write, forget: forget, reset: reset, showNote: showNote,
            toggleTheme: toggleTheme, cycleSort: cycleSort, toggleAdvanced: toggleAdvanced,
            sorted: sorted, bypassService: bypassService,
            siteIcons: function () { return siteIcons; },
            snapMode: function () { return snapMode; },
            autoRefreshMs: function () { return autoRefresh.ms; },
            backToLastTab: function () { return backToLastTab; }
        };
    }

    root.PageSettings = { create: create };
})(window);
