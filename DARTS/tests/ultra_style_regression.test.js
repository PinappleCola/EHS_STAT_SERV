const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'live_map.html'), 'utf8');
const properties = {};
const style = {
    NO_SERVER_COLOUR: '#123456', SERVER_NO_DATA_COLOUR: '#223344', SERVER_ACTIVE_DATA_COLOUR: '#334455',
    TIME_FONT: 'Courier New', TOGGLE_BUTTON_FONT: 'Arial',
    OFF_TOGGLE_FILL_COLOUR: '#445566', OFF_TOGGLE_FONT_COLOUR: '#556677',
    ON_TOGGLE_FILL_COLOUR: '#667788', ON_TOGGLE_FONT_COLOUR: '#778899',
};
let refreshed = 0;
const context = vm.createContext({
    document: { documentElement: { style: { setProperty(name, value) { properties[name] = value; } } } },
    fetch: async () => ({ ok: true, json: async () => style }),
    ultraStyle: {},
    updateUltraStatus() { refreshed++; },
    console,
});
const start = html.indexOf("        const HTTP_API = 'http://localhost:8766';");
const end = html.indexOf('        function getMapFeatureEntries()', start);
assert.ok(start >= 0 && end > start);
vm.runInContext(html.slice(start, end), context);
(async () => {
    await context.loadUltraStyle();
    assert.strictEqual(refreshed, 1);
    assert.strictEqual(context.ultraStyle.NO_SERVER_COLOUR, '#123456');
    assert.strictEqual(properties['--time-font'], '"Courier New"');
    assert.strictEqual(properties['--toggle-font'], '"Arial"');
    assert.strictEqual(properties['--toggle-off-fill'], '#445566');
    assert.strictEqual(properties['--toggle-off-text'], '#556677');
    assert.strictEqual(properties['--toggle-on-fill'], '#667788');
    assert.strictEqual(properties['--toggle-on-text'], '#778899');
    console.log('ultra_style_regression: OK');
})().catch(error => { console.error(error); process.exitCode = 1; });
