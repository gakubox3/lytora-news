/* LYTORA 見出し日本語切り替え（後付けスクリプト）
   data/articles.json と data/translations.json を読み、記事IDで結びつけて
   「原文の見出し → 日本語訳」の対応表を作り、ニュース一覧のカード見出しを
   書き換える。index.html 本体は書き換えず、</body> の直前に
   <script src="translate.js"></script> の1行を足すだけで動く。
   訳ファイルが無い・読み込めない場合は原文のまま（何もしない）。 */
(function () {
  var langJa = true;
  var byTitle = {}; // 原文見出し -> 日本語訳

  function buildMap(articles, translations) {
    var map = {};
    (articles || []).forEach(function (a) {
      if (a && a.id && a.title && translations[a.id]) {
        map[a.title] = translations[a.id];
      }
    });
    return map;
  }

  function apply() {
    var box = document.getElementById('news');
    if (!box) return;
    var heads = box.querySelectorAll('article h2');
    heads.forEach(function (h) {
      if (!h.dataset.orig) h.dataset.orig = h.textContent;
      var orig = h.dataset.orig;
      if (langJa && byTitle[orig]) {
        h.textContent = byTitle[orig];
      } else if (!langJa) {
        h.textContent = orig;
      }
    });
  }

  function addButton() {
    var tools = document.querySelector('.tools');
    if (!tools || document.getElementById('langbtn')) return;
    var b = document.createElement('button');
    b.id = 'langbtn';
    b.type = 'button';
    b.textContent = '見出し：日本語';
    b.style.cssText =
      'background:#0d1b2d;color:#edf5ff;border:1px solid #20364d;' +
      'border-radius:10px;padding:12px;font-size:14px;cursor:pointer';
    b.addEventListener('click', function () {
      langJa = !langJa;
      b.textContent = langJa ? '見出し：日本語' : '見出し：原文';
      apply();
    });
    var sel = tools.querySelector('select');
    if (sel) tools.insertBefore(b, sel);
    else tools.appendChild(b);
  }

  function watch() {
    var box = document.getElementById('news');
    if (!box || typeof MutationObserver === 'undefined') return;
    var queued = false;
    var obs = new MutationObserver(function () {
      if (queued) return;
      queued = true;
      setTimeout(function () {
        queued = false;
        apply();
      }, 30);
    });
    obs.observe(box, { childList: true });
  }

  function load() {
    Promise.all([
      fetch('./data/articles.json', { cache: 'no-store' }).then(function (r) {
        return r.json();
      }),
      fetch('./data/translations.json', { cache: 'no-store' }).then(function (r) {
        return r.json();
      }),
    ])
      .then(function (res) {
        var arts = Array.isArray(res[0]) ? res[0] : res[0].articles || [];
        var trs = (res[1] && res[1].translations) || {};
        byTitle = buildMap(arts, trs);
        apply();
      })
      .catch(function () {
        /* 訳が無ければ原文のまま */
      });
  }

  addButton();
  watch();
  load();
})();
