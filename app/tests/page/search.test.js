// Searching from the page (static/search.js, retro.js): what the tabs, the status line and the Back button do meanwhile.
const test = require("node:test");
const assert = require("node:assert/strict");
const page_ = require("./page");
const { item, REGIONS, TOPICS } = page_;

// Every page a test opens is closed when the test ends, passed or failed: its timers would keep node running
const opened = [];
async function open(views, options) {
    const page = await page_.open(views, options);
    opened.push(page);
    return page;
}
test.afterEach(() => { opened.splice(0).forEach((page) => page.window.close()); });

const [ALL, REGION] = REGIONS, [EVERYTHING, TOPIC] = TOPICS;
const MIX = [item("Storm warning issued", 30), item("Markets close higher", 5), item("Old bridge reopens", 90)];
const VIEWS = {
    [ALL + "/" + EVERYTHING]: MIX,
    [REGION + "/" + EVERYTHING]: [item("Regional election called", 10), MIX[0]],
    [REGION + "/" + TOPIC]: [item("A regional topic story", 20, { summary: "Rain delayed the storm cleanup." })],
};
const statusLine = (page) => page.window.document.querySelector(".status").textContent;

// The archive's answers (/api/search) in place of page.js's empty one
function withArchive(answer) {
    return { setup(window) {
        const rest = window.fetch;
        window.fetch = (url, options) => url.startsWith("/api/search?") ? (rest(url), Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(answer))) })) : rest(url, options);
    } };
}

test("a count of results says when the archive has more", async () => {
    const older = { title: "Storm of 2025", link: "https://pub.example/2025", source: "Pub", published: 1700000000, summary: null, related: [], story: null };
    const answer = { items: [older], words: ["storm"], corrected: [], next: "t5" };
    const page = await open(VIEWS, withArchive(answer));
    await page.key("/");
    await page.type("storm");
    await page.settle(300);
    assert.match(statusLine(page), /^search · 3\+ results$/);
    answer.next = null;
    await page.type("storm w");
    await page.type("storm");  // Kept from before: still more to come
    assert.match(statusLine(page), /3\+ results/);
    const all = await open(VIEWS, withArchive(answer));
    await all.key("/");
    await all.type("storm");
    await all.settle(300);
    assert.match(statusLine(all), /^search · 3 results$/);
});

test("the archive is asked once typing pauses, not at every letter", async () => {
    const page = await open(VIEWS);
    await page.key("/");
    for (const text of ["s", "st", "sto", "storm"]) {
        await page.type(text);
        await page.settle(80);  // A quick typist's pace
    }
    await page.settle(300);
    assert.deepEqual(page.requests.filter((url) => url.startsWith("/api/search?")), ["/api/search?q=storm"]);
});

const marked = (page) => [...page.window.document.querySelectorAll('#regions [aria-current], #topics [aria-current]')].map((a) => a.textContent);

test("while searching no tab is marked: the search covers every one", async () => {
    const page = await open(VIEWS);
    const before = marked(page);
    assert.equal(before.length, 2);
    await page.key("/");
    assert.deepEqual(marked(page), before);  // The tab is still what's listed
    await page.type("storm");
    assert.deepEqual(marked(page), []);
    assert.ok(!/\[/.test(page.$("regions").textContent), page.$("regions").textContent);
    await page.type("");
    assert.deepEqual(marked(page), before);
    await page.type("storm");
    await page.click(page.$("search-toggle"));
    assert.deepEqual(marked(page), before);
});

test("Back closes the search instead of leaving the page", async () => {
    const page = await open(VIEWS);
    await page.click(page.tab("regions", REGION));
    await page.key("/");
    await page.type("storm");
    page.window.history.back();
    await page.settle(60);
    assert.equal(page.$("search").hidden, true);
    assert.deepEqual(page.titles(), ["Regional election called", "Storm warning issued"]);  // The tab it was opened on
    assert.equal(page.window.history.state.region, REGION);
});

// The history as a reader's Back button finds it: how many of its entries are before the current one. jsdom doesn't say, so go back over them
async function entriesBefore(page) {
    let n = 0, moved = true;
    page.window.addEventListener("popstate", () => { moved = true; });
    while (moved) {
        moved = false;
        page.window.history.back();
        await page.settle(40);
        if (moved) n++;
    }
    return n;
}

test("a search closed another way leaves no entry behind for Back", async () => {
    const closed = await open(VIEWS);
    await closed.key("/");
    await closed.type("storm");
    await closed.click(closed.$("search-toggle"));
    await closed.settle(60);
    assert.deepEqual(closed.titles(), MIX.map((i) => i.title));
    assert.equal(await entriesBefore(closed), 0);

    const left = await open(VIEWS);
    await left.key("/");
    await left.type("storm");
    await left.click(left.tab("regions", REGION));  // Picking a tab leaves the search
    await left.settle(60);
    assert.deepEqual([left.window.history.state.region, left.titles()[0]], [REGION, "Regional election called"]);
    assert.equal(await entriesBefore(left), 0);  // Back action "exit": Back leaves the site

    const kept = await open(VIEWS, { stored: { retroBackAction: "last tab" } });
    await kept.key("/");
    await kept.type("storm");
    await kept.click(kept.tab("regions", REGION));
    await kept.settle(60);
    kept.window.history.back();
    await kept.settle(60);
    assert.equal(kept.titles()[0], MIX[0].title);  // Back to the tab the search was opened on, not to the search
    assert.equal(kept.$("search").hidden, true);
});

test("Forward to a search left with Back opens the search box again", async () => {
    const page = await open(VIEWS);
    await page.key("/");
    page.window.history.back();
    await page.settle(60);
    page.window.history.forward();
    await page.settle(60);
    assert.equal(page.$("search").hidden, false);
    page.window.history.back();
    await page.settle(60);
    assert.equal(page.$("search").hidden, true);
});
