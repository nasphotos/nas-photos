// Opens the answer the address names (/faq#update-immich), so a link from the app lands on it unfolded.
(function () {
  function open() {
    const answer = document.getElementById(location.hash.slice(1));
    if (!(answer instanceof HTMLDetailsElement)) return;
    answer.open = true;
    answer.scrollIntoView();
  }
  addEventListener('hashchange', open);
  open();
})();
