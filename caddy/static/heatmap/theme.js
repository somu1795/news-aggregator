// Runs before the page is first drawn: the theme chosen on the news page, and a phone browser's bar in its colour
// (as the app's templates/theme.html, which this page can't use: Caddy serves it, also while the app is down).
window.showTheme = function (theme) {
    if (theme !== "dark" && theme !== "light") return;
    document.documentElement.setAttribute("data-theme", theme);
    document.querySelector("meta[name=theme-color]").content = theme === "dark" ? "#120f0a" : "#f3efe4";
};
try { showTheme(localStorage.getItem("retroTheme")); } catch (e) { /* Private windows: keep the default */ }
