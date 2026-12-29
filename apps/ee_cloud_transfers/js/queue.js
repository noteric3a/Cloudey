const CHUNK_BYTES = 16 * 1024 * 1024;
const MAX_CHUNKS = 10_000;
const MAX_ACTIVE_FILES = 2;
const FOLDER_PREPARE_TIMEOUT_MS = 30_000;
const DAV = 'DAV:';
const OWN_CLOUD = 'http://owncloud.org/ns';
const SEARCH_BATCH = 64;
const DUPLICATE_PROBE_BYTES = 128 * 1024;
const DUPLICATE_RANGE_BYTES = 32 * 1024 * 1024;
const VERIFY_BATCH = 4;
const UPDATE_INTERVAL_MS = 150;
const UTF8 = new TextEncoder();
const MAX_NAME_BYTES = 250;
const RETRYABLE_CHUNK_STATUS = [408, 423, 429, 500, 502, 503, 504];
const RECONNECT_DELAYS_MS = [2000, 5000, 15_000, 30_000];
const IDENTIFIER = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const PHASES = ['new', 'receiving', 'committing', 'review', 'done', 'verified', 'cancelling', 'cancelled'];
const PENDING_CANCELLATION = 'Finish cancellation to confirm that the staged upload was removed.';
const PROPERTIES = '<?xml version="1.0" encoding="UTF-8"?>'
    + '<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/>'
    + '<d:getcontentlength/></d:prop></d:propfind>';
const FOLDER_PROPERTIES = '<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
    + '<d:prop><d:resourcetype/><oc:permissions/></d:prop></d:propfind>';

function segment(value) {
    if (typeof value !== 'string' || !value || value === '.' || value === '..'
        || /[/\\\u0000-\u001f\u007f]/u.test(value)) {
        throw new Error('Choose a valid file or folder name.');
    }
    if (UTF8.encode(value).length > MAX_NAME_BYTES) {
        throw new Error('Use a file or folder name of at most 250 UTF-8 bytes.');
    }
    try {
        return encodeURIComponent(value).replace(/[!'()*]/g, character =>
            '%' + character.charCodeAt(0).toString(16).toUpperCase());
    } catch {
        throw new Error('Choose a file or folder name with valid Unicode.');
    }
}

function describeStatus(status) {
    if (status === 401) return 'Sign in again to continue.';
    if (status === 403) return 'This account cannot write to the selected folder.';
    if (status === 404) return 'The selected folder or transfer is unavailable.';
    if (status === 409) return 'The server reported a folder or destination conflict.';
    if (status === 412) return 'A file already exists at this destination. Choose a different file name or folder.';
    if (status === 413) return 'The server rejected the upload size.';
    if (status === 423) return 'The server is still holding a write lock. Try again shortly.';
    if (status === 429) return 'The server is limiting requests. Wait before trying again.';
    if (status === 507) return 'The account or server has insufficient storage.';
    return 'The server could not complete this request (HTTP ' + status + ').';
}

function requireStatus(response, allowed) {
    if (!allowed.includes(response.status)) throw new Error(describeStatus(response.status));
    return response;
}

// Keep only transfer metadata and chunk digests in IndexedDB.
function openJournal(scope) {
    return new Promise((resolve, reject) => {
        const request = indexedDB.open('ee-clouddrive-uploads', 1);
        request.onupgradeneeded = () => {
            const database = request.result;
            database.createObjectStore('rows', {keyPath: ['scope', 'id']}).createIndex('scope', 'scope');
            database.createObjectStore('chunks', {keyPath: ['scope', 'id', 'number']});
        };
        request.onerror = request.onblocked = () => reject(new Error('The upload journal is unavailable.'));
        request.onsuccess = () => {
            const database = request.result;
            database.onversionchange = () => database.close();
            const transact = (name, mode, operation) => new Promise((done, fail) => {
                const transaction = database.transaction(name, mode);
                const result = operation(transaction.objectStore(name));
                transaction.oncomplete = () => done(result.result);
                transaction.onerror = transaction.onabort =
                    () => fail(new Error('The browser could not save the upload journal.'));
            });
            resolve({
                list: () => transact('rows', 'readonly', store => store.index('scope').getAll(scope)),
                read: id => transact('rows', 'readonly', store => store.get([scope, id])),
                write: row => transact('rows', 'readwrite', store => store.put({...row, scope})),
                readDigest: (id, number) => transact('chunks', 'readonly',
                    store => store.get([scope, id, number])),
                writeDigest: (id, number, digest, accepted) => transact('chunks', 'readwrite',
                    store => store.put({scope, id, number, digest, accepted})),
            });
        };
    });
}

function validRecord(record) {
    if (!record || !IDENTIFIER.test(record.id) || !PHASES.includes(record.phase)
        || !Array.isArray(record.parts) || !record.parts.length
        || !Number.isSafeInteger(record.size) || record.size < 0 || record.size > CHUNK_BYTES * MAX_CHUNKS
        || !Number.isSafeInteger(record.lastModified) || record.lastModified < 0
        || !Number.isSafeInteger(record.created)) return false;
    try {
        segment(record.name);
        record.parts.forEach(segment);
        if (record.sourceParts !== undefined) {
            if (!Array.isArray(record.sourceParts) || record.sourceParts.length < 2
                || record.sourceParts.at(-1) !== record.name) return false;
            record.sourceParts.forEach(segment);
        }
    } catch {
        return false;
    }
    return true;
}

function multistatus(xml, message) {
    if (xml.length > 16 * 1024 * 1024 || /<!\s*(?:DOCTYPE|ENTITY)/i.test(xml)) {
        throw new Error(message);
    }
    const root = new DOMParser().parseFromString(xml, 'application/xml').documentElement;
    if (root.namespaceURI !== DAV || root.localName !== 'multistatus') {
        throw new Error(message);
    }
    return root;
}

function parseListing(xml, location) {
    const root = multistatus(xml, 'The server returned an invalid transfer listing.');
    const base = new URL(location);
    const normalize = path => path.split('/').map(part => encodeURIComponent(decodeURIComponent(part))).join('/');
    const prefix = normalize(base.pathname).replace(/\/$/, '') + '/';
    const listing = {collection: false, chunks: new Map()};
    for (const response of root.getElementsByTagNameNS(DAV, 'response')) {
        const href = response.getElementsByTagNameNS(DAV, 'href')[0]?.textContent.trim();
        if (!href) continue;
        const url = new URL(href, base.href.replace(/\/?$/, '/'));
        if (url.origin !== base.origin || url.search || url.hash) continue;
        const pathname = normalize(url.pathname);
        const self = pathname.replace(/\/$/, '') === prefix.slice(0, -1);
        const child = pathname.startsWith(prefix) ? pathname.slice(prefix.length) : '';
        if (!self && (!child || child.includes('/'))) continue;
        for (const propstat of response.getElementsByTagNameNS(DAV, 'propstat')) {
            const status = propstat.getElementsByTagNameNS(DAV, 'status')[0]?.textContent || '';
            if (!/^HTTP\/\d(?:\.\d)?\s+200\b/.test(status)) continue;
            const directory = propstat.getElementsByTagNameNS(DAV, 'collection').length > 0;
            if (self) {
                if (directory) listing.collection = true;
                continue;
            }
            if (child === '.file') continue;
            const length = propstat.getElementsByTagNameNS(DAV, 'getcontentlength')[0]?.textContent.trim();
            const number = child.padStart(5, '0');
            if (directory || !/^\d{1,5}$/.test(child) || !/^\d+$/.test(length || '')
                || !Number.isSafeInteger(Number(length)) || listing.chunks.has(number)) {
                throw new Error('The server returned unexpected items in the transfer collection.');
            }
            listing.chunks.set(number, Number(length));
        }
    }
    return listing;
}

function parseFolders(xml, location) {
    const invalid = 'The server returned an invalid folder listing.';
    const root = multistatus(xml, invalid);
    const base = new URL(location + '/');
    const pathParts = url => url.pathname.replace(/\/$/, '').split('/').map(decodeURIComponent);
    const parent = pathParts(base);
    const names = new Set();
    let writable;

    for (const resource of root.getElementsByTagNameNS(DAV, 'response')) {
        const href = resource.getElementsByTagNameNS(DAV, 'href')[0]?.textContent.trim();
        if (!href) continue;
        const url = new URL(href, base);
        if (url.origin !== base.origin || url.search || url.hash || url.username || url.password) continue;
        const parts = pathParts(url);
        if (!parent.every((name, index) => name === parts[index])) continue;
        for (const propstat of resource.getElementsByTagNameNS(DAV, 'propstat')) {
            const status = propstat.getElementsByTagNameNS(DAV, 'status')[0]?.textContent || '';
            if (!/^HTTP\/\d(?:\.\d)?\s+200\b/.test(status)
                || !propstat.getElementsByTagNameNS(DAV, 'collection').length) continue;
            if (parts.length === parent.length) {
                const permissions = propstat.getElementsByTagNameNS(OWN_CLOUD, 'permissions')[0]?.textContent ?? '';
                writable = permissions.includes('C');
            } else if (parts.length === parent.length + 1) {
                const name = parts.at(-1);
                try {
                    segment(name);
                } catch {
                    continue;
                }
                names.add(name);
            }
        }
    }
    if (writable === undefined) throw new Error(invalid);
    return {writable, names: [...names].sort((first, second) => first.localeCompare(second))};
}

function fitUtf8(value, bytes) {
    let fitted = '';
    for (const character of value) {
        bytes -= UTF8.encode(character).length;
        if (bytes < 0) break;
        fitted += character;
    }
    return fitted;
}

function targetName(original, suffix) {
    if (suffix === 1) return original;
    const dot = original.lastIndexOf('.');
    const stem = dot > 0 ? original.slice(0, dot) : original;
    const counter = ` (${suffix})`;
    const extension = dot > 0 ? fitUtf8(original.slice(dot), MAX_NAME_BYTES - counter.length - 4) : '';
    return fitUtf8(stem, MAX_NAME_BYTES - counter.length - UTF8.encode(extension).length) + counter + extension;
}

async function digestBlob(blob) {
    const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', await blob.arrayBuffer()));
    return [...hash].map(byte => byte.toString(16).padStart(2, '0')).join('');
}

function parseSearch(xml, anchor, ownFiles) {
    const root = new DOMParser().parseFromString(xml, 'application/xml').documentElement;
    if (root.namespaceURI !== DAV || root.localName !== 'multistatus') {
        throw new Error('The server returned an invalid duplicate listing.');
    }
    const responses = [...root.getElementsByTagNameNS(DAV, 'response')];
    const candidates = [];
    for (const row of responses) {
        const href = row.getElementsByTagNameNS(DAV, 'href')[0]?.textContent.trim();
        const url = href && new URL(href, anchor);
        if (!url || url.origin !== anchor.origin || !url.pathname.startsWith(ownFiles) || url.search || url.hash) continue;
        const path = url.pathname.slice(ownFiles.length).split('/').map(decodeURIComponent);
        path.forEach(segment);
        for (const propstat of row.getElementsByTagNameNS(DAV, 'propstat')) {
            const status = propstat.getElementsByTagNameNS(DAV, 'status')[0]?.textContent || '';
            if (!/^HTTP\/\d(?:\.\d)?\s+200\b/.test(status)) continue;
            const id = Number(propstat.getElementsByTagNameNS(OWN_CLOUD, 'fileid')[0]?.textContent);
            const etag = propstat.getElementsByTagNameNS(DAV, 'getetag')[0]?.textContent.trim().replace(/^"|"$/g, '');
            if (Number.isSafeInteger(id) && id > 0 && etag) candidates.push({id, path: path.join('/'), etag});
        }
    }
    return { count: responses.length, candidates };
}

function rowMetadata(row) {
    const {id, name, size, lastModified, created, parts, sourceParts, phase} = row;
    return {id, name, size, lastModified, created, parts, sourceParts, phase};
}

function awaitsOriginalFolder(row) {
    return row.state === 'awaiting-file' && Boolean(row.sourceParts);
}

function sourceKey(path, size, lastModified) {
    return JSON.stringify([path, size, lastModified]);
}

function uiRow(record) {
    const complete = ['done', 'verified'].includes(record.phase);
    const state = complete || record.phase === 'cancelled' ? record.phase
        : record.phase === 'committing' || record.phase === 'review' ? 'needs-review'
            : record.phase === 'cancelling' ? 'cancel-pending' : 'awaiting-file';
    return {...record, state, uploaded: complete ? record.size : 0, speed: 0,
        error: state === 'needs-review' ? 'Check whether the server finished assembling the file.'
            : state === 'cancel-pending' ? PENDING_CANCELLATION : ''};
}

export function createUploadQueue({userId, baseUrl = '', compareUrl, verifyUploadUrl, requestToken, onChange}) {
    const rootUrl = new URL(baseUrl || '/', window.location.origin);
    if (rootUrl.origin !== window.location.origin || rootUrl.username || rootUrl.password
        || rootUrl.search || rootUrl.hash) throw new Error('The upload endpoint must belong to this server.');
    const user = segment(userId);
    const root = rootUrl.href.replace(/\/$/, '');
    const dav = root.endsWith('/remote.php/dav') ? root : root + '/remote.php/dav';
    const scope = dav + '/' + user;
    const rows = new Map();
    const selected = new Map();
    const initialWrites = new Map();
    const active = new Map();
    const preparingFolders = new Map();
    const reconnectTimers = new Map();
    let journalPromise;
    let enabled = false;

    const journal = () => {
        journalPromise ??= openJournal(scope);
        return journalPromise;
    };
    const destination = parts => dav + '/files/' + user
        + (parts.length ? '/' + parts.map(segment).join('/') : '');
    const collection = id => {
        if (!IDENTIFIER.test(id)) throw new Error('The transfer ID is invalid.');
        return dav + '/uploads/' + user + '/ee-cloud-' + id;
    };

    function headers(extra = {}) {
        const token = typeof requestToken === 'function' ? requestToken() : requestToken;
        if (!token || typeof token !== 'string') throw new Error('Sign in again to continue.');
        return {requesttoken: token, 'X-Requested-With': 'XMLHttpRequest', ...extra};
    }

    function publish() {
        const snapshot = Object.freeze([...rows.values()].map(row => Object.freeze({
            id: row.id, name: row.name, path: row.parts.join('/'), size: row.size,
            lastModified: row.lastModified, uploaded: row.uploaded, speed: row.speed,
            eta: row.speed > 0 ? Math.max(0, (row.size - row.uploaded) / row.speed) : null,
            progress: row.size ? row.uploaded / row.size : Number(['done', 'verified'].includes(row.state)),
            state: row.state, error: row.error, hasFile: selected.has(row.id),
            awaitsOriginalFolder: awaitsOriginalFolder(row),
        })));
        try {
            onChange(snapshot);
        } catch {
            console.error('The upload queue display could not refresh.');
        }
        return snapshot;
    }

    function update(row, state, error = '') {
        row.state = state;
        row.error = error;
        if (state !== 'uploading') row.speed = 0;
        publish();
    }

    function recordFailure(row, error, fallback) {
        const state = row.phase === 'cancelling' ? 'cancel-pending'
            : ['committing', 'review'].includes(row.phase) ? 'needs-review' : 'error';
        update(row, state, error instanceof Error ? error.message : fallback);
        return false;
    }

    async function davRequest(method, url, {head = {}, body, signal} = {}) {
        const requestHeaders = headers(head);
        try {
            return await fetch(url, {method, headers: requestHeaders, body, signal, redirect: 'error',
                credentials: 'same-origin', cache: 'no-store'});
        } catch (error) {
            if (signal?.aborted) throw error;
            throw new DOMException('The server connection ended. Reconnect and check this transfer.', 'NetworkError');
        }
    }

    async function properties(url, depth, signal, allowMissing = false) {
        const response = await davRequest('PROPFIND', url, {signal, body: PROPERTIES,
            head: {Depth: String(depth), 'Content-Type': 'application/xml; charset=utf-8'}});
        if (allowMissing && response.status === 404) return null;
        requireStatus(response, [207]);
        const listing = parseListing(await response.text(), url);
        if (!listing.collection) throw new Error('The server could not verify the requested folder.');
        return listing.chunks;
    }

    async function listFolders(parts, signal) {
        const url = destination(parts);
        const result = requireStatus(await davRequest('PROPFIND', url, {signal, body: FOLDER_PROPERTIES,
            head: {Depth: '1', 'Content-Type': 'application/xml; charset=utf-8'}}), [207]);
        return parseFolders(await result.text(), url);
    }

    async function prepareFolder(folder, signal) {
        signal.throwIfAborted();
        if (!preparingFolders.has(folder)) {
            // Another upload may need the same folder even if this row pauses.
            const sharedSignal = AbortSignal.timeout(FOLDER_PREPARE_TIMEOUT_MS);
            const preparation = davRequest('MKCOL', folder, {signal: sharedSignal}).then(result => {
                requireStatus(result, [201, 405]);
                if (result.status === 405) return properties(folder, 0, sharedSignal);
            }).finally(() => preparingFolders.delete(folder));
            preparingFolders.set(folder, preparation);
        }

        let abort;
        const paused = new Promise((resolve, reject) => {
            abort = () => reject(signal.reason);
            signal.addEventListener('abort', abort, {once: true});
        });
        try {
            await Promise.race([preparingFolders.get(folder), paused]);
        } finally {
            signal.removeEventListener('abort', abort);
        }
    }

    async function prepare(row, db, signal) {
        if (row.phase !== 'new') return;
        const parents = row.parts.slice(0, -1);
        for (let depth = 1; depth <= parents.length; depth++) {
            const folder = destination(parents.slice(0, depth));
            await prepareFolder(folder, signal);
        }
        signal.throwIfAborted();
        await chooseDestination(row, db, signal);
    }

    async function chooseDestination(row, db, signal) {
        const parents = row.parts.slice(0, -1);
        for (let attempt = 1; attempt <= 100; attempt++) {
            const path = [...parents, targetName(row.name, attempt)];
            const result = await davRequest('HEAD', destination(path), {signal});
            requireStatus(result, [200, 404]);
            if (result.status === 404) {
                row.parts = path;
                row.phase = 'receiving';
                await db.write(rowMetadata(row));
                publish();
                return;
            }
        }
        throw new Error('Choose a different folder or file name to avoid an existing copy.');
    }

    function upload(url, blob, head, signal, progress) {
        return new Promise((resolve, reject) => {
            if (signal.aborted) return reject(new DOMException('Transfer paused', 'AbortError'));
            const xhr = new XMLHttpRequest();
            xhr.open('PUT', url);
            for (const [name, value] of Object.entries(headers(head))) xhr.setRequestHeader(name, value);
            const abort = () => xhr.abort();
            const finish = callback => event => {
                signal.removeEventListener('abort', abort);
                callback(event);
            };
            xhr.upload.onprogress = event => progress(Math.min(blob.size, event.loaded));
            xhr.onload = finish(() => {
                if (xhr.responseURL !== url) return reject(new Error('The upload was redirected.'));
                const shortBody = xhr.status === 400 && /Expected filesize of \d+ bytes but read/.test(xhr.responseText);
                resolve({status: xhr.status, checksum: xhr.getResponseHeader('X-Hash-SHA256'), shortBody});
            });
            xhr.onerror = finish(() => reject(new DOMException('The connection ended during this chunk. Retry to resume.', 'NetworkError')));
            xhr.onabort = finish(() => reject(new DOMException('Transfer paused', 'AbortError')));
            signal.addEventListener('abort', abort, {once: true});
            try {
                xhr.send(blob);
            } catch (error) {
                signal.removeEventListener('abort', abort);
                reject(error);
            }
        });
    }

    async function uploadChunk(url, chunk, head, signal, report) {
        for (let attempt = 0; ; attempt++) {
            signal.throwIfAborted();
            try {
                const response = await upload(url, chunk, {...head, 'X-Hash': 'sha256'}, signal, report);
                if (attempt === 3 || !(response.shortBody || RETRYABLE_CHUNK_STATUS.includes(response.status))) {
                    return requireStatus(response, [201, 204]);
                }
            } catch (error) {
                if (attempt === 3 || error.name !== 'NetworkError' || navigator.onLine === false) throw error;
            }
            report(0, true);
            const delay = [500, 1500, 3500][attempt];
            await new Promise(resolve => setTimeout(resolve, delay));
        }
    }

    async function sendChunks(row, file, db, job, head) {
        const {signal} = job.controller;
        const path = collection(row.id);
        let existing = await properties(path, 1, signal, true);
        if (!existing) {
            signal.throwIfAborted();
            // Wait for an admitted collection creation before attempting cleanup.
            const result = await davRequest('MKCOL', path, {head});
            requireStatus(result, [201, 405]);
            signal.throwIfAborted();
            existing = result.status === 201 ? new Map() : await properties(path, 1, signal);
        }
        const count = Math.ceil(row.size / CHUNK_BYTES);
        if ([...existing.keys()].some(name => Number(name) < 1 || Number(name) > count)) {
            throw new Error('The transfer contains unexpected chunks.');
        }
        let sent = 0;
        let lastReport = 0;
        const started = performance.now();
        const report = (value, force = false) => {
            const now = performance.now();
            row.uploaded = Math.min(row.size, job.confirmed + value);
            row.speed = (sent + value) / Math.max(1, (now - started) / 1000);
            if (force || now - lastReport >= UPDATE_INTERVAL_MS) {
                lastReport = now;
                publish();
            }
        };
        for (let number = 1; number <= count; number++) {
            signal.throwIfAborted();
            const name = String(number).padStart(5, '0');
            const offset = (number - 1) * CHUNK_BYTES;
            const chunk = file.slice(offset, offset + CHUNK_BYTES);
            const digest = await digestBlob(chunk);
            const evidence = await db.readDigest(row.id, number);
            if (evidence && evidence.digest !== digest) {
                throw new Error('The selected file differs from the original transfer. Select the original to resume.');
            }
            signal.throwIfAborted();
            if (!evidence?.accepted || existing.get(name) !== chunk.size) {
                await db.writeDigest(row.id, number, digest, false);
                const response = await uploadChunk(path + '/' + name, chunk, head, signal, report);
                if (response.checksum && response.checksum.toLowerCase() !== digest) {
                    throw new Error('The server reported a different chunk checksum. Retry to send the chunk again.');
                }
                await db.writeDigest(row.id, number, digest, true);
                row.reconnectAttempts = 0;
                sent += chunk.size;
            }
            job.confirmed += chunk.size;
            report(0, number === count || number === 1 || (existing.size > 0 && number % 16 === 0));
        }
    }

    async function commit(row, file, db, job, head) {
        const {signal} = job.controller;
        signal.throwIfAborted();
        update(row, 'assembling');
        let collisions = 0;
        let lockRetries = 0;
        for (;;) {
            row.phase = 'committing';
            await db.write(rowMetadata(row));
            const target = destination(row.parts);
            const response = file.size === 0
                ? await upload(target, file, {'If-None-Match': '*', 'Content-Type': 'application/octet-stream'}, signal, () => {})
                : await davRequest('MOVE', collection(row.id) + '/.file', {
                    head: {...head, Destination: target, Overwrite: 'F', 'X-OC-Mtime': String(Math.floor(row.lastModified / 1000))},
                });
            if ((response.status >= 400 && response.status < 500 && response.status !== 408)
                || response.status === 507) {
                row.phase = 'receiving';
                await db.write(rowMetadata(row));
            }
            if (response.status === 423 && lockRetries < 3) {
                lockRetries++;
                await new Promise(resolve => setTimeout(resolve, lockRetries * 500));
                continue;
            }
            if (response.status === 412 && collisions < 4 && (await davRequest('HEAD', target, {signal})).status === 200) {
                // A different client won the name. Preserve it and reuse the confirmed upload collection.
                collisions++;
                await chooseDestination(row, db, signal);
                continue;
            }
            requireStatus(response, [201]);
            break;
        }
        row.phase = 'done';
        await db.write(rowMetadata(row));
        selected.delete(row.id);
        row.uploaded = row.size;
        update(row, 'done');
    }

    function needsReview(row, message) {
        row.uploaded = 0;
        update(row, 'needs-review', message);
    }

    async function review(row, db, {controller: {signal}}) {
        const verifier = verifyUploadUrl && new URL(verifyUploadUrl, window.location.origin);
        if (!verifier || verifier.origin !== window.location.origin || verifier.username || verifier.password
            || verifier.search || verifier.hash) {
            return needsReview(row, 'Refresh Transfers to verify this destination. You can also check it in Files.');
        }

        row.uploaded = 0;
        update(row, 'verifying');
        const path = row.parts.join('/');
        const count = Math.max(1, Math.ceil(row.size / CHUNK_BYTES));
        let revision = {fileId: '', etag: ''};
        for (let first = 0; first < count; first += VERIFY_BATCH) {
            signal.throwIfAborted();
            const batchSize = Math.min(VERIFY_BATCH, count - first);
            const records = row.size === 0
                ? [{digest: await digestBlob(new Blob()), accepted: true}]
                : await Promise.all(Array.from({length: batchSize}, (_, index) => db.readDigest(row.id, first + index + 1)));
            if (records.some(record => record?.accepted !== true || !/^[a-f0-9]{64}$/.test(record.digest))) {
                return needsReview(row, 'The browser is missing upload checksums. Check the destination in Files.');
            }
            const response = await davRequest('POST', verifier.href, {
                head: {'Content-Type': 'application/json'}, signal,
                body: JSON.stringify({path, size: row.size, offset: first * CHUNK_BYTES, ...revision,
                    digests: records.map(record => record.digest)}),
            });
            if (response.status === 404) {
                return needsReview(row, 'Verification requires a readable file you own at the destination. Check Files.');
            }
            if (response.status === 409) {
                const detail = await response.json().catch(() => ({}));
                return needsReview(row, detail.reason === 'unsupported-storage'
                    ? 'This destination uses external storage. Check the file in Files.'
                    : 'The destination changed or has a different size. Check the file and try again.');
            }
            const result = await requireStatus(response, [200]).json();
            if (result.match === false) return needsReview(row, 'The destination has different contents. Check the file in Files.');
            if (result.match !== true || result.size !== row.size || typeof result.fileId !== 'string'
                || !/^[1-9][0-9]{0,18}$/.test(result.fileId) || typeof result.etag !== 'string' || !result.etag) {
                throw new Error('The server returned an invalid verification result.');
            }
            if (first !== 0 && (result.fileId !== revision.fileId || result.etag !== revision.etag)) {
                return needsReview(row, 'The destination changed during verification. Try again.');
            }
            revision = {fileId: result.fileId, etag: result.etag};
            row.uploaded = Math.min(row.size, (first + batchSize) * CHUNK_BYTES);
            publish();
        }
        signal.throwIfAborted();
        await db.write({...rowMetadata(row), phase: 'verified'});
        row.phase = 'verified';
        selected.delete(row.id);
        update(row, 'verified');
    }

    async function withRowLock(row, operation) {
        if (!navigator.locks) {
            throw new Error('Use a current browser with support for secure upload coordination.');
        }
        return navigator.locks.request(scope + '/' + row.id, {ifAvailable: true}, async lock => {
            if (!lock) throw new Error('This transfer is open in another tab.');
            await initialWrites.get(row.id);
            const db = await journal();
            const latest = await db.read(row.id);
            if (!validRecord(latest)) throw new Error('This transfer record is unavailable.');
            const {id, name, size, lastModified, created, parts, sourceParts, phase} = latest;
            if (row.id !== id || row.name !== name || row.size !== size || row.lastModified !== lastModified) {
                throw new Error('This transfer record changed. Select the original file again.');
            }
            Object.assign(row, {created, parts, sourceParts, phase});
            if (['done', 'verified', 'cancelled'].includes(phase)) {
                selected.delete(id);
                row.uploaded = phase === 'cancelled' ? 0 : row.size;
                update(row, phase);
                return false;
            }
            return operation(db);
        });
    }

    async function rememberCancellation(row, db) {
        await db.write({...rowMetadata(row), phase: 'cancelling'});
        row.phase = 'cancelling';
        selected.delete(row.id);
    }

    async function clean(row, db) {
        if (['committing', 'review'].includes(row.phase)) {
            update(row, 'needs-review', 'Check the destination before clearing this transfer.');
            return false;
        }
        if (row.phase === 'receiving') {
            await rememberCancellation(row, db);
        }
        if (row.phase === 'cancelling') {
            requireStatus(await davRequest('DELETE', collection(row.id)), [200, 204, 404]);
        }
        await db.write({...rowMetadata(row), phase: 'cancelled'});
        row.phase = 'cancelled';
        selected.delete(row.id);
        row.uploaded = 0;
        update(row, 'cancelled');
        return true;
    }

    function clearReconnectTimer(id) {
        clearTimeout(reconnectTimers.get(id));
        reconnectTimers.delete(id);
    }

    function requeueAfterReconnect(row) {
        clearReconnectTimer(row.id);
        if (row.state !== 'waiting-network') return;
        update(row, 'queued');
        start();
    }

    function deferReconnect(row) {
        const attempts = row.reconnectAttempts ?? 0;
        const delay = RECONNECT_DELAYS_MS[attempts];
        if (delay === undefined) return false;
        row.reconnectAttempts = attempts + 1;
        update(row, 'waiting-network');
        // The browser's network status is only a hint. A private server can
        // become reachable again without an online event.
        reconnectTimers.set(row.id, setTimeout(() => requeueAfterReconnect(row), delay));
        return true;
    }

    window.addEventListener('online', () => {
        for (const row of rows.values()) {
            if (row.state === 'waiting-network') requeueAfterReconnect(row);
        }
    });

    async function process(job) {
        const {row, controller} = job;
        try {
            return await withRowLock(row, async db => {
                job.db = db;
                try {
                    if (row.phase === 'cancelling') {
                        selected.delete(row.id);
                        return update(row, 'cancel-pending', PENDING_CANCELLATION);
                    }
                    if (['committing', 'review'].includes(row.phase)) return await review(row, db, job);
                    const file = selected.get(row.id);
                    if (!file) return update(row, 'awaiting-file');
                    controller.signal.throwIfAborted();
                    row.uploaded = 0;
                    update(row, 'uploading');
                    await prepare(row, db, controller.signal);
                    const head = {Destination: destination(row.parts), 'OC-Total-Length': String(row.size),
                        'Content-Type': 'application/octet-stream'};
                    if (file.size > 0) await sendChunks(row, file, db, job, head);
                    await commit(row, file, db, job, head);
                } catch (error) {
                    if (row.state === 'verifying') {
                        const message = job.intent === 'pause' ? 'Verification stopped. Try again when ready.'
                            : error instanceof Error ? error.message : 'Verification could not finish. Try again.';
                        return needsReview(row, message);
                    }
                    if (job.intent === 'cancel' && row.state !== 'assembling') {
                        await job.cancellation;
                        return clean(row, db);
                    }
                    row.uploaded = job.confirmed;
                    if (row.phase === 'committing' || row.phase === 'done') {
                        row.phase = 'review';
                        await db.write(rowMetadata(row)).catch(() => {});
                        return update(row, 'needs-review', 'The final result is uncertain. Check the destination.');
                    }
                    if (job.intent === 'pause') return update(row, 'paused');
                    if (row.state === 'uploading' && error.name === 'NetworkError' && deferReconnect(row)) return;
                    if (error instanceof Error && error.message.startsWith('The selected file differs')) {
                        selected.delete(row.id);
                        return update(row, 'awaiting-file', error.message);
                    }
                    throw error;
                }
            });
        } catch (error) {
            return recordFailure(row, error, 'The transfer could not continue.');
        }
    }

    function pump() {
        if (!enabled) return;
        while (active.size < MAX_ACTIVE_FILES) {
            const row = [...rows.values()].find(item => item.state === 'queued' && !active.has(item.id));
            if (!row) {
                if (active.size === 0) enabled = false;
                return;
            }
            const job = {row, controller: new AbortController(), intent: '', confirmed: 0};
            active.set(row.id, job);
            job.done = process(job).finally(() => {
                active.delete(row.id);
                pump();
            });
        }
    }

    async function restore() {
        const entries = (await (await journal()).list()).filter(validRecord);
        entries.sort((a, b) => a.created - b.created);
        for (const entry of entries) if (!rows.has(entry.id)) rows.set(entry.id, uiRow(entry));
        return publish();
    }

    function addFiles(files, {directory = ''} = {}) {
        const parents = Array.isArray(directory) ? [...directory] : directory.split('/').filter(Boolean);
        parents.forEach(segment);
        const entries = Array.from(files, file => {
            const parts = file.webkitRelativePath ? file.webkitRelativePath.split('/') : [file.name];
            segment(file.name);
            parts.forEach(segment);
            if (parts.at(-1) !== file.name) throw new Error('The selected file has an invalid folder path.');
            if (typeof file.slice !== 'function' || !Number.isSafeInteger(file.size)
                || file.size < 0 || file.size > MAX_CHUNKS * CHUNK_BYTES) {
                throw new Error('Choose a file of 156.25 GiB or less.');
            }
            if (!Number.isSafeInteger(file.lastModified) || file.lastModified < 0) {
                throw new Error('The file modification time is unavailable.');
            }
            return {file, parts: [...parents, ...parts], sourceParts: parts.length > 1 ? parts : undefined};
        });
        const added = [];
        for (const {file, parts, sourceParts} of entries) {
            const id = crypto.randomUUID();
            const row = {...uiRow({id, name: file.name, lastModified: file.lastModified, size: file.size,
                parts, sourceParts, phase: 'new', created: Date.now()}), state: 'queued'};
            rows.set(id, row);
            selected.set(id, file);
            const write = journal().then(db => db.write(rowMetadata(row)));
            initialWrites.set(id, write);
            write.then(() => initialWrites.delete(id), error => update(row, 'error', error.message));
            added.push(id);
        }
        publish();
        pump();
        return added;
    }

    function attachFile(id, file) {
        const row = rows.get(id);
        if (!row || !['awaiting-file', 'paused', 'error'].includes(row.state) || active.has(id)) return false;
        if (file?.name !== row.name || file.size !== row.size || file.lastModified !== row.lastModified
            || typeof file.slice !== 'function') {
            update(row, 'awaiting-file', 'Choose the original file with the same name, size and modification time.');
            return false;
        }
        selected.set(id, file);
        update(row, 'queued');
        pump();
        return true;
    }

    function attachFolder(files) {
        const waiting = new Map();
        for (const row of rows.values()) {
            if (!awaitsOriginalFolder(row) || active.has(row.id)) continue;
            const key = sourceKey(row.sourceParts.join('/'), row.size, row.lastModified);
            const group = waiting.get(key) ?? [];
            group.push(row);
            waiting.set(key, group);
        }

        const candidates = new Map();
        for (const file of files) {
            if (typeof file.slice !== 'function' || !file.webkitRelativePath?.endsWith('/' + file.name)) continue;
            const key = sourceKey(file.webkitRelativePath, file.size, file.lastModified);
            if (waiting.has(key)) candidates.set(key, candidates.has(key) ? null : file);
        }

        let attached = 0;
        let ambiguous = 0;
        for (const [key, file] of candidates) {
            const group = waiting.get(key);
            if (!file || group.length !== 1) {
                ambiguous += group.length;
                continue;
            }
            const [row] = group;
            selected.set(row.id, file);
            Object.assign(row, {state: 'queued', error: '', speed: 0});
            attached++;
        }
        if (attached) {
            publish();
            pump();
        }
        return {attached, ambiguous};
    }

    function start() {
        enabled = true;
        pump();
    }

    async function checkDuplicates(id, signal, onProgress) {
        const file = selected.get(id);
        const searchUrl = new URL(dav + '/');
        const ownFiles = new URL(destination([]) + '/').pathname;
        const comparison = new URL(compareUrl, window.location.origin);
        if (!file || !compareUrl || comparison.origin !== window.location.origin) {
            throw new Error('Choose a local file to check for duplicates.');
        }
        const digests = new Map();
        const seen = new Set();
        let changed = false;

        async function matches(candidate, offset, length) {
            signal.throwIfAborted();
            const key = offset + ':' + length;
            if (!digests.has(key)) digests.set(key, await digestBlob(file.slice(offset, offset + length)));
            const response = await davRequest('POST', comparison.href, {
                head: {'Content-Type': 'application/json'}, signal,
                body: JSON.stringify({path: candidate.path, etag: candidate.etag, size: file.size,
                    offset, length, digest: digests.get(key)}),
            });
            if ([404, 409, 423].includes(response.status)) {
                changed = true;
                return false;
            }
            return (await requireStatus(response, [200]).json()).match === true;
        }

        for (let first = 0; ; first += SEARCH_BATCH) {
            // The installed Nextcloud SearchDAV adapter supports firstresult for paging.
            const body = `<d:searchrequest xmlns:d="DAV:" xmlns:oc="${OWN_CLOUD}"
                xmlns:s="https://github.com/icewind1991/SearchDAV/ns"><d:basicsearch>
                <d:select><d:prop><oc:fileid/><d:getetag/></d:prop></d:select>
                <d:from><d:scope><d:href>/files/${user}</d:href><d:depth>infinity</d:depth></d:scope></d:from>
                <d:where><d:and><d:not><d:is-collection/></d:not>
                <d:eq><d:prop><oc:size/></d:prop><d:literal>${file.size}</d:literal></d:eq>
                <d:eq><d:prop><oc:owner-id/></d:prop><d:literal>${userId.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')}</d:literal></d:eq>
                </d:and></d:where><d:orderby>
                <d:order><d:prop><d:getlastmodified/></d:prop><d:descending/></d:order>
                <d:order><d:prop><d:displayname/></d:prop><d:ascending/></d:order>
                </d:orderby><d:limit><d:nresults>${SEARCH_BATCH}</d:nresults><s:firstresult>${first}</s:firstresult></d:limit>
                </d:basicsearch></d:searchrequest>`;
            const response = await davRequest('SEARCH', searchUrl.href, {
                head: {'Content-Type': 'application/xml; charset=utf-8'}, body, signal,
            });
            const page = parseSearch(await requireStatus(response, [207]).text(), searchUrl, ownFiles);
            const before = seen.size;
            candidates: for (const candidate of page.candidates) {
                if (seen.has(candidate.path)) continue;
                seen.add(candidate.path);
                const probe = Math.min(file.size, DUPLICATE_PROBE_BYTES);
                if (!await matches(candidate, 0, probe)) continue;
                const tail = Math.min(probe, file.size - probe);
                const end = file.size - tail;
                if (tail && !await matches(candidate, end, tail)) continue;
                for (let offset = probe; offset < end; offset += DUPLICATE_RANGE_BYTES) {
                    const length = Math.min(DUPLICATE_RANGE_BYTES, end - offset);
                    if (!await matches(candidate, offset, length)) {
                        continue candidates;
                    }
                    onProgress(offset + length + tail, file.size);
                }
                return {candidate, changed};
            }
            if (page.count < SEARCH_BATCH) return {candidate: null, changed};
            if (seen.size === before) throw new Error('The server did not advance the duplicate search.');
        }
    }

    function pause(id) {
        const row = rows.get(id);
        if (!row || !['queued', 'uploading', 'verifying', 'waiting-network'].includes(row.state)) return false;
        const job = active.get(id);
        if (job) {
            if (job.intent) return false;
            job.intent = 'pause';
            job.controller.abort();
        } else {
            clearReconnectTimer(id);
            update(row, 'paused');
        }
        return true;
    }

    function retry(id) {
        const row = rows.get(id);
        if (!row || active.has(id) || !['paused', 'error', 'needs-review', 'waiting-network'].includes(row.state)) return false;
        clearReconnectTimer(id);
        row.reconnectAttempts = 0;
        if (!selected.has(id) && !['review', 'committing'].includes(row.phase)) {
            update(row, 'awaiting-file');
            return false;
        }
        update(row, 'queued');
        start();
        return true;
    }

    async function cancel(id) {
        const row = rows.get(id);
        if (!row || ['assembling', 'verifying', 'done', 'verified', 'needs-review', 'cancelling', 'cancelled'].includes(row.state)) return false;
        clearReconnectTimer(id);
        update(row, 'cancelling');
        const job = active.get(id);
        if (job) {
            job.intent = 'cancel';
            if (job.db && row.phase === 'receiving') {
                // The active job still holds the cross-tab lock and may be waiting on a chunk.
                job.cancellation = rememberCancellation(row, job.db).catch(() => {});
            }
            job.controller.abort();
            return job.done.then(() => row.state === 'cancelled');
        }
        try {
            return await withRowLock(row, db => clean(row, db));
        } catch (error) {
            return recordFailure(row, error, 'Cancellation could not be confirmed.');
        }
    }

    return {restore, addFiles, attachFile, attachFolder, start, pause, retry, cancel, checkDuplicates, listFolders};
}
