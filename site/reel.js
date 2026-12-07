// The screenshot row on the home page: drifts left on its own and loops; a swipe, a sideways
// scroll or the arrows take over, it settles on a screenshot, and drifting resumes 4 s after.
(function () {
  const track = document.querySelector('.shots .track');
  if (!track) return;
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const originals = [...track.children];
  // Two more copies, so there is always room either side to loop through.
  for (let i = 0; i < 2; i++) originals.forEach(img => {
    const copy = img.cloneNode(); copy.alt = ''; copy.setAttribute('aria-hidden', 'true'); track.appendChild(copy);
  });
  const step = () => originals[1].offsetLeft - originals[0].offsetLeft;
  const setWidth = () => step() * originals.length;
  let held = false, resume = 0, last = 0, pos = 0;
  const speed = 28; // pixels a second

  function wrap() {
    const w = setWidth();
    if (track.scrollLeft < w * 0.5) track.scrollLeft += w;
    else if (track.scrollLeft > w * 1.5) track.scrollLeft -= w;
  }
  function hold() {
    held = true; track.classList.add('held');
    clearTimeout(resume);
    resume = setTimeout(() => { held = false; track.classList.remove('held'); pos = track.scrollLeft; }, 4000);
  }
  function frame(t) {
    if (!held && !still && !document.hidden) {
      const dt = last ? Math.min(t - last, 50) / 1000 : 0;
      pos += speed * dt;
      const w = setWidth();
      if (pos > w * 1.5) pos -= w;
      track.scrollLeft = pos;
      // Something else moved it (a resize, the browser): carry on from there.
      if (Math.abs(track.scrollLeft - pos) > 2) pos = track.scrollLeft;
    }
    last = t;
    requestAnimationFrame(frame);
  }
  window.addEventListener('load', () => {
    track.scrollLeft = setWidth(); pos = track.scrollLeft;
    requestAnimationFrame(frame);
  });
  ['pointerdown', 'touchstart', 'keydown'].forEach(e => track.addEventListener(e, hold, { passive: true }));
  // A sideways scroll takes over; scrolling the page past it does not.
  track.addEventListener('wheel', e => { if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) hold(); }, { passive: true });
  track.addEventListener('scroll', () => { if (held) { wrap(); hold(); } }, { passive: true });
  document.querySelectorAll('.shots .paddle').forEach(b => b.addEventListener('click', () => {
    hold();
    track.scrollBy({ left: b.classList.contains('next') ? step() : -step(), behavior: 'smooth' });
  }));
})();
