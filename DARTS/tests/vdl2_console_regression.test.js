const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const liveMap = fs.readFileSync(path.join(__dirname, '..', 'live_map.html'), 'utf8');
const footerMarkup = liveMap.slice(liveMap.indexOf('<div class="vdl2-footer">'), liveMap.indexOf('<pre id="vdl2-message-popup"'));
assert.ok(footerMarkup.indexOf('id="vdl2-previous"') < footerMarkup.indexOf('id="vdl2-next"'));
assert.ok(footerMarkup.indexOf('id="vdl2-next"') < footerMarkup.indexOf('id="vdl2-live"'));
assert.match(liveMap, /\.vdl2-footer\s*\{[^}]*height:\s*150px/s);
assert.match(liveMap, /#vdl2-extracted-data\s*\{[^}]*height:\s*94px;[^}]*overflow:\s*auto/s);
const scriptStart = liveMap.indexOf('    <script>');
const scriptEnd = liveMap.indexOf('</script>', scriptStart);
assert.ok(scriptStart >= 0 && scriptEnd > scriptStart);
new vm.Script(liveMap.slice(scriptStart + '    <script>'.length, scriptEnd));

const elements = {};
function element(id) {
    if (!elements[id]) {
        const classes = new Set();
        elements[id] = {
            value: '',
            textContent: '',
            style: { display: 'none' },
            scrollTop: 0,
            scrollHeight: 0,
            offsetWidth: 240,
            offsetHeight: 80,
            addEventListener(type, listener) { this[type] = listener; },
            setAttribute(name, value) { this[name] = value; },
            classList: { toggle(name, active) { active ? classes.add(name) : classes.delete(name); } },
            classes,
            replaceChildren(fragment) {
                this.children = fragment.children;
                this.textContent = this.children.map(child => child.textContent).join('');
            },
        };
        let content = '';
        Object.defineProperty(elements[id], 'textContent', {
            get() {
                return this.children ? this.children.map(child => child.textContent).join('') : content;
            },
            set(value) { content = value; this.children = null; },
        });
        elements[id].replaceChildren = function(fragment) { this.children = fragment.children; };
    }
    return elements[id];
}

const context = vm.createContext({
    document: {
        documentElement: { style: { setProperty() {} } },
        getElementById: element,
        createDocumentFragment: () => ({
            children: [],
            get childNodes() { return this.children; },
            get textContent() { return this.children.map(child => child.textContent).join(''); },
            appendChild(child) { this.children.push(child); },
        }),
        createTextNode: text => ({ textContent: text }),
        createElement: tag => ({ tagName: tag.toUpperCase(), textContent: '', className: '' }),
    },
    lastAircraftList: [],
    entityCache: {},
    renderHitboxes: [],
    COS_LAT: Math.cos(34 * Math.PI / 180),
    window: { innerWidth: 800, innerHeight: 600 },
    dataTagStyle: { font_family: 'B612 Mono', font_size_px: 11 },
    fetch: async () => ({ ok: true, json: async () => ({}) }),
    setInterval() {},
    console,
    URLSearchParams,
});
const typingTimers = new Map();
let typingTimerId = 0;
context.setTimeout = callback => {
    typingTimers.set(++typingTimerId, callback);
    return typingTimerId;
};
context.clearTimeout = id => typingTimers.delete(id);
function finishTyping() {
    for (let ticks = 0; typingTimers.size; ticks++) {
        assert.ok(ticks < 100, 'typing finishes within a bounded number of ticks');
        const [id, callback] = typingTimers.entries().next().value;
        typingTimers.delete(id);
        callback();
    }
}
const vdl2Sounds = [];
context.playSoundEvent = event => vdl2Sounds.push(event);
vm.runInContext(liveMap.slice(
    liveMap.indexOf('        function setDataTagFont('),
    liveMap.indexOf('        function measureDataTag('),
), context);
vm.runInContext(liveMap.slice(
    liveMap.indexOf('        function applyVdl2TextStyle('),
    liveMap.indexOf('        function normalizeDataTagStyle('),
), context);
const source = liveMap.slice(
    liveMap.indexOf('        async function loadVdl2Config()'),
    liveMap.indexOf('        // Init on load, then poll status every 500ms'),
);
assert.ok(source.length > 0);
vm.runInContext(source, context);

context.sample = {
    vdl2: {
        t: { sec: 1793937866, usec: 237966 },
        freq: 136975000,
        sig_level: -2.85,
        noise_level: -27.0,
        freq_skew: -1.4,
        avlc: {
            src: { addr: '7C7A48', type: 'Aircraft', status: 'Airborne' },
            dst: { addr: '10AD4A', type: 'Ground station' },
            cr: 'Command',
            frame_type: 'I',
            sseq: 1,
            rseq: 2,
            poll: false,
            acars: {
                reg: '.VH-YFU',
                flight: 'VA0328',
                label: 'SA',
                msg_num: 'M27',
                msg_num_seq: 'A',
                msg_text: '0E20410452S',
                mode: '2',
                blk_id: '0',
                more: false,
                ack: '!',
            },
        },
    },
};
context.sample.vdl2.avlc.acars.msg_text = 'A'.repeat(500) + '\r\n  Second line\n\rThird line';
context.sample.vdl2.avlc.acars.extra_payload = { detail: 'not omitted' };
vm.runInContext('latestVdl2Frames = [sample]', context);
context.lastAircraftList = [{ icao: '7c7a48', data_tag_inactive: false }];
vm.runInContext('renderVdl2Frames()', context);
assert.ok(element('vdl2-frame-output').textContent.includes('Reg: .VH-YFU Flight: VA0328'));
assert.ok(element('vdl2-frame-output').textContent.includes('  Message:\n   ' + 'A'.repeat(500)));
assert.ok(element('vdl2-frame-output').textContent.includes('\n     Second line\n   Third line'));
assert.ok(element('vdl2-frame-output').textContent.includes('"extra_payload"'),
    'nested decoded applications must not be discarded');
assert.ok(!element('vdl2-frame-output').textContent.startsWith('{'), 'frames use the compact console format');
assert.ok(element('vdl2-frame-output').textContent.includes('A'.repeat(500)), 'long payloads must not be truncated');

context.sample.vdl2.avlc = {
    src: { addr: '7CF836', type: 'Aircraft', status: 'Airborne' },
    dst: { addr: '29E498', type: 'Ground station' },
    frame_type: 'U', cmd: 'XID', pf: true,
    xid: {
        type_descr: 'Link Establishment',
        raw_extension: 'all fields are displayed',
        pub_params: [{ name: 'param_set_id', value: '8885:1993' }],
        vdl_params: [
            { name: 'dst_airport', value: 'YAMB' },
            { name: 'ac_location', value: { loc: { lat: -33.6, lon: 150.9 }, alt: 4000 } },
        ],
    },
};

vm.runInContext('latestVdl2Frames = [sample]', context);
context.lastAircraftList = [{ icao: '7cf836', data_tag_inactive: false }];
vm.runInContext('renderVdl2Frames()', context);
assert.strictEqual(element('vdl2-source').textContent, '7CF836');
assert.ok(element('vdl2-adsb-match').classes.has('matched'));
assert.ok(element('vdl2-frame-output').textContent.includes('Destination airport: YAMB'));
assert.ok(element('vdl2-frame-output').textContent.includes('Aircraft location: -33.6, 150.9 | 4000 ft'));
assert.ok(element('vdl2-frame-output').textContent.includes('"raw_extension"'));
context.lastAircraftList[0].data_tag_inactive = true;
vm.runInContext('renderVdl2Frames()', context);
assert.ok(!element('vdl2-adsb-match').classes.has('matched'));
context.lastAircraftList = [{ icao: '7CF836', age: 9 }, { icao: '29E498', data_tag_inactive: false }];
vm.runInContext('renderVdl2Frames()', context);
assert.ok(element('vdl2-adsb-match').classes.has('matched'));
context.lastAircraftList = [{ icao: '29E498', data_tag_inactive: false }];
vm.runInContext('renderVdl2Frames()', context);
assert.ok(!element('vdl2-adsb-match').classes.has('matched'), 'ground stations must not count as ADS-B matches');
context.lastAircraftList = [{ icao: '7CF836', age: 10 }];
vm.runInContext('renderVdl2Frames()', context);
assert.ok(!element('vdl2-adsb-match').classes.has('matched'));
context.sample.vdl2.avlc.dst = { addr: '7CF836', type: 'Aircraft' };
context.sample.vdl2.avlc.src = { addr: '29E498', type: 'Ground station' };
context.lastAircraftList = [{ icao: '7CF836', data_tag_inactive: false }];
vm.runInContext('renderVdl2Frames()', context);
assert.ok(element('vdl2-adsb-match').classes.has('matched'), 'uplink aircraft destinations must match');
assert.strictEqual(element('vdl2-destination').textContent, '7CF836');

element('btn-vdl2-toggle').click();
assert.strictEqual(element('vdl2-console').style.display, 'none');
assert.strictEqual(element('btn-vdl2-toggle')['aria-pressed'], 'true');
element('btn-vdl2-console').click();
assert.strictEqual(element('vdl2-console').style.display, 'flex');
context.getCanvasPoint = (lat, lon) => ({ x: lon, y: lat });
const drawCalls = [];
context.drawing = {
    save() {}, restore() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {},
    translate(...args) { drawCalls.push(['translate', ...args]); },
    rotate(angle) { drawCalls.push(['rotate', angle]); },
    closePath() {}, fill() {}, arc() {},
    setLineDash(...args) { drawCalls.push(['dash', ...args]); },
    ellipse(...args) { drawCalls.push(['ellipse', ...args]); },
    strokeRect(...args) { drawCalls.push(['envelope', ...args]); },
    fillText(...args) { drawCalls.push(['label', ...args]); },
};
vm.runInContext("vdl2Positions = [{icao: '7C7A49', lat: -32.7, lon: 149.4, report_time: 1000}]; drawVdl2Positions(drawing, 0, 0, 1, 1599000)", context);
assert.strictEqual(drawCalls.length, 3);
assert.strictEqual(drawCalls[1][1], '7C7A49');
assert.strictEqual(drawCalls[2][1], 'VDL2 POS');
assert.strictEqual(drawCalls[2][3] - drawCalls[1][3], 14);
assert.strictEqual(context.drawing.font, "11px 'B612 Mono', 'B612 Mono', 'Consolas', monospace");
assert.strictEqual(vm.runInContext('findVdl2PositionAt(149.4, -32.7).icao', context), '7C7A49');
drawCalls.length = 0;
vm.runInContext("vdl2Positions = [{icao: '888168', lat: -33.638077, lon: 150.827522, true_track_deg: 313.417969, message_type: 'ADS-C BASIC', report_time: 1000}]; drawVdl2Positions(drawing, 0, 0, 1, 1599000)", context);
assert.ok(drawCalls.some(call => call[0] === 'rotate' && Math.abs(call[1] - 313.417969 * Math.PI / 180) < 1e-10),
    'ADS-C aircraft silhouette rotates to the reported true track');
assert.ok(drawCalls.some(call => call[0] === 'translate' && call[1] === 150.827522 && call[2] === -33.638077));
assert.ok(drawCalls.some(call => call[0] === 'label' && call[1] === 'ADS-C BASIC'));
vm.runInContext('vdl2PositionLabelScale = 2; drawVdl2Positions(drawing, 0, 0, 1, 1599000)', context);
assert.strictEqual(context.drawing.font, "22px 'B612 Mono', 'B612 Mono', 'Consolas', monospace");
context.dataTagStyle = { font_family: 'Courier New', font_size_px: 16 };
vm.runInContext('vdl2PositionLabelScale = 1; drawVdl2Positions(drawing, 0, 0, 1, 1599000)', context);
assert.strictEqual(context.drawing.font, "16px 'Courier New', 'B612 Mono', 'Consolas', monospace",
    'VDL2 labels use the aircraft data-tag font and size at scale 1');
drawCalls.length = 0;
vm.runInContext('drawVdl2Positions(drawing, 0, 0, 1, 1600000)', context);
assert.strictEqual(drawCalls.length, 0, 'positions expire at exactly ten minutes');

context.positionRecord = {
    vdl2: {
        t: { sec: 1793938360 },
        avlc: {
            src: { addr: '7C7A49', type: 'Aircraft' },
            cr: 'Command',
            frame_type: 'I',
            acars: {
                label: 'H1',
                sublabel: 'M1',
                msg_text: 'POSS32433E149269,SPLIZ,041237,390,',
            },
        },
    },
};
const consoleTextBeforeSelection = element('vdl2-frame-output').textContent;
element('vdl2-feed-status').textContent = 'Watching';
vm.runInContext("position = {icao: '7C7A49', message_type: 'H1/M1 POS', report_time: 1000, coordinate_text: 'POSS32433E149269', record: positionRecord}; vdl2PositionHitboxes = [{x: 149.4, y: 32.7, position}]; showVdl2Position(position)", context);
assert.strictEqual(element('vdl2-frame-output').textContent, consoleTextBeforeSelection);
assert.strictEqual(element('vdl2-feed-status').textContent, 'Watching');
assert.strictEqual(element('vdl2-message-popup').textContent, 'POSS32433E149269,SPLIZ,041237,390,');
assert.strictEqual(element('vdl2-message-popup').style.display, 'block');
assert.strictEqual(element('vdl2-message-popup').style.left, '169.4px');
const coordinateHighlight = element('vdl2-message-popup').children.find(child => child.className === 'vdl2-position-coordinates');
assert.ok(coordinateHighlight);
assert.strictEqual(coordinateHighlight.textContent, 'POSS32433E149269');
vm.runInContext('showVdl2Position({...position})', context);
assert.strictEqual(element('vdl2-message-popup').style.display, 'none', 'clicking the same fix toggles off');
vm.runInContext('showVdl2Position(position); showVdl2Position(null)', context);
assert.strictEqual(element('vdl2-message-popup').style.display, 'none', 'clicking away clears selection');
vm.runInContext('showVdl2Position(position); vdl2PositionHitboxes[0].x = 790; vdl2PositionHitboxes[0].y = 590; updateVdl2MessagePopup()', context);
assert.strictEqual(element('vdl2-message-popup').style.left, '548px', 'popup stays within the viewport');
assert.strictEqual(element('vdl2-message-popup').style.top, '508px');
vm.runInContext('vdl2PositionHitboxes = []; updateVdl2MessagePopup()', context);
assert.strictEqual(element('vdl2-message-popup').style.display, 'none', 'expired fixes dismiss the popup');
const mouseHandlers = {};
Object.assign(context, {
    rCanvas: { addEventListener(name, handler) { mouseHandlers[name] = handler; } },
    isDragging: false, dragStartPos: { x: 149.4, y: 32.7 },
    measureActive: false, hoveredEntity: null, lockedEntity: null, secondaryEntity: null,
    measureStartEntityId: null, measureEndEntityId: null, renderHitboxes: [], entityCache: {},
});
vm.runInContext(liveMap.slice(
    liveMap.indexOf("        rCanvas.addEventListener('mousemove'"),
    liveMap.indexOf("        rCanvas.addEventListener('mouseup'"),
), context);
vm.runInContext(liveMap.slice(
    liveMap.indexOf("        rCanvas.addEventListener('mouseup'"),
    liveMap.indexOf("        rCanvas.addEventListener('mouseleave'"),
), context);
vm.runInContext('vdl2PositionHitboxes = [{x: 149.4, y: 32.7, position}]', context);
mouseHandlers.mouseup({ clientX: 149.4, clientY: 32.7 });
assert.strictEqual(element('vdl2-message-popup').style.display, 'block');
mouseHandlers.mouseup({ clientX: 149.4, clientY: 32.7 });
assert.strictEqual(element('vdl2-message-popup').style.display, 'none');
mouseHandlers.mouseup({ clientX: 149.4, clientY: 32.7 });
context.dragStartPos = { x: 400, y: 300 };
mouseHandlers.mouseup({ clientX: 400, clientY: 300 });
assert.strictEqual(element('vdl2-message-popup').style.display, 'none', 'map background click dismisses the message');
assert.strictEqual(element('vdl2-frame-output').textContent, consoleTextBeforeSelection,
    'real envelope clicks never replace the console stream');

vm.runInContext("vdl2LayerVisible = true; vdl2Positions = [{icao: '888168', lat: -33.638077, lon: 150.827522, true_track_deg: 313.417969, message_type: 'ADS-C BASIC', report_time: 1599}]; renderHitboxes = []; drawVdl2Positions(drawing, 0, 0, 1, 1600000)", context);
const adscId = 'VDL2_ADS-C BASIC_888168_1599_-33.638077_150.827522';
assert.ok(vm.runInContext(`Boolean(entityCache['${adscId}'] && renderHitboxes.some(hit => hit.id === '${adscId}'))`, context),
    'ADS-C markers are registered as measurement hitboxes');
context.isDragging = false;
context.dragStartPos = { x: 150.827522, y: -33.638077 };
mouseHandlers.mousemove({ clientX: 150.827522, clientY: -33.638077 });
assert.strictEqual(context.hoveredEntity, adscId);
mouseHandlers.mouseup({ clientX: 150.827522, clientY: -33.638077, ctrlKey: true });
assert.strictEqual(context.measureActive, true, 'Ctrl-clicking an ADS-C marker starts measurement');
assert.strictEqual(context.measureStartEntityId, adscId);
context.renderHitboxes = [{ id: 'WPT_TEST', x: 180, y: -30 }];
context.entityCache.WPT_TEST = { lat: -30, lon: 180, alt: 'GROUND', _isWaypoint: true };
mouseHandlers.mousemove({ clientX: 180, clientY: -30 });
context.dragStartPos = { x: 180, y: -30 };
mouseHandlers.mouseup({ clientX: 180, clientY: -30, ctrlKey: true });
assert.strictEqual(context.measureEndEntityId, 'WPT_TEST',
    'measurement can run from an ADS-C report to a waypoint');
context.measureActive = false;
context.measureStartEntityId = null;
context.measureEndEntityId = null;
context.renderHitboxes = [{ id: 'WPT_TEST', x: 180, y: -30 }];
mouseHandlers.mousemove({ clientX: 180, clientY: -30 });
context.dragStartPos = { x: 180, y: -30 };
mouseHandlers.mouseup({ clientX: 180, clientY: -30, ctrlKey: true });
mouseHandlers.mousemove({ clientX: 150.827522, clientY: -33.638077 });
context.dragStartPos = { x: 150.827522, y: -33.638077 };
mouseHandlers.mouseup({ clientX: 150.827522, clientY: -33.638077, ctrlKey: true });
assert.strictEqual(context.measureStartEntityId, 'WPT_TEST');
assert.strictEqual(context.measureEndEntityId, adscId,
    'measurement can run from a waypoint to an ADS-C report');

vm.runInContext("selectedVdl2Position = null; latestVdl2Frames = [positionRecord]; latestVdl2Coordinates = ['POSS32433E149269']; renderVdl2Frames()", context);
assert.strictEqual(element('vdl2-source').textContent, '7C7A49');
assert.ok(element('vdl2-frame-output').textContent.includes('  Message:\n   POSS32433E149269,SPLIZ,041237,390,'),
    'coordinate highlighting must preserve the formatted ACARS message');
assert.strictEqual(element('vdl2-frame-output').children.filter(
    child => child.className === 'vdl2-position-coordinates'
).length, 1, 'the stream must highlight validated position coordinates');
vm.runInContext('latestVdl2Coordinates = [null]; renderVdl2Frames()', context);
assert.ok(!element('vdl2-frame-output').children.some(
    child => child.className === 'vdl2-position-coordinates'
), 'coordinate-like text not accepted by the backend must not highlight');

vm.runInContext('showVdl2Position(position)', context);
element('btn-vdl2-toggle').click();
assert.strictEqual(element('vdl2-console').style.display, 'flex', 'layer toggle must not hide the console');
assert.strictEqual(element('vdl2-message-popup').style.display, 'none', 'hiding VDL2 clears its selected message');
drawCalls.length = 0;
vm.runInContext('drawVdl2Positions(drawing, 0, 0, 1, 1000000)', context);
assert.strictEqual(drawCalls.length, 0, 'hidden layer must not draw positions');

(async () => {
    const properties = {};
    context.document.documentElement.style.setProperty = (name, value) => { properties[name] = value; };
    vm.runInContext('vdl2PositionLabelScale = 1; applyVdl2TextStyle()', context);
    assert.strictEqual(properties['--vdl2-console-scale'], '1');
    assert.strictEqual(properties['--vdl2-message-scale'], '1');
    assert.strictEqual(properties['--vdl2-font-size'], '16px');
    assert.strictEqual(properties['--vdl2-font-family'], "'Courier New', 'B612 Mono', 'Consolas', monospace");
    assert.strictEqual(properties['--vdl2-position-data-colour'], '#ffff00');

    context.positionAdsC = {
        icao: '888168', lat: -33.638077, lon: 150.827522, true_track_deg: 313.417969,
    };
    vm.runInContext("latestVdl2Frames = [{vdl2:{t:{sec:1793927332},avlc:{src:{addr:'888168',type:'Aircraft'},acars:{label:'B6',msg_text:'ADS-C decoded'}}}}]; latestVdl2Coordinates = [null]; latestVdl2AdsC = [positionAdsC]; renderVdl2Frames()", context);
    const positionDataSpans = element('vdl2-frame-output').children.filter(
        child => child.className === 'vdl2-position-data'
    );
    assert.strictEqual(positionDataSpans.length, 2, 'ADS-C position and valid true track are colored in the console');
    assert.strictEqual(positionDataSpans[0].textContent, '-33.638077, 150.827522');
    assert.strictEqual(positionDataSpans[1].textContent, '313.4°T');
    assert.ok(element('vdl2-frame-output').textContent.includes('ADS-C Basic Report: Position: -33.638077, 150.827522 | True track: 313.4°T'));

    context.xidPosition = {
        icao: '7CF836', lat: -33.6, lon: 150.9, alt: 4000,
        position_uncertainty_nm: 4.2, message_type: 'XID LOCATION',
        report_time: Date.now() / 1000,
        record: { vdl2: { avlc: { xid: { type_descr: 'Handoff Initiation' } } } },
    };
    context.xidRecord = {
        vdl2: {
            t: { sec: 1793937866 },
            avlc: {
                src: { addr: '7CF836', type: 'Aircraft' },
                frame_type: 'U', cmd: 'XID',
                xid: { type_descr: 'Handoff Initiation', vdl_params: [
                    { name: 'ac_location', value: { loc: { lat: -33.6, lon: 150.9 }, alt: 4000 } },
                ] },
            },
        },
    };
    vm.runInContext(
        'latestVdl2Frames = [xidRecord]; latestVdl2Coordinates = [null]; latestVdl2AdsC = [xidPosition]; renderVdl2Frames()',
        context,
    );
    assert.ok(element('vdl2-frame-output').textContent.includes(
        'XID Aircraft Location: Position: -33.600000, 150.900000 | Alt: 4000 ft | Estimated coordinate-rounding radius: 4.2 NM'
    ));
    assert.deepStrictEqual(
        element('vdl2-frame-output').children.filter(child => child.className === 'vdl2-position-data')
            .map(child => child.textContent),
        ['-33.600000, 150.900000', '4000 ft', '4.2 NM'],
    );
    drawCalls.length = 0;
    vm.runInContext(
        'vdl2LayerVisible = true; vdl2Positions = [xidPosition]; drawVdl2Positions(drawing, 0, 0, 1, Date.now())',
        context,
    );
    assert.ok(drawCalls.some(call => call[0] === 'ellipse'), 'XID fix draws an uncertainty ellipse');
    assert.ok(drawCalls.some(call => call[0] === 'dash' && call[1].join(',') === '2,3'),
        'XID uncertainty ellipse uses a dotted outline');
    vm.runInContext('showVdl2Position(vdl2PositionHitboxes[0].position)', context);
    assert.ok(element('vdl2-message-popup').textContent.includes('"type_descr": "Handoff Initiation"'));
    assert.ok(element('vdl2-message-popup').textContent.includes('not reported sensor accuracy'));
    vm.runInContext('showVdl2Position(vdl2PositionHitboxes[0].position)', context);
    assert.strictEqual(element('vdl2-message-popup').style.display, 'none',
        'clicking the same XID fix toggles its payload popup off');

    context.airportRecord = {
        vdl2: { avlc: { src: { addr: '7CF836', type: 'Aircraft' },
            acars: { msg_text: 'YSSY /ypad YSSY XYSSYX YSSY123 YSSYYPAD <script>' } } },
    };
    context.xidPosition.airport_codes = ['YPAD', 'YSSY'];
    vm.runInContext(
        'latestVdl2Frames = [airportRecord]; latestVdl2Coordinates = [null]; latestVdl2AdsC = [null]; latestVdl2Airports = [["YPAD", "YSSY"]]; renderVdl2Frames()',
        context,
    );
    assert.deepStrictEqual(element('vdl2-frame-output').children.filter(
        child => child.className === 'vdl2-position-data').map(child => child.textContent),
    ['YSSY', 'ypad', 'YSSY'], 'airport coloring respects token boundaries and preserves case');
    assert.ok(element('vdl2-frame-output').textContent.includes('<script>'),
        'payloads remain literal text, not HTML');
    drawCalls.length = 0;
    vm.runInContext('vdl2Positions = [xidPosition]; drawVdl2Positions(drawing, 0, 0, 1, Date.now())', context);
    assert.ok(drawCalls.some(call => call[0] === 'label' && call[1] === 'YPAD YSSY'),
        'decoded fixes include deduplicated airport tags');
    context.xidPosition.record = context.airportRecord;
    vm.runInContext('showVdl2Position(xidPosition)', context);
    assert.ok(element('vdl2-message-popup').children.some(
        child => child.className === 'vdl2-position-data' && child.textContent === 'YSSY'));
    vm.runInContext('showVdl2Position(null); latestVdl2Airports = []', context);

    context.HTTP_API = 'http://localhost:8766';
    context.fetch = async () => ({
        ok: true,
        json: async () => ({
            configured: true, frames: [context.sample, context.positionRecord],
            positions: [context.position], frame_coordinates: [null, 'POSS32433E149269'],
            frame_ads_c: [context.positionAdsC, null],
        }),
    });
    vm.runInContext('vdl2LayerVisible = true; vdl2PositionHitboxes = [{x: 149.4, y: 32.7, position}]; showVdl2Position(position)', context);
    await vm.runInContext('pollVdl2Feed()', context);
    finishTyping();
    assert.ok(!element('vdl2-frame-output').textContent.includes('Destination airport: YAMB'),
        'the inspector shows only the latest selected frame, not the previous stack');
    assert.ok(element('vdl2-frame-output').textContent.includes('  Message:\n   POSS32433E149269'));
    assert.strictEqual(element('vdl2-feed-status').textContent, 'Watching · 2 frames');
    assert.strictEqual(element('vdl2-message-popup').style.display, 'block');
    assert.strictEqual(element('vdl2-message-popup').textContent, 'POSS32433E149269,SPLIZ,041237,390,');
    context.fetch = async () => ({ ok: true, json: async () => ({ configured: false }) });
    await vm.runInContext('pollVdl2Feed()', context);
    assert.strictEqual(element('vdl2-message-popup').style.display, 'none');
    context.dotRecord = {
        vdl2: { avlc: { src: { addr: '7c6dd9', type: 'Aircraft' },
            acars: { label: 'SA', msg_text: 'Ordinary message payload YSSY' } } },
    };
    context.dotFeed = {
        path: 'feed.json', stream_id: 'test-stream', frame_ids: [],
        frames: [], frame_positions: [],
    };
    context.lastAircraftList = [
        { icao: '7C6DD9', lat: '-34.1', lon: '150.9', alt: '19801', data_tag_inactive: false },
    ];
    vm.runInContext('ingestVdl2MessageDots(dotFeed)', context);
    context.dotFeed.frames = [context.dotRecord];
    context.dotFeed.frame_ids = [1];
    context.dotFeed.frame_positions = [null];
    context.dotFeed.frame_airports = [['YSSY']];
    vm.runInContext('ingestVdl2MessageDots(dotFeed); ingestVdl2MessageDots(dotFeed)', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots.length', context), 1,
        'repeated polling must not duplicate message dots');
    assert.strictEqual(vm.runInContext('vdl2MessageDots[0].lat', context), -34.1);
    assert.strictEqual(vm.runInContext('vdl2MessageDots[0].airport_codes.join(" ")', context), 'YSSY');
    context.lastAircraftList[0].lat = '-35';
    context.lastAircraftList[0].data_tag_inactive = true;
    vm.runInContext('pruneVdl2MessageDots()', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots[0].lat', context), -34.1,
        'dots stay at their observed ADS-B position, even while a track is inactive');
    context.dotFeed.frames.push(context.dotRecord);
    context.dotFeed.frame_ids.push(2);
    context.dotFeed.frame_positions.push(null);
    vm.runInContext('ingestVdl2MessageDots(dotFeed)', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots.length', context), 1,
        'inactive matches do not create dots');
    context.lastAircraftList[0].data_tag_inactive = false;
    context.dotFeed.frames.push(context.dotRecord);
    context.dotFeed.frame_ids.push(3);
    context.dotFeed.frame_positions.push({ message_type: 'H1/DF RSI' });
    vm.runInContext('ingestVdl2MessageDots(dotFeed)', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots.length', context), 1,
        'decoded position reports must not also create ADS-B message dots');
    let altitudeUsed;
    context.resolveAltitudeTrailColour = altitude => { altitudeUsed = altitude; return [20, 100, 200]; };
    context.drawing.arc = (...args) => drawCalls.push(['dot', ...args]);
    vm.runInContext('vdl2LayerVisible = true; vdl2Positions = []; drawVdl2Positions(drawing, 0, 0, 1, Date.now()); showVdl2Position(vdl2MessageDots[0])', context);
    assert.strictEqual(altitudeUsed, '19801');
    assert.strictEqual(context.drawing.fillStyle, 'rgb(20, 100, 200)');
    assert.ok(drawCalls.some(call => call[0] === 'dot' && call[1] === 150.9 && call[2] === -34.1));
    assert.strictEqual(element('vdl2-message-popup').textContent, 'Ordinary message payload YSSY');
    assert.ok(drawCalls.some(call => call[0] === 'label' && call[1] === 'YSSY'),
        'ADS-B-correlated dots also show their airport tags');
    assert.ok(element('vdl2-message-popup').children.some(
        child => child.className === 'vdl2-position-data' && child.textContent === 'YSSY'));
    vm.runInContext('showVdl2Position(vdl2MessageDots[0])', context);
    assert.strictEqual(element('vdl2-message-popup').style.display, 'none');
    vm.runInContext('showVdl2Position(vdl2MessageDots[0])', context);
    context.lastAircraftList = [];
    vm.runInContext('pruneVdl2MessageDots()', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots.length', context), 0);
    assert.strictEqual(element('vdl2-message-popup').style.display, 'none');
    context.lastAircraftList = [{ icao: '7C6DD9', lat: -35, lon: 151, alt: 20000, age: 1 }];
    vm.runInContext('ingestVdl2MessageDots(dotFeed)', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots.length', context), 0,
        'reappearing tracks cannot restore consumed messages');
    context.dotFeed.frames.push(context.dotRecord);
    context.dotFeed.frame_ids.push(4);
    context.dotFeed.frame_positions.push(null);
    vm.runInContext('ingestVdl2MessageDots(dotFeed)', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots.length', context), 1);
    assert.strictEqual(vm.runInContext('vdl2MessageDots[0].lat', context), -35);
    context.dotFeed.stream_id = 'restarted-stream';
    vm.runInContext('ingestVdl2MessageDots(dotFeed)', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots.length', context), 0,
        'a restarted feed establishes a baseline instead of replaying buffered messages');
    context.dotFeed.frame_ids = [7];
    context.dotFeed.frames = [context.dotRecord];
    context.dotFeed.frame_positions = [null];
    context.dotFeed.new_frames = [5, 6, 7].map(id => ({
        id, record: context.dotRecord, position: null, airport_codes: ['YSSY'],
    }));
    vm.runInContext('ingestVdl2MessageDots(dotFeed)', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots.length', context), 3,
        'new-frame batches include messages that fell out of the console buffer');
    assert.ok(vm.runInContext('vdl2MessageDots.every(dot => dot.airport_codes[0] === "YSSY")', context));
    vm.runInContext('ingestVdl2MessageDots(dotFeed)', context);
    assert.strictEqual(vm.runInContext('vdl2MessageDots.length', context), 3);
    vm.runInContext("vdl2Positions = [{...positionAdsC, message_type: 'H1/DF RSI', report_time: Date.now()/1000}]; vdl2MessageDots = []; drawVdl2Positions(drawing, 0, 0, 1, Date.now())", context);
    assert.ok(drawCalls.some(call => call[0] === 'label' && call[1] === 'H1/DF RSI'));

    context.positionAdsC.message_type = 'H1/DF RSI';
    vm.runInContext('latestVdl2Frames = [dotRecord]; latestVdl2Coordinates = [null]; latestVdl2AdsC = [positionAdsC]; renderVdl2Frames()', context);
    assert.ok(element('vdl2-frame-output').textContent.includes('RSI Report: Position:'));
    assert.strictEqual(element('vdl2-frame-output').children.filter(
        child => child.className === 'vdl2-position-data').length, 2);
    context.waypointReport = {
        icao: '750260', lat: -33.779869, lon: 150.573807,
        true_track_deg: null, message_type: 'ADS-C WPT CHANGE',
        report_time: Date.now() / 1000,
        predicted_route: [
            {label: 'NEXT', lat: -33.746567, lon: 151.124325, eta_sec: 351},
            {label: 'NEXT+1', lat: -33.845959, lon: 151.149902},
        ],
    };
    vm.runInContext('vdl2Positions = [waypointReport]; drawVdl2Positions(drawing, 0, 0, 1, Date.now())', context);
    assert.strictEqual(vm.runInContext('vdl2PositionHitboxes.length', context), 3);
    assert.ok(drawCalls.some(call => call[0] === 'label' && call[1] === '750260 NEXT'));
    assert.ok(drawCalls.some(call => call[0] === 'label' && call[1] === '750260 NEXT+1'));
    vm.runInContext('showVdl2Position(vdl2PositionHitboxes[1].position)', context);
    assert.ok(element('vdl2-message-popup').textContent.includes('Not an observed aircraft position.'));
    assert.ok(element('vdl2-message-popup').textContent.includes('Decoded ETA: 351 s'));
    vm.runInContext('showVdl2Position(vdl2PositionHitboxes[1].position)', context);
    assert.strictEqual(element('vdl2-message-popup').style.display, 'none');
    vm.runInContext('latestVdl2AdsC = [waypointReport]; renderVdl2Frames()', context);
    assert.ok(element('vdl2-frame-output').textContent.includes('ADS-C Waypoint Change: Position:'));
    assert.ok(element('vdl2-frame-output').textContent.includes('Predicted NEXT+1:'));

    context.basicRoute = {
        ...context.waypointReport, message_type: 'ADS-C BASIC', alt: 18348, pos_accuracy_nm: 0.05,
        predicted_route: [
            {label: 'NEXT', lat: -33.411827, lon: 150.438709, alt: 23160, eta_sec: 168},
            {label: 'NEXT+1', lat: -33.113823, lon: 150.079765, alt: 29776},
        ],
    };
    drawCalls.length = 0;
    vm.runInContext('vdl2Positions = [basicRoute]; drawVdl2Positions(drawing, 0, 0, 1, Date.now())', context);
    assert.strictEqual(vm.runInContext('vdl2PositionHitboxes.length', context), 3);
    assert.ok(drawCalls.some(call => call[0] === 'dash' && call[1].join(',') === '2,3'),
        'predicted route is dotted');
    assert.ok(drawCalls.some(call => call[0] === 'label' && call[1] === '750260 NEXT+1'));
    vm.runInContext('showVdl2Position(vdl2PositionHitboxes[1].position)', context);
    assert.ok(element('vdl2-message-popup').textContent.includes('Predicted altitude: 23160 ft'));
    assert.ok(element('vdl2-message-popup').textContent.includes('Not an observed aircraft position.'));
    vm.runInContext('showVdl2Position(vdl2PositionHitboxes[0].position)', context);
    assert.ok(element('vdl2-message-popup').textContent.includes('Reported position accuracy: 0.05 NM'));
    vm.runInContext('latestVdl2AdsC = [basicRoute]; renderVdl2Frames()', context);
    assert.ok(element('vdl2-frame-output').textContent.includes('Predicted NEXT: -33.411827, 150.438709 | Alt: 23160 ft'));
    assert.ok(element('vdl2-frame-output').children.some(
        child => child.className === 'vdl2-position-data' && child.textContent === '-33.411827, 150.438709'));
    vm.runInContext(`vdl2Positions = [basicRoute, {...basicRoute, message_type: 'ADS-C WPT CHANGE'}];
        drawVdl2Positions(drawing, 0, 0, 1, Date.now())`, context);
    assert.notStrictEqual(
        vm.runInContext('vdl2PositionEntityId(vdl2PositionHitboxes[1].position)', context),
        vm.runInContext('vdl2PositionEntityId(vdl2PositionHitboxes[4].position)', context),
        'identical predictions from different report types have distinct identities');
    for (const type of ['ADS-C ALT RANGE', 'ADS-C LAT DEV']) {
        context.eventPosition = {...context.waypointReport, message_type: type, predicted_route: [], alt: 5708};
        drawCalls.length = 0;
        vm.runInContext('vdl2Positions = [eventPosition]; drawVdl2Positions(drawing, 0, 0, 1, Date.now())', context);
        assert.strictEqual(vm.runInContext('vdl2PositionHitboxes.length', context), 1);
        assert.ok(drawCalls.some(call => call[0] === 'label' && call[1] === type));
        vm.runInContext('showVdl2Position(vdl2PositionHitboxes[0].position)', context);
        assert.ok(element('vdl2-message-popup').textContent.includes('Altitude: 5708 ft'));
        vm.runInContext('latestVdl2AdsC = [eventPosition]; renderVdl2Frames()', context);
        assert.ok(element('vdl2-frame-output').textContent.includes(type === 'ADS-C ALT RANGE'
            ? 'ADS-C Altitude Range Event: Position:' : 'ADS-C Lateral Deviation Event: Position:'));
    }

    vm.runInContext('stopVdl2Typing(); latestVdl2Frames = [airportRecord]; latestVdl2AdsC = []; latestVdl2Airports = [["YPAD", "YSSY"]]; latestVdl2Coordinates = []; vdl2LayerVisible = true', context);
    element('vdl2-frame-output').textContent = '';
    vm.runInContext('renderVdl2Frames(true)', context);
    assert.strictEqual(element('vdl2-frame-output').textContent, '',
        'new console text starts unrevealed');
    const [firstTimer, firstTick] = typingTimers.entries().next().value;
    typingTimers.delete(firstTimer);
    firstTick();
    const partialText = element('vdl2-frame-output').textContent;
    assert.ok(partialText.length > 0);
    vm.runInContext('renderVdl2Frames()', context);
    assert.strictEqual(element('vdl2-frame-output').textContent, partialText,
        'ADS-B-triggered console refresh does not restart or finish typing');
    finishTyping();
    const completedText = element('vdl2-frame-output').textContent;
    assert.ok(completedText.includes(context.airportRecord.vdl2.avlc.acars.msg_text));
    assert.strictEqual(element('vdl2-frame-output').children.filter(
        child => child.className === 'vdl2-position-data').length, 3,
    'type-out preserves airport coloring');
    vm.runInContext('renderVdl2Frames(true)', context);
    assert.strictEqual(typingTimers.size, 0, 'unchanged polling does not replay typing');
    context.airportRecord.vdl2.avlc.acars.msg_text += '\nNew message tail';
    vm.runInContext('renderVdl2Frames(true)', context);
    assert.strictEqual(element('vdl2-frame-output').textContent, '',
        'new message starts fresh instead of retaining the previous payload');
    finishTyping();
    assert.ok(element('vdl2-frame-output').textContent.endsWith('New message tail'));
    context.airportRecord.vdl2.avlc.acars.msg_text += '\nHidden tail';
    vm.runInContext('renderVdl2Frames(true)', context);
    element('vdl2-console').style.display = 'flex';
    vm.runInContext('toggleVdl2Console()', context);
    assert.strictEqual(typingTimers.size, 0, 'hiding the console cancels animation');
    assert.ok(element('vdl2-frame-output').textContent.endsWith('Hidden tail'),
        'hiding does not lose unrevealed message content');

    context.inspectorRecord = {
        vdl2: {
            t: {sec: Date.UTC(2026, 11, 21, 14, 30) / 1000}, freq: 136975000,
            avlc: {src: {addr: '7C6DD9', type: 'Aircraft'},
                acars: {msg_text: 'CURRENT YSSY TESAT SS502 TESAT123 <script>'}},
        },
    };
    context.inspectorFeed = {
        configured: true, stream_id: 'inspector-session', path: 'session.json', history_scope: 'daily',
        history_total: 101, frames: [context.airportRecord, context.inspectorRecord], frame_ids: [100, 101],
        frame_airports: [[], ['YSSY']],
        frame_airport_positions: [[], [{code: 'YSSY', lat: -33.95, lon: 151.18, name: 'Sydney'}]],
        frame_ifr_waypoints: [[], ['TESAT', 'SS502']],
    };
    element('vdl2-console').style.display = 'flex';
    vm.runInContext('ingestVdl2Inspector(inspectorFeed)', context);
    assert.strictEqual(typingTimers.size, 0, 'initial buffer is shown without replaying animation');
    assert.strictEqual(element('vdl2-message-index').textContent, '101 / 101');
    assert.strictEqual(element('vdl2-history-scope').textContent, 'DAILY MESSAGES');
    assert.ok(element('vdl2-frame-output').textContent.includes('CURRENT'));
    assert.ok(!element('vdl2-frame-output').textContent.includes('Hidden tail'), 'only the selected payload is present');
    assert.ok(element('vdl2-times').textContent.includes('ZULU 14:30:00 21DEC26'));
    assert.ok(element('vdl2-times').textContent.includes('AEDT 01:30:00 22DEC26'), 'Sydney uses the selected reception date across midnight');
    assert.ok(vm.runInContext("vdl2ReceptionTime(Date.UTC(2026, 6, 1) / 1000, 'Australia/Sydney', '')", context).startsWith('AEST 10:00:00'));
    const extracted = element('vdl2-extracted-data').children;
    assert.strictEqual(extracted.find(chip => chip.textContent === 'YSSY').tagName, 'BUTTON');
    assert.ok(extracted.filter(chip => chip.textContent.startsWith('IFR:')).every(
        chip => chip.tagName === 'SPAN' && !chip.onclick), 'IFR matches are informational, never map controls');
    assert.deepStrictEqual(element('vdl2-frame-output').children.filter(
        child => child.className === 'vdl2-position-data').map(child => child.textContent), ['YSSY', 'TESAT', 'SS502'],
    'yellow matching keeps exact alphanumeric waypoint boundaries and literal payload text');
    assert.ok(element('vdl2-frame-output').textContent.includes('<script>'));

    context.inspectorFeed.history_total = 102;
    context.inspectorFeed.frame_ids = [101, 102];
    vm.runInContext('ingestVdl2Inspector(inspectorFeed)', context);
    assert.strictEqual(element('vdl2-frame-output').textContent, '',
        'a genuinely new frame types out even when its payload equals the previous frame');
    const [newTimer, newTick] = typingTimers.entries().next().value;
    typingTimers.delete(newTimer);
    newTick();
    const selectedNodes = element('vdl2-frame-output').children;
    const revealedText = element('vdl2-frame-output').textContent;
    vm.runInContext('ingestVdl2Inspector(inspectorFeed)', context);
    assert.strictEqual(element('vdl2-frame-output').children, selectedNodes);
    assert.strictEqual(element('vdl2-frame-output').textContent, revealedText,
        'identical polls preserve in-progress typing');
    finishTyping();
    await vm.runInContext('toggleVdl2Live()', context);
    const pausedPayload = element('vdl2-frame-output').textContent;
    const pausedNodes = element('vdl2-frame-output').children;
    element('vdl2-frame-output').scrollTop = 43;
    context.inspectorFeed.history_total = 200;
    context.inspectorFeed.frame_ids = [199, 200];
    vm.runInContext('ingestVdl2Inspector(inspectorFeed)', context);
    assert.strictEqual(element('vdl2-frame-output').textContent, pausedPayload);
    assert.strictEqual(element('vdl2-frame-output').children, pausedNodes);
    assert.strictEqual(element('vdl2-frame-output').scrollTop, 43);
    assert.strictEqual(element('vdl2-message-index').textContent, '102 / 200');
    assert.strictEqual(element('vdl2-newer-count').textContent, '98 newer');
    assert.strictEqual(typingTimers.size, 0, 'new frames do not disturb browsing');
    context.lastAircraftList = [{icao: '7C6DD9', callsign: ' LIVE123 ', data_tag_inactive: false}];
    vm.runInContext('renderVdl2Frames()', context);
    assert.strictEqual(element('vdl2-source-callsign').textContent, 'LIVE123');
    assert.strictEqual(element('vdl2-frame-output').children, pausedNodes, 'ADS-B refresh does not rebuild the payload');
    assert.strictEqual(element('vdl2-frame-output').scrollTop, 43);

    const pendingHistory = [];
    context.fetch = url => new Promise(resolve => pendingHistory.push({url, resolve}));
    const firstHistory = vm.runInContext('selectVdl2History(1)', context);
    const secondHistory = vm.runInContext('selectVdl2History(0)', context);
    assert.ok(pendingHistory[1].url.includes('index=0'), 'history includes messages outside the recent buffer');
    assert.ok(pendingHistory[1].url.includes('stream_id=inspector-session'));
    const historicalRecord = text => ({vdl2: {avlc: {acars: {msg_text: text}}}});
    const historyResult = (index, text) => ({
        ok: true, json: async () => ({stream_id: 'inspector-session', path: 'session.json', total: 200, index,
            frame: {id: index + 1, record: historicalRecord(text), airport_codes: [], ifr_waypoints: []}}),
    });
    pendingHistory[1].resolve(historyResult(0, 'FIRST SESSION MESSAGE'));
    await secondHistory;
    pendingHistory[0].resolve(historyResult(1, 'STALE RESPONSE'));
    await firstHistory;
    assert.ok(element('vdl2-frame-output').textContent.includes('FIRST SESSION MESSAGE'));
    assert.ok(!element('vdl2-frame-output').textContent.includes('STALE RESPONSE'));
    assert.strictEqual(element('vdl2-message-index').textContent, '1 / 200');
    assert.strictEqual(typingTimers.size, 0, 'historical selection never animates');
    context.fetch = async () => ({ok: false, status: 503, json: async () => ({error: 'archive unavailable'})});
    await vm.runInContext('selectVdl2History(4)', context);
    assert.ok(element('vdl2-inspector-notice').textContent.includes('archive unavailable'));
    assert.ok(element('vdl2-frame-output').textContent.includes('FIRST SESSION MESSAGE'), 'history failure preserves selection');
    context.fetch = async () => { throw new Error('connection lost'); };
    await vm.runInContext('pollVdl2Feed()', context);
    assert.ok(element('vdl2-feed-status').textContent.includes('connection lost'));
    assert.ok(element('vdl2-frame-output').textContent.includes('FIRST SESSION MESSAGE'), 'temporary API failure preserves selected payload');
    vm.runInContext("vdl2MapHighlight = {lat: -1, lon: 1};", context);
    element('vdl2-inspector-notice').textContent = 'Old historical position';
    context.fetch = async () => ({ok: true, json: async () => context.inspectorFeed});
    await vm.runInContext('toggleVdl2Live()', context);
    assert.strictEqual(element('vdl2-message-index').textContent, '200 / 200');
    assert.strictEqual(typingTimers.size, 0, 'returning LIVE does not retype buffered messages');
    assert.ok(element('vdl2-frame-output').textContent.includes('CURRENT'));
    assert.strictEqual(vm.runInContext('vdl2MapHighlight', context), null, 'changing selected frames clears the previous map highlight');
    assert.strictEqual(element('vdl2-inspector-notice').textContent, '');

    context.fetch = url => new Promise(resolve => pendingHistory.push({url, resolve}));
    const changedSessionRequest = vm.runInContext('selectVdl2History(0)', context);
    context.inspectorFeed.stream_id = 'new-session';
    context.inspectorFeed.history_total = 1;
    context.inspectorFeed.frame_ids = [1];
    context.inspectorFeed.frames = [historicalRecord('NEW SESSION')];
    vm.runInContext('ingestVdl2Inspector(inspectorFeed)', context);
    pendingHistory[2].resolve(historyResult(0, 'OLD SESSION RESPONSE'));
    await changedSessionRequest;
    assert.ok(!element('vdl2-frame-output').textContent.includes('OLD SESSION RESPONSE'),
        'session changes invalidate outstanding history requests');
    assert.strictEqual(element('vdl2-message-index').textContent, '0 / 1');

    context.soundFeed = {
        stream_id: 'sound-stream', path: 'sound-feed.json', frame_ids: [1, 2],
        new_frames: [{id: 1}, {id: 2}],
    };
    vm.runInContext('notifyNewVdl2Messages(soundFeed)', context);
    assert.strictEqual(vdl2Sounds.length, 0, 'initial buffer does not trigger sound');
    context.soundFeed.frame_ids.push(3, 4);
    context.soundFeed.new_frames = [{id: 3}, {id: 4}];
    vm.runInContext('notifyNewVdl2Messages(soundFeed); notifyNewVdl2Messages(soundFeed)', context);
    assert.strictEqual(vdl2Sounds.length, 1, 'one notification per new batch, no repeated poll playback');
    assert.strictEqual(vdl2Sounds[0].sound_id, '08');
    context.soundFeed.stream_id = 'restarted';
    vm.runInContext('notifyNewVdl2Messages(soundFeed)', context);
    assert.strictEqual(vdl2Sounds.length, 1, 'feed restart does not replay buffered notifications');
    context.soundFeed.frame_ids = [10];
    context.soundFeed.new_frames = [{id: 5}, {id: 10}];
    vm.runInContext('notifyNewVdl2Messages(soundFeed)', context);
    assert.strictEqual(vdl2Sounds.length, 2, 'new batches notify even while the layer is hidden');
    console.log('vdl2_console_regression: OK');
})().catch(error => { console.error(error); process.exitCode = 1; });
