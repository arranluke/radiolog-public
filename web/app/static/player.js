/* Player: 24-hour timeline, playback, track history, silences and clips.
 *
 * Ported from the old index.php with these fixes:
 *  - no random ?cb= on audio URLs, so finished hours are cached by the browser
 *  - day filtering uses the station's timezone (was UTC in several places,
 *    which dropped tracks/silences for stations like KIIS or Z100)
 *  - timeline mouse/wheel handlers are bound once (they stacked up on every
 *    zoom, making zoom speed up and drag misbehave)
 *  - track titles and artwork URLs are escaped (they come from third-party
 *    streams and were inserted as raw HTML)
 *  - "today" refreshes itself every minute, and the hour being recorded
 *    reloads at its end instead of stopping
 */
(function () {
  'use strict';

  // ── Station picker: default the date to the chosen station's own "today" ──
  (function () {
    var stationSel = document.getElementById('stationSel');
    var dateSel = document.getElementById('dateSel');
    if (!stationSel || !dateSel) return;
    var touched = false;
    dateSel.addEventListener('input', function () { touched = true; });
    stationSel.addEventListener('change', function () {
      if (touched || !stationSel.value) return;
      fetch('/api/timezone?station=' + encodeURIComponent(stationSel.value))
        .then(function (r) { return r.json(); })
        .then(function (js) {
          if (touched || !js.timezone) return;
          dateSel.value = new Intl.DateTimeFormat('en-CA', {
            timeZone: js.timezone, year: 'numeric', month: '2-digit', day: '2-digit'
          }).format(new Date());
        }).catch(function () {});
    });
  })();

  var dataEl = document.getElementById('playerData');
  if (!dataEl) return;
  var CFG = JSON.parse(dataEl.textContent);
  var STATION = CFG.station, DATE = CFG.date, STATION_TZ = CFG.tz;
  var STATION_LABEL = (function () {
    var opt = document.querySelector('#stationSel option[value="' + STATION.replace(/"/g, '') + '"]');
    return opt ? opt.textContent.replace(/ \(not recording\)$/, '').trim() : STATION;
  })();
  var DAY_TZ_OFFSET_MIN = CFG.tzOffsetMin;
  var DAY_SECS = 86400, GAP_TOLERANCE_SEC = 3;
  // Track history: how many to a page (remembered in this browser)
  var NP_SIZES = [10, 25, 50, 100], NP_PER = 10;
  try { if (NP_SIZES.indexOf(+localStorage.getItem('npPer')) !== -1) NP_PER = +localStorage.getItem('npPer'); } catch (e) {}

  var segments = [], silenceEvs = [], renderSegs = [];
  var NP_ALL = [], NP_SORTED = [], npPage = 1;
  var activeRec = null, activeStartMs = 0, pxPerSec = 260 / 3600, zoomTimer = null;
  // Zoom runs from the whole day on screen (60 px an hour) to 4 px a second
  // (14,400 px an hour). The slider is logarithmic so each step feels alike.
  var ZOOM_MIN = 60, ZOOM_MAX = 14400;
  function sliderToZoom(v) { return ZOOM_MIN * Math.pow(ZOOM_MAX / ZOOM_MIN, v / 1000); }
  function zoomToSlider(z) { return Math.round(1000 * Math.log(z / ZOOM_MIN) / Math.log(ZOOM_MAX / ZOOM_MIN)); }
  var errorRetries = 0, lastPos = 0;

  var $ = function (id) { return document.getElementById(id); };
  var audio = $('audioPlayer');
  // A second player that loads the next file while this one finishes, so the
  // move from one file to the next doesn't wait for the network.
  var spare = new Audio();
  spare.preload = 'auto';
  var pad2 = function (n) { return String(n).padStart(2, '0'); };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function safeImg(url) { return /^https:\/\//i.test(url || '') ? url : ''; }

  // ── Time helpers (everything displayed in the station's own timezone) ──────
  var fmtHMS = new Intl.DateTimeFormat('en-GB', {timeZone: STATION_TZ, hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false});
  var fmtHMSTZ = new Intl.DateTimeFormat('en-GB', {timeZone: STATION_TZ, hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false, timeZoneName: 'short'});
  var fmtHour = new Intl.DateTimeFormat('en-GB', {timeZone: STATION_TZ, hour: '2-digit', hour12: false});
  var fmtDate = new Intl.DateTimeFormat('en-CA', {timeZone: STATION_TZ, year: 'numeric', month: '2-digit', day: '2-digit'});
  var stationToday = function () { return fmtDate.format(new Date()); };
  var isToday = function () { return DATE === stationToday(); };

  function parseISO(s) { if (!s) return null; var d = new Date(s); return isNaN(d) ? null : d; }
  // Station-local midnight for DATE, as epoch ms (offset resolved server-side, DST-correct)
  function dayStartMs() { return new Date(DATE + 'T00:00:00Z').getTime() - DAY_TZ_OFFSET_MIN * 60000; }
  function fmtTime(iso) { var d = parseISO(iso); return d ? fmtHMS.format(d) : '—'; }
  function fmtWallSec(sec) { return fmtHMS.format(new Date(dayStartMs() + sec * 1000)); }
  function nowWallSec() { return (Date.now() - dayStartMs()) / 1000; }
  function secondsToHMS(sec) {
    sec = Math.max(0, Math.floor(sec));
    return pad2(Math.floor(sec / 3600)) + ':' + pad2(Math.floor((sec % 3600) / 60)) + ':' + pad2(sec % 60);
  }
  function hmsToSeconds(hms) {
    var raw = (hms || '').trim();
    if (!raw) return null;
    if (/^\d+(\.\d+)?$/.test(raw)) return Math.max(0, parseFloat(raw));
    var parts = raw.split(':');
    if (parts.some(function (p) { return !/^\d{1,2}$/.test(p.trim()); })) return null;
    var h = 0, m = 0, s = 0;
    if (parts.length === 3) { h = +parts[0]; m = +parts[1]; s = +parts[2]; }
    else if (parts.length === 2) { m = +parts[0]; s = +parts[1]; }
    else return null;
    if (m > 59 || s > 59) return null;
    return h * 3600 + m * 60 + s;
  }
  var secToX = function (sec) { return Math.round(sec * pxPerSec); };
  var xToSec = function (x) { return x / pxPerSec; };
  function currentWallSec() { return (activeStartMs - dayStartMs()) / 1000 + (audio.currentTime || 0); }

  var toast = $('toast') ? bootstrap.Toast.getOrCreateInstance($('toast')) : null;
  function showToast(msg) { if (!toast) return; $('toastBody').textContent = msg; toast.show(); }

  function tickClock() {
    var el = $('clockDisplay'); if (!el) return;
    var p = fmtHMSTZ.formatToParts(new Date());
    var get = function (t) { var x = p.find(function (q) { return q.type === t; }); return x ? x.value : ''; };
    el.textContent = get('hour') + ':' + get('minute') + ':' + get('second') + ' ' + get('timeZoneName');
  }
  setInterval(tickClock, 1000); tickClock();

  // ── Data ────────────────────────────────────────────────────────────────────
  function fetchJSON(url) {
    return fetch(url, {headers: {'Accept': 'application/json'}}).then(function (r) {
      if (r.status === 401) { location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search); }
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    });
  }
  var q = 'station=' + encodeURIComponent(STATION) + '&date=' + encodeURIComponent(DATE);

  function loadAll() {
    var loads = [fetchJSON('/api/playlist?' + q), fetchJSON('/api/silence?' + q)];
    return Promise.all(loads)
      .then(function (res) {
        segments = (Array.isArray(res[0]) ? res[0] : []).sort(function (a, b) { return a.start_iso.localeCompare(b.start_iso); });
        silenceEvs = Array.isArray(res[1]) ? res[1] : [];
        $('tlError').hidden = true;
        if (activeRec) {  // keep the playing segment's state (recording → final) current
          var fresh = segments.find(function (s) { return s.rel === activeRec.rel; });
          if (fresh) {
            activeRec.state = fresh.state;
            if (fresh.duration) activeRec.duration = fresh.duration;
          }
        }
      })
      .catch(function (e) {
        $('tlError').hidden = false;
        $('tlError').textContent = "Couldn't load this day's recordings (" + e.message + '). Reload the page to try again.';
      });
  }

  // End of a segment: its own duration if known, else the next segment's start
  function segEndMs(i, cap) {
    var s = segments[i], st = parseISO(s.start_iso).getTime();
    var next = i + 1 < segments.length ? parseISO(segments[i + 1].start_iso).getTime() : null;
    var end = s.duration ? st + s.duration * 1000 : (next || cap);
    if (next) end = Math.min(end, next);
    return Math.min(end, cap);
  }

  function buildRenderSegments() {
    var ds = dayStartMs();
    var cap = isToday() ? Date.now() - 2000 : ds + DAY_SECS * 1000;
    var out = [], cursor = ds;
    segments.forEach(function (seg, i) {
      var st = parseISO(seg.start_iso); if (!st) return;
      var startMs = st.getTime(), endMs = segEndMs(i, cap);
      if (endMs <= startMs) return;
      if (startMs > cursor && (startMs - cursor) / 1000 > GAP_TOLERANCE_SEC) {
        out.push({type: 'missing', startSec: (cursor - ds) / 1000, endSec: (startMs - ds) / 1000});
      } else if (startMs > cursor && out.length && out[out.length - 1].type !== 'missing') {
        // A file starting a moment after the last one ended (the hour change):
        // draw them as one continuous bar.
        out[out.length - 1].endSec = (startMs - ds) / 1000;
      }
      // Silences overlapping this segment (by time, not by UTC date string)
      var sil = silenceEvs.filter(function (ev) {
        var s = parseISO(ev.start), e = parseISO(ev.end) || new Date(Math.min(Date.now(), cap));
        return s && s.getTime() < endMs && e.getTime() > startMs;
      });
      var c = startMs;
      sil.forEach(function (ev) {
        var s = Math.max(parseISO(ev.start).getTime(), startMs);
        var e = Math.min((parseISO(ev.end) || new Date(cap)).getTime(), endMs);
        if (s > c) out.push({type: 'rec', seg: seg, startSec: (c - ds) / 1000, endSec: (s - ds) / 1000});
        out.push({type: 'silence', ev: ev, startSec: (s - ds) / 1000, endSec: (e - ds) / 1000});
        c = Math.max(c, e);
      });
      if (c < endMs) out.push({type: 'rec', seg: seg, startSec: (c - ds) / 1000, endSec: (endMs - ds) / 1000});
      cursor = Math.max(cursor, endMs);
    });
    var dayEnd = isToday() ? Math.min(cap, ds + DAY_SECS * 1000) : ds + DAY_SECS * 1000;
    if (cursor < dayEnd) out.push({type: 'missing', startSec: (cursor - ds) / 1000, endSec: (dayEnd - ds) / 1000});
    return out;
  }


  // ── Timeline ────────────────────────────────────────────────────────────────
  function renderTimeline() {
    var canvas = $('timelineCanvas'), track = $('trackBar'), labels = $('hourLabels');
    canvas.style.width = secToX(DAY_SECS) + 'px';
    labels.innerHTML = '';
    // Hour marks, plus minute marks once zoomed in far enough to read them
    var pxPerMin = pxPerSec * 60, stepMin = 60;
    [30, 15, 10, 5, 2, 1].forEach(function (m) { if (m * pxPerMin >= 70) stepMin = m; });
    var frag = document.createDocumentFragment();
    for (var m = 0; m <= 24 * 60; m += stepMin) {
      var x = secToX(m * 60), onHour = m % 60 === 0;
      var at = new Date(dayStartMs() + m * 60000);
      var tick = document.createElement('div');
      tick.className = 'hour-tick' + (onHour ? '' : ' minute-tick');
      tick.textContent = onHour && stepMin === 60 ? fmtHour.format(at) : fmtHMS.format(at).slice(0, 5);
      tick.style.left = x + 'px';
      frag.appendChild(tick);
      if (m > 0 && m < 24 * 60) {
        var line = document.createElement('div');
        line.className = 'hour-tick-line' + (onHour ? '' : ' minute-tick-line'); line.style.left = x + 'px';
        frag.appendChild(line);
      }
    }
    labels.appendChild(frag);
    track.innerHTML = '';
    renderSegs = buildRenderSegments();
    renderSegs.forEach(function (rs, idx) {
      var x = secToX(rs.startSec), w = Math.max(1, secToX(rs.endSec) - x);
      var div = document.createElement('div');
      div.className = 'seg seg-' + rs.type;
      div.style.left = x + 'px'; div.style.width = w + 'px';
      div.dataset.idx = idx;
      track.appendChild(div);
    });
    updatePlayhead();
  }

  // Bound once — previously re-bound on every render.
  function setupTimelineInteraction() {
    var wrap = $('timelineWrap'), track = $('trackBar'), tip = $('tlTooltip');
    track.addEventListener('click', function (e) {
      var el = e.target.closest('.seg'); if (!el) return;
      var rs = renderSegs[+el.dataset.idx]; if (!rs) return;
      var rect = $('timelineCanvas').getBoundingClientRect();
      var clickSec = xToSec(e.clientX - rect.left);
      if (rs.type === 'rec') {
        var segSec = (parseISO(rs.seg.start_iso).getTime() - dayStartMs()) / 1000;
        loadRecording(rs.seg, Math.max(0, clickSec - segSec), clickSec);
      } else if (rs.type === 'silence') {
        clipAroundEvent(parseISO(rs.ev.start), parseISO(rs.ev.end) || new Date(), 'silence');
      }
    });
    track.addEventListener('mousemove', function (e) {
      var rect = $('timelineCanvas').getBoundingClientRect();
      var sec = Math.max(0, Math.min(DAY_SECS - 1, xToSec(e.clientX - rect.left)));
      var rs = renderSegs.find(function (r) { return sec >= r.startSec && sec < r.endSec; });
      var tag = '';
      if (!rs || rs.type === 'missing') tag = sec > nowWallSec() ? ', not recorded yet' : ', no recording';
      else if (rs.type === 'silence') tag = ', silence';
      tip.textContent = fmtWallSec(sec) + tag;
      tip.style.display = 'block';
      tip.style.left = (e.clientX + 12) + 'px'; tip.style.top = (e.clientY - 30) + 'px';
    });
    track.addEventListener('mouseleave', function () { tip.style.display = 'none'; });

    var down = false, startX = 0, startScroll = 0, moved = false;
    wrap.addEventListener('mousedown', function (e) { down = true; moved = false; startX = e.pageX; startScroll = wrap.scrollLeft; });
    window.addEventListener('mouseup', function () { down = false; wrap.classList.remove('dragging'); });
    wrap.addEventListener('mousemove', function (e) {
      if (!down) return;
      var dx = e.pageX - startX;
      if (Math.abs(dx) > 3) { moved = true; wrap.classList.add('dragging'); }
      if (moved) { e.preventDefault(); wrap.scrollLeft = startScroll - dx; }
    });
    // Don't treat the end of a drag as a click on a segment
    wrap.addEventListener('click', function (e) { if (moved) { e.stopPropagation(); moved = false; } }, true);

    var slider = $('zoomSlider');
    wrap.addEventListener('wheel', function (e) {
      if (!e.ctrlKey) return;
      e.preventDefault();
      var z = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, pxPerSec * 3600 * Math.exp(-e.deltaY * 0.002)));
      slider.value = zoomToSlider(z);
      applyZoom(z, e.clientX);
    }, {passive: false});
    slider.value = zoomToSlider(pxPerSec * 3600);
    slider.addEventListener('input', function () { applyZoom(sliderToZoom(+slider.value)); });
  }

  // Zoom, keeping the point under the cursor (or the centre) in place
  function applyZoom(pxPerHour, anchorClientX) {
    clearTimeout(zoomTimer);
    zoomTimer = setTimeout(function () {
      var wrap = $('timelineWrap'), rect = wrap.getBoundingClientRect();
      var ax = anchorClientX != null ? anchorClientX - rect.left : wrap.clientWidth / 2;
      var anchorSec = xToSec(wrap.scrollLeft + ax);
      pxPerSec = pxPerHour / 3600;
      renderTimeline();
      wrap.scrollLeft = Math.max(0, secToX(anchorSec) - ax);
    }, 40);
  }

  function updatePlayhead() {
    var ph = $('playhead');
    if (!activeRec) { ph.style.display = 'none'; return; }
    ph.style.display = 'block';
    ph.style.left = secToX(currentWallSec()) + 'px';
  }

  function scrollToSec(sec) {
    var wrap = $('timelineWrap');
    wrap.scrollLeft = Math.max(0, secToX(sec) - wrap.clientWidth / 2);
  }

  // ── Lookup ──────────────────────────────────────────────────────────────────
  function findRecordingForTime(d) {
    if (!d) return null;
    var ts = d.getTime();
    for (var i = 0; i < segments.length; i++) {
      var st = parseISO(segments[i].start_iso).getTime();
      // real end if known (so gaps report "no recording"), else up to now
      if (ts >= st && ts < segEndMs(i, Date.now() + 60000)) return segments[i];
    }
    return null;
  }
  // The file to play after rec, and where in it to start: files can overlap
  // (older recordings repeat a few seconds around each hour), so skip
  // whatever was already heard rather than play it twice.
  function nextPlayable(rec) {
    var i = segments.findIndex(function (s) { return s.rel === rec.rel; });
    if (i === -1) return null;
    var dur = rec.duration || (rec === activeRec && isFinite(audio.duration) ? audio.duration : 0);
    var curEnd = parseISO(rec.start_iso).getTime() + dur * 1000;
    for (var j = i + 1; j < segments.length; j++) {
      var s = segments[j], st = parseISO(s.start_iso).getTime();
      var en = s.duration ? st + s.duration * 1000 : Infinity;
      if (en > curEnd + 1000) return {rec: s, offset: Math.max(0, (curEnd - st) / 1000)};
    }
    return null;
  }
  function resetSpare() {
    spare.pause();
    if (spare.getAttribute('src')) { spare.removeAttribute('src'); spare.load(); }
    spare.dataset.rel = '';
  }
  function preloadNext() {
    if (!activeRec || live || activeRec.state === 'recording' || !isFinite(audio.duration)) return;
    if (audio.duration - audio.currentTime > 20) return;
    var nx = nextPlayable(activeRec);
    if (!nx || spare.dataset.rel === nx.rec.rel) return;
    preload(nx);
  }
  function preload(nx) {
    spare.dataset.rel = nx.rec.rel;
    spare.dataset.offset = nx.offset;
    spare.src = audioUrl(nx.rec);
    spare.load();
    spare.addEventListener('loadedmetadata', function () {
      if (nx.offset > 0) spare.currentTime = nx.offset;
    }, {once: true});
  }
  // Play the preloaded next file in place of the one that just ended.
  function swapToSpare(nx) {
    stopLive();
    var old = audio;
    audio = spare; spare = old;
    audio.volume = old.volume; audio.muted = old.muted; audio.playbackRate = old.playbackRate;
    activeRec = nx.rec;
    activeStartMs = parseISO(nx.rec.start_iso).getTime();
    errorRetries = 0;
    $('liveBadge').hidden = nx.rec.state !== 'recording';
    var started = audio.play();
    if (started && started.catch) started.catch(function () {
      // Not allowed to start a player the listener never pressed play on
      // (iPhone can refuse): carry on with the old one instead.
      if (audio !== nx.player) return;
      var mine = audio; audio = old; spare = mine;
      resetSpare();
      activeRec = null;
      loadRecording(nx.rec, nx.offset);
    });
    nx.player = audio;
    resetSpare();
    lastMetaKey = null;
    updateMediaSession(null);
    validateClipUI();
    updatePlayhead(); updatePlayerTime();
  }

  function adjacent(rec, dir) {
    var i = segments.findIndex(function (s) { return s.rel === rec.rel; });
    return i === -1 ? null : (segments[i + dir] || null);
  }
  function jumpTo(d) {
    if (!d) { showToast("That time couldn't be read"); return; }
    var rec = findRecordingForTime(d);
    if (!rec) { showToast('No recording at that time'); return; }
    loadRecording(rec, Math.max(0, (d - parseISO(rec.start_iso)) / 1000), (d - dayStartMs()) / 1000);
  }

  // ── Playback ────────────────────────────────────────────────────────────────
  function audioUrl(rec) {
    var url = '/recordings/' + rec.rel.split('/').map(encodeURIComponent).join('/');
    // The hour being recorded keeps growing; make sure we fetch the latest.
    return rec.state === 'recording' ? url + '?t=' + Date.now() : url;
  }

  // ── The hour being recorded, streamed in pieces ─────────────────────────────
  // A file that is still being written has no index, so a browser given its
  // URL reads all of it before it will play: tens of MB late in the hour,
  // and it can give up part-way. Instead, fetch the header, then only the
  // 4-second fragments from the listener's position on, and keep fetching
  // new ones as they're recorded, so playback follows the station live.
  // Browsers without Media Source (iPhone) and older files whose header
  // lacks the AAC settings play the plain way.
  var AAC_TYPE = 'audio/mp4; codecs="mp4a.40.2"';
  var CHUNK = 512 * 1024, AHEAD_SEC = 60;
  var liveBroken = {};   // rel → true once streaming it failed
  var live = null;

  function canStreamLive(rec) {
    return rec.state === 'recording' && !liveBroken[rec.rel] && window.MediaSource &&
      MediaSource.isTypeSupported && MediaSource.isTypeSupported(AAC_TYPE);
  }
  function u32(b, o) { return ((b[o] << 24) | (b[o + 1] << 16) | (b[o + 2] << 8) | b[o + 3]) >>> 0; }
  function boxType(b, o) { return String.fromCharCode(b[o + 4], b[o + 5], b[o + 6], b[o + 7]); }
  // Offset of the first fragment (a moof box starting with mfhd), or -1
  function findMoof(b) {
    for (var i = 4; i + 12 <= b.length; i++) {
      if (b[i] === 0x6D && b[i + 1] === 0x6F && b[i + 2] === 0x6F && b[i + 3] === 0x66 &&
          boxType(b, i + 4) === 'mfhd') return i - 4;
    }
    return -1;
  }
  // Does the header's esds box hold the AAC settings (descriptor tag 5)?
  function hasAudioConfig(b) {
    var i = -1;
    for (var k = 0; k + 4 <= b.length; k++) {
      if (b[k] === 0x65 && b[k + 1] === 0x73 && b[k + 2] === 0x64 && b[k + 3] === 0x73) { i = k; break; }
    }
    if (i < 0) return false;
    var p = i + 8;
    function desc() {
      var tag = b[p++], n = 0, c;
      do { c = b[p++]; n = (n << 7) | (c & 0x7F); } while (c & 0x80 && p < b.length);
      return {tag: tag, len: n};
    }
    if (desc().tag !== 3) return false;
    var flags = b[p + 2]; p += 3;
    p += (flags & 0x80 ? 2 : 0) + (flags & 0x20 ? 2 : 0);
    if (flags & 0x40) p += 1 + b[p];
    if (desc().tag !== 4) return false;
    p += 13;
    var d = desc();
    return d.tag === 5 && d.len >= 2;
  }
  function fetchRange(rec, start, end) {
    var url = '/recordings/' + rec.rel.split('/').map(encodeURIComponent).join('/') + '?t=' + Date.now();
    return fetch(url, {headers: {Range: 'bytes=' + start + '-' + end}, cache: 'no-store'}).then(function (r) {
      var m = /\/(\d+)\s*$/.exec(r.headers.get('Content-Range') || '');
      var total = m ? +m[1] : null;
      if (r.status === 416) return {bytes: new Uint8Array(0), total: total};
      if (r.status !== 206) throw new Error('HTTP ' + r.status);
      return r.arrayBuffer().then(function (buf) { return {bytes: new Uint8Array(buf), total: total}; });
    });
  }

  function LiveStream(el, rec) {
    this.el = el; this.rec = rec; this.dead = false; this.gen = 0; this.busy = false;
    this.ms = new MediaSource();
    this.url = URL.createObjectURL(this.ms);
    el.src = this.url;
  }
  LiveStream.prototype.close = function () {
    this.dead = true;
    clearInterval(this.timer);
    URL.revokeObjectURL(this.url);
  };
  LiveStream.prototype.fail = function (e) {
    if (this.dead) return;
    if (this.onfail) this.onfail(e);
  };
  LiveStream.prototype.append = function (bytes) {
    var sb = this.sb, self = this;
    return new Promise(function (res, rej) {
      if (self.dead) { rej(new Error('closed')); return; }
      var done = function () { off(); res(); };
      var bad = function () { off(); rej(new Error('append failed')); };
      var off = function () { sb.removeEventListener('updateend', done); sb.removeEventListener('error', bad); };
      sb.addEventListener('updateend', done); sb.addEventListener('error', bad);
      try { sb.appendBuffer(bytes); } catch (e) { off(); rej(e); }
    });
  };
  LiveStream.prototype.removeAll = function () {
    var sb = this.sb, self = this;
    return new Promise(function (res, rej) {
      if (self.dead) { rej(new Error('closed')); return; }
      if (sb.updating) {
        sb.addEventListener('updateend', function () { self.removeAll().then(res, rej); }, {once: true});
        return;
      }
      var b = sb.buffered;
      if (!b.length) { res(); return; }
      sb.addEventListener('updateend', function () { res(); }, {once: true});
      try { sb.remove(0, b.end(b.length - 1) + 1); } catch (e) { rej(e); }
    });
  };
  // Seconds of audio recorded so far, from the file's size
  LiveStream.prototype.edgeSec = function () { return (this.total - this.dataStart) / this.bps; };
  LiveStream.prototype.bufferedAhead = function () {
    var b = this.sb.buffered, t = this.el.currentTime;
    for (var i = 0; i < b.length; i++) if (t >= b.start(i) - 0.5 && t <= b.end(i)) return b.end(i) - t;
    return 0;
  };
  LiveStream.prototype.start = function () {
    var self = this;
    return new Promise(function (res) { self.ms.addEventListener('sourceopen', res, {once: true}); })
      .then(function () { return fetchRange(self.rec, 0, 131071); })
      .then(function (r) {
        var b = r.bytes, o = findMoof(b);
        if (o <= 0 || !r.total) throw new Error('no fragment in the first 128 kB');
        if (!hasAudioConfig(b.subarray(0, o))) throw new Error('header has no AAC settings');
        self.dataStart = o; self.total = r.total;
        var elapsed = Math.max(5, (Date.now() - parseISO(self.rec.start_iso).getTime()) / 1000);
        self.bps = Math.max(2000, (r.total - o) / elapsed);
        self.sb = self.ms.addSourceBuffer(AAC_TYPE);
        return self.append(b.slice(0, o));
      })
      .then(function () {
        self.el.addEventListener('seeking', function () {
          if (self.dead || self.seekingInternally || self.bufferedAhead() > 0) return;
          self.seekTo(self.el.currentTime).catch(function (e) { self.fail(e); });
        });
        self.timer = setInterval(function () { self.pump(); }, 2000);
        // To the latest place asked for: it may have changed while loading
        var go = function () {
          var t = self.want;
          return self.seekTo(t).then(function () { if (self.want !== t && !self.dead) return go(); });
        };
        return go();
      });
  };
  // Start the stream at t seconds into the file: fetch from a fragment a
  // little before t (the file's size per second places it closely enough).
  LiveStream.prototype.seekTo = function (t) {
    var self = this, gen = ++this.gen;
    t = Math.max(0, Math.min(t, this.edgeSec() - 8));
    var from = Math.max(this.dataStart, Math.floor(this.dataStart + (t - 12) * this.bps));
    return fetchRange(this.rec, from, from + 262143).then(function (r) {
      if (gen !== self.gen || self.dead) return;
      if (r.total) self.total = r.total;
      var i = findMoof(r.bytes);
      if (i < 0) throw new Error('no fragment near ' + Math.round(t) + 's');
      self.next = from + i;
      self.ended = false;
      return self.removeAll().then(function () { return self.fill(gen, true); }).then(function () {
        if (gen !== self.gen || self.dead) return;
        var b = self.sb.buffered;
        if (b.length && t < b.start(0)) t = b.start(0);
        self.seekingInternally = true;
        self.el.currentTime = t;
        self.seekingInternally = false;
      });
    });
  };
  // Fetch and append the next whole fragments. At the end of what's been
  // recorded there's nothing yet: try again on the next tick.
  LiveStream.prototype.fill = function (gen, force) {
    var self = this;
    if (self.dead || gen !== self.gen || self.ended || (self.busy && !force)) return Promise.resolve();
    self.busy = true;
    return fetchRange(self.rec, self.next, self.next + CHUNK - 1).then(function (r) {
      if (gen !== self.gen || self.dead) return;
      // A file being recorded only grows. Smaller than what we've already
      // had: it was finished and rewritten, so our place in it means nothing.
      if (r.total && r.total < Math.max(self.total, self.next)) { self.finish(true); return; }
      if (r.total) self.total = r.total;
      // Take whole fragments only: a header (moof) with its audio (mdat).
      // Given a header alone, the browser would use whatever is appended
      // next as its audio, which after a seek is from somewhere else.
      var b = r.bytes, o = 0, at = 0;
      while (at + 8 <= b.length) {
        var size = u32(b, at), type = boxType(b, at);
        if (type !== 'moof' && type !== 'mdat') {
          // mfra: the writer closed the file, and we have all of it. Anything
          // else: it was rewritten, and there may be more that we don't have.
          if (!at) { self.finish(type !== 'mfra'); return; }
          break;
        }
        if (size < 8 || at + size > b.length) break;
        at += size;
        if (type === 'mdat') o = at;
      }
      if (!o) {
        if (b.length >= CHUNK) throw new Error('fragment larger than ' + CHUNK + ' bytes');
        return;   // the live edge: nothing new yet
      }
      self.next += o;
      return self.append(b.subarray(0, o));
    }).then(function () {
      if (gen === self.gen) self.busy = false;     // else a newer seek is filling
    }, function (e) {
      if (gen !== self.gen) return;
      self.busy = false;
      throw e;
    });
  };
  // Nothing more can be streamed from this file. rewritten: it was replaced
  // by its finished version before we had read to the end of it.
  LiveStream.prototype.finish = function (rewritten) {
    this.ended = true;
    if (rewritten && this.onrewritten) this.onrewritten();
    if (this.ms.readyState === 'open' && !this.sb.updating) {
      try { this.ms.endOfStream(); } catch (e) {}
    }
  };
  LiveStream.prototype.pump = function () {
    var self = this;
    if (self.dead || self.busy || self.ended || self.sb.updating) return;
    // Let the seek bar and the skip buttons reach what's been recorded so far
    var b = self.sb.buffered, bufEnd = b.length ? b.end(b.length - 1) : 0;
    var d = Math.max(self.edgeSec(), bufEnd);
    if (self.ms.readyState === 'open' && (!isFinite(self.ms.duration) || d > self.ms.duration + 1)) {
      try { self.ms.duration = d; } catch (e) {}
    }
    // Drop what's long been played, so an hour doesn't pile up in memory
    var t = self.el.currentTime;
    if (b.length && t - b.start(0) > 180) {
      try { self.sb.remove(0, t - 120); } catch (e) {}
      return;
    }
    if (self.bufferedAhead() < AHEAD_SEC) {
      self.fill(self.gen).catch(function (e) { self.fail(e); });
    }
  };

  function stopLive() { if (live) { live.close(); live = null; } }
  function startLive(rec, seekSec) {
    var s = live = new LiveStream(audio, rec);
    s.want = seekSec || 0;
    // The hour ended and its file was replaced by the finished one. What's
    // buffered plays on; get the finished file ready to take over from there.
    s.onrewritten = function () {
      s.cut = true;
      loadAll().then(function () {
        var fresh = segments.find(function (x) { return x.rel === rec.rel; });
        if (live !== s || !fresh || fresh.state === 'recording') return;
        renderTimeline();
        var b = s.sb.buffered;
        var from = b.length ? b.end(b.length - 1) : 0;
        if (from && fresh.duration - from > 1.5) preload({rec: fresh, offset: from});
      });
    };
    var fallBack = function (e) {
      if (live !== s) return;
      console.warn('[player] streaming the live hour failed, loading the file instead:', e && e.message);
      liveBroken[rec.rel] = true;
      var pos = s.ready && audio.currentTime > 0 ? audio.currentTime : s.want;
      stopLive();
      activeRec = null;
      loadRecording(rec, pos);
    };
    s.onfail = fallBack;
    s.start().then(function () {
      if (live !== s) return;
      s.ready = true;
      audio.play().catch(function () {});
      updatePlayhead();
    }, fallBack);
  }

  function loadRecording(rec, seekSec, wallSec) {
    if (live && !live.ended && live.rec.rel === rec.rel && activeRec && activeRec.rel === rec.rel && seekSec != null) {
      var s = live;
      s.want = seekSec;
      if (s.ready) s.seekTo(seekSec).then(function () { audio.play().catch(function () {}); updatePlayhead(); },
                             function (e) { s.ready = false; s.fail(e); });
      scrollToSec(wallSec != null ? wallSec : (activeStartMs - dayStartMs()) / 1000 + seekSec);
      return;
    }
    if (!live && activeRec && activeRec.rel === rec.rel && seekSec != null && rec.state !== 'recording') {
      audio.currentTime = Math.max(0, seekSec);
      audio.play().catch(function () {});
      updatePlayhead();
      return;
    }
    resetSpare();
    stopLive();
    activeRec = rec;
    activeStartMs = parseISO(rec.start_iso).getTime();
    errorRetries = 0;
    $('liveBadge').hidden = rec.state !== 'recording';
    if (canStreamLive(rec)) {
      startLive(rec, seekSec);
      lastMetaKey = null;
      updateMediaSession(null);
      validateClipUI();
      scrollToSec(wallSec != null ? wallSec : (activeStartMs - dayStartMs()) / 1000);
      return;
    }
    audio.src = audioUrl(rec);
    audio.load();
    var applySeek = function () {
      var dur = isFinite(audio.duration) ? audio.duration : null;
      // Files the index doesn't know yet have no stored length: learn it now
      // and redraw, so the timeline stops guessing.
      if (dur && !rec.duration && rec.state !== 'recording') { rec.duration = dur; renderTimeline(); }
      if (seekSec != null) {
        // Never seek past the audio (that just ends playback immediately)
        audio.currentTime = dur && seekSec >= dur - 1 ? Math.max(0, dur - 30) : seekSec;
      }
      audio.play().catch(function () {});
      updatePlayhead();
    };
    if (audio.readyState >= 1) applySeek();
    else audio.addEventListener('loadedmetadata', applySeek, {once: true});
    lastMetaKey = null;
    updateMediaSession(null);
    validateClipUI();
    scrollToSec(wallSec != null ? wallSec : (activeStartMs - dayStartMs()) / 1000);
  }

  function onEnded() {
    var here = currentWallSec();
    // The file changed from recording to finished while it was playing: what
    // had been streamed of it has run out, so carry on in the finished file.
    if (live && activeRec) {
      finishLive(live, audio.currentTime, 0);
      return;
    }
    // Playing the hour that's still being recorded: fetch what's been added.
    if (activeRec && activeRec.state === 'recording') {
      loadAll().then(function () {
        renderTimeline();
        var nx = nextPlayable(activeRec);
        var pos = (Date.now() - activeStartMs) / 1000;
        if (nx) loadRecording(nx.rec, nx.offset);
        else if (pos - audio.currentTime > 3) { var rec = activeRec; activeRec = null; loadRecording(rec, audio.currentTime); }
        else setPlayIcon(false);
      });
      return;
    }
    var nx = nextPlayable(activeRec);
    if (!nx) return;
    if (spare.dataset.rel === nx.rec.rel && spare.readyState >= 2) swapToSpare(nx);
    else loadRecording(nx.rec, nx.offset, here);
  }

  function finishLive(s, pos, tries) {
    var rec = s.rec, ready = +spare.dataset.offset;
    if (spare.dataset.rel === rec.rel && spare.readyState >= 2 && Math.abs(ready - pos) < 2) {
      var full = segments.find(function (x) { return x.rel === rec.rel; });
      if (full) { swapToSpare({rec: full, offset: ready}); return; }
    }
    loadAll().then(function () {
      if (live !== s) return;                       // the listener moved on
      renderTimeline();
      var fresh = segments.find(function (x) { return x.rel === rec.rel; });
      if (fresh && fresh.state !== 'recording' && fresh.duration && fresh.duration - pos > 1.5) {
        loadRecording(fresh, pos, currentWallSec());
        return;
      }
      // Rewritten, but not listed as finished yet: there's more of it to play
      var nx = s.cut && fresh && fresh.state === 'recording' ? null : nextPlayable(activeRec);
      if (nx) { loadRecording(nx.rec, nx.offset); return; }
      // Right at the live edge as the hour changes: the next file isn't
      // listed until its first audio is in.
      if (tries < 10) setTimeout(function () { if (live === s) finishLive(s, pos, tries + 1); }, 2000);
      else setPlayIcon(false);
    });
  }

  function setPlayIcon(playing) {
    $('playPauseBtn').innerHTML = '<i class="bi bi-' + (playing ? 'pause' : 'play') + '-fill fs-4"></i>';
    $('playPauseBtn').setAttribute('aria-label', playing ? 'Pause' : 'Play');
  }

  // Split a logged track into artist and title. Titles are stored as the
  // stream sent them ("Artist - Title"); when Spotify matched the track its
  // artist name is used to split reliably, even if the title has a " - ".
  function splitTrack(ev) {
    if (ev.song && ev.song.title) return {artist: ev.song.artist || '', title: ev.song.title};
    var raw = (ev.title || '').trim(), sp = ev.spotify || {};
    if (sp.artist && raw.toLowerCase().indexOf(sp.artist.toLowerCase() + ' - ') === 0) {
      return {artist: sp.artist, title: raw.slice(sp.artist.length + 3).trim()};
    }
    var i = raw.indexOf(' - ');
    if (i > 0) return {artist: sp.artist || raw.slice(0, i).trim(), title: raw.slice(i + 3).trim()};
    return {artist: sp.artist || '', title: raw};
  }

  // "Artist - Title" as Spotify has it when the track is matched, else as sent
  function trackLabel(ev) {
    return ev.song && ev.song.title ? (ev.song.artist ? ev.song.artist + ' - ' : '') + ev.song.title : (ev.title || '');
  }

  // Lock screen / notification / car display. Shows the track that was
  // playing at the current position, with Spotify artwork when there is
  // some; falls back to the station and time. Only rebuilt when the track
  // changes (not on every timeupdate).
  var lastMetaKey = null;
  function updateMediaSession(track) {
    if (!('mediaSession' in navigator) || !activeRec) return;
    var key = track ? track.timestamp : 'rec:' + activeRec.rel;
    if (key === lastMetaKey) return;
    lastMetaKey = key;
    var station = STATION_LABEL + ' · ' + fmtTime(track ? track.timestamp : activeRec.start_iso);
    var meta;
    if (track && track.title) {
      var t = splitTrack(track), sp = track.spotify || {}, img = safeImg(sp.image);
      if (track.song && track.song.album) sp = Object.assign({}, sp, {album: track.song.album});
      meta = {
        title: t.title || track.title,
        artist: t.artist || STATION_LABEL,
        album: sp.album ? sp.album + ' (' + station + ')' : station,
        artwork: img ? [{src: img, sizes: '640x640', type: 'image/jpeg'}] : []
      };
    } else {
      meta = {title: STATION_LABEL, artist: fmtTime(activeRec.start_iso) + ', ' + DATE, album: 'Recordings', artwork: []};
    }
    try { navigator.mediaSession.metadata = new MediaMetadata(meta); } catch (e) {}
  }
  function initMediaSession() {
    if (!('mediaSession' in navigator)) return;
    var set = function (a, h) { try { navigator.mediaSession.setActionHandler(a, h); } catch (e) {} };
    set('play', function () { audio.play().catch(function () {}); });
    set('pause', function () { audio.pause(); });
    set('seekbackward', function (d) { skip(-(d.seekOffset || 10)); });
    set('seekforward', function (d) { skip(d.seekOffset || 10); });
    set('seekto', function (d) { if (d.seekTime != null) audio.currentTime = d.seekTime; });
    set('previoustrack', function () { var p = activeRec && adjacent(activeRec, -1); if (p) loadRecording(p, 0); });
    set('nexttrack', function () { var n = activeRec && adjacent(activeRec, 1); if (n) loadRecording(n, 0); });
  }
  function skip(d) {
    var max = isFinite(audio.duration) ? audio.duration : Infinity;
    audio.currentTime = Math.max(0, Math.min(max, audio.currentTime + d));
  }

  // ── Silences ────────────────────────────────────────────────────────────────
  function renderSilenceList() {
    renderEventList($('silenceList'), $('silenceSummary'), silenceEvs, 'silence', 'still silent',
                    'No silences on this day.', function (s) { return s + ' seconds'; });
  }
  function renderEventList(list, summary, all, what, openText, emptyText, fmtDur) {
    var ds = dayStartMs(), de = ds + DAY_SECS * 1000;
    var evs = all.filter(function (ev) { var s = parseISO(ev.start); return s && s.getTime() < de; });
    summary.textContent = evs.length ? evs.length + (evs.length === 1 ? ' event' : ' events') : '';
    if (!evs.length) { list.innerHTML = '<div class="list-group-item small text-body-secondary">' + emptyText + '</div>'; return; }
    list.innerHTML = '';
    evs.forEach(function (ev) {
      var s = parseISO(ev.start), e = parseISO(ev.end);
      var dur = e ? Math.round((e - s) / 1000) : null;
      var row = document.createElement('div');
      row.className = 'list-group-item d-flex align-items-center gap-2 small';
      row.innerHTML = '<div class="me-auto"><div class="fw-semibold">' + esc(fmtTime(ev.start)) + ' to ' +
        (ev.lost_off ? 'unknown' : e ? esc(fmtTime(ev.end)) : '<span class="text-danger">' + openText + '</span>') + '</div>' +
        (ev.lost_off ? '<div class="text-body-secondary">No "off" signal was received</div>' :
         dur != null ? '<div class="text-body-secondary">' + fmtDur(dur) + '</div>' : '') + '</div>' +
        '<button class="btn btn-outline-secondary btn-sm" data-a="jump" type="button">Play</button>' +
        '<button class="btn btn-outline-secondary btn-sm" data-a="clip" type="button">Clip</button>';
      row.querySelector('[data-a=jump]').addEventListener('click', function () { jumpTo(s); });
      row.querySelector('[data-a=clip]').addEventListener('click', function () { clipAroundEvent(s, e || new Date(), what); });
      list.appendChild(row);
    });
  }

  // ── Track history ───────────────────────────────────────────────────────────
  function loadMetadata() {
    return fetchJSON('/api/metadata?' + q).then(function (rows) {
      NP_ALL = Array.isArray(rows) ? rows : [];
    }).catch(function () { NP_ALL = []; }).then(function () {
      NP_SORTED = NP_ALL.slice().sort(function (a, b) { return a.timestamp.localeCompare(b.timestamp); });
      renderNPPage();
    });
  }

  // Page numbers to show: the first, the last, and those around the current
  // one, with 0 where some are left out
  function pageNumbers(cur, pages) {
    var out = [];
    for (var p = 1; p <= pages; p++) {
      if (p === 1 || p === pages || Math.abs(p - cur) <= 1 || (cur <= 3 && p <= 4) || (cur >= pages - 2 && p >= pages - 3)) out.push(p);
      else if (out[out.length - 1] !== 0) out.push(0);
    }
    return out;
  }
  function goToNPPage(p) {
    npPage = p;
    renderNPPage();
    var on = $('npPager').querySelector('.active .page-link');
    if (on) on.focus({preventScroll: true});
  }

  function renderNPPage() {
    var list = $('npList'), pager = $('npPager');
    var items = NP_SORTED.slice().reverse();  // newest first
    $('npCount').textContent = items.length ? items.length + ' tracks' : '';
    if (!items.length) {
      list.innerHTML = '<div class="list-group-item small text-body-secondary">No track information for this day.</div>';
      pager.hidden = true; return;
    }
    var pages = Math.max(1, Math.ceil(items.length / NP_PER));
    npPage = Math.max(1, Math.min(npPage, pages));
    list.innerHTML = '';
    items.slice((npPage - 1) * NP_PER, npPage * NP_PER).forEach(function (ev) {
      var img = safeImg(ev.spotify && ev.spotify.image);
      var a = document.createElement('button');
      a.type = 'button';
      a.className = 'list-group-item list-group-item-action d-flex align-items-center gap-3';
      a.innerHTML = (img ? '<img class="np-art" src="' + esc(img) + '" alt="" loading="lazy" data-hide-on-error>' : '<div class="np-art d-flex align-items-center justify-content-center text-body-secondary"><i class="bi bi-music-note"></i></div>') +
        '<div class="min-w-0"><div class="fw-semibold text-truncate" title="' + esc(ev.title || '') + '">' + esc(trackLabel(ev) || 'Unknown') + '</div>' +
        '<div class="small text-body-secondary">' + esc(fmtTime(ev.timestamp)) + '</div></div>';
      a.addEventListener('click', function () { jumpTo(parseISO(ev.timestamp)); });
      list.appendChild(a);
    });
    pager.hidden = items.length <= NP_SIZES[0];
    if (pager.hidden) return;
    var first = (npPage - 1) * NP_PER + 1, last = Math.min(items.length, npPage * NP_PER);
    var link = function (p, text, label, cls) {
      return '<li class="page-item ' + (cls || '') + '"><button type="button" class="page-link" data-page="' + p + '"' +
        (label ? ' aria-label="' + label + '"' : '') + (cls === 'active' ? ' aria-current="page"' : '') +
        (cls === 'disabled' ? ' disabled' : '') + '>' + text + '</button></li>';
    };
    pager.innerHTML = '<div class="d-flex flex-wrap align-items-center gap-2 small">' +
      '<nav aria-label="Track history pages"><ul class="pagination pagination-sm mb-0">' +
      link(npPage - 1, '<i class="bi bi-chevron-left"></i>', 'Newer tracks', npPage <= 1 ? 'disabled' : '') +
      pageNumbers(npPage, pages).map(function (p) {
        return p ? link(p, p, 'Page ' + p, p === npPage ? 'active' : '') :
          '<li class="page-item disabled" aria-hidden="true"><span class="page-link px-1">…</span></li>';
      }).join('') +
      link(npPage + 1, '<i class="bi bi-chevron-right"></i>', 'Older tracks', npPage >= pages ? 'disabled' : '') +
      '</ul></nav>' +
      '<span class="text-body-secondary">' + first + ' to ' + last + ' of ' + items.length + '</span>' +
      '<label class="ms-auto d-flex align-items-center gap-2 text-body-secondary">Per page' +
      '<select class="form-select form-select-sm w-auto" id="npPer">' + NP_SIZES.map(function (n) {
        return '<option' + (n === NP_PER ? ' selected' : '') + '>' + n + '</option>';
      }).join('') + '</select></label></div>';
    pager.querySelectorAll('[data-page]').forEach(function (b) {
      b.addEventListener('click', function () { goToNPPage(+b.dataset.page); });
    });
    $('npPer').addEventListener('change', function () {
      NP_PER = +this.value;
      try { localStorage.setItem('npPer', NP_PER); } catch (e) {}
      npPage = Math.ceil(first / NP_PER);      // stay with the tracks on screen
      renderNPPage();
      $('npPer').focus({preventScroll: true});
    });
  }

  function updatePlayerTime() {
    if (!activeRec) return;
    var wall = currentWallSec();
    $('playerCurrent').textContent = fmtWallSec(wall);
    var ms = dayStartMs() + wall * 1000, cur = null;
    for (var i = 0; i < NP_SORTED.length; i++) {
      var t = parseISO(NP_SORTED[i].timestamp);
      if (t && t.getTime() <= ms) cur = NP_SORTED[i]; else break;
    }
    updateMediaSession(cur);
    var box = $('playerNowPlaying'), boxKey = cur && cur.title ? cur.timestamp : '';
    if (box.dataset.key === boxKey) return;  // unchanged — don't rebuild 4× a second
    box.dataset.key = boxKey;
    if (!boxKey) { box.innerHTML = ''; return; }
    var img = safeImg(cur.spotify && cur.spotify.image);
    box.innerHTML = (img ? '<img class="np-art" style="width:32px;height:32px" src="' + esc(img) + '" alt="" data-hide-on-error>' : '') +
      '<span class="fw-semibold text-truncate" title="' + esc(cur.title) + '">' + esc(trackLabel(cur)) + '</span>';
  }

  // ── Clips ───────────────────────────────────────────────────────────────────
  function setClipField(id, sec) { $(id).value = secondsToHMS(sec); validateClipUI(); }
  function markClip(which) {
    if (!activeRec) { showToast('Play something first'); return; }
    setClipField(which === 'start' ? 'clipStart' : 'clipEnd', currentWallSec());
    showToast(which === 'start' ? 'Clip start set' : 'Clip end set');
  }
  function openClipPanel() { bootstrap.Collapse.getOrCreateInstance($('clipPanel'), {toggle: false}).show(); }

  function clipAroundEvent(s, e, what) {
    setClipField('clipStart', Math.max(0, (s - dayStartMs()) / 1000 - 5));
    setClipField('clipEnd', Math.min(DAY_SECS, (e - dayStartMs()) / 1000 + 5));
    openClipPanel();
    showToast('Clip set around the ' + what);
  }

  function setClipStatus(html, cls) { var st = $('clipStatus'); st.className = 'small mt-2 ' + (cls || ''); st.innerHTML = html; }

  function validateClipUI() {
    var s = hmsToSeconds($('clipStart').value), e = hmsToSeconds($('clipEnd').value);
    var ok = true, msg = '';
    if (s == null || e == null) { ok = false; msg = (s == null && e == null) ? '' : 'Set both a start and an end.'; }
    else if (e <= s) { ok = false; msg = 'The end must be after the start.'; }
    else if (e > DAY_SECS) { ok = false; msg = 'The end is past the end of this day.'; }
    else if (!renderSegs.some(function (r) { return r.type !== 'missing' && r.startSec < e && r.endSec > s; })) {
      ok = false; msg = "There's no recorded audio in that range.";
    }
    $('makeClipBtn').disabled = !ok;
    $('clipDuration').textContent = (s != null && e != null && e > s) ? secondsToHMS(e - s) : '';
    if (!$('clipStatus').dataset.busy) setClipStatus(esc(msg), 'text-warning');
  }

  function padClip(n) {
    var s = hmsToSeconds($('clipStart').value), e = hmsToSeconds($('clipEnd').value);
    if (s == null || e == null) return;
    $('clipStart').value = secondsToHMS(Math.max(0, s - n));
    $('clipEnd').value = secondsToHMS(Math.min(DAY_SECS, e + n));
    validateClipUI();
  }

  function makeClip() {
    var s = hmsToSeconds($('clipStart').value), e = hmsToSeconds($('clipEnd').value);
    if (s == null || e == null || e <= s) return;
    var email = $('clipNotifyEmail').value.trim();
    $('makeClipBtn').disabled = true;
    $('clipStatus').dataset.busy = '1';
    setClipStatus('<span class="spinner-border spinner-border-sm me-1"></span>Starting…', 'text-body-secondary');
    fetch('/api/clips', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken()},
      body: JSON.stringify({station: STATION, date: DATE, start: secondsToHMS(s), end: secondsToHMS(e), notify_email: email})
    }).then(function (r) { return r.json(); }).then(function (js) {
      if (!js.ok) throw new Error(js.message || 'unknown error');
      pollClip(js.job, email, 0);
    }).catch(function (err) {
      delete $('clipStatus').dataset.busy;
      setClipStatus("Couldn't make the clip: " + esc(err.message), 'text-danger');
      $('makeClipBtn').disabled = false;
    });
  }

  function pollClip(id, email, elapsed) {
    setTimeout(function () {
      fetchJSON('/api/clips/' + encodeURIComponent(id)).then(function (st) {
        if (st.status === 'pending') {
          setClipStatus('<span class="spinner-border spinner-border-sm me-1"></span>Making clip… ' + (elapsed + 2) + 's', 'text-body-secondary');
          return pollClip(id, email, elapsed + 2);
        }
        delete $('clipStatus').dataset.busy;
        $('makeClipBtn').disabled = false;
        if (st.status === 'error') { setClipStatus("Couldn't make the clip: " + esc(st.message || 'ffmpeg error'), 'text-danger'); return; }
        var abs = location.origin + st.url;
        setClipStatus('<div class="text-success mb-2">Clip ready' + (st.size ? ' (' + Math.round(st.size / 1024) + ' KB)' : '') +
          (email ? '. Link emailed to ' + esc(email) : '') + '.</div>' +
          '<div class="d-flex flex-wrap gap-2">' +
          '<a class="btn btn-success btn-sm" href="' + esc(st.url) + '?download=1"><i class="bi bi-download me-1"></i>Download</a>' +
          '<a class="btn btn-outline-secondary btn-sm" href="' + esc(st.url) + '" target="_blank" rel="noopener">Open</a>' +
          '<button class="btn btn-outline-secondary btn-sm" type="button" id="copyClipLink">Copy link</button></div>' +
          '<div class="form-text">Anyone with the link can download this clip until it expires.</div>');
        $('copyClipLink').addEventListener('click', function () {
          navigator.clipboard.writeText(abs).then(function () { showToast('Link copied'); }, function () { showToast("Couldn't copy the link"); });
        });
        showToast('Clip ready');
      }).catch(function () { pollClip(id, email, elapsed + 2); });
    }, 2000);
  }

  // ── Wiring ──────────────────────────────────────────────────────────────────
  function setVolume(v) {
    v = Math.max(0, Math.min(1, v));
    audio.volume = v;
    $('volumeSlider').value = Math.round(v * 100);
    $('volIcon').className = 'bi fs-5 bi-volume-' + (v === 0 ? 'mute' : v < 0.5 ? 'down' : 'up');
  }

  document.addEventListener('keydown', function (e) {
    if (['INPUT', 'SELECT', 'TEXTAREA'].indexOf(e.target.tagName) !== -1 || e.ctrlKey || e.metaKey || e.altKey) return;
    // Let a focused button handle Space/Enter itself; other shortcuts still work.
    if ((e.target.tagName === 'BUTTON' || e.target.tagName === 'A') && (e.key === ' ' || e.key === 'Enter')) return;
    switch (e.key) {
      case ' ': e.preventDefault(); if (activeRec) { audio.paused ? audio.play() : audio.pause(); } break;
      case 'ArrowLeft': e.preventDefault(); skip(-10); break;
      case 'ArrowRight': e.preventDefault(); skip(10); break;
      case '[': markClip('start'); break;
      case ']': markClip('end'); break;
      case 'm': case 'M': $('muteBtn').click(); break;
    }
  });

  // Both players get the same handlers; only the one playing acts on them.
  function onAudio(type, fn) {
    [audio, spare].forEach(function (el) {
      el.addEventListener(type, function (e) { if (el === audio) fn.call(el, e); });
    });
  }
  onAudio('play', function () { setPlayIcon(true); if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'playing'; });
  onAudio('pause', function () { setPlayIcon(false); if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'paused'; });
  onAudio('ended', onEnded);
  onAudio('timeupdate', function () {
    lastPos = audio.currentTime;
    updatePlayhead(); updatePlayerTime(); preloadNext();
    if ('mediaSession' in navigator && isFinite(audio.duration)) {
      try { navigator.mediaSession.setPositionState({duration: audio.duration, playbackRate: audio.playbackRate || 1, position: Math.min(audio.currentTime, audio.duration)}); } catch (e) {}
    }
  });
  onAudio('loadedmetadata', updatePlayerTime);
  // If the file changed underneath us (the hour just finished and was
  // optimised), reload it once at the same position.
  onAudio('error', function () {
    if (live && activeRec && live.rec.rel === activeRec.rel) { live.fail(audio.error); return; }
    if (!activeRec || errorRetries >= 2) { if (activeRec) showToast("This recording couldn't be played"); return; }
    errorRetries++;
    var rec = activeRec, pos = lastPos;
    loadAll().then(function () {
      var fresh = segments.find(function (s) { return s.rel === rec.rel; }) || rec;
      activeRec = null;
      var retries = errorRetries;
      loadRecording(fresh, pos);
      errorRetries = retries;
    });
  });
  initMediaSession();

  $('playPauseBtn').addEventListener('click', function () {
    if (!activeRec) {  // nothing loaded: today → just before the latest audio; other days → the start
      if (!segments.length) { showToast('No recordings on this day'); return; }
      if (isToday()) {
        var i = segments.length - 1, last = segments[i];
        var endSec = (segEndMs(i, Date.now()) - parseISO(last.start_iso).getTime()) / 1000;
        loadRecording(last, Math.max(0, endSec - 30));
      } else {
        loadRecording(segments[0], 0);
      }
      return;
    }
    audio.paused ? audio.play() : audio.pause();
  });
  $('rew10').addEventListener('click', function () { skip(-10); });
  $('rew30').addEventListener('click', function () { skip(-30); });
  $('ff10').addEventListener('click', function () { skip(10); });
  $('ff30').addEventListener('click', function () { skip(30); });
  var lastVol = 1;
  $('volumeSlider').addEventListener('input', function () { var v = this.value / 100; if (v > 0) lastVol = v; setVolume(v); });
  $('muteBtn').addEventListener('click', function () { if (audio.volume > 0) { lastVol = audio.volume; setVolume(0); } else setVolume(lastVol || 1); });

  $('markClipStart').addEventListener('click', function () { markClip('start'); });
  $('markClipEnd').addEventListener('click', function () { markClip('end'); });
  $('pad5').addEventListener('click', function () { padClip(5); });
  $('pad10').addEventListener('click', function () { padClip(10); });
  $('clipStart').addEventListener('input', validateClipUI);
  $('clipEnd').addEventListener('input', validateClipUI);
  $('makeClipBtn').addEventListener('click', makeClip);
  $('clearClip').addEventListener('click', function () {
    $('clipStart').value = ''; $('clipEnd').value = ''; $('clipNotifyEmail').value = '';
    delete $('clipStatus').dataset.busy; validateClipUI();
  });
  ['clipStart', 'clipEnd'].forEach(function (id) {
    $(id).addEventListener('keydown', function (e) { if (e.key === 'Enter' && !$('makeClipBtn').disabled) makeClip(); });
  });

  setupTimelineInteraction();
  loadAll().then(function () {
    renderTimeline();
    renderSilenceList();
    if (!openFromLink()) scrollToSec(isToday() ? nowWallSec() : 0);
  });

  // Links from the Gaps page: ?at=<ISO>[&until=<ISO>][&clip=1]
  // Positions the player 10s before `at` (ready to play: browsers only
  // allow sound after a tap), and with clip=1 fills in a clip around it.
  function openFromLink() {
    var qs = new URLSearchParams(location.search);
    var at = parseISO(qs.get('at'));
    if (!at) return false;
    var until = parseISO(qs.get('until')) || at;
    var ds = dayStartMs();
    if (qs.get('clip') === '1') {
      setClipField('clipStart', Math.max(0, (at - ds) / 1000 - 5));
      setClipField('clipEnd', Math.min(DAY_SECS, (until - ds) / 1000 + 5));
      openClipPanel();
    }
    var target = new Date(Math.max(at.getTime() - 10000, ds));
    var rec = findRecordingForTime(target) || findRecordingForTime(at);
    if (!rec) {
      scrollToSec((at - ds) / 1000);
      showToast('No recording at ' + fmtTime(at.toISOString()));
      return true;
    }
    if (!findRecordingForTime(target)) target = at;
    loadRecording(rec, Math.max(0, (target - parseISO(rec.start_iso)) / 1000), (at - ds) / 1000);
    // Some browsers let this start playing (the click on the Gaps page
    // counts), others (notably iPhone) need a tap — say which happened.
    var when = fmtTime(target.toISOString());
    setTimeout(function () {
      showToast(audio.paused ? 'Ready at ' + when + '. Press play to listen.' : 'Playing from ' + when);
    }, 1200);
    return true;
  }
  loadMetadata();

  // Today: pick up new audio, silences and tracks every minute.
  if (isToday()) {
    setInterval(function () {
      if (document.hidden) return;
      var wrap = $('timelineWrap'), keep = wrap.scrollLeft;
      loadAll().then(function () { renderTimeline(); renderSilenceList(); wrap.scrollLeft = keep; });
      loadMetadata();
    }, 60000);
  }
})();
