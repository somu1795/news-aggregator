(function () {
    "use strict";

    // Regions (All + regions) and topics (Everything + topics) come from the server's source catalog.
    // A view is a region and a topic; the default topic is the region's main view.
    var VIEWS = JSON.parse(document.getElementById("views-data").textContent);
    var TOPICS = JSON.parse(document.getElementById("topics-data").textContent);
    var DEFAULT_VIEW = VIEWS[0].id;
    var DEFAULT_TOPIC = TOPICS[0].id;
    // Starting region for visitors who haven't picked one: the server's guess from their country
    var HOME_VIEW = JSON.parse(document.getElementById("home-data").textContent);
    if (!VIEWS.some(function (v) { return v.id === HOME_VIEW; })) HOME_VIEW = DEFAULT_VIEW;
    var STALE_MS = 60000;  // Re-fetch a cached view in the background after this long

    var SITE_NAME = document.title;  // site.yaml name, set by the server
    // text.js
    var ago = PageText.ago, cleanTitle = PageText.cleanTitle, highlighted = PageText.highlighted,
        hostOf = PageText.hostOf, safeUrl = PageText.safeUrl, snippetOf = PageText.snippetOf;

    var list = document.getElementById("list");
    var statusEl = document.getElementById("status");
    var statusAgeEl = document.getElementById("status-age");
    var statusBusyEl = document.getElementById("status-busy");
    var notice = document.getElementById("notice");
    var regionsEl = document.getElementById("regions");
    var topicsEl = document.getElementById("topics");
    var refreshBtn = document.getElementById("refresh");

    // Per-view state, by viewKey(): { data, fetchedAt, loadedAt, loading, error }
    var SNAPSHOT_OLD_SECONDS = 900;  // A snapshot older than this means the server's refresh is stuck (STALE_AFTER_SECONDS)
    var views = {};
    var current = DEFAULT_VIEW;
    var currentTopic = DEFAULT_TOPIC;
    function viewKey(region, topic) { return region + "/" + topic; }
    function stateOf(region, topic) {
        var key = viewKey(region, topic);
        if (!views[key]) views[key] = { data: null, fetchedAt: null, expiresAt: 0, loadedAt: 0, checkedAt: 0, loading: false, error: null };
        return views[key];
    }

    // settings.js, search.js: the page's settings and search, with their buttons; they ask for the list to be drawn again
    var settings = PageSettings.create({ onChange: render, onAutoRefresh: autoRefreshIfDue });
    var search = PageSearch.create({
        regions: VIEWS, topics: TOPICS, regionLabel: labelOf, topicLabel: topicLabel, getJson: getJson,
        onChange: function () {
            if (tabMarked === search.searching()) renderTabs();
            render();
            updateStatus();
        }, onStatus: updateStatus, onOpen: searchOpened, onClose: searchClosed
    });

    function labelOf(id) {
        var match = VIEWS.filter(function (v) { return v.id === id; })[0];
        return match ? match.label : id;
    }
    function isView(id) { return VIEWS.some(function (v) { return v.id === id; }); }
    function isTopic(id) { return TOPICS.some(function (t) { return t.id === id; }); }
    function topicLabel(id) {
        var match = TOPICS.filter(function (t) { return t.id === id; })[0];
        return match ? match.label : id;
    }
    // e.g. "asia", "asia / sport"
    function viewName(region, topic) {
        return labelOf(region).toLowerCase() + (topic === DEFAULT_TOPIC ? "" : " / " + topicLabel(topic).toLowerCase());
    }

    // --- Region and topic tabs: real links (shareable, open in new tab), switched in place on click ---
    function urlFor(region, topic) {
        var params = new URLSearchParams();
        if (region !== DEFAULT_VIEW) params.set("region", region);
        if (topic !== DEFAULT_TOPIC) params.set("topic", topic);
        var query = params.toString();
        return query ? "/?" + query : "/";
    }
    // The address without a tab in it: switching tabs doesn't show the tab there, and a shared link's
    // tab (/?region=asia) goes on the first switch, so the address never names the wrong one
    function addressWithoutTab() {
        var url = new URL(location.href);
        url.searchParams.delete("region");
        url.searchParams.delete("topic");
        return url.pathname + url.search + url.hash;
    }
    function renderNav(el, items, selected, hrefFor, onSelect, hint) {
        var focused = el.contains(document.activeElement);
        el.textContent = "";
        items.forEach(function (item, i) {
            var a = document.createElement("a");
            a.href = hrefFor(item.id);
            a.textContent = item.id === selected ? "[" + item.label.toLowerCase() + "]" : item.label.toLowerCase();
            a.title = item.label + " (" + hint(i) + ")";
            if (item.id === selected) a.setAttribute("aria-current", "page");
            if (hint === numberKey && i < 9) {
                var key = document.createElement("sup");
                key.textContent = String(i + 1);
                key.setAttribute("aria-hidden", "true");
                a.appendChild(key);
            }
            a.addEventListener("click", function (event) {
                if (event.ctrlKey || event.metaKey || event.shiftKey || event.button !== 0) return;
                event.preventDefault();
                onSelect(item.id);
            });
            el.appendChild(a);
        });
        if (focused) focusTab(el);  // The tab chosen from the keyboard was drawn anew: a reader goes on from there
    }
    function focusTab(el) { (el.querySelector("[aria-current]") || el.firstChild).focus({ preventScroll: true }); }
    function numberKey(i) { return String(i + 1); }
    function topicKey() { return "t: next topic"; }
    var tabMarked = true;  // The open tab is; none is while searching, which covers every tab
    function renderTabs() {
        tabMarked = !search.searching();
        renderNav(regionsEl, VIEWS, tabMarked ? current : null, function (id) { return urlFor(id, currentTopic); },
            function (id) { selectView(id, currentTopic, true); }, numberKey);
        renderNav(topicsEl, TOPICS, tabMarked ? currentTopic : null, function (id) { return urlFor(current, id); },
            function (id) { selectView(current, id, true); }, topicKey);
    }

    // --- Helpers ---
    function link(href, text, className) {
        var a = document.createElement("a");
        a.href = href;
        a.textContent = text;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        if (className) a.className = className;
        return a;
    }
    function showNotice(text, isError) {
        notice.textContent = text;
        notice.className = isError ? "notice error" : "notice";
        notice.hidden = false;
    }

    // --- Rendering (always of the current view) ---
    function autoRefreshIfDue() {
        if (!settings.autoRefreshMs() || document.hidden) return;
        if (Date.now() - stateOf(current, currentTopic).loadedAt >= settings.autoRefreshMs()) load(current, currentTopic);
    }

    // Summaries made since the open tab was loaded (the summarizer writes them all the time; each snapshot
    // carries those made so far): once its next snapshot is due, the tab is asked again, and each headline
    // listed that has gained a summary gets its "summary" button where it would be. Nothing else changes:
    // new and reordered headlines wait for a refresh, so nothing moves under the reader. Not while the tab
    // is hidden or searching, nor with auto refresh on (which reloads the whole tab); a late snapshot is
    // asked for at most every SUMMARY_CHECK_MS.
    var SNAPSHOT_LATE_MS = 30000;  // The refresher's publishing takes a moment past the time it's due
    var SUMMARY_CHECK_MS = 2 * 60 * 1000;
    function summariesIfDue() {
        if (settings.autoRefreshMs() || document.hidden || search.isOpen()) return;
        var region = current, topic = currentTopic, state = stateOf(region, topic), now = Date.now();
        if (!state.data || state.loading || !state.expiresAt) return;
        if (now < state.expiresAt * 1000 + SNAPSHOT_LATE_MS || now - state.checkedAt < SUMMARY_CHECK_MS) return;
        state.checkedAt = now;
        getJson(window.headlinesUrl(region, topic)).then(function (body) {
            state.expiresAt = body.expires_at || state.expiresAt;
            var summaries = Object.create(null);  // Keyed by links from feeds: no inherited keys
            (Array.isArray(body.data) ? body.data : []).forEach(function (one) { if (one.summary) summaries[one.link] = one.summary; });
            var gained = (state.data || []).filter(function (one) { return !one.summary && summaries[one.link]; });
            gained.forEach(function (one) { one.summary = summaries[one.link]; });
            if (region === current && topic === currentTopic && !search.isOpen()) gained.forEach(redrawItem);
        }).catch(function () {});  // Asked again at the next check
    }

    // One listed headline drawn again in its place (its summary or sources stay open, as on any render); left as
    // it is while it holds the keyboard focus, so a reader tabbing through isn't moved (a render shows it)
    function redrawItem(item) {
        var at = shown[item.link];
        if (!at || !at.li.parentNode || at.li.contains(document.activeElement)) return;
        var li = renderItem(item, at.i, search.words());
        if (!li) return;
        at.li.parentNode.replaceChild(li, at.li);
        at.li = li;
    }

    function resetAll() {
        settings.reset();
        openSummaries = Object.create(null);
        openRelated = Object.create(null);
        selectView(HOME_VIEW, DEFAULT_TOPIC, true);
        settings.forget("retroRegion");  // Back to following the visitor's location
        settings.forget("retroTopic");
        render();
        settings.showNote("Back to the defaults.", 3);
    }

    // Open summaries, by link: they stay open when the list is re-rendered
    var openSummaries = Object.create(null);  // Keyed by links from feeds: no inherited keys

    // Open lists of other outlets' headlines, by link (as for summaries)
    var openRelated = Object.create(null);

    function setRelatedOpen(related, toggle, itemLink, open) {
        related.hidden = !open;
        var others = related.children.length;
        toggle.textContent = open ? "hide sources" : "+" + others + (others === 1 ? " source" : " sources");
        toggle.setAttribute("aria-expanded", String(open));
        if (open) openRelated[itemLink] = true; else delete openRelated[itemLink];
    }

    function setSummaryOpen(summary, toggle, itemLink, open) {
        summary.hidden = !open;
        toggle.textContent = open ? "hide summary" : "summary";
        toggle.setAttribute("aria-expanded", String(open));
        if (open) openSummaries[itemLink] = true; else delete openSummaries[itemLink];
    }

    // The open tab's headlines as listed, by link: { li, i } (a summary made since is added to its own, summariesIfDue)
    var shown = Object.create(null);

    function render() {
        var refocus = document.activeElement && document.activeElement.classList.contains("more");
        list.textContent = "";
        notice.hidden = true;
        shown = Object.create(null);
        var items = itemsToShow() || [];
        var words = search.words();
        var mark = true;
        var more = items.length && search.more() ? search.moreMark() : null;
        var moreFirst = more && search.more() === "titles";  // Headline matches to come: before the summary matches
        items.forEach(function (item, i) {
            if (mark && item.inSummaryOnly) {
                if (moreFirst) list.appendChild(more);
                list.appendChild(groupMark());
                mark = false;
            }
            var li = renderItem(item, i, words);
            if (li) list.appendChild(li);
            if (li && !search.searching()) shown[item.link] = { li: li, i: i };
        });
        if (more && !more.parentNode) list.appendChild(more);
        if (refocus && more) more.firstChild.focus({ preventScroll: true });
    }

    // The open view's items in the chosen order, or the search results in theirs (whatever the sort);
    // null if there's nothing to list (with a notice saying why)
    function itemsToShow() {
        if (search.searching()) {
            var items = search.results();
            if (items && !items.length && search.archiveAnswered()) showNotice("nothing matches \u201c" + search.query() + "\u201d", false);
            return items;
        }
        var state = stateOf(current, currentTopic);
        if (state.data === null) {
            if (state.error) showNotice("could not load " + viewName(current, currentTopic) + ": " + state.error, true);
            return null;
        }
        if (state.data.length) return settings.sorted(state.data);
        showNotice("no headlines for " + viewName(current, currentTopic) + " right now.", false);
        return null;
    }

    // Search results come headline matches first: this line starts the rest, found in a summary or source
    function groupMark() {
        var li = document.createElement("li");
        li.className = "group-mark";
        li.textContent = "\u00b7 in summaries \u00b7";
        return li;
    }

    // One item: its headline, a line of details and buttons, and what the buttons open
    function renderItem(item, i, words) {
        var href = safeUrl(item.link);
        if (!href) return null;
        var host = hostOf(href);

        var li = document.createElement("li");
        var num = document.createElement("span");
        num.className = "num";
        // A tab's rank; search results have none: each page of older headlines adds results among them
        num.textContent = search.searching() ? "" : (i + 1) + ".";
        li.appendChild(num);
        li.appendChild(headline(item, href, host, words));

        var meta = document.createElement("div");
        meta.className = "meta";
        var source = document.createElement("bdi");  // A right-to-left name kept apart from the age after it
        source.appendChild(highlighted(item.source, words));
        meta.appendChild(source);
        meta.appendChild(document.createTextNode(" · " + ago(item.published)));
        if (item.where) {  // A search result: the tabs it's in
            var where = document.createElement("span");
            where.className = "where";
            where.textContent = item.where;
            appendPart(meta, where);
        }
        var comments = item.comments && safeUrl(item.comments);
        if (comments) appendPart(meta, link(comments, "discuss"));
        var summary = item.summary ? summaryOf(item, i, words) : null;
        if (summary) appendPart(meta, summary.toggle);
        var related = relatedOf(item, i, words);
        if (related) appendPart(meta, related.toggle);
        appendBypasses(meta, href);
        li.appendChild(meta);

        // A result found only in its summary: show where, so it's clear why it's here
        var snippetText = item.inSummaryOnly && item.summary && snippetOf(item.summary, words);
        if (snippetText) {
            var snippet = document.createElement("p");
            snippet.className = "snippet";
            snippet.appendChild(highlighted(snippetText, words));
            li.appendChild(snippet);
        }
        if (summary) li.appendChild(summary.block);
        if (related) li.appendChild(related.block);
        return li;
    }

    // The website's icon (with site icons on), the linked title and the domain
    function headline(item, href, host, words) {
        var body = document.createElement("div");
        if (settings.siteIcons() && host) {
            var icon = document.createElement("img");
            icon.className = "site-icon";
            icon.src = "/site-icon/" + encodeURIComponent(host);
            icon.alt = "";
            icon.width = 16;
            icon.height = 16;
            icon.loading = "lazy";
            icon.addEventListener("error", function () { this.remove(); });  // No icon cached for that site
            body.appendChild(icon);
        }
        var titleLink = link(href, "", "title");
        titleLink.appendChild(highlighted(cleanTitle(item.title, item.source), words));
        body.appendChild(titleLink);
        if (host) {
            var domain = document.createElement("span");
            domain.className = "domain";
            domain.textContent = " (" + host + ")";
            body.appendChild(domain);
        }
        return body;
    }

    // The item's machine summary and the button that opens it: { block, toggle }
    function summaryOf(item, i, words) {
        var block = document.createElement("p");
        block.className = "summary";
        block.id = "summary-" + i;
        block.appendChild(highlighted(item.summary, words));
        var note = document.createElement("small");
        note.textContent = "machine summary · may contain errors";
        var snapMode = settings.snapMode();
        if (snapMode !== "off") {
            var snap = document.createElement("button");
            snap.type = "button";
            snap.textContent = "snap";
            snap.title = "Save this headline and its summary as an image" + {
                image: ", and copy its link", url: ", with its link as the caption when shared",
                text: ", and copy the headline and its link (also the caption when shared)" }[snapMode];
            snap.addEventListener("click", function () { Snap.save(item, snap, snapMode, settings.siteIcons()); });
            note.appendChild(document.createTextNode(" · "));
            note.appendChild(snap);
        }
        block.appendChild(note);
        var toggle = document.createElement("button");
        toggle.type = "button";
        toggle.setAttribute("aria-controls", block.id);
        setSummaryOpen(block, toggle, item.link, !!openSummaries[item.link]);
        toggle.addEventListener("click", function () { setSummaryOpen(block, toggle, item.link, block.hidden); });
        return { block: block, toggle: toggle };
    }

    // Other outlets' headlines about the same story (folded under this one by the server) and the
    // button that opens them: { block, toggle }, or null if there are none
    function relatedOf(item, i, words) {
        if (!item.related || !item.related.length) return null;
        var block = document.createElement("ul");
        block.className = "related";
        block.id = "related-" + i;
        item.related.forEach(function (other) {
            var otherHref = safeUrl(other.link);
            if (!otherHref) return;
            var row = document.createElement("li");
            var otherLink = link(otherHref, "");
            otherLink.appendChild(highlighted(cleanTitle(other.title, other.source), words));
            row.appendChild(otherLink);
            var from = document.createElement("span");
            from.textContent = " · " + other.source;
            row.appendChild(from);
            appendBypasses(row, otherHref);
            var otherComments = other.comments && safeUrl(other.comments);
            if (otherComments) appendPart(row, link(otherComments, "discuss", "discuss"));
            block.appendChild(row);
        });
        if (!block.children.length) return null;
        var toggle = document.createElement("button");
        toggle.type = "button";
        toggle.setAttribute("aria-controls", block.id);
        setRelatedOpen(block, toggle, item.link, !!openRelated[item.link]);
        toggle.addEventListener("click", function () { setRelatedOpen(block, toggle, item.link, block.hidden); });
        return { block: block, toggle: toggle };
    }

    // With bypass on, a paywalled site's link through each service that opens it, as "via <service>"
    // (the headline keeps the site's own link)
    function appendBypasses(line, href) {
        var host = hostOf(href);
        settings.bypassServices().forEach(function (service) {
            if (service.hosts.some(function (d) { return host === d || host.endsWith("." + d); })) {
                appendPart(line, link(service.via(href), "via " + service.name, "paywall"));
            }
        });
    }

    function appendPart(line, node) {  // " · " and the next part of a line
        line.appendChild(document.createTextNode(" · "));
        line.appendChild(node);
    }

    function updateStatus() {
        var state = stateOf(current, currentTopic);
        refreshBtn.disabled = state.loading;
        if (search.isOpen()) {
            var found = search.status();
            setStatus(found.text, "", found.busy);
            return;
        }
        var label = viewName(current, currentTopic);
        if (state.data === null) {
            setStatus(state.error ? label + " \u00b7 offline" : "loading " + label + "...");
            return;
        }
        // "updated": when this page last got the view. The headlines themselves are from the server's
        // latest snapshot (one every 5 minutes); only an unusually old one is mentioned
        var age = " \u00b7 updated " + ago(state.loadedAt / 1000);
        if (Date.now() / 1000 - state.fetchedAt > SNAPSHOT_OLD_SECONDS) age += " \u00b7 headlines from " + ago(state.fetchedAt);
        setStatus(label + " \u00b7 " + state.data.length + " items", age,
            state.loading ? " \u00b7 refreshing..." : state.error ? " \u00b7 couldn't refresh" : "");
    }

    // The status line's three parts. Screen readers announce changes to the first and last (aria-live),
    // not to its age, which changes every minute
    function setStatus(text, age, busy) {
        setText(statusEl, text);
        setText(statusAgeEl, age || "");
        setText(statusBusyEl, busy || "");
    }
    function setText(el, text) {  // Unchanged text isn't rewritten, so it isn't announced again
        if (el.textContent !== text) el.textContent = text;
    }

    // --- Data ---
    var ANSWER_MS = 15000;
    // The response, or an error if none has come by ANSWER_MS: without a network a phone can wait for minutes. Its body may
    // take longer
    function inTime(asked) {
        return new Promise(function (resolve, reject) {
            var timer = setTimeout(function () { reject(new Error("no answer")); }, ANSWER_MS);
            asked.then(resolve, reject).then(function () { clearTimeout(timer); });
        });
    }
    // An API response's body, or an error with the API's message
    function getJson(url, signal) {
        // The first tab's headlines, asked for by the page before this script arrived (retro.html): taken once
        var early = window.firstHeadlines;
        var asked = early && early.url === url && !signal ? early.response : fetch(url, { headers: { "Accept": "application/json" }, signal: signal });
        if (early && asked === early.response) window.firstHeadlines = null;
        return inTime(asked).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (body) {
                if (!response.ok) throw new Error(body.detail || body.error || "HTTP " + response.status);
                return body;
            });
        });
    }

    function load(region, topic) {
        var state = stateOf(region, topic);
        if (state.loading) return state.promise;
        state.loading = true;
        function isCurrent() { return region === current && topic === currentTopic; }
        if (isCurrent()) updateStatus();
        var url = window.headlinesUrl(region, topic);
        var redraw = true;
        state.promise = getJson(url)
            .then(function (body) {
                var fetchedAt = body.fetched_at || Date.now() / 1000;
                // The same snapshot again (e.g. a refresh before the next one is out): the list stays as it
                // is, so reading position, keyboard focus and selected text in it aren't lost
                redraw = state.data === null || fetchedAt !== state.fetchedAt;
                if (redraw) {
                    state.data = Array.isArray(body.data) ? body.data : [];
                    state.fetchedAt = fetchedAt;
                }
                state.expiresAt = body.expires_at || 0;
                state.loadedAt = state.checkedAt = Date.now();
                state.error = null;
            })
            .catch(function (error) {
                state.error = error.message;  // Keep any data we already have
                redraw = state.data === null;  // Only to say it couldn't load
            })
            .then(function () {
                state.loading = false;
                if (isCurrent()) {  // Ignore responses for a view the user has left
                    if (redraw) render();
                    updateStatus();
                }
            });
        return state.promise;
    }

    // An open search has a history entry of its own, over its tab's: Back closes it instead of leaving the page. When it's
    // closed another way that entry is gone back over, and any other change to the history waits until that's done
    var goingBack = null;  // The changes waiting, on the way back
    function changeHistory(change) { if (goingBack) goingBack.push(change); else change(); }
    function onSearchsEntry() { return Boolean(history.state && history.state.search); }
    function searchOpened() {
        changeHistory(function () {
            if (search.isOpen() && !onSearchsEntry()) history.pushState(Object.assign({}, history.state, { search: true }), "", location.href);
        });
    }
    function searchClosed() {
        if (goingBack || !onSearchsEntry()) return;  // Closed by Back itself: already on the tab's
        goingBack = [];
        history.back();
    }

    function selectView(region, topic, byUser) {
        if (byUser && search.isOpen()) search.close(false);  // Picking a tab leaves the search
        if (!isView(region)) region = DEFAULT_VIEW;
        if (!isTopic(topic)) topic = DEFAULT_TOPIC;
        var changed = region !== current || topic !== currentTopic;
        current = region;
        currentTopic = topic;
        if (byUser) {  // Remember the user's own choices only, not the starting region
            settings.write("retroRegion", region);
            settings.write("retroTopic", topic);
        }
        // The address stays as it is (the last tab is remembered, so a refresh reopens it). By default
        // the switch replaces the history entry, so Back leaves the site; with back action "last tab",
        // each switch is a history entry of its own, holding its tab
        if (byUser && changed) {
            changeHistory(function () {
                var entry = { region: region, topic: topic };
                if (settings.backToLastTab()) history.pushState(entry, "", addressWithoutTab());
                else history.replaceState(entry, "", addressWithoutTab());
            });
        }
        document.title = region === DEFAULT_VIEW && topic === DEFAULT_TOPIC ? SITE_NAME : SITE_NAME + " / " + viewName(region, topic);
        renderTabs();
        render();
        updateStatus();
        if (changed) window.scrollTo(0, 0);
        var state = stateOf(region, topic);
        if (state.data === null || Date.now() - state.loadedAt > STALE_MS) load(region, topic);
    }

    function fromUrl(name, isValid) {
        var param = new URLSearchParams(location.search).get(name);
        return param && isValid(param) ? param : null;
    }

    // --- Wiring ---
    refreshBtn.addEventListener("click", function () { load(current, currentTopic); });
    document.getElementById("reset").addEventListener("click", resetAll);
    document.getElementById("to-top").addEventListener("click", function () {
        window.scrollTo(0, 0);
        focusTab(regionsEl);
    });
    document.addEventListener("visibilitychange", function () {  // Catch up on returning to the tab
        autoRefreshIfDue();
        summariesIfDue();
    });
    window.addEventListener("popstate", function (event) {
        if (goingBack) {  // Off the entry of a search closed without Back
            var waiting = goingBack;
            goingBack = null;
            waiting.forEach(function (change) { change(); });
            // The browser now scrolls to where the search's tab was left: not where a tab just chosen starts
            if (waiting.length) setTimeout(function () { window.scrollTo(0, 0); }, 0);
            return;
        }
        // Back or Forward to a search, or to another tab: it's in the history entry, not the address
        var entry = event.state || {};
        var region = isView(entry.region) ? entry.region : fromUrl("region", isView) || DEFAULT_VIEW;
        var topic = isTopic(entry.topic) ? entry.topic : fromUrl("topic", isTopic) || DEFAULT_TOPIC;
        if (search.isOpen() && !entry.search) search.close();
        if (region !== current || topic !== currentTopic) {
            selectView(region, topic, false);
            settings.write("retroRegion", current);  // A refresh reopens the tab shown, as after a click
            settings.write("retroTopic", currentTopic);
        }
        if (entry.search) search.open();
    });
    document.addEventListener("keydown", function (event) {
        if (event.ctrlKey || event.metaKey || event.altKey) return;
        if (event.target && /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName)) return;
        if (event.key === "/") { event.preventDefault(); search.open(); return; }  // Don't type the "/" into the box
        if (event.key === "r") load(current, currentTopic);
        else if (event.key === "d") settings.toggleTheme();
        else if (event.key === "s") settings.cycleSort();
        else if (event.key === "a") settings.toggleAdvanced();
        else if (event.key === "t" || event.key === "T") {
            var index = TOPICS.map(function (t) { return t.id; }).indexOf(currentTopic);
            var step = event.key === "t" ? 1 : TOPICS.length - 1;  // Shift+t goes back
            selectView(current, TOPICS[(index + step) % TOPICS.length].id, true);
        }
        else if (/^[1-9]$/.test(event.key) && VIEWS[Number(event.key) - 1]) selectView(VIEWS[Number(event.key) - 1].id, currentTopic, true);
    });
    setInterval(function () {
        updateStatus();  // Keep "updated Xm ago" honest
        autoRefreshIfDue();
        summariesIfDue();
        if (window.HeaderMoon) HeaderMoon.render();
    }, 30000);

    if (window.HeaderMoon) HeaderMoon.render();
    // A view in the URL wins (shared links); otherwise reopen the last one viewed (the rule is retro.html's firstTab,
    // which has already asked for that tab's headlines)
    var first = window.firstTab();
    var initialRegion = first.region, initialTopic = first.topic;
    history.replaceState({ region: initialRegion, topic: initialTopic }, "", location.href);  // The address stays as typed
    current = null;
    selectView(initialRegion, initialTopic, false);
})();
