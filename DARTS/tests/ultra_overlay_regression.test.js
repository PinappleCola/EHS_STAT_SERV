const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'live_map.html'), 'utf8');
const elements = {};
function element(id) {
    if (!elements[id]) {
        elements[id] = {
            style: {}, attributes: {}, classes: new Set(),
            setAttribute(name, value) { this.attributes[name] = value; },
            addEventListener(name, callback) { this[name] = callback; },
            classList: { toggle(name, enabled) { enabled ? elements[id].classes.add(name) : elements[id].classes.delete(name); } },
        };
    }
    return elements[id];
}
class FixedDate extends Date {
    constructor(...args) { super(...(args.length ? args : ['2026-12-16T18:35:00Z'])); }
}
const context = vm.createContext({
    document: { getElementById: element },
    Date: FixedDate,
    setInterval() {},
    hoveredEntity: null, lockedEntity: null, secondaryEntity: null,
});
const start = html.indexOf('        let lastAircraftList = [];');
const end = html.indexOf('        let renderHitboxes = [];', start);
assert.ok(start >= 0 && end > start);
vm.runInContext(html.slice(start, end), context);
assert.strictEqual(element('clock-utc').textContent, '18:35 UTC');
assert.strictEqual(element('clock-aest').textContent, '04:35 AEST');
function run(code) { vm.runInContext(code, context); }
function colour(expected) {
    run('updateUltraStatus()');
    assert.strictEqual(element('ultra-status').style.color, expected);
}
colour('#ffffff');
run('serverConnected = true; receiverStatusKnown = true');
colour('#1e3a8a');
run("receiverStatus = {A: {connected: true, last_adsb_frame_age_ms: null}}");
colour('#ffbd80');
run('receiverStatus.A.last_adsb_frame_age_ms = 1999');
colour('#a8e6a3');
run('receiverStatus.A.last_adsb_frame_age_ms = 2000');
colour('#ffbd80');
run("lastAircraftList = [{icao: 'ABC123', tcas_ra: 'RA ALERT'}]");
colour('#ff0000');
run('serverConnected = false');
colour('#ffffff');
run("serverConnected = true; lastAircraftList[0].tcas_ra = ' clean '");
colour('#ffbd80');

run("hoveredEntity = 'ABC123'; lockedEntity = 'ABC123'; secondaryEntity = 'WPT_X'");
element('btn-adsb-toggle').click({ currentTarget: element('btn-adsb-toggle') });
assert.strictEqual(vm.runInContext('adsbLayerVisible', context), false);
assert.strictEqual(context.hoveredEntity, null);
assert.strictEqual(context.lockedEntity, null);
assert.strictEqual(context.secondaryEntity, 'WPT_X');
assert.strictEqual(element('btn-adsb-toggle').attributes['aria-pressed'], 'false');
assert.match(html, /if \(adsbLayerVisible\) Object\.keys\(trailHistory\)/);
assert.match(html, /if \(adsbLayerVisible\) planes\.forEach/);
assert.match(html, /showIntentCoord && adsbLayerVisible/);
assert.match(html, /renderTacticalScope\(lastAircraftList\)/);
assert.match(html, /\['btn-landmarks-toggle', 'unclassified_waypoints'\]/);
assert.match(html, /id="btn-acars-toggle"[^>]*disabled/);
console.log('ultra_overlay_regression: OK');
