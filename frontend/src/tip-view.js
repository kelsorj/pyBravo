// The Tip View card on the camera calibration page: what is asked for and how the answer is worded.
// No page or network in here, so it can be run by itself.

// The rows of tips a camera can be looking at. A camera at the side of the deck sees the short row of
// the head; one at the front or back sees the long row.
export const TIP_ROWS = [
  { id: '384-short', label: '16 tips, 4.5 mm apart (384 head from the side)', count: 16, pitch_mm: 4.5 },
  { id: '384-long', label: '24 tips, 4.5 mm apart (384 head from the front)', count: 24, pitch_mm: 4.5 },
  { id: '96-short', label: '8 tips, 9 mm apart (96 head from the side)', count: 8, pitch_mm: 9 },
  { id: '96-long', label: '12 tips, 9 mm apart (96 head from the front)', count: 12, pitch_mm: 9 },
];

export const COUNT_LIMITS = [3, 48];
export const PITCH_LIMITS_MM = [1, 40];

// The row among TIP_ROWS that a count and spacing are, or null when they are something else.
export function rowFor(count, pitchMm) {
  return TIP_ROWS.find((row) => row.count === Number(count) && Math.abs(row.pitch_mm - Number(pitchMm)) < 1e-6) || null;
}

// What to send to find the tips, from what was typed. Throws a sentence when it makes no sense.
export function tipRequest(countText, pitchText) {
  const count = Number(String(countText).trim());
  const pitch = Number(String(pitchText).trim());
  if (!Number.isInteger(count) || count < COUNT_LIMITS[0] || count > COUNT_LIMITS[1]) {
    throw new Error(`The number of tips in the row must be a whole number from ${COUNT_LIMITS[0]} to ${COUNT_LIMITS[1]}.`);
  }
  if (!Number.isFinite(pitch) || pitch < PITCH_LIMITS_MM[0] || pitch > PITCH_LIMITS_MM[1]) {
    throw new Error(`The spacing of the tips must be from ${PITCH_LIMITS_MM[0]} to ${PITCH_LIMITS_MM[1]} mm.`);
  }
  return { count, pitch_mm: pitch };
}

function degrees(value) {
  return `${Math.abs(Number(value) || 0).toFixed(1)}°`;
}

// The name the server keeps a view under when the kind of tip was not said.
export const ANY_TIPS = 'any';

// The kinds of tip to choose from: one whose kind is not said, then every tip in the tip list. Each says
// whether this camera already has a view for it. A kind with a saved view that is no longer in the tip
// list is still offered, by its id, so that its view can be seen and forgotten.
export function tipChoices(tipList, savedFor) {
  const saved = new Set(savedFor || []);
  const mark = (label, id) => (saved.has(id) ? `${label} (view saved)` : label);
  const choices = [{ id: '', label: mark('Tips of any kind', ANY_TIPS), saved: saved.has(ANY_TIPS) }];
  const listed = new Set([ANY_TIPS]);
  for (const tip of tipList || []) {
    const id = String((tip && tip.tip_id) || '');
    if (!id || listed.has(id)) continue;
    listed.add(id);
    choices.push({ id, label: mark(String(tip.label || id), id), saved: saved.has(id) });
  }
  for (const id of savedFor || []) {
    if (!listed.has(id)) choices.push({ id, label: mark(id, id), saved: true });
  }
  return choices;
}

// The kind of tip to show first: the one whose view was saved last, else the one not said.
export function firstChoice(savedFor) {
  const newest = (savedFor || [])[0];
  return !newest || newest === ANY_TIPS ? '' : newest;
}

// Where a camera's view of one kind of tip is read, found and forgotten.
export function viewPath(cameraId, tipId) {
  const base = `/api/vision/cameras/${encodeURIComponent(cameraId)}/tip-view`;
  return tipId ? `${base}?tip_id=${encodeURIComponent(tipId)}` : base;
}

// One line about a saved tip view, or about there being none.
export function describeSaved(record, now = Date.now() / 1000) {
  if (!record || !record.view) return 'No tip view is saved for this camera and these tips.';
  const view = record.view;
  const age = record.saved_at ? ageText(now - record.saved_at) : '';
  return `${record.count} tips, ${record.pitch_mm} mm apart, found in ${record.found_in || 'a picture'}${age}. `
    + `The picture had the ends on a ${degrees(view.tilt_deg)} slope and the tips fanned out by ${degrees(view.fan_deg)}; `
    + `straightened, it is ${Number(view.px_per_mm).toFixed(1)} pixels to the millimetre.`;
}

export function ageText(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return '';
  if (seconds < 90) return ' just now';
  if (seconds < 5400) return ` ${Math.round(seconds / 60)} minutes ago`;
  if (seconds < 129600) return ` ${Math.round(seconds / 3600)} hours ago`;
  return ` ${Math.round(seconds / 86400)} days ago`;
}

// What to say after asking for the tips to be found: a headline and the lines under it.
export function describeFind(result) {
  if (!result || !result.found) {
    const kept = result && result.tip_view ? ' The tip view saved before is still in use.' : '';
    return { ok: false, headline: `The tips were not found.${kept}`,
             lines: [result && result.problem ? result.problem : 'No reason was given.', ...((result && result.messages) || [])] };
  }
  return { ok: true, headline: result.saved ? 'Tips found and the view saved.' : 'Tips found; nothing was saved.',
           lines: [...(result.messages || [])] };
}

// Where the straightened picture is fetched from. `tick` only makes each address new.
export function framePath(cameraId, tipId, lines, tick) {
  const kind = tipId ? `tip_id=${encodeURIComponent(tipId)}&` : '';
  return `/api/vision/cameras/${encodeURIComponent(cameraId)}/tip-view/frame?${kind}lines=${lines ? 'true' : 'false'}&t=${tick}`;
}
