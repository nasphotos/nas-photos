// The screenshot carousel on the home page.
//
// One row of screenshots drifting left on its own, looping. It is moved by a transform (sub-pixel,
// on the GPU), never by the browser's scrolling, so nothing fights it. A drag (mouse or finger), a
// sideways trackpad scroll, the arrow keys or the ‹ › buttons take over; on letting go it glides to
// the nearest screenshot, carried by the throw. Six seconds after the last touch it eases back into
// its drift. With less motion asked for it does not drift, and settles without gliding.
// Without this script the row is an ordinary sideways-scrolling strip (style.css).
(function () {
  const viewport = document.querySelector('.shots .track');
  if (!viewport) return;
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const cards = [...viewport.children];
  const rail = document.createElement('div');
  rail.className = 'rail';
  cards.forEach(c => rail.appendChild(c));
  // Two more copies: the row is kept on the middle one and moved back or on by one whole set,
  // which looks the same, so it never runs out.
  for (let i = 0; i < 2; i++) cards.forEach(c => {
    const copy = c.cloneNode(); copy.alt = ''; copy.setAttribute('aria-hidden', 'true'); rail.appendChild(copy);
  });
  viewport.appendChild(rail);
  viewport.classList.add('live');

  const DRIFT = 26;          // px a second
  const IDLE = 6000;         // ms after the last touch before drifting again
  const EASE_IN = 1.2;       // s for the drift to come back up to speed

  let step = 0, setW = 0, cardW = 0, viewW = 0;
  function measure() {
    step = cards[1].offsetLeft - cards[0].offsetLeft;
    setW = step * cards.length;
    cardW = cards[0].offsetWidth;
    viewW = viewport.clientWidth;
  }

  let x = 0;                 // how far the rail is moved left, in px
  let mode = 'drift';        // drift | drag | glide | wheel
  let speed = still ? 0 : DRIFT, resumeAt = 0;
  let glide = null;          // { from, to, t0, dur }
  let drag = null;           // { id, startX, startPos, samples: [[t, pos]] }
  let wheelTimer = 0, last = 0, tailUntil = 0;

  const draw = () => { rail.style.transform = `translate3d(${-x}px,0,0)`; };
  function keepInMiddle() {
    if (!setW) return;
    while (x < setW) { x += setW; if (drag) drag.startX += setW; if (glide) { glide.from += setW; glide.to += setW; } }
    while (x >= 2 * setW) { x -= setW; if (drag) drag.startX -= setW; if (glide) { glide.from -= setW; glide.to -= setW; } }
  }
  // The rail position that puts card i in the middle of the screen.
  const centred = i => i * step + cardW / 2 - viewW / 2;
  const nearest = pos => Math.round((pos + viewW / 2 - cardW / 2) / step);

  function touched() {
    resumeAt = performance.now() + IDLE;
    speed = 0;
  }
  function glideTo(target, ms) {
    mode = 'glide';
    glide = { from: x, to: target, t0: performance.now(), dur: still ? 1 : ms };
  }
  function settle(velocity) {           // velocity in px per ms, positive = moving left
    const carry = still ? 0 : velocity * 180;
    glideTo(centred(nearest(x + carry)), 420);
  }
  const easeOut = t => 1 - Math.pow(1 - t, 3);

  function frame(t) {
    const dt = last ? Math.min(t - last, 50) / 1000 : 0;
    last = t;
    if (mode === 'glide' && glide) {
      const k = Math.min(1, (t - glide.t0) / glide.dur);
      x = glide.from + (glide.to - glide.from) * easeOut(k);
      if (k >= 1) { glide = null; mode = 'drift'; }
    } else if (mode === 'drift' && !still && !document.hidden && t >= resumeAt && onScreen) {
      speed = Math.min(DRIFT, speed + DRIFT * dt / EASE_IN);
      x += speed * dt;
    }
    keepInMiddle();
    draw();
    requestAnimationFrame(frame);
  }

  // Dragging, with mouse or finger. Up-and-down finger moves are left to the page (touch-action).
  viewport.addEventListener('pointerdown', e => {
    if (e.button !== 0 || e.target.closest('.paddle')) return;
    touched();
    mode = 'drag'; glide = null;
    drag = { id: e.pointerId, startX: x, startPos: e.clientX, samples: [[e.timeStamp, x]], moved: false };
    viewport.setPointerCapture(e.pointerId);
    viewport.classList.add('dragging');
  });
  viewport.addEventListener('pointermove', e => {
    if (!drag || e.pointerId !== drag.id) return;
    x = drag.startX - (e.clientX - drag.startPos);
    if (Math.abs(e.clientX - drag.startPos) > 4) drag.moved = true;
    drag.samples.push([e.timeStamp, x]);
    if (drag.samples.length > 6) drag.samples.shift();
  });
  function endDrag(e) {
    if (!drag || e.pointerId !== drag.id) return;
    const s = drag.samples, a = s[0], b = s[s.length - 1];
    const v = b[0] > a[0] && e.timeStamp - b[0] < 80 ? (b[1] - a[1]) / (b[0] - a[0]) : 0;
    drag = null;
    viewport.classList.remove('dragging');
    touched();
    settle(v);
  }
  viewport.addEventListener('pointerup', endDrag);
  viewport.addEventListener('pointercancel', endDrag);

  // A sideways trackpad scroll moves it directly; when the scroll stops, it settles.
  viewport.addEventListener('wheel', e => {
    if (Math.abs(e.deltaX) <= Math.abs(e.deltaY)) return;   // the page scrolling past
    e.preventDefault();
    // The last small events of a trackpad's coasting, after it has settled, are let go by.
    if (e.timeStamp < tailUntil && Math.abs(e.deltaX) < 10) return;
    touched();
    mode = 'wheel'; glide = null;
    x += e.deltaX;
    clearTimeout(wheelTimer);
    wheelTimer = setTimeout(() => { if (mode === 'wheel') { settle(0); tailUntil = performance.now() + 400; } }, 140);
  }, { passive: false });

  function by(n) {
    touched();
    const from = glide ? nearest(glide.to) : nearest(x);
    glideTo(centred(from + n), 480);
  }
  document.querySelectorAll('.shots .paddle').forEach(b =>
    b.addEventListener('click', () => by(b.classList.contains('next') ? 1 : -1)));
  viewport.addEventListener('keydown', e => {
    if (e.key === 'ArrowRight') { by(1); e.preventDefault(); }
    if (e.key === 'ArrowLeft') { by(-1); e.preventDefault(); }
  });

  // Only drift while the row can be seen.
  let onScreen = true;
  if ('IntersectionObserver' in window)
    new IntersectionObserver(es => { onScreen = es[0].isIntersecting; }).observe(viewport);

  function start() {
    measure();
    x = setW + centred(0) + step * 0.5;
    keepInMiddle(); draw();
    requestAnimationFrame(frame);
  }
  window.addEventListener('resize', () => {
    const i = nearest(x); measure(); x = centred(i); keepInMiddle(); draw();
  });
  if (document.readyState === 'complete') start(); else window.addEventListener('load', start);
})();
