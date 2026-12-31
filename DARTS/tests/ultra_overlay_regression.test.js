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
            getAttribute(name) { return this.attributes[name]; },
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
assert.strictEqual(element('clock-utc').textContent, 'ZULU 18:35:00 16DEC26');
assert.strictEqual(element('clock-aest').textContent, 'AEDT 05:35:00 17DEC26');
function run(code) { vm.runInContext(code, context); }
for (const [iso, expected] of [
    ['2026-06-16T18:35:09Z', 'AEST 04:35:09 17JUN26'],
    ['2026-10-03T15:59:59Z', 'AEST 01:59:59 04OCT26'],
    ['2026-10-03T16:00:00Z', 'AEDT 03:00:00 04OCT26'],
    ['2026-04-04T15:59:59Z', 'AEDT 02:59:59 05APR26'],
    ['2026-04-04T16:00:00Z', 'AEST 02:00:00 05APR26'],
]) {
    assert.strictEqual(vm.runInContext(`formatUltraClock(new Date('${iso}'), 'Australia/Sydney')`, context), expected);
}
function colour(expected) {
    run('updateUltraStatus()');
    assert.strictEqual(element('ultra-status').style.color, expected);
}
colour('#ffffff');
run('serverConnected = true; receiverStatusKnown = true');
colour('#1e3a8a');
run("receiverStatus = {A: {connected: true, last_adsb_frame_age_ms: null}}");
colour('#1e3a8a');
run('receiverStatus.A.last_adsb_frame_age_ms = 1999');
colour('#a8e6a3');
run('receiverStatus.A.last_adsb_frame_age_ms = 2000');
colour('#1e3a8a');
run("lastAircraftList = [{icao: 'ABC123', tcas_ra: 'RA ALERT'}]");
colour('#ff0000');
run('serverConnected = false');
colour('#ffffff');
run("serverConnected = true; lastAircraftList[0].tcas_ra = ' clean '");
colour('#1e3a8a');
run("ultraStyle.NO_SERVER_COLOUR = '#123456'; ultraStyle.SERVER_NO_DATA_COLOUR = '#654321'; ultraStyle.SERVER_ACTIVE_DATA_COLOUR = '#abc123'");
colour('#654321');
run('receiverStatus.A.last_adsb_frame_age_ms = 0');
colour('#abc123');
run("lastAircraftList[0].tcas_ra = 'RA ALERT'");
colour('#ff0000');
run('serverConnected = false');
colour('#123456');

run("hoveredEntity = 'ABC123'; lockedEntity = 'ABC123'; secondaryEntity = 'WPT_X'");
element('btn-adsb-toggle').click({ currentTarget: element('btn-adsb-toggle') });
assert.strictEqual(vm.runInContext('adsbLayerVisible', context), false);
assert.strictEqual(context.hoveredEntity, 'ABC123');
assert.strictEqual(context.lockedEntity, 'ABC123');
assert.strictEqual(context.secondaryEntity, 'WPT_X');
assert.strictEqual(element('btn-adsb-toggle').attributes['aria-pressed'], 'false');
assert.match(html, /if \(adsbLayerVisible\) Object\.keys\(trailHistory\)/);
assert.match(html, /if \(aircraftDisplay\.visible \|\| adsbLayerVisible\) planes\.forEach/);
assert.doesNotMatch(html, /showIntentCoord|toggleIntentCoord|btn-intent-coord/);
assert.match(html, /renderTacticalScope\(lastAircraftList\)/);
assert.match(html, /\['btn-landmarks-toggle', 'unclassified_waypoints'\]/);
element('btn-acars-toggle').click({ currentTarget: element('btn-acars-toggle') });
assert.strictEqual(element('btn-acars-toggle').attributes['aria-pressed'], 'true');
assert.ok(element('btn-acars-toggle').classes.has('active'));
element('btn-acars-toggle').click({ currentTarget: element('btn-acars-toggle') });
assert.strictEqual(element('btn-acars-toggle').attributes['aria-pressed'], 'false');
assert.ok(!element('btn-acars-toggle').classes.has('active'));
console.log('ultra_overlay_regression: OK');
