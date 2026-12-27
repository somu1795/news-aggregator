// The heatmap page (caddy/static/heatmap): what a reader sees of a refresh. Caddy serves its files as they are.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const DIR = path.join(__dirname, "../../../caddy/static/heatmap");
const read = (name) => fs.readFileSync(path.join(DIR, name), "utf8");
const MAP = { width: 4, height: 2, north: 80, south: -60, names: { IN: "India", FR: "France" }, cells: [[0, 0, "IN"], [3, 1, "FR"]] };
const story = (title) => ({ title: title, link: "https://pub.example/" + title.length, source: "Pub" });

const opened = [];
test.afterEach(() => { opened.splice(0).forEach((page) => page.window.close()); });

// Opens the page with its scripts, its three files answered from page.data and page.stories (page.failing: not at all).
// page.refresh() is its minute passing
async function open(stored, failing) {
    const page = { failing: Boolean(failing), asked: [], every: [], data: { generated_at: Date.now() / 1000, countries: { IN: { colour: 0.1, brightness: 1 } }, dots: [] },
        stories: { IN: [story("Bridge opens"), story("Rain expected")] } };
    const html = read("index.html").replace(/<script src="\/heatmap\/([\w.]+)"[^>]*><\/script>/g, (tag, name) => {
        const script = "<script>" + read(name) + "</script>";
        return / defer>/.test(tag) ? "<!-- deferred -->" : script;
    }).replace("</body>", () => "<script>" + read("heatmap.js") + "</script></body>");
    const dom = new JSDOM(html, { runScripts: "dangerously", pretendToBeVisual: true, url: "https://testserver/heatmap/", beforeParse(window) {
        Object.entries(stored || {}).forEach(([key, value]) => window.localStorage.setItem(key, value));
        window.matchMedia = () => ({ matches: true });
        window.requestAnimationFrame = () => 0;
        window.setInterval = (callback) => page.every.push(callback);
        window.HTMLCanvasElement.prototype.getContext = () => new Proxy({}, { get: () => () => {}, set: () => true });
        window.fetch = (url) => {
            page.asked.push(url);
            if (page.failing) return Promise.reject(new Error("no network"));
            const body = { "/heatmap/map.json": MAP, "/heatmap/heatmap.json": page.data, "/heatmap/stories.json": page.stories }[url];
            return Promise.resolve({ ok: true, json: () => Promise.resolve(JSON.parse(JSON.stringify(body))) });
        };
    } });
    page.window = dom.window;
    page.$ = (id) => dom.window.document.getElementById(id);
    page.settle = () => new Promise((resolve) => setTimeout(resolve, 20));
    page.refresh = async () => { page.every.forEach((callback) => callback()); await page.settle(); };
    page.choose = async (code) => { page.$("jump").value = code; page.$("jump").dispatchEvent(new dom.window.Event("change")); await page.settle(); };
    opened.push(page);
    await page.settle();
    return page;
}

test("a country chosen in the list shows its stories", async () => {
    const page = await open();
    assert.deepEqual([...page.$("jump").options].map((o) => o.textContent), ["Choose a country", "India"]);
    await page.choose("IN");
    assert.match(page.$("country").textContent, /^India: calm/);
    assert.deepEqual([...page.$("country").querySelectorAll("a")].map((a) => a.textContent), ["Bridge opens", "Rain expected"]);
});

test("a refresh leaves an open country's stories alone unless they changed", async () => {
    const page = await open();
    await page.choose("IN");
    const link = page.$("country").querySelector("a");
    link.focus();
    await page.refresh();  // The same file again
    page.data = Object.assign({}, page.data, { generated_at: page.data.generated_at + 300 });
    await page.refresh();  // A new one, with the same stories
    assert.equal(page.window.document.activeElement, link);
    page.data = Object.assign({}, page.data, { generated_at: page.data.generated_at + 300, countries: { IN: { colour: 0.9, brightness: 1 } } });
    page.stories = { IN: [story("Bridge closed again")] };
    await page.refresh();
    assert.match(page.$("country").textContent, /^India: stressful/);
    assert.deepEqual([...page.$("country").querySelectorAll("a")].map((a) => a.textContent), ["Bridge closed again"]);
});

test("one refresh that fails keeps the map and the open country, and says so", async () => {
    const page = await open();
    await page.choose("IN");
    page.failing = true;
    await page.refresh();
    assert.equal(page.$("country").hidden, false);
    assert.match(page.$("status").textContent, /^updated .* · couldn't refresh$/);
    page.failing = false;
    await page.refresh();
    assert.doesNotMatch(page.$("status").textContent, /couldn't refresh/);
});

test("with nothing to show yet, a failure says the heatmap is offline", async () => {
    const page = await open(null, true);
    assert.equal(page.$("status").textContent, "the heatmap is offline");
});

test("the saved theme is set before the page is drawn, with the browser's bar in its colour", async () => {
    const html = read("index.html");
    assert.ok(html.indexOf('<script src="/heatmap/theme.js"></script>') < html.indexOf('rel="stylesheet"') && html.includes("/heatmap/theme.js"));
    const page = await open({ retroTheme: "dark" });
    const bar = () => page.window.document.querySelector("meta[name=theme-color]").content;
    assert.equal(page.window.document.documentElement.getAttribute("data-theme"), "dark");
    assert.equal(bar(), "#120f0a");
    page.$("theme").click();
    assert.equal(bar(), "#f3efe4");
    assert.equal(page.window.localStorage.getItem("retroTheme"), "light");
});
