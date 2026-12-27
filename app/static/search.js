// The page's search: every tab's headlines, in the browser, and older ones from the server's archive (retro.js
// lists the results).
(function (root) {
    "use strict";
    var cleanTitle = root.PageText.cleanTitle, escapeRegExp = root.PageText.escapeRegExp, normalize = root.PageText.normalize;

    // options: { regions, topics: [{ id, label }], the default first; regionLabel(id), topicLabel(id); getJson(url, signal);
    // onChange(): the list and the status line must be drawn again, onStatus(): the status line only; onOpen(), onClose() }
    function create(options) {
        var searchBtn = document.getElementById("search-toggle");
        var searchEl = document.getElementById("search");
        var searchInput = document.getElementById("search-input");
        var searchNote = document.getElementById("search-note");
        var DEFAULT_VIEW = options.regions[0].id;
        var DEFAULT_TOPIC = options.topics[0].id;

        // --- Search: every tab's headlines and summaries, in the browser ---
        // Opening it loads every tab's headlines in one response (/api/search-index, cached by Cloudflare),
        // then each keystroke filters in memory. Every word typed must start a word in the headline, source
        // or summary (case and accents ignored); headline matches first, newest first.
        var SEARCH_LIMIT = 100;
        var SEARCH_STALE_MS = 5 * 60 * 1000;
        var search = { active: false, query: "", index: null, loadedAt: 0, loading: false, error: null, matches: [], count: 0, olderCount: 0 };

        function searching() { return search.active && search.query.trim() !== ""; }
        function loadSearchIndex() {
            if (search.loading || (search.index && Date.now() - search.loadedAt < SEARCH_STALE_MS)) return;
            search.loading = true;
            search.error = null;
            updateSearchNote();
            options.getJson("/api/search-index")
                .then(function (body) {
                    search.index = indexOf(Array.isArray(body.items) ? body.items : []);
                    search.loadedAt = Date.now();
                })
                .catch(function (error) {
                    search.error = error.message;  // Keep any older index; reopening search tries again
                })
                .then(function () {
                    search.loading = false;
                    updateSearchNote();
                    options.onChange();
                });
        }
        // One entry per story: the server lists each link once, with the views it's in ("asia:tech");
        // the tabs' headlines of one story (the same "story", which a story's headline has in every tab,
        // or the same headline from another outlet) are one entry's members
        function indexOf(items) {
            var seen = Object.create(null), stories = new Map(), index = [];  // No inherited keys: a headline "constructor" is just a headline
            items.forEach(function (item) {
                var title = normalize(cleanTitle(item.title, item.source));
                var key = title.replace(/[^a-z0-9]+/g, " ").trim();
                var entry = (item.story != null && stories.get(item.story)) || seen[key];
                if (!entry) {
                    entry = { members: [], titles: [], views: [], text: "" };
                    index.push(entry);
                }
                seen[key] = entry;
                if (item.story != null) stories.set(item.story, entry);
                entry.members.push(item);
                entry.titles.push(title);
                entry.text += " " + normalize(cleanTitle(item.title, item.source) + " " + item.source + " " + (item.summary || ""));
                (item.views || []).forEach(function (view) {
                    var parts = view.split(":");
                    entry.views.push([parts[0], parts[1] || DEFAULT_TOPIC]);
                });
            });
            // A story from several outlets: its tabs in tab order, which sets the order of its "where" label
            index.forEach(function (entry) { entry.views.sort(function (a, b) { return tabPosition(a) - tabPosition(b); }); });
            return index;
        }
        function tabPosition(view) {  // [region, topic]: each region, then its topics
            return options.regions.findIndex(function (v) { return v.id === view[0]; }) * options.topics.length +
                options.topics.findIndex(function (t) { return t.id === view[1]; });
        }
        function whereLabel(inViews) {
            var regions = [], topics = [];
            inViews.forEach(function (view) {
                var region = options.regionLabel(view[0]).toLowerCase(), topic = options.topicLabel(view[1]).toLowerCase();
                if (view[0] !== DEFAULT_VIEW && regions.indexOf(region) < 0) regions.push(region);
                if (view[1] !== DEFAULT_TOPIC && topics.indexOf(topic) < 0) topics.push(topic);
            });
            var everyRegion = regions.length === options.regions.length - 1;
            return (everyRegion ? "every region" : regions.length ? regions.join(", ") : options.regionLabel(DEFAULT_VIEW).toLowerCase()) +
                (topics.length ? " / " + topics.join(", ") : "");
        }
        function searchResults() {
            // Each word must start a word in the text ("elect" finds "election", "ai" doesn't find "said")
            var words = normalize(search.query).split(/\s+/).filter(Boolean).map(function (w) {
                return new RegExp("(^|[^a-z0-9])" + escapeRegExp(w));
            });
            function all(text) { return words.every(function (w) { return w.test(text); }); }
            var inTitle = [], inSummary = [];
            search.index.forEach(function (entry) {
                var lead = entry.titles.findIndex(all);  // A story is shown by a headline that matches, if one does
                entry.lead = entry.members[Math.max(lead, 0)];
                if (lead >= 0) inTitle.push(entry);
                else if (all(entry.text)) inSummary.push(entry);
            });
            function newest(a, b) { return b.lead.published - a.lead.published; }
            inSummary.forEach(function (entry) { entry.inSummaryOnly = true; });
            inTitle.forEach(function (entry) { entry.inSummaryOnly = false; });
            var matches = inTitle.sort(newest).concat(inSummary.sort(newest));
            search.matches = matches;
            search.count = matches.length;
            return matches.slice(0, SEARCH_LIMIT).map(function (entry) {
                var item = Object.assign({}, entry.lead, { related: [], where: whereLabel(entry.views), inSummaryOnly: entry.inSummaryOnly });
                entry.members.forEach(function (member) { addRelated(item, [member].concat(member.related || [])); });
                return item;
            });
        }
        // Other headlines of an item's story, under it: each link once, not the item's own
        function addRelated(item, others) {
            var listed = new Set([item.link].concat(item.related.map(function (other) { return other.link; })));
            others.forEach(function (other) {
                if (listed.has(other.link)) return;
                listed.add(other.link);
                item.related.push({ title: other.title, link: other.link, source: other.source, comments: other.comments });
            });
        }
        // Highlighting: the searched words (two letters or more) wherever they start a word,
        // found on the normalized text and mapped back to the original's letters ("cafe" marks "Café")
        function highlightWords() {
            if (!searching()) return [];
            var corrected = older.result ? older.result.corrected.map(function (c) { return normalize(c.to); }) : [];
            return normalize(search.query).split(/\s+/).concat(corrected).filter(function (w) { return w.length >= 2; });
        }
        function updateSearchNote() {
            searchNote.textContent = search.loading ? "loading every tab..." :
                search.error ? "couldn't load " + (search.index ? "the latest headlines" : "the headlines") + " (" + search.error +
                    "); reopen search to try again" : "";
        }
        function openSearch() {
            var opened = !search.active;
            search.active = true;
            if (opened) options.onOpen();
            searchEl.hidden = false;
            searchBtn.classList.add("on");
            searchBtn.setAttribute("aria-expanded", "true");
            searchInput.focus();
            loadSearchIndex();
            options.onChange();
        }
        function closeSearch(redraw) {
            search.active = false;
            search.query = "";
            searchInput.value = "";
            searchEl.hidden = true;
            searchBtn.classList.remove("on");
            searchBtn.setAttribute("aria-expanded", "false");
            stopOlder();
            options.onClose();
            if (redraw !== false) options.onChange();
        }

        // --- Older headlines: the server's archive, listed with the tabs' search results ---
        // Asked for once typing pauses (OLDER_DELAY_MS); a newer keystroke cancels the request in flight, and
        // recent answers are kept, so going back to a query shows its results at once. Headlines the tabs'
        // search already found are left out. 50 at a time: "more headlines" adds the next 50.
        var OLDER_DELAY_MS = 200;  // Longer than between a typist's keys: at 60 ms nearly every letter was a request
        var OLDER_KEPT = 30;
        var older = { key: "", result: null, loading: false, error: null, timer: 0, controller: null, kept: new Map() };

        function olderKey() { return normalize(search.query).trim().replace(/\s+/g, " "); }
        function scheduleOlder() {
            clearTimeout(older.timer);
            if (older.controller) older.controller.abort();
            older.controller = null;
            older.key = olderKey();
            older.error = null;
            older.result = searching() ? older.kept.get(older.key) || null : null;
            older.loading = searching() && !older.result;
            if (older.loading) older.timer = setTimeout(fetchOlder, OLDER_DELAY_MS);
        }
        function fetchOlder(after) {
            var key = older.key, before = older.result, controller = older.controller = new AbortController();
            options.getJson("/api/search?q=" + encodeURIComponent(search.query.trim()) + (after ? "&after=" + after : ""), controller.signal)
                .then(function (body) {
                    if (after) body = Object.assign({}, body, { items: before.items.concat(body.items) });  // Added to those listed
                    older.kept.delete(key);
                    older.kept.set(key, body);
                    if (older.kept.size > OLDER_KEPT) older.kept.delete(older.kept.keys().next().value);  // The oldest
                    if (key === older.key) older.result = body;
                })
                .catch(function (error) {
                    if (key === older.key && error.name !== "AbortError") older.error = error.message;
                })
                .then(function () {
                    if (key !== older.key) return;  // A newer query took over
                    older.loading = false;
                    older.controller = null;
                    options.onChange();
                });
        }
        function moreOlder() {
            if (older.loading) return;
            older.loading = true;
            older.error = null;
            this.textContent = "loading more headlines...";
            fetchOlder(older.result.next);
            options.onStatus();
        }
        function stopOlder() {
            clearTimeout(older.timer);
            if (older.controller) older.controller.abort();
            older.controller = null;
            older.key = "";
            older.result = null;
            older.loading = false;
        }
        function titleKey(item) { return cleanTitle(item.title, item.source).toLowerCase().replace(/[^a-z0-9]+/g, " ").trim(); }
        // The older stories to list: one the tabs' search found (searchResults(), `found`), or one listed
        // already (from an earlier page), gets the archive's headlines of it under it instead; else none
        // of the headlines the tabs' search found, each headline once
        function olderItems(found) {
            var shown = new Set(), byStory = new Map();
            found.forEach(function (item) { if (item.story != null) byStory.set(item.story, item); });
            search.matches.forEach(function (entry) {
                entry.members.forEach(function (member) {
                    shown.add(member.link);
                    shown.add(titleKey(member));
                    (member.related || []).forEach(function (other) { shown.add(other.link); });
                });
            });
            var words = older.result.words.map(function (w) { return new RegExp("(^|[^a-z0-9])" + escapeRegExp(normalize(w))); });
            var list = [];
            older.result.items.forEach(function (item) {
                var into = item.story != null && byStory.get(item.story);
                if (into) return addRelated(into, [item].concat(item.related || []));
                var key = titleKey(item);
                if (shown.has(item.link) || shown.has(key)) return;
                shown.add(key);
                var title = normalize(cleanTitle(item.title, item.source));
                var copy = Object.assign({}, item, { related: [], inSummaryOnly: !words.every(function (w) { return w.test(title); }) });
                addRelated(copy, item.related || []);
                if (item.story != null) byStory.set(item.story, copy);
                list.push(copy);
            });
            return list;
        }
        // The tabs' results and the archive's together: headline matches first, then the rest, each newest first;
        // null while the tabs' headlines are still loading, or if they couldn't be loaded
        function results() {
            if (!search.index) return null;
            var found = searchResults(), archived = older.result ? olderItems(found) : [];
            search.olderCount = archived.length;
            return found.concat(archived).sort(function (a, b) {
                return a.inSummaryOnly - b.inSummaryOnly || b.published - a.published;
            });
        }

        // What the status line says of the search: { text, busy }
        function status() {
            if (!search.index) return { text: search.error ? "search \u00b7 could not load the headlines" : "search \u00b7 loading every tab..." };
            if (!searching()) return { text: "search \u00b7 type to search " + search.index.length + " headlines in every tab" };
            var total = search.count + search.olderCount, shown = Math.min(search.count, SEARCH_LIMIT) + search.olderCount;
            var more = older.result && older.result.next;  // The archive's come 50 at a time
            return {
                text: "search \u00b7 " + total + (more ? "+" : "") + (total === 1 && !more ? " result" : " results") +
                    (total > shown ? " (showing " + shown + ")" : "") +
                    (older.result ? older.result.corrected.map(function (c) {
                        return " \u00b7 showing \u201c" + c.to + "\u201d for \u201c" + c.from + "\u201d";
                    }).join("") : ""),
                busy: older.loading ? " \u00b7 searching older headlines..." :
                    older.error ? " \u00b7 couldn't search older headlines (" + older.error + ")" : ""
            };
        }

        // The archive has more: where its next ones will be listed
        function moreMark() {
            var li = document.createElement("li"), button = document.createElement("button");
            li.className = "group-mark";
            button.type = "button";
            button.className = "more";
            button.textContent = older.loading ? "loading more headlines..." : "more headlines";
            button.addEventListener("click", moreOlder);
            li.appendChild(button);
            return li;
        }

        searchBtn.addEventListener("click", function () { if (search.active) closeSearch(); else openSearch(); });
        searchInput.addEventListener("input", function () {
            search.query = searchInput.value;
            scheduleOlder();
            options.onChange();
        });
        searchInput.addEventListener("keydown", function (event) {
            if (event.key === "Escape") { closeSearch(); searchBtn.focus(); }
        });

        return {
            open: openSearch, close: closeSearch, searching: searching, words: highlightWords, results: results, status: status,
            isOpen: function () { return search.active; },
            query: function () { return search.query.trim(); },
            archiveAnswered: function () { return !!older.result; },
            moreMark: moreMark,
            // Whether the archive has more: "titles" (more headline matches to come), "rest", or null
            more: function () { return !searching() || !older.result || !older.result.next ? null : older.result.next.charAt(0) === "t" ? "titles" : "rest"; }
        };
    }

    root.PageSearch = { create: create };
})(window);
