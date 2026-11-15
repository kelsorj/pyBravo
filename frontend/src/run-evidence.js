// Pictures and clips recorded during a run.
//
// The server records every workflow run: its events in order, a picture from
// each camera when a step starts and ends, and a clip around anything that
// goes wrong. This module turns that record into something to look at. The
// functions at the top are plain data handling and are tested under Node;
// the ones below build page elements.

// The address of one stored file. Each part of the name is encoded on its own
// so the slashes between folders survive.
export function runFileUrl(apiBase, runId, file) {
    const name = String(file).split('/').map(encodeURIComponent).join('/');
    return `${apiBase}/api/runs/${encodeURIComponent(runId)}/files/${name}`;
}

// "0:07", "3:25", "1:02:03".
export function formatClock(seconds) {
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const rest = String(total % 60).padStart(2, '0');
    return hours ? `${hours}:${String(minutes).padStart(2, '0')}:${rest}` : `${minutes}:${rest}`;
}

const STATUS_LABELS = {
    running: 'Running', completed: 'Completed', aborted: 'Aborted', error: 'Stopped on an error',
    interrupted: 'Interrupted',
};

export function statusLabel(status) {
    return STATUS_LABELS[status] || String(status || 'Unknown');
}

const END_OF_RUN = 'flow/End';

// "liquid/Aspirate" -> "Aspirate".
export function taskLabel(taskName) {
    const text = String(taskName || '');
    if (text === END_OF_RUN) return 'End of run';
    return text.includes('/') ? text.slice(text.lastIndexOf('/') + 1) : text || 'Step';
}

// One line saying what a run was.
export function describeRun(record) {
    const kind = record.mode === 'simulate' ? 'Simulation' : 'On the instrument';
    const parts = [kind, statusLabel(record.status)];
    if (record.started_at && record.ended_at) parts.push(formatClock(record.ended_at - record.started_at));
    const evidence = record.evidence || {};
    if (evidence.snapshots) parts.push(`${evidence.snapshots} picture${evidence.snapshots === 1 ? '' : 's'}`);
    if (evidence.clips) parts.push(`${evidence.clips} clip${evidence.clips === 1 ? '' : 's'}`);
    return parts.join(' · ');
}

// The event types a run view needs. Positions and variable snapshots are
// most of a log and are left out.
export const VIEW_EVENT_TYPES = [
    'workflow:start', 'workflow:node_start', 'workflow:node_complete', 'workflow:task_aborted',
    'workflow:task_warning', 'workflow:script_error', 'workflow:error', 'workflow:complete',
    'workflow:evidence', 'workflow:evidence_gap', 'workflow:evidence_resumed',
    'workflow:check', 'workflow:check_override',
    'engine:step_error', 'engine:error_action',
];

// A run's events as steps, each with its pictures, failures and clips.
export function stepsFromEvents(events) {
    const steps = [];
    const gaps = [];
    const checks = [];          // camera checks, in the order they were made
    const loose = [];           // pictures and clips that belong to no step
    const latestByNode = new Map();
    let current = null;
    let lastCheck = null;
    let error = null;
    let started = null;
    let ended = null;

    const stepForSeq = (seq) => {
        let found = null;
        for (const step of steps) {
            if (step.startSeq <= seq) found = step;
            else break;
        }
        return found;
    };

    for (const event of events || []) {
        const time = Number(event.run_time) || null;
        if (started === null && time) started = time;
        if (time) ended = time;
        switch (event.type) {
            case 'workflow:node_start':
                current = {
                    nodeId: event.node_id, taskName: event.task_name || '', startSeq: event.run_seq,
                    endSeq: null, startTime: time, endTime: null, status: 'running', error: '',
                    pictures: [], incidents: [], clips: [], warnings: [], checks: [],
                };
                steps.push(current);
                latestByNode.set(event.node_id, current);
                break;
            case 'workflow:node_complete': {
                const step = latestByNode.get(event.node_id);
                if (step) {
                    step.endSeq = event.run_seq;
                    step.endTime = time;
                    if (step.status === 'running') step.status = 'ok';
                }
                break;
            }
            case 'workflow:task_warning': {
                const step = latestByNode.get(event.node_id) || current;
                if (step) step.warnings.push(String(event.warning || ''));
                break;
            }
            case 'workflow:task_aborted':
            case 'workflow:script_error': {
                const step = latestByNode.get(event.node_id) || current;
                if (step) {
                    step.status = 'failed';
                    step.error = String(event.error || '');
                    step.endTime = step.endTime || time;
                }
                break;
            }
            case 'engine:step_error':
                if (current) {
                    current.incidents.push({
                        seq: event.run_seq, time, task: event.task || '', step: event.step || '',
                        error: String(event.error || ''), action: null,
                    });
                }
                break;
            case 'engine:error_action':
                if (current && current.incidents.length) {
                    const incident = current.incidents[current.incidents.length - 1];
                    if (incident.action === null) incident.action = String(event.action || '');
                }
                break;
            case 'workflow:evidence': {
                const step = stepForSeq(Number(event.for_seq) || 0);
                const target = step || null;
                if (event.kind === 'clip') {
                    const clip = {
                        camera: event.camera, file: event.file, frames: event.frames || 0,
                        incidentAt: event.incident_at || null, forSeq: event.for_seq,
                    };
                    (target ? target.clips : loose).push(clip);
                } else {
                    const picture = {
                        phase: event.phase || '', camera: event.camera, file: event.file,
                        offsetMs: Number(event.offset_ms) || 0, capturedAt: event.captured_at || null,
                        forSeq: event.for_seq,
                    };
                    (target ? target.pictures : loose).push(picture);
                }
                break;
            }
            case 'workflow:check': {
                const check = {
                    check: event.check, policy: event.policy, decision: event.decision, attempt: event.attempt || 1,
                    summary: event.summary || {}, findings: event.findings || [], pictures: event.pictures || [],
                    taskName: event.task_name || '', nodeId: event.node_id, time, overridden: false,
                };
                // A check after a step belongs to that step; the deck check belongs to the run.
                const step = event.check === 'step' ? latestByNode.get(event.node_id) : null;
                (step ? step.checks : checks).push(check);
                lastCheck = check;
                break;
            }
            case 'workflow:check_override':
                // The operator looked and chose to run anyway.
                if (lastCheck) lastCheck.overridden = true;
                break;
            case 'workflow:evidence_gap':
                gaps.push({ camera: event.camera, reason: String(event.reason || ''), from: time, to: null });
                break;
            case 'workflow:evidence_resumed': {
                const open = gaps.filter((gap) => gap.camera === event.camera && gap.to === null).pop();
                if (open) open.to = time;
                break;
            }
            case 'workflow:error':
                error = String(event.error || 'Unknown error');
                if (current && current.status === 'running') {
                    current.status = 'failed';
                    current.error = current.error || error;
                }
                break;
            case 'workflow:complete':
                if (current && current.status === 'running') current.status = event.status === 'aborted' ? 'failed' : 'ok';
                break;
            default:
                break;
        }
    }
    return { steps, gaps, checks, loose, error, started, ended };
}

// How far a picture is from the moment it stands for, in words.
export function describeOffset(offsetMs) {
    const offset = Math.round(Number(offsetMs) || 0);
    if (Math.abs(offset) < 1000) return `${offset >= 0 ? '+' : '−'}${Math.abs(offset)} ms`;
    return `${offset >= 0 ? '+' : '−'}${(Math.abs(offset) / 1000).toFixed(1)} s`;
}

const PHASE_LABELS = { start: 'Start', end: 'End', incident: 'At the failure' };

export function phaseLabel(phase) {
    return PHASE_LABELS[phase] || String(phase || '');
}

// What a picture shows: "Aspirate · Start". The last node of a run is one
// moment, not a step with a start and an end.
export function pictureLabel(taskName, phase) {
    return taskName === END_OF_RUN ? taskLabel(taskName) : `${taskLabel(taskName)} · ${phaseLabel(phase)}`;
}

// ── Page elements ───────────────────────────────────────────────────

function element(tag, properties = {}, children = []) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(properties)) {
        if (name === 'style') node.style.cssText = value;
        else if (name === 'text') node.textContent = value;
        else if (name.startsWith('on')) node.addEventListener(name.slice(2), value);
        else node.setAttribute(name, value);
    }
    for (const child of children) node.append(child);
    return node;
}

// A full-size view of one picture, closed by clicking it or pressing Escape.
export function showPicture(url, caption = '') {
    const close = () => {
        overlay.remove();
        document.removeEventListener('keydown', onKey);
    };
    const onKey = (event) => {
        if (event.key === 'Escape') close();
    };
    const overlay = element('div', {
        style: 'position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.88);display:flex;flex-direction:column;'
            + 'align-items:center;justify-content:center;gap:10px;cursor:zoom-out;padding:24px;',
        onclick: close,
    }, [
        element('img', { src: url, alt: caption, style: 'max-width:100%;max-height:90%;border-radius:6px;' }),
        element('div', { text: caption, style: 'color:#ddd;font:13px system-ui,sans-serif;' }),
    ]);
    document.addEventListener('keydown', onKey);
    document.body.append(overlay);
}

// One picture as a small tile that opens full size.
export function pictureTile({ apiBase, runId, picture, label, height = 84 }) {
    const url = runFileUrl(apiBase, runId, picture.file);
    const caption = `${label} · ${picture.camera} · ${describeOffset(picture.offsetMs)}`;
    return element('button', {
        type: 'button', title: `${caption}. Click to enlarge.`,
        style: 'padding:0;border:1px solid rgba(128,128,128,0.4);border-radius:6px;background:#000;cursor:zoom-in;'
            + 'overflow:hidden;display:block;flex:0 0 auto;',
        onclick: () => showPicture(url, caption),
    }, [element('img', { src: url, alt: caption, loading: 'lazy', style: `display:block;height:${height}px;width:auto;` })]);
}

// The strip of step pictures shown under the Designer's scrubber while a run
// is going. Feed it every workflow event.
export function createEvidenceStrip(container, options = {}) {
    const apiBase = options.apiBase || window.location.origin;
    const limit = options.limit || 60;
    let runId = null;
    const taskNames = new Map();

    const note = element('div', { style: 'font-size:10px;opacity:0.75;margin-bottom:4px;display:flex;gap:8px;align-items:center;' });
    const row = element('div', { style: 'display:flex;gap:4px;overflow-x:auto;padding-bottom:4px;' });
    container.replaceChildren(note, row);
    container.style.display = 'none';

    function setNote(text) {
        const link = runId ? element('a', {
            href: `/runs#${encodeURIComponent(runId)}`, target: '_blank', rel: 'noopener noreferrer',
            text: 'Open run record', style: 'color:inherit;',
        }) : '';
        note.replaceChildren(element('span', { text }), link);
    }

    return {
        get runId() {
            return runId;
        },
        handle(event) {
            if (!event || typeof event.type !== 'string') return;
            if (event.type === 'workflow:start') {
                runId = event.run_id || null;
                taskNames.clear();
                row.replaceChildren();
                container.style.display = runId ? '' : 'none';
                if (runId) setNote('Recording this run.');
                return;
            }
            if (!runId || event.run_id !== runId) return;
            if (event.type === 'workflow:node_start') {
                taskNames.set(event.node_id, event.task_name || '');
            } else if (event.type === 'workflow:evidence' && event.kind === 'snapshot') {
                const label = pictureLabel(event.task_name || taskNames.get(event.node_id), event.phase);
                const tile = pictureTile({
                    apiBase, runId, label, height: 54,
                    picture: { file: event.file, camera: event.camera, offsetMs: event.offset_ms },
                });
                if (event.phase === 'incident') tile.style.borderColor = '#f27a7a';
                row.append(tile);
                while (row.children.length > limit) row.firstChild.remove();
                row.scrollLeft = row.scrollWidth;
                setNote('Pictures from this run.');
                if (event.phase === 'incident' && typeof options.onIncidentPicture === 'function') {
                    options.onIncidentPicture(runFileUrl(apiBase, runId, event.file), event);
                }
            } else if (event.type === 'workflow:evidence' && event.kind === 'clip') {
                setNote('A clip of the failure was saved.');
            } else if (event.type === 'workflow:evidence_gap') {
                setNote(event.camera === '*' ? 'No pictures: the cameras cannot be reached.'
                    : `No pictures from camera ${event.camera}.`);
            } else if (event.type === 'workflow:evidence_resumed') {
                setNote('Pictures from this run.');
            }
        },
    };
}

// Plays a stored clip: the frames around an incident, at the speed they were
// taken, with a slider to step through them.
export function createClipPlayer(container, { apiBase, runId, file }) {
    const image = element('img', { alt: 'Clip', style: 'display:block;width:100%;height:auto;background:#000;border-radius:6px;min-height:120px;' });
    const slider = element('input', { type: 'range', min: '0', max: '0', value: '0', style: 'flex:1;min-width:0;' });
    const button = element('button', { type: 'button', text: 'Play', style: 'min-width:64px;' });
    const label = element('span', { text: 'Loading…', style: 'font-size:12px;opacity:0.8;min-width:150px;text-align:right;' });
    container.replaceChildren(image, element('div', { style: 'display:flex;gap:8px;align-items:center;margin-top:6px;' }, [button, slider, label]));

    let frames = [];
    let incidentAt = null;
    let index = 0;
    let timer = null;

    function show(next) {
        if (!frames.length) return;
        index = Math.max(0, Math.min(frames.length - 1, next));
        const frame = frames[index];
        image.src = runFileUrl(apiBase, runId, frame.file);
        slider.value = String(index);
        const relative = incidentAt === null ? frame.captured_at - frames[0].captured_at : frame.captured_at - incidentAt;
        const sign = relative >= 0 ? '+' : '−';
        const what = incidentAt === null ? 'from the start' : (relative >= 0 ? 'after the failure' : 'before the failure');
        label.textContent = `${sign}${Math.abs(relative).toFixed(1)} s ${what}`;
        // Fetch the next frame ahead of time so playback does not flicker.
        if (index + 1 < frames.length) new Image().src = runFileUrl(apiBase, runId, frames[index + 1].file);
    }

    function stop() {
        clearTimeout(timer);
        timer = null;
        button.textContent = 'Play';
    }

    function step() {
        if (index + 1 >= frames.length) {
            stop();
            return;
        }
        const wait = Math.max(20, Math.min(500, (frames[index + 1].captured_at - frames[index].captured_at) * 1000));
        timer = setTimeout(() => {
            show(index + 1);
            step();
        }, wait);
    }

    button.addEventListener('click', () => {
        if (timer) {
            stop();
            return;
        }
        if (index + 1 >= frames.length) show(0);
        button.textContent = 'Pause';
        step();
    });
    slider.addEventListener('input', () => {
        stop();
        show(Number(slider.value));
    });

    fetch(runFileUrl(apiBase, runId, file)).then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
    }).then((clip) => {
        frames = Array.isArray(clip.frames) ? clip.frames : [];
        incidentAt = typeof clip.incident_at === 'number' ? clip.incident_at : null;
        slider.max = String(Math.max(0, frames.length - 1));
        if (!frames.length) {
            label.textContent = 'This clip has no frames.';
            return;
        }
        // Open on the moment of the failure, not twenty seconds before it.
        const atIncident = incidentAt === null ? 0 : frames.findIndex((frame) => frame.captured_at >= incidentAt);
        show(atIncident < 0 ? frames.length - 1 : atIncident);
    }).catch((error) => {
        label.textContent = `Could not load the clip: ${error.message}`;
    });

    return { stop };
}

// ── Comparing with a reference run ───────────────────────────────────

export const COMPARISON_LABELS = {
    same: 'Same as the reference', different: 'Differs from the reference',
    unclear: 'Differs a little from the reference', unknown: 'Could not be compared',
};

export const COMPARISON_COLOURS = { same: '#52d273', different: '#f27a7a', unclear: '#f0c35b', unknown: '#8a8fa8' };

// A comparison's results, by the picture file each is about.
export function comparisonByFile(comparison) {
    const found = {};
    for (const item of (comparison && comparison.pictures) || []) found[item.file] = item;
    return found;
}

// One line saying how a run compares with its reference.
export function describeComparison(comparison) {
    const summary = (comparison && comparison.summary) || {};
    const total = (summary.same || 0) + (summary.different || 0) + (summary.unclear || 0) + (summary.unknown || 0);
    if (!total) return 'No pictures of this run have a counterpart in the reference run.';
    const parts = [`${summary.same || 0} of ${total} step pictures look the same as the reference`];
    if (summary.different) parts.push(`${summary.different} differ`);
    if (summary.unclear) parts.push(`${summary.unclear} differ a little`);
    if (summary.unknown) parts.push(`${summary.unknown} could not be compared`);
    let text = `${parts.join(', ')}.`;
    if (comparison.only_in_run) text += ` ${comparison.only_in_run} picture(s) of this run have no counterpart.`;
    if (comparison.only_in_reference) text += ` ${comparison.only_in_reference} picture(s) of the reference have none here.`;
    return text;
}

// This run's picture beside the reference's, with the places that differ boxed.
export function showComparison({ apiBase, runId, referenceId, item, label }) {
    const close = () => {
        overlay.remove();
        document.removeEventListener('keydown', onKey);
    };
    const onKey = (event) => {
        if (event.key === 'Escape') close();
    };
    const side = (title, url, cells) => {
        const frame = element('div', { style: 'position:relative;line-height:0;' });
        const image = element('img', { src: url, alt: title, style: 'display:block;width:100%;height:auto;border-radius:6px;' });
        frame.append(image);
        if (cells && cells.length && item.width && item.height) {
            const layer = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
            layer.setAttribute('viewBox', `0 0 ${item.width} ${item.height}`);
            layer.setAttribute('preserveAspectRatio', 'none');
            layer.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;pointer-events:none;';
            for (const cell of cells) {
                const [x0, y0, x1, y1] = cell.box;
                const box = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
                box.setAttribute('x', x0);
                box.setAttribute('y', y0);
                box.setAttribute('width', x1 - x0);
                box.setAttribute('height', y1 - y0);
                box.setAttribute('fill', 'rgba(242,122,122,0.18)');
                box.setAttribute('stroke', '#f27a7a');
                box.setAttribute('stroke-width', '1.5');
                box.setAttribute('vector-effect', 'non-scaling-stroke');
                layer.append(box);
            }
            frame.append(layer);
        }
        return element('div', { style: 'display:grid;gap:6px;min-width:0;' }, [
            element('div', { text: title, style: 'color:#ddd;font:13px system-ui,sans-serif;' }), frame,
        ]);
    };
    const verdict = COMPARISON_LABELS[item.verdict] || item.verdict;
    const overlay = element('div', {
        style: 'position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.9);display:grid;align-content:center;gap:12px;'
            + 'padding:24px;cursor:zoom-out;overflow:auto;',
        onclick: close,
    }, [
        element('div', { text: `${label}: ${verdict}${item.reason ? ` (${item.reason})` : ''}. Boxes mark where the two pictures differ.`, style: `color:${COMPARISON_COLOURS[item.verdict] || '#fff'};font:14px system-ui,sans-serif;` }),
        element('div', { style: 'display:grid;grid-template-columns:1fr 1fr;gap:12px;' }, [
            side('Reference run', runFileUrl(apiBase, referenceId, item.reference_file), null),
            side('This run', runFileUrl(apiBase, runId, item.file), item.cells),
        ]),
    ]);
    document.addEventListener('keydown', onKey);
    document.body.append(overlay);
}

// ── Camera checks ────────────────────────────────────────────────────

// Choices for one step's own setting: the workflow's, or one of the four.
export const STEP_CHECK_CHOICES = [
    { value: '', label: 'As the workflow says' },
    { value: 'off', label: 'Off' },
    { value: 'record', label: 'Record only' },
    { value: 'advise', label: 'Advise' },
    { value: 'require', label: 'Require' },
];

// Steps a camera can look at afterwards, and what it looks for.
export const STEP_CHECKS = {
    'tips/TipsOn': 'that tips are on the head',
    'tips/TipsOff': 'that the tips have gone from the head',
    'plate/PickPlace': 'the deck again', 'plate/Stack': 'the deck again', 'plate/Destack': 'the deck again',
    'plate/Mount': 'the deck again', 'plate/Unmount': 'the deck again', 'plate/Delid': 'the deck again',
    'plate/Relid': 'the deck again',
};

export const DECK_CHECK_POLICIES = [
    { value: 'off', label: 'Off', detail: 'The cameras are not asked.' },
    { value: 'record', label: 'Record only', detail: 'The check is made and kept with the run. It never holds the run.' },
    { value: 'advise', label: 'Advise (default)', detail: 'A clear mismatch holds the run until you have looked and chosen. Anything the cameras could not judge is recorded and does not hold it.' },
    { value: 'require', label: 'Require', detail: 'The run starts only when every position was seen and matched. A mismatch, a position that could not be checked, or cameras that cannot be reached all hold it, and it cannot be waved through.' },
];

const VERDICT_COLOURS = { ok: '#52d273', mismatch: '#f27a7a', unknown: '#f0c35b' };

const CHOICE_LABELS = { continue: 'Run anyway', retry: 'Check again', abort: 'Stop the run' };

// One line for the run panel about a finished check.
export function describeCheck(event) {
    const summary = event.summary || {};
    const parts = [];
    if (summary.mismatch) parts.push(`${summary.mismatch} not as expected`);
    if (summary.unknown) parts.push(`${summary.unknown} could not be checked`);
    if (summary.ok) parts.push(`${summary.ok} as expected`);
    const what = parts.length ? parts.join(', ') : 'nothing was checked';
    const name = event.check === 'step' ? `Camera check after ${taskLabel(event.taskName || event.task_name)}`
        : 'Camera deck check';
    return `${name} (${event.policy}): ${what}.`;
}

// What a finding says, in words an operator can act on.
export function describeFinding(finding) {
    if (finding.check === 'tips_on_head') {
        if (finding.verdict === 'mismatch') {
            return finding.expected === 'present' ? 'The camera does not see tips on the head.'
                : 'The camera still sees something under the head where the tips were.';
        }
        if (finding.verdict === 'unknown') return `Tips on the head could not be checked (${finding.reason || 'no reason given'}).`;
        return 'Tips on the head: as expected.';
    }
    if (finding.check === 'tips_uniformity') {
        if (finding.verdict === 'mismatch') return `The tips do not all look alike: ${finding.reason || 'one column differs'}.`;
        if (finding.verdict === 'unknown') return `The tips could not be compared with each other (${finding.reason || 'no reason given'}).`;
        return 'Every column of tips looks like the others.';
    }
    const place = `Position ${finding.location}`;
    if (finding.verdict === 'mismatch') {
        return finding.observed === 'occupied'
            ? `${place}: something is there. The deck model has nothing in it.`
            : `${place}: looks empty. The deck model has ${finding.expected_label || 'labware'} there.`;
    }
    if (finding.verdict === 'unknown') return `${place}: could not be checked (${finding.reason || 'no reason given'}).`;
    return `${place}: as expected.`;
}

// Findings worth an operator's attention first: mismatches, then unknowns.
export function findingsToShow(findings) {
    const order = { mismatch: 0, unknown: 1, ok: 2 };
    return [...(findings || [])]
        .filter((finding) => finding.verdict !== 'ok')
        .sort((a, b) => (order[a.verdict] - order[b.verdict]) || ((a.location || 0) - (b.location || 0)));
}

// A picture a check judged from, with each position it looked at outlined:
// green as expected, red not as expected, yellow could not tell.
export function checkPicture({ apiBase, runId, picture, findings }) {
    const frame = element('div', { style: 'position:relative;line-height:0;border-radius:6px;overflow:hidden;background:#000;' });
    const image = element('img', {
        src: runFileUrl(apiBase, runId, picture.file), alt: `What camera ${picture.camera} saw`,
        style: 'display:block;width:100%;height:auto;',
    });
    const layer = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    layer.setAttribute('preserveAspectRatio', 'none');
    layer.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;pointer-events:none;';
    image.addEventListener('load', () => {
        layer.setAttribute('viewBox', `0 0 ${image.naturalWidth} ${image.naturalHeight}`);
        for (const finding of findings || []) {
            if (finding.camera !== picture.camera || !(finding.region_px || []).length) continue;
            const colour = VERDICT_COLOURS[finding.verdict] || '#ffffff';
            const outline = document.createElementNS('http://www.w3.org/2000/svg', 'polygon');
            outline.setAttribute('points', finding.region_px.map(([x, y]) => `${x},${y}`).join(' '));
            outline.setAttribute('fill', 'none');
            outline.setAttribute('stroke', colour);
            outline.setAttribute('stroke-width', '2');
            outline.setAttribute('vector-effect', 'non-scaling-stroke');
            const label = document.createElementNS('http://www.w3.org/2000/svg', 'text');
            const cx = finding.region_px.reduce((sum, point) => sum + point[0], 0) / finding.region_px.length;
            const cy = finding.region_px.reduce((sum, point) => sum + point[1], 0) / finding.region_px.length;
            label.setAttribute('x', cx);
            label.setAttribute('y', cy);
            label.setAttribute('fill', colour);
            label.setAttribute('font-size', Math.max(14, image.naturalWidth / 40));
            label.setAttribute('font-family', 'system-ui, sans-serif');
            label.setAttribute('text-anchor', 'middle');
            label.setAttribute('paint-order', 'stroke');
            label.setAttribute('stroke', 'rgba(0,0,0,0.8)');
            label.setAttribute('stroke-width', '3');
            label.textContent = String(finding.location);
            layer.append(outline, label);
        }
    });
    frame.append(image, layer);
    return frame;
}

// The dialog shown while a run is held on a camera check. `onAnswer` is called
// once with 'continue', 'retry' or 'abort'. Only the choices the server offers
// are shown: a required check never offers to run anyway.
export function showCheckHold({ apiBase, event, onAnswer }) {
    const existing = document.getElementById('check-hold-dialog');
    if (existing) existing.remove();
    const required = event.policy === 'require';
    const answer = (choice) => {
        overlay.remove();
        onAnswer(choice);
    };
    const pictures = element('div', { style: 'display:grid;gap:8px;' });
    for (const picture of event.pictures || []) {
        if (!event.run_id) break;
        pictures.append(
            element('div', { text: `Camera ${picture.camera}. Not live: this is the picture the check judged from.`, style: 'font-size:11px;opacity:0.75;' }),
            checkPicture({ apiBase, runId: event.run_id, picture, findings: event.findings }),
        );
    }
    const buttons = element('div', { style: 'display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;' });
    for (const choice of event.choices || ['retry', 'abort']) {
        if (!CHOICE_LABELS[choice]) continue;
        const primary = choice === 'retry';
        buttons.append(element('button', {
            type: 'button', text: CHOICE_LABELS[choice], 'data-choice': choice,
            style: `padding:7px 14px;border-radius:6px;cursor:pointer;font:inherit;border:1px solid ${primary ? '#646cff' : '#4a4f6a'};`
                + `background:${primary ? '#646cff' : '#262a40'};color:${choice === 'abort' ? '#ff9a9a' : '#fff'};`,
            onclick: () => answer(choice),
        }));
    }
    const overlay = element('div', {
        id: 'check-hold-dialog', role: 'dialog', 'aria-modal': 'true',
        style: 'position:fixed;inset:0;z-index:10001;background:rgba(0,0,0,0.6);display:flex;align-items:center;justify-content:center;padding:20px;',
    }, [
        element('div', {
            style: 'width:min(720px,100%);max-height:92vh;overflow:auto;background:#1a1b2b;color:#e7e9f4;border:1px solid #f0c35b;'
                + 'border-radius:12px;padding:18px;display:grid;gap:12px;font-family:system-ui,sans-serif;',
        }, [
            element('div', { text: required ? 'Run held: the required camera check did not pass' : 'Run held: the camera sees something unexpected', style: 'font-size:16px;font-weight:600;color:#f0c35b;' }),
            element('div', { text: event.message || '', style: 'font-size:13px;line-height:1.45;white-space:pre-wrap;' }),
            pictures,
            buttons,
        ]),
    ]);
    document.body.append(overlay);
    return { close: () => overlay.remove() };
}

if (typeof window !== 'undefined') {
    window.PyBravoRunEvidence = {
        runFileUrl, formatClock, statusLabel, taskLabel, describeRun, stepsFromEvents, describeOffset, phaseLabel,
        pictureLabel, COMPARISON_LABELS, COMPARISON_COLOURS, comparisonByFile, describeComparison, showComparison,
        STEP_CHECK_CHOICES, STEP_CHECKS, DECK_CHECK_POLICIES, describeCheck, describeFinding, findingsToShow, checkPicture, showCheckHold,
        showPicture, pictureTile, createEvidenceStrip, createClipPlayer, VIEW_EVENT_TYPES,
    };
}
