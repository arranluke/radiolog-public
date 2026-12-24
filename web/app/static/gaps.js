/* Gaps page: live "Right now" panel.
 * Server-Sent Events from /api/live/stream — the recorder publishes each
 * change the moment it happens, so stations appear here within seconds of
 * going silent or off air, and disappear as soon as audio returns. */
(function () {
  'use strict';
  var list = document.getElementById('liveList');
  if (!list || !window.EventSource) return;

  var dot = document.getElementById('liveDot'), text = document.getElementById('liveText');
  var warn = document.getElementById('liveWarning'), count = document.getElementById('liveCount');
  var refresh = document.getElementById('liveRefresh');
  var baseTitle = document.title, items = [], fmtCache = {};

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function clock(iso, tz) {
    var f = fmtCache[tz] || (fmtCache[tz] = new Intl.DateTimeFormat('en-GB',
      {timeZone: tz, hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false, timeZoneName: 'short'}));
    return f.format(new Date(iso));
  }
  function forHowLong(iso) {
    var s = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
    if (s < 60) return s + 's';
    if (s < 3600) return Math.floor(s / 60) + 'm ' + String(s % 60).padStart(2, '0') + 's';
    return Math.floor(s / 3600) + 'h ' + String(Math.floor(s % 3600 / 60)).padStart(2, '0') + 'm';
  }
  function setState(cls, label) { dot.className = 'status-dot ' + cls; text.textContent = label; }

  function render() {
    if (count) {
      count.textContent = items.length;
      count.classList.toggle('text-danger', items.length > 0);
    }
    document.title = (items.length ? '(' + items.length + ') ' : '') + baseTitle;
    if (window.setGapsBadge) window.setGapsBadge(items.length);
    if (!items.length) {
      list.innerHTML = '<div class="list-group-item d-flex align-items-center gap-2 text-success">' +
        '<i class="bi bi-check-circle-fill"></i>Every recording station is on air and has sound.</div>';
      return;
    }
    list.innerHTML = items.map(function (it) {
      var off = it.kind === 'offair';
      return '<div class="list-group-item d-flex flex-wrap align-items-center gap-2">' +
        '<span class="badge ' + (off ? 'text-bg-dark' : 'text-bg-danger') + '" style="min-width:5rem">' + (off ? 'Off air' : 'Silent') + '</span>' +
        '<span class="fw-semibold">' + esc(it.label) + '</span>' +
        '<span class="small text-body-secondary">' + (off ? 'no audio since ' : 'since ') + esc(it.since_local || clock(it.since, it.tz)) + '</span>' +
        '<span class="ms-auto fw-semibold" data-since="' + esc(it.since) + '">' + forHowLong(it.since) + '</span>' +
        '<a class="btn btn-sm ' + (off ? 'btn-outline-secondary' : 'btn-outline-primary') + '" href="' + esc(it.player_url) + '">' +
        (off ? '<i class="bi bi-clock-history"></i> Timeline' : '<i class="bi bi-play-fill"></i> Listen') + '</a></div>';
    }).join('');
  }

  // Durations tick every second without waiting for the server
  setInterval(function () {
    list.querySelectorAll('[data-since]').forEach(function (el) { el.textContent = forHowLong(el.dataset.since); });
  }, 1000);

  var es = new EventSource('/api/live/stream');
  es.onmessage = function (e) {
    var d;
    try { d = JSON.parse(e.data); } catch (err) { return; }
    if (!d.ok) {
      setState('bg-warning', 'Live status unavailable');
      warn.hidden = false; warn.textContent = d.message || 'Live status is unavailable.';
      return;
    }
    items = d.items || [];
    render();
    if (d.recorder_alive) {
      setState('bg-success', 'Live');
      warn.hidden = true;
    } else {
      setState('bg-warning', 'Recorder not reporting');
      warn.hidden = false;
      warn.textContent = "The recorder isn't reporting, so this may be out of date. Check the recorder container.";
    }
    if (d.event && (d.event.type === 'silence_start' || d.event.type === 'silence_end')) refresh.hidden = false;
  };
  es.onerror = function () {
    if (es.readyState === EventSource.CLOSED) {
      // Not a network blip (e.g. signed out) — reload to sort it out
      setState('bg-danger', 'Disconnected');
      setTimeout(function () { location.reload(); }, 10000);
    } else {
      setState('bg-secondary', 'Reconnecting…');
    }
  };
  document.getElementById('liveRefreshLink').addEventListener('click', function (e) {
    e.preventDefault(); location.reload();
  });
})();
