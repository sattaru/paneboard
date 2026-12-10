// Node check of the pure Insights helpers in index.html (synthetic data). Run by tests/test_insights_ui_static.py.
const fs = require('fs'), path = require('path'), assert = require('assert');
const html = fs.readFileSync(path.join(__dirname, '..', 'paneboard', 'static', 'index.html'), 'utf8');
const pure = html.split('/*USG-PURE-START*/')[1].split('/*USG-PURE-END*/')[0];
const make = new Function(pure + '\nreturn {gaugeBand,usageMetricVal,usageCleanLimits,usagePctOf,usageLabel,tokGaugeText,fmtBytes,fmtRate,usageLimitText};');
const h = make();
// bands
assert.strictEqual(h.gaugeBand(null), 'none');
assert.strictEqual(h.gaugeBand(0), 'g'); assert.strictEqual(h.gaugeBand(69.9), 'g');
assert.strictEqual(h.gaugeBand(70), 'a'); assert.strictEqual(h.gaugeBand(100), 'a');
assert.strictEqual(h.gaugeBand(100.1), 'r'); assert.strictEqual(h.gaugeBand(250), 'r');
// labels
assert.strictEqual(h.usageLabel(72, 'best', 'week', null), '72% of your busiest week');
assert.strictEqual(h.usageLabel(72, 'best', 'month', null), '72% of your busiest month');
assert.strictEqual(h.usageLabel(131.4, 'best', 'week', null), 'Above your busiest week by 31%');
assert.strictEqual(h.usageLabel(100.2, 'best', 'week', null), 'Above your busiest week by 1%');
assert.strictEqual(h.usageLabel(null, 'best', 'week', null), 'No history yet');
assert.strictEqual(h.usageLabel(40, 'limit', 'week', {}), '40% of your limit');
assert.strictEqual(h.usageLabel(120, 'limit', 'week', {}), 'Above your limit by 20%');
assert.strictEqual(h.tokGaugeText(null, 1), 'Not enough history yet (1 of 3 finished blocks needed)');
assert.strictEqual(h.tokGaugeText(0.5, 5), '50% of your usual heavy block');
assert.strictEqual(h.tokGaugeText(1.25, 5), 'Above your usual heavy block by 25%');
// personal limit math
const b = { current: { activeMinutes: 90, userMessages: 40, tokens: { input: 100, output: 50, cacheRead: 9999, cacheCreation: 50 } }, pctOfBest: { activeMinutes: 72 } };
assert.deepStrictEqual(h.usagePctOf(b, null), { basis: 'best', pct: 72 });
assert.deepStrictEqual(h.usagePctOf(b, { metric: 'hours', value: 3 }), { basis: 'limit', pct: 50 });
assert.deepStrictEqual(h.usagePctOf(b, { metric: 'messages', value: 20 }), { basis: 'limit', pct: 200 });
assert.deepStrictEqual(h.usagePctOf(b, { metric: 'tokens', value: 400 }), { basis: 'limit', pct: 50 });   // cache reads excluded
const agy = { current: { activeMinutes: 10, userMessages: 3, tokens: null }, pctOfBest: { activeMinutes: null } };
assert.deepStrictEqual(h.usagePctOf(agy, { metric: 'tokens', value: 10 }), { basis: 'limit', pct: null });
assert.deepStrictEqual(h.usagePctOf(agy, null), { basis: 'best', pct: null });
assert.deepStrictEqual(h.usagePctOf({ current: { activeMinutes: 1 }, pctOfBest: {} }, null), { basis: 'best', pct: null });
// stored limits: old state without the key, junk values
assert.deepStrictEqual(h.usageCleanLimits(undefined), { claude: {}, agy: {} });
assert.deepStrictEqual(h.usageCleanLimits({ claude: { week: { metric: 'hours', value: 5 }, month: { metric: 'bogus', value: 5 } }, agy: { week: { metric: 'tokens', value: -1 } } }),
  { claude: { week: { metric: 'hours', value: 5 } }, agy: {} });
assert.strictEqual(h.fmtBytes(512), '512 B'); assert.strictEqual(h.fmtBytes(2048), '2.0 KB');
assert.strictEqual(h.fmtRate(0.9876), '98.8%'); assert.strictEqual(h.fmtRate(null), 'n/a');
console.log('node helper checks OK');
