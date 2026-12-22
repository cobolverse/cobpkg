// cobpkg's version requirements (class VersionReq in cobpkg.py), for the page.
// check.mjs compares this with cobpkg's own answers.

const PART = /^(\^|~|=|>=|<=|>|<)?\s*v?(\d+|\*)(?:\.(\d+|\*))?(?:\.(\d+|\*))?(?:-([0-9A-Za-z.-]+))?$/;
const compare = (a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2];
const TESTS = { ">=": (c) => c >= 0, "<=": (c) => c <= 0, ">": (c) => c > 0, "<": (c) => c < 0 };

export function version(s) {
  const m = /^(\d+)\.(\d+)\.(\d+)(?:-(.+))?$/.exec(s);
  return { text: s, at: [+m[1], +m[2], +m[3]], pre: Boolean(m[4]) };
}

function expand(op, given) {
  const [major, minor = 0, patch = 0] = given, low = [major, minor, patch];
  if (op === "=" && given.length === 3) return [[">=", low], ["<=", low]];
  if (op === "=") op = "~";
  if (op === "^") {
    const high = major > 0 || given.length === 1 ? [major + 1, 0, 0] : minor > 0 || given.length === 2 ? [0, minor + 1, 0] : [0, 0, patch + 1];
    return [[">=", low], ["<", high]];
  }
  if (op === "~") return [[">=", low], ["<", given.length === 1 ? [major + 1, 0, 0] : [major, minor + 1, 0]]];
  return [[op, low]];
}

/** A test for a version, or null when cobpkg would refuse the requirement. */
export function requirement(text) {
  const preds = [];
  for (const raw of (text.trim() || "*").split(",")) {
    const part = raw.trim();
    if (part === "*" || part === "") continue;
    const m = PART.exec(part);
    if (!m) return null;
    let op = m[1] ?? "^", nums = [m[2], m[3], m[4]].filter((n) => n !== undefined);
    if (nums.includes("*")) {
      op = "~";
      nums = nums.filter((n) => n !== "*");
      if (!nums.length) continue;
    }
    preds.push(...expand(op, nums.map(Number)));
  }
  return (v) => (!v.pre || preds.some(([op]) => op === "<=")) && preds.every(([op, b]) => TESTS[op](compare(v.at, b)));
}
