function setReloadMarker(key: string, marker?: string | true) {
  try {
    const state = globalThis.history?.state;
    if (state?.odStaleDrafts?.[key] === marker) return;
    const markers = { ...state?.odStaleDrafts };
    if (marker) markers[key] = marker;
    else delete markers[key];
    const next = { ...state, odStaleDrafts: markers };
    if (!Object.keys(markers).length) delete next.odStaleDrafts;
    history.replaceState(next, "");
  } catch {
  }
}

export function clearReloadMarker(key: string) {
  setReloadMarker(key);
}

export function staleOnReload(key: string, generation?: string) {
  try {
    return globalThis.history?.state?.odStaleDrafts?.[key] === (generation ?? true);
  } catch {
    return true;
  }
}

export function markDraftStale(area: "localStorage" | "sessionStorage", key: string, generation?: string) {
  try {
    const storage = globalThis[area];
    const raw = storage.getItem(key);
    if (!raw) return;
    const record = JSON.parse(raw);
    if (record.stale || (generation && record.generation !== generation)) return;
    record.stale = true;
    storage.setItem(key, JSON.stringify(record));
  } catch {
    setReloadMarker(key, generation ?? true);
  }
}
