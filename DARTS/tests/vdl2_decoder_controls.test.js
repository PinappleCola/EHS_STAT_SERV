const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'live_map.html'), 'utf8');
const elements = {};
function element(id) {
    if (!elements[id]) {
        let value = '';
        elements[id] = {
            get value() { return value; },
            set value(next) { value = String(next); },
            checked: false, disabled: false, textContent: '',
        };
    }
    return elements[id];
}
const config = {
    executable: 'C:\\Radio Tools\\dumpvdl2.exe', archive_dir: 'D:\\VDL Archives',
    device: '0', gain: 50, bias: true, correction_ppm: 0,
    frequencies_mhz: [136.975, 136.925, 136.875],
    msg_filter: 'all,-avlc_s,-acars_nodata',
};
let status = {state: 'not_started', running: false};
const requests = [];
let polls = 0;
const context = vm.createContext({
    document: {getElementById: element},
    HTTP_API: 'http://localhost:8766',
    pollVdl2Feed: async () => { polls++; },
    fetch: async (url, options = {}) => {
        requests.push({url, options});
        if (options.method === 'POST') {
            const body = JSON.parse(options.body);
            if (body.action === 'start') {
                status = {state: 'running', running: true, pid: 123,
                    json_path: 'D:\\logs\\vdl2.json', text_path: 'D:\\logs\\vdl2.txt'};
            } else if (body.action === 'stop') {
                status = {...status, state: 'stopped', running: false};
            }
        }
        return {ok: true, json: async () => ({config, status})};
    },
});
vm.runInContext(source.slice(
    source.indexOf('        function readVdl2DecoderSettings()'),
    source.indexOf('        async function loadVdl2Config()'),
), context);

(async () => {
    await vm.runInContext('pollVdl2Decoder(true)', context);
    assert.strictEqual(element('vdl2-executable').value, config.executable);
    assert.strictEqual(element('vdl2-bias').checked, true);
    assert.deepStrictEqual(JSON.parse(vm.runInContext('JSON.stringify(readVdl2DecoderSettings())', context)), config);
    assert.strictEqual(element('vdl2-decoder-stop').disabled, true);
    await vm.runInContext("controlVdl2Decoder('start')", context);
    const request = requests.find(item => item.options.method === 'POST');
    assert.deepStrictEqual(JSON.parse(request.options.body), {action: 'start', config});
    assert.strictEqual(element('vdl2-decoder-start').disabled, true);
    assert.strictEqual(element('vdl2-decoder-stop').disabled, false);
    assert.ok(element('vdl2-decoder-status').textContent.includes('RUNNING (PID 123)'));
    assert.ok(element('vdl2-decoder-status').textContent.includes('D:\\logs\\vdl2.txt'));
    assert.strictEqual(element('vdl2-json-path').value, 'D:\\logs\\vdl2.json');
    assert.strictEqual(polls, 1);
    element('vdl2-gain').value = '12';
    await vm.runInContext('pollVdl2Decoder()', context);
    assert.strictEqual(element('vdl2-gain').value, '12', 'polling must not overwrite edits');
    element('vdl2-gain').value = '';
    const previousPosts = requests.filter(item => item.options.method === 'POST').length;
    await vm.runInContext("controlVdl2Decoder('start')", context);
    assert.ok(element('vdl2-decoder-action-status').textContent.includes('requires a number'));
    assert.strictEqual(requests.filter(item => item.options.method === 'POST').length, previousPosts);
    await vm.runInContext("controlVdl2Decoder('stop')", context);
    const stop = requests.filter(item => item.options.method === 'POST').at(-1);
    assert.deepStrictEqual(JSON.parse(stop.options.body), {action: 'stop'}, 'invalid edits must not prevent stopping');
    assert.strictEqual(element('vdl2-decoder-start').disabled, false);
    context.fetch = async () => ({ok: false, json: async () => ({error: 'Receiver busy'})});
    element('vdl2-gain').value = '50';
    await vm.runInContext("controlVdl2Decoder('start')", context);
    assert.strictEqual(element('vdl2-decoder-action-status').textContent, 'START failed: Receiver busy');
    assert.ok(element('vdl2-decoder-status').textContent.includes('Receiver busy'));
    console.log('vdl2_decoder_controls: OK');
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
