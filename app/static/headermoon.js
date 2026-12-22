// The moon in the header (#moon), from the sky's astronomy (sky.js) and the pixel moon (moonart.js).
(function (root) {
    "use strict";
    // The moon: its phase now, drawn in 24x24 square pixels, with its name. With the visitor's
    // rough position, the sky there (sky.js): the moon tilted as seen from there and sunk behind the horizon once
    // set, a small sun by day, stars only at night, the brightest planet, a meteor shower's streaks, eclipses
    var MOON_DATA = JSON.parse(document.getElementById("moon-data").textContent);
    var MOON_SOUTH = MOON_DATA.south;  // Mirrored: lit on the left while waxing (when the position isn't known)
    var MOON_POSITION = MOON_DATA.position;  // [latitude, longitude], rounded (Cloudflare's), or null
    // The icon is 39x24 pixels, one CSS pixel each (so they fall on whole screen pixels at any zoom of 1x, 2x, 3x)
    var MOON_SIZE = 24, MOON_X = 7;  // The moon's diameter and left edge; the stars are either side of it
    var MOON_STARS = [[1, 4], [4, 18], [34, 1], [36, 15]];  // At dusk and dawn only the first two
    var MOON_CLOUD = [[2, 0, 3], [7, 0, 3], [0, 1, 12], [0, 2, 12], [2, 3, 8]];  // The cloud's rows of pixels: x, y, width
    var MOON_CLOUD_WIDTH = 12, MOON_CLOUD_Y = 2;  // Across the top: lower down, the craters and a cloud looked like a face
    // The row a set moon's horizon is on: the label's baseline, as the icon is centred on the label (its top half shows above)
    var MOON_HORIZON = 16;
    var SUN = [[2, 2, 3], [2, 3, 3], [2, 4, 3], [3, 0, 1], [3, 6, 1], [0, 3, 1], [6, 3, 1], [1, 1, 1], [5, 1, 1], [1, 5, 1], [5, 5, 1]];  // Disc and rays, 7x7
    var PLANET = { left: [3, 10], right: [33, 9] };  // A steady pixel beside the moon
    var REDRAW_DEGREES = 3;  // The tilt is redrawn when it has turned this far (less hardly moves a pixel)
    var COMPASS = ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"];
    var DEGREES = 180 / Math.PI;
    var moonEl = document.getElementById("moon");
    var moonShown = null;

    // Hours until the next full moon (while waxing) or new moon (while waning)
    function hoursToNext(time, e) {
        var target = e < 180 ? 180 : 360;
        for (var h = 1; h < 24 * 31; h++) {
            var next = Sky.elongation(time + h * 3600000);
            if (target === 180 ? next >= 180 : next < e) return h;
            e = next;
        }
        return null;
    }

    // What the icon shows: plain values, rounded, so a change is easy to see (and redrawn only then)
    function skyScene(now, e) {
        var scene = { e: Math.round(e), stars: 4 };
        if (!MOON_POSITION) {
            scene.limb = e < 180 !== MOON_SOUTH ? -90 : 90;  // Lit on the right while waxing, or mirrored
            scene.south = MOON_SOUTH;
            return scene;
        }
        var view = Sky.moonView(now, MOON_POSITION), sunAlt = Sky.altitude("sun", now, MOON_POSITION);
        scene.limb = Math.round(view.limb * DEGREES / REDRAW_DEGREES) * REDRAW_DEGREES;
        scene.face = Math.round(view.face * DEGREES / REDRAW_DEGREES) * REDRAW_DEGREES;
        scene.stars = sunAlt < -6 ? 4 : sunAlt < -0.833 ? 2 : 0;  // Night, dusk or dawn, day
        scene.set = !Sky.isUp("moon", now, MOON_POSITION);
        if (sunAlt > -0.833) scene.sun = -Math.sin(view.limb) >= 0 ? "right" : "left";  // On the side the lit edge faces
        var planet = Sky.brightPlanet(now, MOON_POSITION);
        if (planet) {
            var moonAz = Sky.horizontal(Sky.sunAndMoon(now).moon, now, MOON_POSITION).az;
            // Facing the moon, a larger azimuth (further round from north through east) is to the right
            scene.planet = { name: planet.name, toward: COMPASS[Math.round(planet.az / 45) % 8],
                side: ((planet.az - moonAz) % 360 + 540) % 360 - 180 > 0 ? "right" : "left" };
        }
        var shower = Sky.meteorShower(now, MOON_POSITION);
        if (shower) scene.shower = shower.name;
        var eclipse = Sky.eclipse(now, MOON_POSITION);
        if (eclipse) {
            scene.eclipse = { kind: eclipse.kind, type: eclipse.type, covered: Math.round(eclipse.covered * 100),
                at: [Math.round(eclipse.at[0] * 50) / 50, Math.round(eclipse.at[1] * 50) / 50], size: Math.round(eclipse.size * 100) / 100 };
            if (eclipse.kind === "solar") delete scene.sun;  // It's in the moon's place
        }
        return scene;
    }

    // The icon (39x24 pixels): the moon (24x24, 7 pixels in) or, in a solar eclipse, the sun with the moon over it,
    // between twinkling stars, with a cloud now and then
    function skyPixels(scene) {
        var svg = svgElement("svg", { viewBox: "0 0 39 24", "shape-rendering": "crispEdges", "aria-hidden": "true" });
        MOON_STARS.slice(0, scene.stars).forEach(function (star, i) {
            if (!scene.set || star[1] < MOON_HORIZON) svg.appendChild(pixel(star[0], star[1], 1, "star s" + (i + 1)));  // None in the ground
        });
        if (scene.planet) svg.appendChild(pixel(PLANET[scene.planet.side][0], PLANET[scene.planet.side][1], 1, "planet"));
        if (scene.sun) SUN.forEach(function (p) { svg.appendChild(pixel((scene.sun === "right" ? 32 : 0) + p[0], p[1], p[2], "sun")); });
        var clip = svgElement("clipPath", { id: "moon-disc" });  // The cloud shows only where it crosses the disc
        var drop = scene.set ? MOON_HORIZON - MOON_SIZE / 2 : 0, bottom = scene.set ? MOON_HORIZON - 1 : MOON_SIZE - 1, eclipse = scene.eclipse;
        // What each of the disc's pixels shows (moonart.js)
        var disc = MoonArt.disc({ size: MOON_SIZE, e: scene.e, limb: scene.limb, face: scene.face, south: scene.south,
            eclipse: eclipse, craters: MoonArt.CRATERS });
        for (var y = 0; y < MOON_SIZE; y++) {
            var first = null, last = null, run = null;  // Pixels of one kind side by side are drawn as one
            for (var x = 0; x < MOON_SIZE; x++) {
                var kind = disc[y][x];
                if (kind === null || y + drop > bottom) { run = null; continue; }
                if (first === null) first = x;
                last = x;
                if (run && run.getAttribute("class") === kind) run.setAttribute("width", Number(run.getAttribute("width")) + 1);
                else svg.appendChild(run = pixel(MOON_X + x, y + drop, 1, kind));
            }
            if (first !== null) clip.appendChild(pixel(MOON_X + first, y + drop, last - first + 1));
        }
        if (scene.set) svg.appendChild(pixel(0, MOON_HORIZON, 39, "horizon"));
        svg.appendChild(clip);
        var cloud = svgElement("g", { "class": "cloud" });  // Starts left of the moon; the CSS animation moves it across
        MOON_CLOUD.forEach(function (run) { cloud.appendChild(pixel(run[0] - MOON_CLOUD_WIDTH, MOON_CLOUD_Y + run[1], run[2])); });
        var clipped = svgElement("g", { "clip-path": "url(#moon-disc)" });
        clipped.appendChild(cloud);
        svg.appendChild(clipped);
        if (scene.shower) {  // A streak with a fading tail, now and then (the CSS animation; one of three paces)
            var meteor = svgElement("g", { "class": "meteor m" + (1 + Math.floor(Math.random() * 3)) });
            [[0, 0, 1], [1, 0, 0.7], [2, -1, 0.5], [3, -1, 0.3]].forEach(function (p) {
                var streak = pixel(28 + p[0], 4 + p[1], 1);
                streak.setAttribute("opacity", p[2]);
                meteor.appendChild(streak);
            });
            svg.appendChild(meteor);
        }
        return svg;
    }

    function svgElement(name, attributes) {
        var element = document.createElementNS("http://www.w3.org/2000/svg", name);
        Object.keys(attributes).forEach(function (key) { element.setAttribute(key, attributes[key]); });
        return element;
    }

    function pixel(x, y, width, className) {  // A row of square pixels
        var attributes = { x: x, y: y, width: width, height: 1 };
        if (className) attributes["class"] = className;
        return svgElement("rect", attributes);
    }

    // A time on the visitor's clock, 24-hour (by hand: the browser's own formatting is slow to start, ~12 ms on load)
    function clock(time) {
        var d = new Date(time), h = d.getHours(), m = d.getMinutes();
        return (h < 10 ? "0" : "") + h + ":" + (m < 10 ? "0" : "") + m;
    }

    // The next rise and set of the sun or moon, kept until one of them (or an hour) has passed: a day's search each time is wasted
    var riseSets = {};
    function nextRiseSet(body, now) {
        var kept = riseSets[body];
        if (!kept || now >= kept.until) {
            var found = Sky.riseSet(body, now, MOON_POSITION);
            kept = riseSets[body] = { found: found, until: Math.min(found.rise || Infinity, found.set || Infinity, now + 3600000) };
        }
        return kept.found;
    }

    // The tooltip's sky: an eclipse, when the moon and sun next rise or set, the planet, the meteor shower
    function skyNotes(now, scene) {
        var notes = [], eclipse = scene.eclipse;
        if (eclipse) {
            var name = eclipse.type + " " + eclipse.kind + " eclipse";
            notes.push(name.charAt(0).toUpperCase() + name.slice(1) + (eclipse.type === "partial" ? ", " + eclipse.covered +
                (eclipse.kind === "solar" ? "% of the sun covered" : "% of the moon in Earth's shadow") : ""));
        }
        ["moon", "sun"].forEach(function (body) {
            var up = Sky.isUp(body, now, MOON_POSITION), next = nextRiseSet(body, now)[up ? "set" : "rise"];
            notes.push(next ? body + (up ? "set " : "rise ") + clock(next) : "the " + body + " doesn't " + (up ? "set" : "rise") + " today");
        });
        if (scene.planet) notes.push(scene.planet.name + " in the " + scene.planet.toward);
        if (scene.shower) notes.push(scene.shower + " meteor shower");
        return notes;
    }

    function render() {
        if (!window.Sky || !window.MoonArt) return;  // sky.js or moonart.js didn't load: no moon, the rest of the page as usual
        var now = Date.now();
        var e = Sky.elongation(now);
        var percent = MoonArt.litPercent(e);
        var name = percent === 0 ? "new moon" : percent === 100 ? "full moon" : MoonArt.phaseName(e);
        var label = name === "new moon" || name === "full moon" ? name : name + " " + percent + "%";
        var scene = skyScene(now, e);
        var hours = hoursToNext(now, e);
        var next = e < 180 ? "full moon" : "new moon";
        var when = hours === null ? "" : hours < 12 ? " today" : hours < 36 ? " tomorrow" : " in " + Math.round(hours / 24) + " days";
        var title = name.charAt(0).toUpperCase() + name.slice(1) + " · " + percent + "% lit" + (name === next ? "" : " · " + next + when) +
            (MOON_POSITION ? " · " + skyNotes(now, scene).join(" · ") : "");
        if (scene.eclipse) label = scene.eclipse.type + " " + scene.eclipse.kind + " eclipse" + (scene.eclipse.type === "partial" ? " " + scene.eclipse.covered + "%" : "");
        var key = label + JSON.stringify(scene);
        if (key !== moonShown) {
            moonShown = key;
            moonEl.textContent = "";
            var text = document.createElement("span");
            text.textContent = label;
            moonEl.appendChild(text);
            moonEl.appendChild(skyPixels(scene));
        }
        if (moonEl.title !== title) {
            moonEl.title = title;
            moonEl.setAttribute("aria-label", "Moon: " + title);
        }
    }

    root.HeaderMoon = { render: render };
})(window);
