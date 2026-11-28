/* Workspace confirm pages: show the cost estimate for the resume that is selected. */
(function () {
  "use strict";
  document.querySelectorAll("[data-estimates]").forEach(function (box) {
    var form = box.closest("form");
    var pick = form && form.querySelector("select[name=resume]");
    if (!pick) return;
    function show() {
      box.querySelectorAll("[data-est-for]").forEach(function (d) { d.hidden = d.dataset.estFor !== pick.value; });
    }
    pick.addEventListener("change", show);
    show();
  });
})();
