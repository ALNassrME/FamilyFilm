/* «طباعة التقرير» button of the report page shown by the program (app.report_web_html). */
"use strict";
document.addEventListener("DOMContentLoaded", () => {
  const b = document.getElementById("ffPrint");
  if (b) b.addEventListener("click", () => window.print());
});
