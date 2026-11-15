// The expected deck, drawn over a camera's picture.
//
// A calibrated camera has a 3x4 matrix that takes machine millimetres to
// pixels. With it, everything the software believes is on the deck (pads,
// labware, the head) can be outlined where it should appear. Where the outline
// and the picture disagree, either the deck or the calibration is not what the
// software thinks.
//
// The overlay is a guide for a person to look at. Nothing here judges the
// picture. Lens distortion is not modelled, so expect outlines to drift a few
// pixels near the edges of a wide-angle view.
//
// Coordinates are machine millimetres with Z up: X and Y as the instrument
// reports them, Z = -(reported Z). The arithmetic mirrors
// pybravo/vision/projection.py and pybravo/web/vision_scene.py;
// tests/test_frontend_camera_overlay.py holds the two to the same answers.

// A point's pixel position and depth, or null when it is behind the camera.
export function projectPoint(matrix, point) {
    const [x, y, z] = point;
    const u = matrix[0][0] * x + matrix[0][1] * y + matrix[0][2] * z + matrix[0][3];
    const v = matrix[1][0] * x + matrix[1][1] * y + matrix[1][2] * z + matrix[1][3];
    const w = matrix[2][0] * x + matrix[2][1] * y + matrix[2][2] * z + matrix[2][3];
    if (!(w > 1e-9)) return null;
    return [u / w, v / w, w];
}

export function boxCorners(lower, upper) {
    const [x0, y0, z0] = lower;
    const [x1, y1, z1] = upper;
    return [
        [x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
        [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1],
    ];
}

export const BOX_EDGES = [
    [0, 1], [1, 2], [2, 3], [3, 0], [4, 5], [5, 6], [6, 7], [7, 4], [0, 4], [1, 5], [2, 6], [3, 7],
];

// A box as the twelve lines of its wireframe, or null when any corner is
// behind the camera: such a box has no honest outline.
export function projectBox(matrix, lower, upper) {
    const corners = boxCorners(lower, upper).map((corner) => projectPoint(matrix, corner));
    if (corners.some((corner) => corner === null)) return null;
    const top = corners.slice(4);
    return {
        corners: corners.map(([u, v]) => [u, v]),
        edges: BOX_EDGES.map(([a, b]) => [corners[a][0], corners[a][1], corners[b][0], corners[b][1]]),
        labelAt: [top.reduce((sum, c) => sum + c[0], 0) / 4, top.reduce((sum, c) => sum + c[1], 0) / 4],
        depth: Math.min(...corners.map((corner) => corner[2])),
    };
}

const HEAD_BODY_HEIGHT_MM = 120;
const HEAD_MARGIN_MM = 10;

// The head, and any tips on it, as boxes at the given axis positions.
// Reported Z is referenced to the teach tip: with that tip on, its end is at
// -Z, so the barrels end one teach-tip length above that.
export function headBoxes(positions, head) {
    if (!positions || !head) return [];
    const x = Number(positions.X);
    const y = Number(positions.Y);
    const z = Number(positions.Z);
    const teach = Number(head.teach_tip_length_mm);
    if (![x, y, z].every(Number.isFinite) || !(teach > 0)) return [];
    const pitch = Number(head.pitch_mm) || 9;
    const spanX = ((Number(head.cols) || 12) - 1) * pitch;
    const spanY = ((Number(head.rows) || 8) - 1) * pitch;
    const barrelZ = -z + teach;
    const boxes = [{
        id: 'head/body', kind: 'head', label: 'Head',
        lower_mm: [x - HEAD_MARGIN_MM, y - HEAD_MARGIN_MM, barrelZ],
        upper_mm: [x + spanX + HEAD_MARGIN_MM, y + spanY + HEAD_MARGIN_MM, barrelZ + HEAD_BODY_HEIGHT_MM],
    }];
    const tipLength = Number(head.attached_tip_length_mm);
    if (head.tips_on && tipLength > 0) {
        boxes.push({
            id: 'head/tips', kind: 'tips', label: 'Tips',
            lower_mm: [x - pitch / 2, y - pitch / 2, barrelZ - tipLength],
            upper_mm: [x + spanX + pitch / 2, y + spanY + pitch / 2, barrelZ],
        });
    }
    return boxes;
}

// A point on the head whose position is known from the axis readouts: the end
// of the A1 tip when tips are on, otherwise the end of the A1 barrel.
export function headReferencePoint(positions, head) {
    const boxes = headBoxes(positions, head);
    if (!boxes.length) return null;
    const x = Number(positions.X);
    const y = Number(positions.Y);
    const barrelZ = boxes[0].lower_mm[2];
    const tips = boxes.find((box) => box.kind === 'tips');
    return tips
        ? { label: 'Head, end of the A1 tip', world: [x, y, tips.lower_mm[2]] }
        : { label: 'Head, end of the A1 barrel', world: [x, y, barrelZ] };
}

// Everything to draw for a set of boxes, nearest last so it is drawn on top.
export function overlayShapes(matrix, boxes) {
    const shapes = [];
    for (const box of boxes || []) {
        const projected = projectBox(matrix, box.lower_mm, box.upper_mm);
        if (!projected) continue;
        shapes.push({ id: box.id, kind: box.kind, label: box.label || '', ...projected });
    }
    return shapes.sort((a, b) => b.depth - a.depth);
}

export const KIND_COLOURS = { pad: '#5ac8fa', labware: '#52d273', head: '#f0c35b', tips: '#f27a7a' };

const SVG_NS = 'http://www.w3.org/2000/svg';

function svg(tag, attributes = {}) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value));
    return node;
}

// Draw shapes into an <svg> whose viewBox is the picture's size in pixels.
export function drawShapes(target, shapes, options = {}) {
    const width = Number(options.strokeWidth) || 2;
    const group = svg('g');
    for (const shape of shapes) {
        const colour = KIND_COLOURS[shape.kind] || '#ffffff';
        for (const [x1, y1, x2, y2] of shape.edges) {
            group.append(svg('line', {
                x1, y1, x2, y2, stroke: colour, 'stroke-width': width, 'stroke-opacity': 0.9,
                'vector-effect': 'non-scaling-stroke',
            }));
        }
        if (shape.label && options.labels !== false) {
            const text = svg('text', {
                x: shape.labelAt[0], y: shape.labelAt[1], fill: colour, 'font-size': options.fontSize || 14,
                'font-family': 'system-ui, sans-serif', 'text-anchor': 'middle', 'paint-order': 'stroke',
                stroke: 'rgba(0,0,0,0.75)', 'stroke-width': 3,
            });
            text.textContent = shape.label;
            group.append(text);
        }
    }
    target.replaceChildren(group);
}

// The overlay for one live camera view. `frame` is the element that holds the
// picture (createCameraView's `frame`). Nothing is drawn until the camera has
// a calibration.
export function createOverlay(frame, options = {}) {
    const apiBase = options.apiBase || window.location.origin;
    const cameraId = options.cameraId;
    const layer = svg('svg', { preserveAspectRatio: 'none' });
    layer.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;pointer-events:none;display:none;';
    frame.append(layer);

    let matrix = null;
    let scene = null;
    let positions = null;
    let visible = false;
    let timer = null;

    function draw() {
        if (!visible || !matrix || !scene) {
            layer.style.display = 'none';
            return;
        }
        const boxes = [...(scene.boxes || []), ...headBoxes(positions, scene.head)];
        drawShapes(layer, overlayShapes(matrix, boxes));
        layer.style.display = '';
    }

    async function load() {
        try {
            const [calibration, expected] = await Promise.all([
                fetch(`${apiBase}/api/vision/cameras/${encodeURIComponent(cameraId)}/calibration`, { cache: 'no-store' })
                    .then((response) => (response.ok ? response.json() : null)),
                fetch(`${apiBase}/api/vision/scene`, { cache: 'no-store' })
                    .then((response) => (response.ok ? response.json() : null)),
            ]);
            const model = calibration && calibration.calibrated ? calibration.calibration.model : null;
            matrix = model ? model.matrix : null;
            if (model) layer.setAttribute('viewBox', `0 0 ${model.width} ${model.height}`);
            scene = expected;
            if (typeof options.onState === 'function') {
                options.onState({ calibrated: Boolean(matrix), quality: model ? calibration.calibration.quality : null });
            }
        } catch (error) {
            matrix = null;
        }
        draw();
    }

    return {
        get calibrated() {
            return Boolean(matrix);
        },
        // Show or hide the outlines. While shown, the deck model is read again
        // every few seconds so a plate added in the software appears.
        setVisible(show) {
            visible = Boolean(show);
            clearInterval(timer);
            timer = null;
            if (visible) {
                load();
                timer = setInterval(load, 5000);
            } else {
                draw();
            }
        },
        // Axis positions for the head outline; pass null when they are not real.
        setPositions(next) {
            positions = next || null;
            if (visible) draw();
        },
        refresh: load,
        dispose() {
            clearInterval(timer);
            layer.remove();
        },
    };
}

if (typeof window !== 'undefined') {
    window.PyBravoCameraOverlay = {
        projectPoint, projectBox, boxCorners, headBoxes, headReferencePoint, overlayShapes, drawShapes,
        createOverlay, KIND_COLOURS, BOX_EDGES,
    };
}
