// The arithmetic typed into a dimension's box ("25.4*2", "(10+2)/3", "2**3"). It is read here and not handed to the
// browser as code: the page's Content-Security-Policy refuses code made from text (eval, new Function).

const MAX_LENGTH = 500, MAX_DEPTH = 50;
const TOKEN = /\s*(?:((?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)|(\*\*|\+\+|--|[-+*/()]))/y;

// The value of an expression of + - * / ** and brackets, or null for anything else: a typing mistake, a division by
// zero, or a formula no person would type (very long, or brackets very deep). Powers go right to left and bind
// tighter than a sign after them (2**-1); as in JavaScript, a signed number is not raised without brackets
// (-2**2 may mean 4 or -4), and "--" and "++" are not two signs.
export function arithmetic(text) {
  const s = String(text).trim();
  if (!s || s.length > MAX_LENGTH) return null;
  const tokens = [];
  for (TOKEN.lastIndex = 0; TOKEN.lastIndex < s.length;) {
    const m = TOKEN.exec(s);
    if (!m || (m[1] !== undefined && !Number.isFinite(Number(m[1])))) return null;
    tokens.push(m[1] !== undefined ? Number(m[1]) : m[2]);
  }
  let at = 0, depth = 0;
  const bad = () => { throw new SyntaxError("not a calculation"); };
  const deeper = (read) => { if (++depth > MAX_DEPTH) bad(); const v = read(); depth--; return v; };
  const sign = () => tokens[at] === "+" || tokens[at] === "-";
  const sum = () => {
    let v = product();
    while (sign()) v = tokens[at++] === "+" ? v + product() : v - product();
    return v;
  };
  const product = () => {
    let v = signed();
    while (tokens[at] === "*" || tokens[at] === "/") v = tokens[at++] === "*" ? v * signed() : v / (signed() || bad());
    return v;
  };
  const signed = () => {
    if (!sign()) return power();
    const minus = tokens[at++] === "-", v = deeper(() => (sign() ? signed() : single()));
    if (tokens[at] === "**") bad();
    return minus ? -v : v;
  };
  const power = () => {
    const base = single();
    if (tokens[at] !== "**") return base;
    at++;
    return base ** deeper(signed);
  };
  const single = () => {
    const t = tokens[at++];
    if (typeof t === "number") return t;
    if (t !== "(") bad();
    const v = deeper(sum);
    if (tokens[at++] !== ")") bad();
    return v;
  };
  try {
    const v = sum();
    return at === tokens.length && Number.isFinite(v) ? v : null;
  } catch (err) {
    if (err instanceof SyntaxError) return null;
    throw err;
  }
}

const UNIT_MM = { mm: 1, cm: 10, m: 1000, in: 25.4, '"': 25.4, ft: 304.8 };

// What was typed in a dimension's box: arithmetic with an optional unit, like the SOLIDWORKS Modify box ("25.4*2",
// "1in", "30deg"), or null. A length comes back in the document's units; perUnit: how many mm one of those is.
// isAngle: false a length, true an angle, null a plain number; a unit of another kind than the box's is refused.
export function typedValue(text, isAngle = false, perUnit = 1) {
  const m = /^(.*?)(mm|cm|m|in|ft|"|\u00b0|deg)?$/.exec(String(text).trim());
  const v = m && arithmetic(m[1]);
  if (v === null || !m[2]) return v;
  const angle = !UNIT_MM[m[2]];
  if (isAngle === null || isAngle !== angle) return null;
  if (angle) return v;
  const converted = v * UNIT_MM[m[2]] / perUnit;
  return Number.isFinite(converted) ? converted : null;
}
