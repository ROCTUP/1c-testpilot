"""Collector executed in the native Web Inspector's frontend."""

# Kept separate from the bootstrap. Arguments arrive through the script element
# and never become executable source.
COLLECT = r"""
(function () {
    'use strict';
    const script = document.currentScript;
    const [url, proof, witness, limit, expires] = JSON.parse(script.getAttribute('data-history'));
    const maxNodes = 4096, maxBytes = 4 * 1024 * 1024, maxDepth = 32;
    const safeInt = (n) => Number.isSafeInteger(n) && n >= 0;
    const bad = () => { throw 'console_unverified'; };
    const check = () => { if (Date.now() >= expires) throw 'collection_timeout'; };
    function text(value, limit, fallback) {
        if (value == null) return fallback;
        if (typeof value !== 'string') bad();
        let out = '', count = 0;
        for (const ch of value) {
            if (count++ === limit) break;
            const n = ch.charCodeAt(0);
            out += ch.length === 1 && n >= 0xd800 && n <= 0xdfff ? '\uFFFD' : ch;
        }
        return out;
    }
    function coordinate(value) {
        if (value == null) return 0;
        if (!safeInt(value)) bad();
        return value;
    }
    function location(message) {
        return [text(message.url, 8192, ''), coordinate(message.line), coordinate(message.column)];
    }
    function verifyMessage(node, message) {
        if (!['source','level','messageText','type'].every((name) => typeof message[name] === 'string') ||
            (message.url != null && typeof message.url !== 'string'))
            bad();
        coordinate(message.line);
        coordinate(message.column);
        const repeated = node.__messageView ? node.__messageView.repeatCount : message.repeatCount;
        if (repeated != null && !safeInt(repeated)) bad();
        return repeated;
    }
    function rendered(node, message) {
        const view = node.__messageView, raw = message.messageText;
        const element = view && view._messageTextElement;
        return !raw && !(message.parameters && message.parameters.length) ? '' :
            text(element && element.textContent, 1024, text(raw, 1024, ''));
    }
    function bytes(value, remaining) {
        let size = 0;
        for (const ch of value) {
            const code = ch.codePointAt(0);
            size += code < 128 ? 1 : code < 2048 ? 2 : code < 65536 ? 3 : 4;
            if (size > remaining) throw 'console_too_large';
        }
        return size;
    }
    function collect(view) {
        if (window !== window.top || InspectorFrontendHost.inspectionLevel() !== 1)
            bad();
        if (WI.settings.clearLogOnNavigate.value !== true)
            throw 'navigation_history_preserved';
        if (!Array.isArray(view._sessions) || view._sessions.length !== 1 || view._pendingMessages.length)
            bad();
        const session = view._sessions[0].element;
        if (session.ownerDocument !== document || session.parentElement !== view._element ||
            !session.classList.contains('console-session'))
            bad();
        const header = session.firstElementChild;
        if (!header || !header.classList.contains('console-session-header'))
            bad();
        const [prefix, suffix] = WI.UIString('Console opened at %s').split('%s');
        const heading = header.textContent;
        if (typeof suffix !== 'string' || !heading.startsWith(prefix) || !heading.endsWith(suffix) ||
            heading.length <= prefix.length + suffix.length)
            throw 'console_session_replaced';
        const stack = [{node: header.nextElementSibling, path: []}];
        const rows = [], groups = [];
        let scanned = 0, matched = 0, markers = 0, boundary = 0;
        while (stack.length) {
            check();
            const cursor = stack[stack.length - 1], node = cursor.node, path = cursor.path;
            if (!node) {
                stack.pop();
                continue;
            }
            if (++scanned > maxNodes) throw 'console_too_large';
            cursor.node = node.nextElementSibling;
            if (node.classList.contains('console-group')) {
                const heading = node.firstElementChild, body = node.lastElementChild;
                const message = heading && heading.__message;
                if (!message || !['startGroup', 'startGroupCollapsed'].includes(message.type) ||
                    !body || body === heading || heading.nextElementSibling !== body ||
                    !body.classList.contains('console-group-messages') || path.length >= maxDepth)
                    bad();
                verifyMessage(heading, message);
                if (message.messageText === witness) bad();
                const id = groups.length + 1;
                groups.push([scanned, heading, message]);
                stack.push({node: body.firstElementChild, path: path.concat(id)});
                continue;
            }
            const message = node.__message;
            if (!message) {
                if (node.__commandView) continue;
                bad();
            }
            const repeated = verifyMessage(node, message);
            if (message.messageText === witness) {
                if (++markers !== 1 || message.source !== 'console-api' || message.type !== 'log' ||
                    message.level !== 'log' || repeated !== 1)
                    bad();
                boundary = scanned;
            } else if (!markers && (message.level === 'error' || message.level === 'warning')) {
                rows.push([scanned, message.level, text(message.messageText, 1024, '') || rendered(node, message),
                           ...location(message), repeated || null, path]);
                matched++;
                if (rows.length > limit) rows.shift();
            }
        }
        check();
        if (markers !== 1 || view._pendingMessages.length || view._sessions.length !== 1 ||
            view._sessions[0].element !== session || header.textContent !== heading ||
            WI.settings.clearLogOnNavigate.value !== true)
            bad();
        const used = new Set();
        for (const row of rows)
            for (const id of row[7]) used.add(id);
        let space = maxBytes - 1024 - bytes(JSON.stringify(rows), maxBytes - 1024);
        const titles = [];
        for (const id of used) {
            check();
            const [position, heading, message] = groups[id - 1];
            const title = [id, position, rendered(heading, message), ...location(message)];
            space -= bytes(JSON.stringify(title), space - 1) + 1;
            titles.push(title);
        }
        titles.sort((a, b) => a[0] - b[0]);
        return {scanned, boundary, matched, rows, groups: titles};
    }
    function send(result) {
        const body = JSON.stringify({proof, result});
        if (Date.now() >= expires) return;
        const request = new XMLHttpRequest();
        request.open('POST', url);
        request.setRequestHeader('Content-Type', 'text/plain');
        request.send(body);
    }
    function read() {
        try {
            check();
            const view = WI.consoleLogViewController;
            if (!view || !Array.isArray(view._pendingMessages)) bad();
            if (view._pendingMessages.length > maxNodes) throw 'console_too_large';
            if (view._pendingMessages.length) {
                // Later occurrences of the witness can still be in the render queue.
                setTimeout(read, 25);
                return;
            }
            send(collect(view));
        } catch (error) {
            send({error: typeof error === 'string' ? error : 'console_unverified'});
        }
    }
    read();
})();
""".encode('ascii')


# The bootstrap checks the response address and proof before loading the
# separately integrity-pinned collector.
BOOTSTRAP = r"""
(function () {
    'use strict';
    const tag = document.currentScript;
    if (self !== top || location.protocol !== 'file:' || InspectorFrontendHost.inspectionLevel() !== 1 ||
        !location.pathname.endsWith('/WebKit.resources/WebInspectorUI/Main.html'))
        return;
    const [url, responseProof, postProof, witness, limit, expires] = JSON.parse(tag.id);
    tag.removeAttribute('id');
    const xhr = new XMLHttpRequest();
    xhr.open('GET', url);
    xhr.onload = function () {
        const reply = xhr.responseText;
        if (Date.now() >= expires || xhr.status !== 200 || xhr.responseURL !== url ||
            reply.length !== responseProof.length + __SCRIPT_LENGTH__ || !reply.startsWith(responseProof))
            return;
        const payload = reply.slice(responseProof.length);
        if (!/^[A-Za-z0-9+/]+={0,2}$/.test(payload)) return;
        const script = document.createElement('script');
        script.integrity = '__SCRIPT_INTEGRITY__';
        script.setAttribute('data-history', JSON.stringify([url, postProof, witness, limit, expires]));
        script.src = 'data:text/javascript;base64,' + payload;
        document.head.appendChild(script);
    };
    xhr.send();
})();
""".encode('ascii')
