// Helpers for headlines' text and links, shared by the page (retro.js) and its snaps (snap.js).
(function (root) {
    "use strict";

    function safeUrl(url) {
        try {
            var parsed = new URL(url);
            if (parsed.protocol === "https:" || parsed.protocol === "http:") return url;
        } catch (e) { /* invalid */ }
        return null;
    }
    function hostOf(url) {
        try { return new URL(url).hostname.replace(/^www\./, ""); } catch (e) { return ""; }
    }
    function ago(seconds) {
        var s = Math.max(0, Date.now() / 1000 - seconds);
        if (s < 60) return "just now";
        if (s < 3600) return Math.floor(s / 60) + "m ago";
        if (s < 86400) return Math.floor(s / 3600) + "h ago";
        return Math.floor(s / 86400) + "d ago";
    }
    function cleanTitle(title, source) {
        // Google News appends " - Publisher"; the publisher is already shown below the title
        var suffix = " - " + source;
        return source && title.length > suffix.length && title.slice(-suffix.length) === suffix
            ? title.slice(0, -suffix.length)
            : title;
    }
    function normalize(text) {
        return (text || "").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "");
    }
    function escapeRegExp(text) { return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }

    // Where the words start a word in the text, as [start, end] in its own letters, found on the normalized text
    function matchRanges(text, words) {
        if (!words.length || !text) return [];
        var norm = "", map = [];
        for (var i = 0; i < text.length; i++) {
            var n = normalize(text[i]);
            for (var j = 0; j < n.length; j++) { norm += n[j]; map.push(i); }
        }
        var ranges = [];
        words.forEach(function (w) {
            var re = new RegExp("(^|[^a-z0-9])(" + escapeRegExp(w) + ")", "g"), m;
            while ((m = re.exec(norm))) {
                var start = m.index + m[1].length;
                ranges.push([map[start], map[start + w.length - 1] + 1]);
            }
        });
        ranges.sort(function (a, b) { return a[0] - b[0]; });
        var merged = [];
        ranges.forEach(function (r) {
            var last = merged[merged.length - 1];
            if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1]);
            else merged.push(r.slice());
        });
        return merged;
    }
    function highlighted(text, words) {  // Text nodes and <mark>s, never HTML
        var fragment = document.createDocumentFragment(), at = 0;
        matchRanges(text, words).forEach(function (r) {
            if (r[0] > at) fragment.appendChild(document.createTextNode(text.slice(at, r[0])));
            var mark = document.createElement("mark");
            mark.textContent = text.slice(r[0], r[1]);
            fragment.appendChild(mark);
            at = r[1];
        });
        if (at < text.length) fragment.appendChild(document.createTextNode(text.slice(at)));
        return fragment;
    }
    function snippetOf(text, words) {  // A few words around the first match, cut at spaces
        var first = matchRanges(text, words)[0];
        if (!first) return null;
        var start = Math.max(0, first[0] - 60), end = Math.min(text.length, first[1] + 90);
        if (start > 0) start = text.indexOf(" ", start) + 1 || start;
        if (end < text.length) end = text.lastIndexOf(" ", end) > first[1] ? text.lastIndexOf(" ", end) : end;
        return (start > 0 ? "\u2026" : "") + text.slice(start, end).trim() + (end < text.length ? "\u2026" : "");
    }

    root.PageText = { ago: ago, cleanTitle: cleanTitle, escapeRegExp: escapeRegExp, highlighted: highlighted, hostOf: hostOf,
        normalize: normalize, safeUrl: safeUrl, snippetOf: snippetOf };
})(window);
