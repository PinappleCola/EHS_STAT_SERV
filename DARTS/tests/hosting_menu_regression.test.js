const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const page = fs.readFileSync(path.join(__dirname, '..', 'live_map.html'), 'utf8');
const start = page.indexOf("        const HTTP_API = 'http://localhost:8766';");
const end = page.indexOf('        async function loadUltraStyle()', start);
assert.ok(start >= 0 && end > start);
const elements = {};
function element(id) {
    if (!elements[id]) elements[id] = {style: {}, value: '', checked: false, disabled: false, hidden: false};
    return elements[id];
}
let state = {
    gateway_running: false,
    tunnel_process_running: false,
    error: null,
    config: {hostname: '', tunnel_id: '', credentials_file: '', cloudflared: 'cloudflared',
        access_team: '', access_audience: ''},
};
const requests = [];
const context = vm.createContext({
    document: {getElementById: element},
    location: {origin: 'http://localhost:8766'},
    setInterval: () => 1,
    clearInterval() {},
    fetch: async (_url, options) => {
        const request = options.body ? JSON.parse(options.body) : null;
        requests.push(request);
        assert.strictEqual(options.headers['X-DARTS-Hosting'], '1');
        if (request?.action === 'save') state.config = request.config;
        if (request?.action === 'start') {
            assert.strictEqual(request.access_confirmed, true);
            state.gateway_running = state.tunnel_process_running = true;
        }
        if (request?.action === 'stop') state.gateway_running = state.tunnel_process_running = false;
        return {ok: true, json: async () => ({...state})};
    },
});
vm.runInContext(page.slice(start, end), context);

(async () => {
    await vm.runInContext('refreshHosting(true)', context);
    assert.match(element('hosting-status').textContent, /gateway: off/);
    assert.strictEqual(element('hosting-stop').disabled, true);
    element('hosting-hostname').value = 'live.example.com';
    element('hosting-tunnel-id').value = 'tunnel-id';
    element('hosting-credentials').value = 'C:\\private\\tunnel.json';
    await vm.runInContext('startHosting()', context);
    assert.strictEqual(requests.length, 1, 'starting requires explicit Access confirmation');
    assert.match(element('hosting-error').textContent, /Cloudflare Access/);
    element('hosting-access-confirm').checked = true;
    await vm.runInContext('startHosting()', context);
    assert.deepStrictEqual(requests.slice(1).map(request => request.action), ['save', 'start']);
    assert.match(element('hosting-status').textContent, /connection not verified/);
    assert.strictEqual(element('hosting-start').disabled, true);
    await vm.runInContext('stopHosting()', context);
    assert.strictEqual(element('hosting-access-confirm').checked, false);
    assert.match(element('hosting-status').textContent, /gateway: off/);
    context.location.origin = 'null';
    vm.runInContext('toggleHostingModal()', context);
    assert.strictEqual(element('hosting-controls').hidden, true);
    assert.strictEqual(element('hosting-local-only').hidden, false);
    console.log('hosting_menu_regression: OK');
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
