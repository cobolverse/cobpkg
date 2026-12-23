import { $, $$, esc, cobol, json } from "./kit.js";
import { version, requirement } from "./versions.js";

const site = await json("data/site.json"), { package: pkg } = site;
$("[data-commit]").textContent = site.commit.slice(0, 7);
$("[data-commit]").href = `https://github.com/cobolverse/cobpkg/commit/${site.commit}`;

$("#what").textContent = `${pkg.name} ${pkg.version}`;
$("#weight").textContent = "1 commit";
$("#from").textContent = pkg.source.replace("git+https://", "");
$("#rev").textContent = pkg.rev.match(/.{1,4}/g).join(" ");
// Every bit of the commit id is a bar: wide for 1, narrow for 0.
let x = 0, bars = "";
for (const digit of pkg.rev) for (const bit of parseInt(digit, 16).toString(2).padStart(4, "0")) {
  const w = bit === "1" ? 3 : 1;
  bars += `<rect x="${x}" width="${w}" height="10"/>`;
  x += w + 2;
}
$("#bars").setAttribute("viewBox", `0 0 ${x - 2} 10`);
$("#bars").innerHTML = bars;

$("#session").innerHTML = site.session.map((s) => `<span class="cmd">$ ${esc(s.cmd)}</span>${esc(s.out)}\n`).join("");
$("#src").innerHTML = cobol(site.source);
$("#order").textContent = site.order.trim();
$("#invoice").textContent = site.invoice;
$("#calls").textContent = site.calls;

const shelf = site.shelf.map(version);
$("#shelf").innerHTML = shelf.map((v) => `<div class="box"><span>v${v.text}</span></div>`).join("");
const TRIES = [["^1.2", "<1.10"], ["~1.2", "*"], [">=1.0, <2", "=1.2.0"], ["*", "=2.0.0-rc.1"], ["^1", "^2"]];
$("#tries").innerHTML = TRIES.map(([a, b]) => `<button class="btn s">${esc(a)} and ${esc(b)}</button>`).join("");

function update() {
  const wants = ["#a", "#b"].map((id) => {
    const test = requirement($(id).value);
    $(id).setAttribute("aria-invalid", !test);
    return test;
  });
  const bad = wants.some((t) => !t), ok = shelf.map((v) => !bad && wants.every((t) => t(v))), best = ok.lastIndexOf(true);
  $$(".box").forEach((b, i) => { b.className = `box ${ok[i] ? "yes" : "no"} ${i === best ? "pick" : ""}`; });
  $("#pick").textContent = bad ? "cobpkg would refuse that: bad version requirement." : best < 0
    ? "No version suits both, so cobpkg stops and says who wants what."
    : `v${shelf[best].text} goes in the lockfile.`;
}
for (const id of ["#a", "#b"]) $(id).addEventListener("input", update);
$("#tries").addEventListener("click", (e) => {
  const i = $$("#tries button").indexOf(e.target);
  if (i >= 0) { [$("#a").value, $("#b").value] = TRIES[i]; update(); }
});
update();
