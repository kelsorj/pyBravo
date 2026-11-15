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
// The server offers video on a port of its own, where nothing else it is doing
// can hold up a frame. The view uses that when it can and the server's main
// socket when it cannot: an older server, a blocked port, or a page served
// over https.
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

// The address of the server's separate video socket for one camera, or null
// when there is none to use. That port speaks plain ws, so an https page
// cannot use it.
export function videoSocketUrl(apiBase, port, cameraId) {
    if (!Number.isInteger(port) || port <= 0 || port > 65535) return null;
    const url = new URL(apiBase);
    if (url.protocol === 'https:') return null;
    url.protocol = 'ws:';
    url.port = String(port);
    url.pathname = `/vision/${encodeURIComponent(cameraId)}`;
    url.search = '';
    url.hash = '';
    return url.toString();
}

// Which socket to open: the video port unless it has just failed.
export function chooseSocket(apiBase, cameraId, videoPort, directFailed) {
    const direct = directFailed ? null : videoSocketUrl(apiBase, videoPort, cameraId);
    return { url: direct || cameraSocketUrl(apiBase, cameraId), direct: Boolean(direct) };
}

const knownVideoPorts = new Map();

// The server's video port, or null. An answer is remembered for the life of
// the page; a failure to get one is not, so the next connection asks again.
export async function lookUpVideoPort(apiBase, fetcher = globalThis.fetch) {
    if (knownVideoPorts.has(apiBase)) return knownVideoPorts.get(apiBase);
    try {
        const response = await fetcher(`${apiBase}/api/vision/video`, { cache: 'no-store' });
        if (!response.ok) {
            // A server without the route has no video port, and never will.
            if (response.status === 404 || response.status === 405) knownVideoPorts.set(apiBase, null);
            return null;
        }
        const port = (await response.json()).port;
        const value = Number.isInteger(port) && port > 0 ? port : null;
        knownVideoPorts.set(apiBase, value);
        return value;
    } catch (error) {
        return null;
    }
}

// How long the video port gets to answer before the main socket is used.
export const DIRECT_OPEN_TIMEOUT_MS = 3000;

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
    let openTimer = null;
    let lookingUp = false;
    let directFailed = false;
    let attempt = 0;
    let shownUrl = null;
    let pendingUrl = null;
    let arrivals = [];

    const image = document.createElement('img');
    image.alt = 'Live camera';
    image.style.cssText = 'display:block;width:100%;height:auto;background:#000;border-radius:6px;min-height:120px;';
    const status = document.createElement('div');
    status.style.cssText = 'font-size:12px;opacity:0.75;margin-top:4px;';
    // The picture sits in a frame of its own so an overlay can be laid exactly over it.
    const frame = document.createElement('div');
    frame.style.cssText = 'position:relative;line-height:0;';
    frame.append(image);
    container.replaceChildren(frame, status);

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
        clearTimeout(openTimer);
        openTimer = null;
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
        if (!wanted || !onScreen || !cameraId || socket || lookingUp) return;
        setStatus('Connecting…');
        lookingUp = true;
        lookUpVideoPort(apiBase).then((videoPort) => {
            lookingUp = false;
            // Whatever changed while the answer was on its way is read here.
            if (wanted && onScreen && cameraId && !socket) open(videoPort);
        });
    }

    function open(videoPort) {
        const choice = chooseSocket(apiBase, cameraId, videoPort, directFailed);
        const current = new WebSocket(choice.url);
        current.binaryType = 'arraybuffer';
        socket = current;
        let opened = false;
        if (choice.direct) {
            // A blocked port can leave the attempt hanging for a long time.
            openTimer = setTimeout(() => {
                if (!opened) current.close();
            }, DIRECT_OPEN_TIMEOUT_MS);
        }
        current.onopen = () => {
            opened = true;
            clearTimeout(openTimer);
            openTimer = null;
        };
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
            clearTimeout(openTimer);
            openTimer = null;
            arrivals = [];
            if (choice.direct && !opened) {
                // The video port did not answer: use the main socket, at once.
                directFailed = true;
                connect();
                return;
            }
            // The server itself went away. When it is back, try its video port again.
            directFailed = false;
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
        // The element holding the picture, for overlays (see camera-overlay.js).
        get frame() {
            return frame;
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
    window.PyBravoCameraView = {
        createCameraView, parseFrameMessage, nextReconnectDelay, cameraSocketUrl, videoSocketUrl,
    };
}
