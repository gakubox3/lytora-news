/* LYTORA 記事の下書きタブ（後付けスクリプト）
   data/article-drafts.json を読み、タブ「記事の下書き」を追加して
   自動生成された「型」の下書き（事実と構成だけ）を表示する。
   index.html 本体は書き換えず、</body> の直前に translate.js の行と並べて
   <script src="drafts.js"></script> の1行を足すだけで動く。
   下書きファイルが無い・読み込めない場合は空表示（既存タブには影響しない）。 */
(function () {
  var drafts = null;

  function fmtDate(s) {
    var d = new Date(s);
    if (!s || isNaN(d)) return s || '';
    return (
      d.getMonth() + 1 + '月' + d.getDate() + '日 ' +
      String(d.getHours()).padStart(2, '0') + ':' +
      String(d.getMinutes()).padStart(2, '0')
    );
  }

  function ensureSection() {
    var sec = document.getElementById('artdrafts');
    if (sec) return sec;
    sec = document.createElement('section');
    sec.className = 'grid';
    sec.id = 'artdrafts';
    sec.hidden = true;
    var anchor = document.getElementById('drafts');
    if (anchor && anchor.parentNode) {
      anchor.parentNode.insertBefore(sec, anchor.nextSibling);
    } else {
      document.querySelector('main').appendChild(sec);
    }
    return sec;
  }

  function showDrafts() {
    var news = document.getElementById('news');
    var vd = document.getElementById('drafts');
    if (news) news.hidden = true;
    if (vd) vd.hidden = true;
    var sec = ensureSection();
    sec.hidden = false;
    var status = document.getElementById('status');
    if (!drafts) {
      sec.innerHTML =
        '<div class="empty">記事の下書きを読み込んでいます…</div>';
      loadDrafts();
      return;
    }
    if (status) {
      status.textContent =
        '記事の下書き：' + drafts.length +
        '件 · 自動生成した「型」だけの下書きです。仕上げと公開は書き手が行います';
    }
    sec.innerHTML = '';
    if (!drafts.length) {
      sec.innerHTML =
        '<div class="empty">記事の下書きはまだありません。確かめカードが貯まると、自動で少しずつ作られます。</div>';
      return;
    }
    drafts.forEach(function (d) {
      var el = document.createElement('article');
      var badge = document.createElement('span');
      badge.className = 'draft-badge';
      badge.textContent = '記事の下書き（型のみ・未公開）';
      el.append(badge);
      var meta = document.createElement('div');
      meta.className = 'meta';
      meta.textContent =
        [(d.countries || []).join('・'), fmtDate(d.created_at)]
          .filter(Boolean).join(' · ') || 'DRAFT';
      el.append(meta);
      var h = document.createElement('h2');
      h.textContent = d.title || d.card_headline || 'Untitled';
      el.append(h);
      var p = document.createElement('p');
      p.style.whiteSpace = 'pre-wrap';
      p.textContent = d.body || '';
      el.append(p);
      var src = document.createElement('div');
      src.className = 'srclist';
      src.textContent = '元の確かめカード：' + (d.card_headline || '');
      el.append(src);
      sec.append(el);
    });
  }

  function hideDrafts() {
    var sec = document.getElementById('artdrafts');
    if (sec) sec.hidden = true;
    var btn = document.getElementById('drafttab');
    if (btn) btn.classList.remove('active');
  }

  function loadDrafts() {
    fetch('./data/article-drafts.json', { cache: 'no-store' })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (raw) {
        drafts = Array.isArray(raw) ? raw : raw.drafts || [];
        var sec = document.getElementById('artdrafts');
        if (sec && !sec.hidden) showDrafts();
      })
      .catch(function () {
        drafts = [];
        var sec = document.getElementById('artdrafts');
        if (sec && !sec.hidden) showDrafts();
      });
  }

  function addTab() {
    var tabs = document.querySelector('.tabs');
    if (!tabs || document.getElementById('drafttab')) return;
    var b = document.createElement('button');
    b.id = 'drafttab';
    b.type = 'button';
    b.textContent = '記事の下書き';
    b.addEventListener('click', function () {
      tabs.querySelectorAll('button').forEach(function (x) {
        x.classList.remove('active');
      });
      b.classList.add('active');
      showDrafts();
    });
    tabs.appendChild(b);
    // 既存タブが押されたら、このタブの表示を消す
    tabs.querySelectorAll('button').forEach(function (x) {
      if (x !== b) x.addEventListener('click', hideDrafts);
    });
  }

  addTab();
  ensureSection();
  loadDrafts();
})();
