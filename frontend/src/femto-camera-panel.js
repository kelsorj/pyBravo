// Controls and native depth beside the normal RGB camera view.
export function nativeDepthPixel(bounds, width, height, clientX, clientY) {
    if (!(width > 0 && height > 0 && bounds.width > 0 && bounds.height > 0)) return null;
    const scale = Math.min(bounds.width / width, bounds.height / height);
    const left = bounds.left + (bounds.width - width * scale) / 2;
    const top = bounds.top + (bounds.height - height * scale) / 2;
    const x = Math.floor((clientX - left) / scale), y = Math.floor((clientY - top) / scale);
    return x >= 0 && x < width && y >= 0 && y < height ? {x, y} : null;
}

export function describeFemtoStatus(status) {
    const mode = status.depth_mode === 'wfov-binned' ? 'Wide field' : 'Narrow field';
    const backend = status.conversion_backend === 'native' ? 'Native macOS · Metal'
        : status.conversion_backend === 'docker' ? 'Linux converter · Docker' : '';
    const rate = Number.isFinite(status.depth_fps) ? `${status.depth_fps.toFixed(1)} depth fps` : '';
    const coverage = Number.isFinite(status.valid_within_illumination_fraction)
        ? `${Math.round(status.valid_within_illumination_fraction * 100)}% valid inside illumination`
        : Number.isFinite(status.valid_depth_fraction) ? `${Math.round(status.valid_depth_fraction * 100)}% valid depth` : '';
    const freshness = status.live === true ? 'Live' : status.error || status.converter_error || 'Waiting for fresh frames';
    return [freshness, backend, mode, rate, coverage].filter(Boolean).join(' · ');
}

export function describeFemtoCalibration(value) {
    if (typeof value.summary === 'string') return value.summary;
    if (typeof value.message === 'string') return value.message;
    return ({idle: 'No deck check has run yet.', running: 'Checking visible deck geometry…',
        complete: 'Deck check complete. Review the measurements below.', failed: 'Deck check failed.'})[value.status]
        || 'Review the latest calibration measurements below.';
}

export function createFemtoCameraPanel(container, {apiBase, fetcher = globalThis.fetch, onLiveState} = {}) {
    let camera = null, active = true, timer = null, generation = 0, imageUrl = null;
    let lastStatus = 0, lastCalibration = 0, busy = false, lastLive = false;
    let calibrationRequest = 0;
    let drawnSequence = null, drawnStreamId = null;
    const depth = document.createElement('img');
    depth.alt = 'Native depth from the Femto camera, separate from the RGB sensor';
    depth.style.cssText = 'display:block;width:100%;height:auto;min-height:120px;object-fit:contain;background:#000;border-radius:6px';
    const label = document.createElement('div');
    label.textContent = 'Axial depth · millimetres';
    const legend = document.createElement('div');
    legend.style.cssText = 'margin:8px 0;font-size:11px';
    const gradient = document.createElement('div'); gradient.style.cssText = 'height:7px;border-radius:3px;background:linear-gradient(90deg,#30123b,#466be3,#28bbec,#32f298,#a4fc3c,#e3bc31,#f4621b,#c62d06,#7a0403)';
    const ends = document.createElement('div'); ends.style.cssText = 'display:flex;justify-content:space-between';
    const near = document.createElement('span'), far = document.createElement('span'); near.textContent = '150 mm'; far.textContent = '800 mm'; ends.append(near, far); legend.append(gradient, ends);
    const view = document.createElement('select');
    view.setAttribute('aria-label', 'Depth camera view');
    for (const [value, text] of [['native', 'Depth distance'], ['registered', 'RGB aligned to depth']]) {
        const option = document.createElement('option'); option.value = value; option.textContent = text; view.append(option);
    }
    const pointReadout = document.createElement('div');
    pointReadout.style.cssText = 'font-size:12px;margin:6px 0';
    pointReadout.textContent = 'Click depth to inspect distance and measurement stability.';
    const explanation = document.createElement('div');
    explanation.textContent = 'Depth keeps the full sensor view. Registered RGB uses this camera’s factory 3D calibration; black pixels have no shared valid observation.';
    explanation.style.cssText = 'font-size:12px;opacity:.75;margin:6px 0';
    const status = document.createElement('div');
    status.setAttribute('role', 'status');
    status.style.cssText = 'font-size:12px;margin:6px 0';
    const controls = document.createElement('div');
    controls.className = 'form-row';
    controls.style.flexWrap = 'wrap';
    const start = document.createElement('button');
    start.textContent = 'Start camera';
    const stop = document.createElement('button');
    stop.textContent = 'Stop camera';
    const mode = document.createElement('select');
    mode.setAttribute('aria-label', 'Depth field of view');
    for (const [value, text] of [['nfov', 'Narrow field'], ['wfov-binned', 'Wide field']]) {
        const option = document.createElement('option');
        option.value = value; option.textContent = text; mode.append(option);
    }
    const calibrate = document.createElement('button');
    calibrate.textContent = 'Check deck calibration';
    for (const button of [start, stop, calibrate]) { button.type = 'button'; button.className = 'btn btn-sm'; }
    controls.append(start, stop, mode, calibrate);
    const calibration = document.createElement('div');
    calibration.style.cssText = 'font-size:12px;margin:6px 0';
    const review = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = 'Review calibration measurements';
    const record = document.createElement('pre');
    record.style.cssText = 'max-height:240px;overflow:auto;white-space:pre-wrap;font-size:11px';
    const previousRuns = document.createElement('select');
    const evidence = document.createElement('div');
    evidence.style.cssText = 'font-size:12px;overflow:auto;margin:8px 0';
    previousRuns.setAttribute('aria-label', 'Saved calibration check');
    const raw = document.createElement('details');
    const rawTitle = document.createElement('summary'); rawTitle.textContent = 'Full measurement record';
    raw.append(rawTitle, record);
    review.append(summary, previousRuns, evidence, raw);
    container.replaceChildren(label, view, depth, legend, pointReadout, explanation, controls, status, calibration, review);
    container.hidden = true;

    const path = (suffix) => `${apiBase}/api/vision/cameras/${encodeURIComponent(camera.id)}${suffix}`;
    const visible = () => active && camera && !document.hidden && container.getBoundingClientRect().width > 0;
    async function request(url, options = {}) {
        const response = await fetcher(url, {cache: 'no-store', ...options});
        const value = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(value.detail || `Camera request failed (${response.status})`);
        return value;
    }
    function clearImage() {
        depth.removeAttribute('src');
        drawnSequence = null;
        drawnStreamId = null;
        if (imageUrl) URL.revokeObjectURL(imageUrl);
        imageUrl = null;
    }
    async function updateCalibration(token) {
        const requestId = ++calibrationRequest;
        const selectedRun = previousRuns.value;
        const suffix = selectedRun ? `?run_id=${encodeURIComponent(selectedRun)}` : '';
        const result = await request(path(`/femto/calibration${suffix}`));
        if (token !== generation || requestId !== calibrationRequest || selectedRun !== previousRuns.value) return;
        calibration.textContent = describeFemtoCalibration(result);
        record.textContent = JSON.stringify(result.report || result, null, 2);
        evidence.replaceChildren();
        const report = result.report;
        if (report) {
            const identity = document.createElement('p');
            identity.textContent = `Camera ${report.factory_geometry?.serial || 'unknown'} · ${report.factory_geometry?.mode || 'unknown mode'} · ${report.frame_count || 0} distinct frames · ${report.status || 'unresolved'}`;
            evidence.append(identity);
            const conclusion = document.createElement('p');
            conclusion.textContent = report.summary?.calibration_conclusion || report.status || '';
            evidence.append(conclusion);
            const table = document.createElement('table'); table.style.cssText = 'width:100%;border-collapse:collapse';
            const header = document.createElement('tr');
            for (const title of ['Position', 'Check', 'Reference', 'Measured', 'Difference']) {
                const cell = document.createElement('th'); cell.textContent = title; cell.style.cssText = 'text-align:left;padding:4px'; header.append(cell);
            }
            table.append(header);
            for (const edge of report.summary?.edge_measurements || []) {
                const row = document.createElement('tr');
                for (const value of [edge.position, `${edge.side} corner span${edge.below_specified_minimum_range ? ' · below minimum range' : ''}`,
                    `${edge.reference_mm.toFixed(2)} mm`, `${edge.measured_mm.toFixed(2)} mm`, `${edge.error_mm >= 0 ? '+' : ''}${edge.error_mm.toFixed(2)} mm`]) {
                    const cell = document.createElement('td'); cell.textContent = value; cell.style.padding = '4px'; row.append(cell);
                }
                table.append(row);
            }
            for (const check of report.position_holdouts || []) {
                const row = document.createElement('tr');
                for (const value of [check.position, `Independent pose · ${check.passed ? 'passes' : 'unresolved'}`, '≤2 px RMS',
                    Number.isFinite(check.rms_px) ? `${check.rms_px.toFixed(2)} px` : 'Unavailable', '']) {
                    const cell = document.createElement('td'); cell.textContent = value; cell.style.padding = '4px'; row.append(cell);
                }
                table.append(row);
            }
            evidence.append(table);
            const planes = (report.positions || []).filter(position => position.status === 'measured');
            if (planes.length) {
                const title = document.createElement('p');
                title.textContent = 'Measured deck surfaces · height differences include camera-pose uncertainty.';
                const planeTable = document.createElement('table');
                planeTable.style.cssText = 'width:100%;border-collapse:collapse';
                const headings = document.createElement('tr');
                for (const text of ['Position', 'Camera distance', 'Height difference', 'Temporal SD', 'Below minimum range']) {
                    const cell = document.createElement('th'); cell.textContent = text; cell.style.cssText = 'text-align:left;padding:4px'; headings.append(cell);
                }
                planeTable.append(headings);
                const mm = value => Number.isFinite(value) ? `${value.toFixed(2)} mm` : 'Unresolved';
                for (const plane of planes) {
                    const row = document.createElement('tr');
                    const failed = report.position_holdouts?.some(check => check.position === plane.position && !check.passed);
                    for (const value of [plane.position, mm(plane.median_range_mm),
                        `${mm(plane.deck_height_error_mm)}${failed ? ' · pose unresolved' : ''}`,
                        mm(plane.temporal_axial_std_median_mm),
                        Number.isFinite(plane.fraction_below_specified_minimum_range)
                            ? `${Math.round(100 * plane.fraction_below_specified_minimum_range)}% of surface` : 'Unknown']) {
                        const cell = document.createElement('td'); cell.textContent = value; cell.style.padding = '4px'; row.append(cell);
                    }
                    planeTable.append(row);
                }
                evidence.append(title, planeTable);
            }
            if (typeof result.run_id === 'string') {
                const image = document.createElement('img');
                image.alt = 'Saved depth-frame evidence with measured deck boundaries and rejected candidates';
                image.loading = 'lazy'; image.style.cssText = 'width:100%;height:auto;max-height:none;margin-top:12px';
                image.src = path(`/femto/calibration/image?run_id=${encodeURIComponent(result.run_id)}`);
                evidence.append(image);
            }
            if (report.rgb_registration) {
                const rgb = document.createElement('p');
                const error = report.rgb_registration.rms_error_px;
                rgb.textContent = `Factory RGB registration: ${report.rgb_registration.status}${Number.isFinite(error) ? ` · ${error.toFixed(2)} px RMS over ${report.rgb_registration.corners_checked} corners` : ''}.`;
                evidence.append(rgb);
            }
        }
        if (Array.isArray(result.runs)) {
            const latest = document.createElement('option'); latest.value = ''; latest.textContent = 'Latest check';
            const entries = result.runs.filter(run => typeof run.run_id === 'string').map(run => {
                const option = document.createElement('option');
                option.value = run.run_id; option.textContent = run.run_id; return option;
            });
            previousRuns.replaceChildren(latest, ...entries);
            previousRuns.value = selectedRun;
        }
        lastCalibration = Date.now();
    }
    async function poll() {
        const token = generation;
        if (!visible()) { timer = setTimeout(poll, 1000); return; }
        try {
            if (Date.now() - lastStatus >= 1000) {
                const value = await request(path('/femto/status'));
                if (token !== generation) return;
                status.textContent = describeFemtoStatus(value);
                lastLive = value.live === true;
                if (typeof onLiveState === 'function') onLiveState(value.live === true);
                if (!busy && ['nfov', 'wfov-binned'].includes(value.depth_mode)) mode.value = value.depth_mode;
                lastStatus = Date.now();
                if (!value.live) clearImage();
            }
            if (Date.now() - lastCalibration > 5000) {
                try { await updateCalibration(token); }
                catch (error) { if (token === generation) calibration.textContent = error.message; }
            }
            if (!lastLive) return;
            const response = await fetcher(path(`/depth/${view.value}/frame`), {cache: 'no-store'});
            if (!response.ok) throw new Error('No fresh native depth frame');
            const blob = await response.blob();
            if (token !== generation) return;
            if (imageUrl) URL.revokeObjectURL(imageUrl);
            imageUrl = URL.createObjectURL(blob);
            const sequence = Number(response.headers.get('X-Depth-Sequence'));
            const streamId = response.headers.get('X-Depth-Stream-Id');
            drawnSequence = null;
            drawnStreamId = null;
            depth.onload = () => { if (token === generation && view.value === 'native' && sequence > 0 && streamId) { drawnSequence = sequence; drawnStreamId = streamId; } };
            depth.src = imageUrl;
        } catch (error) {
            if (token === generation) {
                status.textContent = error.message; clearImage();
                if (typeof onLiveState === 'function') onLiveState(false);
            }
        } finally {
            if (token === generation) timer = setTimeout(poll, 250);
        }
    }
    async function control(varName, val) {
        if (!camera || busy) return;
        const token = generation;
        busy = true;
        for (const element of [start, stop, mode, calibrate]) element.disabled = true;
        try {
            await request(path('/control'), {method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({var: varName, val})});
            if (token === generation) {
                lastStatus = 0; clearImage();
                pointReadout.textContent = 'Click a fresh depth frame to inspect distance and measurement stability.';
            }
        } catch (error) { if (token === generation) status.textContent = error.message; }
        finally { busy = false; for (const element of [start, stop, mode, calibrate]) element.disabled = false; }
    }
    start.addEventListener('click', () => control('capture', 'start'));
    stop.addEventListener('click', () => control('capture', 'stop'));
    mode.addEventListener('change', () => control('depth_mode', mode.value));
    view.addEventListener('change', () => {
        generation += 1; clearTimeout(timer); clearImage();
        legend.hidden = view.value !== 'native';
        label.textContent = view.value === 'native' ? 'Axial depth · millimetres' : 'Factory registered RGB · depth coordinates';
        depth.alt = view.value === 'native' ? 'Native depth from the Femto camera' : 'RGB registered into native depth coordinates';
        if (camera) poll();
    });
    depth.addEventListener('click', async event => {
        if (drawnSequence === null) { pointReadout.textContent = 'Select Depth distance and wait for a fresh frame.'; return; }
        const bounds = depth.getBoundingClientRect();
        const pixel = nativeDepthPixel(bounds, depth.naturalWidth, depth.naturalHeight, event.clientX, event.clientY);
        if (!pixel) { pointReadout.textContent = 'Click inside the depth image.'; return; }
        const {x, y} = pixel;
        const sequence = drawnSequence, token = generation;
        try {
            const value = await request(path(`/femto/point?x=${x}&y=${y}&sequence=${sequence}&stream_id=${encodeURIComponent(drawnStreamId)}`));
            if (token !== generation) return;
            const pieces = value.valid ? [`Axial Z ${value.z_mm} mm`] : ['No valid depth return'];
            if (Number.isFinite(value.radial_distance_mm)) pieces.push(`camera distance ${value.radial_distance_mm.toFixed(1)} mm`);
            if (Number.isFinite(value.temporal_z_std_mm)) pieces.push(`temporal SD ${value.temporal_z_std_mm.toFixed(2)} mm (${value.temporal_samples} frames)`);
            if (value.quality_flags?.length) pieces.push(value.quality_flags.map(flag => flag.replaceAll('_', ' ')).join(', '));
            pointReadout.textContent = pieces.join(' · ') + '. Temporal stability does not establish absolute accuracy.';
        } catch (error) { if (token === generation) pointReadout.textContent = error.message; }
    });
    previousRuns.addEventListener('change', () => {
        lastCalibration = 0;
        updateCalibration(generation).catch(error => { calibration.textContent = error.message; });
    });
    calibrate.addEventListener('click', async () => {
        if (!camera || busy) return;
        const token = generation;
        busy = true;
        calibrate.disabled = true;
        previousRuns.value = '';
        calibrationRequest += 1;
        try {
            const value = await request(path('/femto/calibration'), {method: 'POST',
                headers: {'Content-Type': 'application/json'}, body: '{}'});
            if (token === generation) {
                calibration.textContent = describeFemtoCalibration(value);
                evidence.replaceChildren(); record.textContent = '';
                lastCalibration = 0;
            }
        } catch (error) { if (token === generation) calibration.textContent = error.message; }
        finally { busy = false; calibrate.disabled = false; }
    });
    return {
        setCamera(value) {
            const selected = value?.kind === 'femto_bridge' ? value : null;
            if (camera?.id === selected?.id && Boolean(camera) === Boolean(selected)) return;
            generation += 1; clearTimeout(timer); clearImage();
            camera = selected; lastStatus = lastCalibration = 0;
            pointReadout.textContent = 'Click depth to inspect distance and measurement stability.';
            container.hidden = !camera; status.textContent = ''; calibration.textContent = ''; record.textContent = '';
            evidence.replaceChildren();
            previousRuns.replaceChildren();
            if (camera) poll();
        },
        setActive(value) { active = Boolean(value); },
        dispose() { generation += 1; clearTimeout(timer); clearImage(); container.replaceChildren(); },
    };
}

if (typeof window !== 'undefined') window.PyBravoFemtoCameraPanel = {createFemtoCameraPanel};
