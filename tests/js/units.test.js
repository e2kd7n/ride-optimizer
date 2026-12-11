// Unit-system helpers in common.js (#672): getUnitSystem() must survive
// corrupt/blocked storage, the imperial-input converters must follow the
// setting, and getWeatherSeverity() must judge °C/km/h input the same as
// the equivalent °F/mph input.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const src = fs.readFileSync(path.join(__dirname, '..', '..', 'static', 'js', 'common.js'), 'utf8');
// Just the unit + severity block, so the rest of common.js (DOM wiring) never runs.
const start = src.indexOf('// Unit conversion utilities');
const end = src.indexOf('/**\n * Format a duration in minutes');
assert.ok(start > 0 && end > start, 'unit block markers not found in common.js');
const block = src.slice(start, end);

/** Evaluate the block against a fake localStorage. `stored` may be a function that throws. */
function load(stored) {
    const ctx = {
        localStorage: {
            getItem: () => (typeof stored === 'function' ? stored() : stored),
        },
    };
    ctx.window = ctx;
    vm.createContext(ctx);
    vm.runInContext(block, ctx);
    return ctx;
}

const metric = () => load(JSON.stringify({ unitSystem: 'metric' }));
const imperial = () => load(JSON.stringify({ unitSystem: 'imperial' }));

test('getUnitSystem defaults to imperial when nothing is stored', () => {
    assert.equal(load(null).getUnitSystem(), 'imperial');
});

test('getUnitSystem reads the metric setting', () => {
    assert.equal(metric().getUnitSystem(), 'metric');
});

test('getUnitSystem falls back to imperial on corrupt JSON', () => {
    assert.equal(load('{not json').getUnitSystem(), 'imperial');
});

test('getUnitSystem falls back to imperial when storage throws', () => {
    const w = load(() => { throw new Error('SecurityError'); });
    assert.equal(w.getUnitSystem(), 'imperial');
    // and the formatters keep working
    assert.equal(w.formatDistance(10), '6.2 mi');
});

test('formatters follow the setting', () => {
    assert.equal(metric().formatSpeed(20, 0), '20 km/h');
    assert.equal(imperial().formatSpeed(20, 0), '12 mph');
    assert.equal(metric().formatTemperature(20, 0), '20°C');
    assert.equal(imperial().formatTemperature(20, 0), '68°F');
    assert.equal(metric().formatElevation(100), '100 m');
    assert.equal(imperial().formatElevation(100), '328 ft');
});

test('imperial-input converters follow the setting', () => {
    const m = metric();
    assert.equal(Math.round(m.convertTempF(68)), 20);
    assert.equal(Math.round(m.convertSpeedMph(10)), 16);
    assert.equal(Math.round(m.convertDistanceMiles(10)), 16);
    assert.equal(Math.round(m.convertElevationFt(328)), 100);
    assert.equal(m.getSpeedUnit(), 'km/h');
    assert.equal(m.getElevationUnit(), 'm');
    assert.equal(m.getTemperatureUnit(), '°C');

    const i = imperial();
    assert.equal(i.convertTempF(68), 68);
    assert.equal(i.convertSpeedMph(10), 10);
    assert.equal(i.convertDistanceMiles(10), 10);
    assert.equal(i.convertElevationFt(328), 328);
    assert.equal(i.getSpeedUnit(), 'mph');
});

test('°F → °C → display round-trips for the API-in-°F pattern', () => {
    const m = metric();
    assert.equal(m.formatTemperature(m.fahrenheitToCelsius(32), 0), '0°C');
    const i = imperial();
    assert.equal(i.formatTemperature(i.fahrenheitToCelsius(70), 0), '70°F');
    assert.equal(i.formatSpeed(i.mphToKmh(12), 0), '12 mph');
});

test('getWeatherSeverity: metric fields are judged like their °F/mph equivalents', () => {
    const w = imperial();
    // 100 °F ≈ 37.8 °C — extreme either way
    assert.equal(w.getWeatherSeverity({ temperature: 100 }).label, 'Extreme Temp');
    assert.equal(w.getWeatherSeverity({ temperature_c: 37.8 }).label, 'Extreme Temp');
    // 30 °C is hot, not "Excellent" (a raw 30 read as °F would say "Cold")
    assert.equal(w.getWeatherSeverity({ temp_c: 30 }).label, 'Hot');
    // 20 km/h ≈ 12 mph is only breezy; the same number read as mph is windy
    assert.equal(w.getWeatherSeverity({ temperature: 65, wind_speed_kph: 20 }).label, 'Breezy');
    assert.equal(w.getWeatherSeverity({ temperature: 65, wind_speed: 20 }).label, 'Windy');
});

test('getWeatherSeverity: 0 °F is a real reading, not "missing"', () => {
    assert.equal(imperial().getWeatherSeverity({ temperature: 0 }).label, 'Extreme Temp');
});

test('getWeatherSeverity: severity does not depend on the display setting', () => {
    const wx = { temperature: 88, wind_speed: 5 };
    assert.equal(metric().getWeatherSeverity(wx).label, imperial().getWeatherSeverity(wx).label);
});
