// node site/check.mjs _site (see harness.mjs)
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";
import { check } from "./harness.mjs";
import { version, requirement } from "./versions.js";

const out = process.argv[2] || "_site";
const { accepts, shelf } = JSON.parse(readFileSync(`${out}/data/site.json`));
for (const [text, want] of Object.entries(accepts)) {
  const test = requirement(text);
  assert.deepEqual(test && shelf.filter((v) => test(version(v))), want, `"${text}": the page and cobpkg disagree`);
}

await check(out, async (page, name, assert) => {
  const pick = page.locator("#pick");
  await page.waitForSelector(".box.pick");
  assert.match(await pick.textContent(), /v1\.3\.0/);
  await page.locator("#a").fill("~1.2");
  assert.match(await pick.textContent(), /v1\.2\.5/);
  await page.locator("#a").fill("newest");
  assert.match(await pick.textContent(), /refuse/);
  await page.getByRole("button", { name: "^1 and ^2" }).click();
  assert.match(await pick.textContent(), /No version suits both/);
  assert.match(await page.locator("#session").textContent(), /Hello from invoices!/);
});
