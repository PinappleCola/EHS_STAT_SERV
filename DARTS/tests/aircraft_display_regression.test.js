const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'live_map.html'), 'utf8');
const elements = {};
function element(id) {
    return elements[id] ||= {
        value: '', attributes: {}, classes: new Set(),
        addEventListener(name, callback) { this[name] = callback; },
        setAttribute(name, value) { this.attributes[name] = value; },
        classList: { toggle(name, active) { active ? elements[id].classes.add(name) : elements[id].classes.delete(name); } },
    };
}
let saved = JSON.stringify({ visible: false, feeler: false, colour: '#12ab34' });
const calls = { icons: 0, segments: [] };
let startPoint;
const ctx = {
    beginPath() {}, stroke() {},
    moveTo(x, y) { startPoint = { x, y }; },
    lineTo(x, y) { calls.segments.push({ start: startPoint, end: { x, y } }); },
};
const context = vm.createContext({
    document: { getElementById: element },
    localStorage: { getItem: () => saved, setItem: (key, value) => { saved = value; } },
});
function run(code) { return vm.runInContext(code, context); }
function section(startMarker, endMarker) {
    const start = html.indexOf(startMarker);
    const end = html.indexOf(endMarker, start);
    assert.ok(start >= 0 && end > start);
    return html.slice(start, end);
}
run(section('        // --- Aircraft icon display ---', '        const JET_ICON'));
assert.strictEqual(run('aircraftDisplay.visible && aircraftDisplay.feeler'), true);
assert.strictEqual(element('icon-colour').value, '#12ab34');
element('icon-colour').input({ currentTarget: { value: '#aabbcc' } });
assert.strictEqual(JSON.parse(saved).colour, '#aabbcc');
for (const expected of ['LARGE ICON', 'SMALL ICON', 'NORM ICON']) {
    element('btn-icon-size').onclick();
    assert.strictEqual(element('btn-icon-size').textContent, expected);
}
for (const [plane, expected] of [
    [{ track: 0, display_heading: 180 }, 0],
    [{ track: '0', display_heading: 90 }, 0],
    [{ track: 359, display_heading: 179 }, 359],
    [{ track: 360 }, 0],
    [{ track: '----', display_heading: 0 }, 0],
    [{ track: null, display_heading: 45 }, 45],
    [{ track: 'invalid', display_heading: 90 }, 90],
    [{ track: -10, display_heading: 361 }, null],
    [{ track: '', display_heading: '----' }, null],
    [{ display_heading: 180, display_heading_source: 'selected_heading' }, null],
    [{ track: 0, display_heading: 180, display_heading_source: 'selected_heading' }, 0],
    [{}, null],
]) {
    context.plane = plane;
    assert.strictEqual(run('aircraftBearing(plane)'), expected);
}
context.ctx = ctx;
for (const bearing of [0, 90, 180, 270, 359]) {
    context.bearing = bearing;
    run("drawAircraftFeeler(ctx, 100, 200, bearing, '#12ab34')");
    const { start, end } = calls.segments.at(-1);
    assert.ok(Math.abs(Math.hypot(end.x - start.x, end.y - start.y) - 32) < 1e-9);
    assert.strictEqual(ctx.strokeStyle, '#12ab34');
}
const north = calls.segments[0];
assert.deepStrictEqual(north, { start: { x: 100, y: 200 }, end: { x: 100, y: 168 } });
const before = calls.segments.length;
run("drawAircraftFeeler(ctx, 0, 0, null, '#12ab34')");
assert.strictEqual(calls.segments.length, before);

Object.assign(context, {
    rCtx: ctx, elementBrightness: 1, rCanvas: { width: 1000, height: 800 },
    planes: [{ icao: 'ABC123', track: 0, alt: 5000, speed: 400, tcas_ra: 'CLEAN' }],
    getRenderablePos: () => ({ lat: 0, lon: 0 }),
    getCanvasPoint: (lat, lon) => ({ x: lon, y: lat }),
    R_CX: 0, R_CY: 0, ppd: 1, renderTime: 1000, minAgeMs: 0, maxAgeMs: 2000, timeSpan: 2000,
    trailHistory: { ABC123: { path: [{ lat: 0, lon: 0, time: 0 }, { lat: 1, lon: 1, time: 100 }] } },
    resolveAltitudeTrailColour: () => [255, 255, 255],
    hoveredEntity: null, lockedEntity: null, secondaryEntity: null, renderHitboxes: [], activeIcaosList: ['ABC123'],
    drawAircraftIcon: () => { calls.icons++; },
});
const render = section('                if (adsbLayerVisible) Object.keys(trailHistory)', '                            let vRateSym');
run('let adsbLayerVisible = true;');
for (const aircraft of [false, true]) {
    for (const trails of [false, true]) {
        run(`aircraftDisplay.visible = ${aircraft}; aircraftDisplay.feeler = true; adsbLayerVisible = ${trails};`);
        calls.icons = 0;
        calls.segments = [];
        run(render + '}}});');
        assert.strictEqual(calls.icons, aircraft ? 1 : 0);
        assert.strictEqual(calls.segments.length, Number(aircraft) + Number(trails));
    }
}
run('aircraftDisplay.feeler = false; adsbLayerVisible = false;');
calls.icons = 0;
calls.segments = [];
run(render + '}}});');
assert.strictEqual(calls.icons, 1);
assert.strictEqual(calls.segments.length, 0);
run('aircraftDisplay.feeler = true;');
for (const size of ['SMALL', 'NORM', 'LARGE']) {
    for (const speed of [0, 5, 100, 600]) {
        context.planes[0].speed = speed;
        context.ppd = speed + 1;
        run(`aircraftDisplay.size = '${size}';`);
        calls.segments = [];
        run(render + '}}});');
        const { start, end } = calls.segments[0];
        assert.strictEqual(Math.hypot(end.x - start.x, end.y - start.y), 32);
        assert.strictEqual(ctx.fillStyle, '#aabbcc');
    }
}
for (const [update, colour] of [
    [{ squawk: '7700', tcas_ra: 'CLEAN', alt: 5000 }, '#ef4444'],
    [{ squawk: '1200', tcas_ra: 'RA ALERT', alt: 5000 }, '#ef4444'],
    [{ squawk: '1200', tcas_ra: 'CLEAN', alt: 'GROUND' }, '#f97316'],
]) {
    Object.assign(context.planes[0], update);
    run(render + '}}});');
    assert.strictEqual(ctx.fillStyle, colour);
    assert.strictEqual(ctx.strokeStyle, colour);
}
Object.assign(context.planes[0], { squawk: '1200', tcas_ra: 'CLEAN', alt: 5000, is_coasting: true });
run(render + '}}});');
assert.strictEqual(ctx.strokeStyle, '#aabbcc50', 'quiet aircraft feeler dims with its icon');
assert.strictEqual(ctx.strokeStyle, ctx.fillStyle);
context.getRenderablePos = () => ({ lat: 0, lon: 0, stalePos: true });
run(render + '}}});');
assert.strictEqual(ctx.strokeStyle, '#aabbcc90', 'stale-position feeler matches its icon');
assert.strictEqual(ctx.strokeStyle, ctx.fillStyle);

for (const [id, on] of [
    ['btn-adsb-toggle', true], ['btn-vdl2-toggle', false], ['btn-acars-toggle', false],
    ['btn-ifr-toggle', false], ['btn-vfr-toggle', false], ['btn-audit-layer-toggle', false],
    ['btn-landmarks-toggle', true], ['btn-airspace-toggle', true], ['btn-vdl2-console', false],
]) {
    assert.match(html, new RegExp(`id="${id}"[^>]*aria-pressed="${on}"`));
}
assert.match(html, /ifr_waypoints: true, vfr_waypoints: true, audit_points: true/);
assert.match(html, /if \(leafMap\) toggleMap\(\);/);
assert.match(section('<div class="left-controls', '<div class="right-controls'), /id="btn-aircraft-toggle"/);
assert.doesNotMatch(section('<div class="right-controls', '<label class="map-visual-control'), /id="btn-aircraft-toggle"/);
console.log('aircraft_display_regression: OK');
