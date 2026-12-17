// 文字の大きさ（ブラウザごとの設定）を、描画前にルートの font-size へ反映する。
// 画面の文字はほぼ rem 指定なので、ルートを変えればまとめて大きさが変わる。
(function () {
  var KEY = "agent-deck-font-scale";
  var SCALES = [87.5, 100, 112.5, 125];
  function normalize(value) {
    var scale = Number(value);
    return SCALES.indexOf(scale) >= 0 ? scale : 100;
  }
  function apply(value) {
    var scale = normalize(value);
    document.documentElement.style.fontSize = scale === 100 ? "" : scale + "%";
  }
  function read() {
    try { return normalize(localStorage.getItem(KEY)); } catch (error) { return 100; }
  }
  apply(read());
  // 別タブや埋め込みの新規起動画面で変えたときも追従する。
  window.addEventListener("storage", function (event) {
    if (event.key === KEY) apply(event.newValue);
  });
  window.AgentDeckFontScale = {
    scales: SCALES,
    get: read,
    set: function (value) {
      try { localStorage.setItem(KEY, String(normalize(value))); } catch (error) {}
      apply(value);
    }
  };
})();
