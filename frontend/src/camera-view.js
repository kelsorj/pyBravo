// Live camera view.
//
// Frames arrive over a WebSocket from the pyBravo server, which relays them
// from the vision service. Each message is 8 bytes of capture time (seconds,
// host clock), 4 bytes of frame number, then one JPEG.
//
// A WebSocket is used instead of an <img> pointed at a multipart stream
// because every such <img> holds one of the browser's six connections to the
// server for as long as it is on the page. A few of them could leave Abort
// and Stop waiting for a free connection.
//
// The view connects only while it is on screen and the tab is in front, so a
// camera nobody is looking at costs nothing.

export const FRAME_HEADER_BYTES = 12;

// One frame from a binary message, or null if it is not one.
export function parseFrameMessage(buffer) {
    if (!(buffer instanceof ArrayBuffer) || buffer.byteLength <= FRAME_HEADER_BYTES) return null;
    const view = new DataView(buffer);
    return {
        capturedAt: view.getFloat64(0),
        seq: view.getUint32(8),
        jpeg: new Uint8Array(buffer, FRAME_HEADER_BYTES),
    };
}

// Wait before reconnect number `attempt` (0 is the first): 0.5 s doubling to 5 s.
export function nextReconnectDelay(attempt) {
    const step = Math.max(0, Math.min(10, Math.floor(Number(attempt) || 0)));
    return Math.min(5000, 500 * 2 ** step);
}

// The server's WebSocket address for one camera, from its HTTP address.
export function cameraSocketUrl(apiBase, cameraId) {
    const url = new URL(apiBase);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    url.pathname = `/ws/vision/${encodeURIComponent(cameraId)}`;
    url.search = '';
    url.hash = '';
    return url.toString();
}

// Frames per second from recent arrival times in milliseconds.
export function frameRate(arrivals) {
    if (!Array.isArray(arrivals) || arrivals.length < 2) return 0;
    const span = arrivals[arrivals.length - 1] - arrivals[0];
    return span > 0 ? ((arrivals.length - 1) * 1000) / span : 0;
}

// The line of text under the picture.
export function describeLive(fps, delayMs) {
    const rate = `${fps.toFixed(fps < 10 ? 1 : 0)} fps`;
    // A delay outside this range means the two clocks disagree, not that the
    // picture is that old; say nothing misleading.
    if (!Number.isFinite(delayMs) || delayMs < 0 || delayMs > 60000) return `Live · ${rate}`;
    return `Live · ${rate} · ${Math.round(delayMs)} ms behind`;
}

export function createCameraView(container, options = {}) {
    const apiBase = options.apiBase || `${window.location.protocol}//${window.location.hostname}:8000`;
    let cameraId = options.cameraId || null;
    let wanted = false;
    let onScreen = true;
    let socket = null;
    let retryTimer = null;
    let attempt = 0;
    let shownUrl = null;
    let pendingUrl = null;
    let arrivals = [];

    const image = document.createElement('img');
    image.alt = 'Live camera';
    image.style.cssText = 'display:block;width:100%;height:auto;background:#000;border-radius:6px;min-height:120px;';
    const status = document.createElement('div');
    status.style.cssText = 'font-size:12px;opacity:0.75;margin-top:4px;';
    container.replaceChildren(image, status);

    function setStatus(text) {
        status.textContent = text;
        if (typeof options.onStatus === 'function') options.onStatus(text);
    }

    image.addEventListener('load', () => {
        if (image.src !== pendingUrl) return;
        if (shownUrl) URL.revokeObjectURL(shownUrl);
        shownUrl = pendingUrl;
        pendingUrl = null;
    });

    function show(frame) {
        // A frame that arrived before the previous one was drawn replaces it.
        if (pendingUrl) URL.revokeObjectURL(pendingUrl);
        pendingUrl = URL.createObjectURL(new Blob([frame.jpeg], { type: 'image/jpeg' }));
        image.src = pendingUrl;
        const now = Date.now();
        arrivals.push(now);
        arrivals = arrivals.filter((stamp) => now - stamp <= 2000);
        setStatus(describeLive(frameRate(arrivals), now - frame.capturedAt * 1000));
    }

    function disconnect() {
        clearTimeout(retryTimer);
        retryTimer = null;
        const current = socket;
        socket = null;
        if (current) {
            current.onclose = null;
            current.onerror = null;
            current.onmessage = null;
            current.close();
        }
    }

    function connect() {
        if (!wanted || !onScreen || !cameraId || socket) return;
        setStatus('Connecting…');
        const current = new WebSocket(cameraSocketUrl(apiBase, cameraId));
        current.binaryType = 'arraybuffer';
        socket = current;
        current.onmessage = (event) => {
            const frame = parseFrameMessage(event.data);
            if (!frame) return;
            attempt = 0;
            show(frame);
        };
        current.onerror = () => current.close();
        current.onclose = () => {
            if (socket !== current) return;
            socket = null;
            arrivals = [];
            if (!wanted || !onScreen) return;
            setStatus('No picture. Trying again…');
            retryTimer = setTimeout(connect, nextReconnectDelay(attempt));
            attempt += 1;
        };
    }

    function updateVisibility(visible) {
        if (visible === onScreen) return;
        onScreen = visible;
        if (onScreen) connect();
        else disconnect();
    }

    const observer = typeof IntersectionObserver === 'function'
        ? new IntersectionObserver((entries) => {
            updateVisibility(entries.some((entry) => entry.isIntersecting) && !document.hidden);
        })
        : null;
    if (observer) observer.observe(container);
    const onVisibilityChange = () => {
        const rect = container.getBoundingClientRect();
        updateVisibility(!document.hidden && rect.width > 0 && rect.height > 0);
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return {
        start() {
            wanted = true;
            connect();
        },
        stop() {
            wanted = false;
            disconnect();
            setStatus('Stopped');
        },
        setCamera(id) {
            if (id === cameraId) return;
            cameraId = id || null;
            disconnect();
            arrivals = [];
            image.removeAttribute('src');
            setStatus(cameraId ? 'Connecting…' : 'No camera selected');
            connect();
        },
        get cameraId() {
            return cameraId;
        },
        dispose() {
            wanted = false;
            disconnect();
            if (observer) observer.disconnect();
            document.removeEventListener('visibilitychange', onVisibilityChange);
            if (shownUrl) URL.revokeObjectURL(shownUrl);
            if (pendingUrl) URL.revokeObjectURL(pendingUrl);
            container.replaceChildren();
        },
    };
}

// Pages that are not modules reach the view through this.
if (typeof window !== 'undefined') {
    window.PyBravoCameraView = { createCameraView, parseFrameMessage, nextReconnectDelay, cameraSocketUrl };
}
