// Printed deck position cards on the camera calibration page.
//
// The server reads the cards in a picture and returns the points it used.
// These functions turn that answer into the page's own marks, the outlines
// drawn over the picture, and the rows listed beside it. Nothing here talks
// to the server or the page, so it can all be checked without a browser.

// A point this far from where the fit puts it is shown as out, as on hand-marked points.
export const OUT_PX = 6;

export const CARD_COLOURS = {
  good: '#52d273',      // used, and where the fit says
  out: '#f27a7a',       // used, and not where the fit says
  pending: '#ffffff',   // used, not solved yet
  unused: '#f2c14e',    // read, left out
  standing: '#7ab8f5',  // a standing marker: names its position, measures nothing
};

/** The page's marks for the points a card read returned: one per marker corner. */
export function cardMarks(points) {
  return (points || []).map((point, index) => ({
    id: `card/${point.marker}/${index}`,
    label: point.label,
    world: point.world,
    pixel: point.pixel,
    card: point.card,
    marker: point.marker,
  }));
}

function errorsByMark(marks, solvedPoints) {
  return marks.map((mark, index) => {
    const error = solvedPoints ? solvedPoints[index]?.error_px : undefined;
    return typeof error === 'number' ? error : null;
  });
}

/**
 * What to draw over the picture for the cards: one outline per marker.
 *
 * Markers in use come from the marks, so an outline follows the latest solve.
 * Markers that were read and left out, and standing markers, come from what
 * the server read. One marker of each card carries the card's caption: its
 * large position marker when that is among them.
 */
export function markerOutlines(marks, solvedPoints, readMarkers) {
  const errors = errorsByMark(marks || [], solvedPoints);
  const used = new Map();
  (marks || []).forEach((mark, index) => {
    if (mark.marker === undefined) return;
    const entry = used.get(mark.marker) || { card: mark.card, corners: [], errors: [] };
    entry.corners.push(mark.pixel);
    if (errors[index] !== null) entry.errors.push(errors[index]);
    used.set(mark.marker, entry);
  });
  const outlines = [];
  for (const [marker, entry] of used) {
    if (entry.corners.length !== 4) continue;
    const state = entry.errors.length < 4 ? 'pending' : Math.max(...entry.errors) > OUT_PX ? 'out' : 'good';
    outlines.push({ marker, card: entry.card, corners: entry.corners, state, caption: '' });
  }
  for (const read of readMarkers || []) {
    if (used.has(read.id) || !Array.isArray(read.corners) || read.corners.length !== 4) continue;
    const standing = String(read.role).startsWith('standing');
    outlines.push({
      marker: read.id, card: read.position, corners: read.corners,
      state: standing ? 'standing' : 'unused', caption: standing ? `Standing ${read.position}` : '',
    });
  }
  const flat = outlines.filter((outline) => outline.state !== 'standing');
  for (const card of new Set(flat.map((outline) => outline.card))) {
    const own = flat.filter((outline) => outline.card === card);
    (own.find((outline) => outline.marker === card) || own[0]).caption = `Card ${card}`;
  }
  return outlines;
}

/**
 * The rows listed beside the picture: one per card read, then one per standing marker seen.
 *
 * `cards` and `standing` are the server's account of the read; the marks say
 * which cards are still in use and, once solved, how far out each is.
 */
export function cardRows(cards, standing, marks, solvedPoints) {
  const errors = errorsByMark(marks || [], solvedPoints);
  const rows = [];
  for (const card of cards || []) {
    const own = (marks || []).map((mark, index) => ({ mark, error: errors[index] }))
      .filter(({ mark }) => mark.card === card.position);
    if (!own.length) {
      const why = card.used ? 'taken out' : card.note ? `left out, ${card.note}` : 'not used';
      rows.push({ card: card.position, state: 'unused', text: `Card ${card.position}: ${why}` });
      continue;
    }
    const markers = new Set(own.map(({ mark }) => mark.marker)).size;
    const count = `${markers} marker${markers === 1 ? '' : 's'}`;
    const solved = own.every(({ error }) => error !== null);
    if (!solved) {
      rows.push({ card: card.position, state: 'pending', text: `Card ${card.position}: ${count}` });
      continue;
    }
    const rms = Math.sqrt(own.reduce((sum, { error }) => sum + error * error, 0) / own.length);
    rows.push({
      card: card.position, state: rms > OUT_PX ? 'out' : 'good',
      text: `Card ${card.position}: ${count}, ${rms.toFixed(1)} px out`,
    });
  }
  for (const position of standing || []) {
    rows.push({ card: position, state: 'standing', text: `Standing marker for position ${position}: seen, not measured from` });
  }
  return rows;
}

/** The marks left after taking away the last thing added: one hand-marked point, or one whole card. */
export function withoutLast(marks) {
  if (!marks.length) return [];
  const last = marks[marks.length - 1];
  if (last.card === undefined) return marks.slice(0, -1);
  return marks.filter((mark) => mark.card !== last.card);
}

/**
 * Cards stood on something of known height, as typed: "5=14.4, 9=41" gives {5: 14.4, 9: 41}.
 * Throws with a plain reason for anything that is not a deck position and a height.
 */
export function parseRaised(text) {
  const raised = {};
  for (const part of String(text || '').split(/[,;\s]+/).filter(Boolean)) {
    const match = /^([1-9])\s*[=:]\s*(\d+(?:\.\d+)?)$/.exec(part);
    if (!match) throw new Error(`"${part}" is not a deck position and a height, such as 5=14.4`);
    raised[match[1]] = Number(match[2]);
  }
  return raised;
}

/** Plain lines about a card read, to show under the fit. */
export function describeCardRead(result) {
  const lines = [];
  const used = (result.cards || []).filter((card) => card.used);
  if (!result.calibration) {
    lines.push(result.problem || 'The cards could not place the camera.');
  } else {
    const markers = used.reduce((sum, card) => sum + card.markers_used, 0);
    lines.push(`From ${used.length} card${used.length === 1 ? '' : 's'} (${used.map((card) => card.position).join(', ')}), ${markers} markers.`);
  }
  const placed = result.placed || {};
  if (placed.card_thickness_mm) lines.push(`Cards taken to be ${placed.card_thickness_mm} mm thick.`);
  for (const [position, height] of Object.entries(placed.raised_mm || {})) {
    if (height) lines.push(`Card ${position} taken to be raised ${height} mm.`);
  }
  if (result.mirrored_picture) lines.push('The picture had to be read as a mirror image.');
  lines.push(...(result.messages || []));
  return lines;
}
