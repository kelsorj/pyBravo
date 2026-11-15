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
    'engine:step_error', 'engine:error_action',
];

// A run's events as steps, each with its pictures, failures and clips.
export function stepsFromEvents(events) {
    const steps = [];
    const gaps = [];
    const loose = [];           // pictures and clips that belong to no step
    const latestByNode = new Map();
    let current = null;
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
                    pictures: [], incidents: [], clips: [], warnings: [],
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
    return { steps, gaps, loose, error, started, ended };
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

if (typeof window !== 'undefined') {
    window.PyBravoRunEvidence = {
        runFileUrl, formatClock, statusLabel, taskLabel, describeRun, stepsFromEvents, describeOffset, phaseLabel,
        pictureLabel,
        showPicture, pictureTile, createEvidenceStrip, createClipPlayer, VIEW_EVENT_TYPES,
    };
}
