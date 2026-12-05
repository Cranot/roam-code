export async function loadHeavy() {
  const mod = await import('./heavy.js');
  return mod.renderHeavy();
}

export function loadHeavyLater() {
  return import('./heavy.js').then((heavy) => heavy.renderHeavy());
}
