// Shared behaviour for every page.
(function () {
  // Light/dark toggle (Bootstrap colour modes)
  var btn = document.getElementById('themeToggle');
  if (btn) btn.addEventListener('click', function () {
    var next = document.documentElement.getAttribute('data-bs-theme') === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-bs-theme', next);
    try { localStorage.setItem('theme', next); } catch (e) {}
  });

  // <select data-autosubmit>: submit its form when it changes
  document.addEventListener('change', function (e) {
    if (e.target.hasAttribute && e.target.hasAttribute('data-autosubmit') && e.target.form) e.target.form.submit();
  });

  // Artwork that fails to load: <img data-hide-on-error> disappears,
  // <img data-fallback-class="…"> becomes a placeholder with those classes.
  // (Error events don't bubble, so this listens in the capture phase.)
  document.addEventListener('error', function (e) {
    var el = e.target;
    if (!el || el.tagName !== 'IMG') return;
    if (el.hasAttribute('data-hide-on-error')) el.remove();
    else if (el.hasAttribute('data-fallback-class')) {
      var s = document.createElement('span'); s.className = el.getAttribute('data-fallback-class'); el.replaceWith(s);
    }
  }, true);

  // <form data-confirm="Are you sure?"> or <button data-confirm="…"> — ask before submitting
  document.addEventListener('submit', function (e) {
    var msg = (e.submitter && e.submitter.getAttribute('data-confirm')) || e.target.getAttribute('data-confirm');
    if (msg && !window.confirm(msg)) e.preventDefault();
  });

  // Red count on "Gaps" in the menu: stations silent or off air right now.
  // The Gaps page has its own live connection and sets it from there.
  var badge = document.getElementById('gapsBadge');
  window.setGapsBadge = function (n) {
    if (!badge) return;
    badge.textContent = n;
    badge.hidden = !n;
  };
  if (badge && !document.getElementById('liveList')) {
    var poll = function () {
      if (document.hidden) return;
      fetch('/api/live', {headers: {'Accept': 'application/json'}})
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) { if (d && d.ok) window.setGapsBadge((d.items || []).length); })
        .catch(function () {});
    };
    poll();
    setInterval(poll, 30000);
    document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });
  }

  // Enable Bootstrap tooltips
  document.querySelectorAll('[data-bs-toggle="tooltip"]').forEach(function (el) {
    new bootstrap.Tooltip(el);
  });
})();

window.csrfToken = function () {
  var m = document.querySelector('meta[name="csrf-token"]');
  return m ? m.content : '';
};
