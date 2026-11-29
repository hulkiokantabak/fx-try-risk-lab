/* Count published page paths only, without third-party JavaScript. */
(function () {
  "use strict";
  if (location.origin !== "https://hulkiokantabak.github.io" ||
      window.__fxRiskLabAnalyticsStarted ||
      navigator.webdriver === true || navigator.onLine === false || navigator.globalPrivacyControl === true || [navigator.doNotTrack, window.doNotTrack,
        navigator.msDoNotTrack].some(function (value) { return value === "1" || value === "yes"; })) return;
  const root = '/fx-try-risk-lab/';
  const path = location.pathname === root + 'methodology.html' ? root + 'methodology.html' : root;
  if (location.pathname !== path && location.pathname !== root + 'index.html') return;
  window.__fxRiskLabAnalyticsStarted = true;

  function countVisiblePage() {
    if (document.visibilityState && document.visibilityState !== "visible") return;
    document.removeEventListener("visibilitychange", countVisiblePage);
    var pixel = document.createElement("img");
    pixel.alt = "";
    pixel.hidden = true;
    pixel.width = pixel.height = 1;
    pixel.referrerPolicy = "no-referrer";
    pixel.crossOrigin = "anonymous";
    pixel.onload = pixel.onerror = function () {
      if (pixel.parentNode) pixel.parentNode.removeChild(pixel);
    };
    pixel.src = "https://hulkiokantabak.goatcounter.com/count?p=" +
      encodeURIComponent(path) + "&rnd=" + Math.random().toString(36).slice(2);
    document.body.appendChild(pixel);
  }
  document.addEventListener("visibilitychange", countVisiblePage);
  countVisiblePage();
}());
