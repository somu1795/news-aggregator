// Snap: a headline and its summary as an image, drawn on a canvas in the page's colours, and saved or shared
// (the "snap" button of an open summary, retro.js).
(function (root) {
    "use strict";
    var ago = root.PageText.ago, cleanTitle = root.PageText.cleanTitle, hostOf = root.PageText.hostOf,
        normalize = root.PageText.normalize, safeUrl = root.PageText.safeUrl;
    var SNAP_FOOTER = "news.txt | news.freestuffsthat.work";
    var SNAP_WIDTH = 640, SNAP_PAD = 28, SNAP_SCALE = 2;  // CSS pixels; drawn at twice that, for sharp text

    // Lines at most `width` wide from runs of text ({ text, font, color }), broken at spaces (a word
    // longer than a line where it must be), the first starting `indent` in (after an icon): each line
    // a list of { text, font, color, x }
    function wrapRuns(ctx, runs, width, indent) {
        var lines = [], line = [], x = indent || 0, space = false;
        function measure(text, font) { ctx.font = font; return ctx.measureText(text).width; }
        function put(text, run) {
            line.push({ text: text, font: run.font, color: run.color, x: x });
            x += measure(text, run.font);
        }
        function newLine() { lines.push(line); line = []; x = 0; }
        runs.forEach(function (run) {
            run.text.split(/(\s+)/).forEach(function (word) {
                if (!word) return;
                if (/^\s+$/.test(word)) { space = line.length > 0; return; }
                var gap = space ? measure(" ", run.font) : 0;
                space = false;
                if ((line.length || x > 0) && x + gap + measure(word, run.font) > width) newLine();
                else x += gap;
                while (word.length > 1 && x + measure(word, run.font) > width) {
                    var n = word.length - 1;
                    while (n > 1 && x + measure(word.slice(0, n), run.font) > width) n--;
                    put(word.slice(0, n), run);
                    word = word.slice(n);
                    newLine();
                }
                put(word, run);
            });
        });
        if (line.length) lines.push(line);
        return lines;
    }

    // The website's icon as an image to draw, if site icons are on and it loads within 1.5 s; else null
    function snapIcon(host, siteIcons) {
        return new Promise(function (resolve) {
            if (!siteIcons || !host) { resolve(null); return; }
            var icon = new Image();
            var timer = setTimeout(function () { resolve(null); }, 1500);
            icon.onload = function () { clearTimeout(timer); resolve(icon); };
            icon.onerror = function () { clearTimeout(timer); resolve(null); };
            icon.src = "/site-icon/" + encodeURIComponent(host);
        });
    }

    // The canvas: icon, headline and domain, source and age, the summary with its rule and note, the footer
    function snapCanvas(item, host, icon) {
        var canvas = document.createElement("canvas");
        var ctx = canvas.getContext("2d");
        if (!ctx) return null;
        var css = getComputedStyle(document.documentElement);
        function colour(name) { return css.getPropertyValue(name).trim(); }
        var family = getComputedStyle(document.body).fontFamily;
        function font(px) { return px + "px " + family; }
        var paper = colour("--paper"), ink = colour("--ink"), muted = colour("--muted"), rule = colour("--rule");

        var pad = SNAP_PAD, inner = SNAP_WIDTH - 2 * pad;
        // As on the page: the icon inline before the headline (1em, then .6ch), its other lines and the source line flush left
        var iconSize = 17, titleIndent = icon ? iconSize + 6 : 0, summaryX = 14;
        var TITLE = 26, META = 22, SUMMARY = 22, NOTE = 20, FOOTER = 20;  // Line heights
        var titleRuns = [{ text: cleanTitle(item.title, item.source), font: font(17), color: ink }];
        if (host) titleRuns.push({ text: " (" + host + ")", font: font(15), color: muted });
        var title = wrapRuns(ctx, titleRuns, inner, titleIndent);
        var summary = wrapRuns(ctx, [{ text: item.summary || "", font: font(14), color: ink }], inner - summaryX);

        var summaryTop = pad + title.length * TITLE + META + 14;
        var ruleY = summaryTop + summary.length * SUMMARY + NOTE + 18;
        var height = ruleY + 12 + FOOTER + pad - 6;
        canvas.width = SNAP_WIDTH * SNAP_SCALE;
        canvas.height = height * SNAP_SCALE;
        ctx.scale(SNAP_SCALE, SNAP_SCALE);
        ctx.fillStyle = paper;
        ctx.fillRect(0, 0, SNAP_WIDTH, height);
        ctx.textBaseline = "middle";

        function text(value, x, y, size, color) { ctx.font = font(size); ctx.fillStyle = color; ctx.fillText(value, x, y); }
        function lines(list, x, top, lineHeight) {
            list.forEach(function (line, i) {
                line.forEach(function (part) {
                    ctx.font = part.font;
                    ctx.fillStyle = part.color;
                    ctx.fillText(part.text, x + part.x, top + i * lineHeight + lineHeight / 2);
                });
            });
        }
        if (icon) {
            var iconTop = pad + (TITLE - iconSize) / 2;
            ctx.save();
            if (ctx.roundRect) {  // Rounded corners, as on the page
                ctx.beginPath();
                ctx.roundRect(pad, iconTop, iconSize, iconSize, 2);
                ctx.clip();
            }
            var ground = colour("--icon-ground");
            if (ground && ground !== "transparent") {
                ctx.fillStyle = ground;
                ctx.fillRect(pad, iconTop, iconSize, iconSize);
            }
            ctx.drawImage(icon, pad, iconTop, iconSize, iconSize);
            ctx.restore();
        }
        lines(title, pad, pad, TITLE);
        text("\u2068" + item.source + "\u2069 \u00b7 " + ago(item.published), pad, pad + title.length * TITLE + META / 2, 13, muted);
        ctx.fillStyle = muted;
        ctx.fillRect(pad, summaryTop, 1, summary.length * SUMMARY + NOTE);  // The summary's rule, as on the page
        lines(summary, pad + summaryX, summaryTop, SUMMARY);
        text("machine summary \u00b7 may contain errors", pad + summaryX, summaryTop + summary.length * SUMMARY + NOTE / 2, 12, muted);
        ctx.strokeStyle = rule;
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(pad, ruleY + 0.5);
        ctx.lineTo(SNAP_WIDTH - pad, ruleY + 0.5);
        ctx.stroke();
        text(SNAP_FOOTER, pad, ruleY + 12 + FOOTER / 2, 12, muted);
        return canvas;
    }

    // Saves the snap (`mode`: the snap setting; `siteIcons`: whether icons are on): the share sheet on phones (save to photos, send to an app), a PNG download elsewhere. By
    // mode, also copies the link (image) or the headline and link (text), to paste beside it (only on https: browsers
    // have no clipboard API on plain http), and gives the link (url) or the headline and link (text) to the share
    // sheet as the caption
    function save(item, button, mode, siteIcons) {
        var href = safeUrl(item.link), host = href ? hostOf(href) : "";
        var title = cleanTitle(item.title, item.source);
        var name = "news-" + (normalize(title).replace(/[^a-z0-9]+/g, "-")
            .replace(/^-|-$/g, "").slice(0, 60) || "snap") + ".png";
        var both = title + "\n" + href;
        var copy = !href ? "" : mode === "image" ? href : mode === "text" ? both : "";
        var caption = !href ? "" : mode === "url" ? href : mode === "text" ? both : "";
        if (copy && navigator.clipboard && navigator.clipboard.writeText) {  // Now, while the click still counts
            navigator.clipboard.writeText(copy).catch(function () {});  // Not copied: the image is still saved
        }
        button.disabled = true;
        snapIcon(host, siteIcons)
            .then(function (icon) {
                var canvas = snapCanvas(item, host, icon);
                if (!canvas) throw new Error("no canvas");
                return new Promise(function (resolve) { canvas.toBlob(resolve, "image/png"); });
            })
            .then(function (blob) {
                if (!blob) throw new Error("no image");
                var file = new File([blob], name, { type: "image/png" });
                var phone = window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
                if (phone && navigator.canShare && navigator.canShare({ files: [file] })) {
                    var data = { files: [file], title: title };
                    // The caption, where the app takes one (WhatsApp on Android; on iPhones it may drop it)
                    if (caption) data.text = caption;
                    return navigator.share(data)
                        .catch(function (error) { if (error.name !== "AbortError") throw error; });  // Closing the sheet isn't a failure
                }
                var url = URL.createObjectURL(blob);
                var a = document.createElement("a");
                a.href = url;
                a.download = name;
                document.body.appendChild(a);
                a.click();
                a.remove();
                setTimeout(function () { URL.revokeObjectURL(url); }, 10000);
            })
            .catch(function () {
                button.textContent = "snap failed";
                setTimeout(function () { button.textContent = "snap"; }, 3000);
            })
            .then(function () { button.disabled = false; });
    }

    root.Snap = { save: save };
})(window);
