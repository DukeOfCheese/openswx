let names = null;

const known = (name) => {
  names ??= new Set([...document.querySelectorAll("#icons symbol")].map((s) => s.id.replace(/^icon-/, "")));
  return names.has(name);
};

// 16 px, unless the style sheet gives the place it is in another size: with none at all it would be as wide as the place
export function icon(name) {
  const n = known(name) ? name : "part";
  return `<svg width="16" height="16" viewBox="0 0 32 32" xmlns="http://www.w3.org/2000/svg" fill="none" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true" focusable="false"><use href="#icon-${n}" width="100%" height="100%"></use></svg>`;
}
