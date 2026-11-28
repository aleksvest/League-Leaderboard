// Tests for the page script in site/index.html. Run with: node --test tests/
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'site', 'index.html'), 'utf8');
const source = html.match(/<script>([\s\S]*)<\/script>/)[1];
const sandbox = { module: { exports: {} }, console, Date, Math, JSON, Number, String, Array, Object };
vm.runInNewContext(source, sandbox);
const page = sandbox.module.exports;

const NOW = Date.UTC(2026, 10, 28, 12, 0, 0);
const sec = ms => Math.round(ms / 1000);
const DAY = 86400 * 1000;

function game(over = {}) {
  return Object.assign({ champ: 'MissFortune', name: 'Miss Fortune', t: sec(NOW - 3600e3), dur: 1832, win: true, role: 'Bot',
    k: 9, de: 3, a: 12, cs: 231, dmg: 31250, kp: 68, vis: 24 }, over);
}
function account(name, rank, extra = {}) {
  return Object.assign({
    riotId: name + '#Athen', gameName: name, tagLine: 'Athen', epithet: 'Test epithet', error: null,
    rank, peak: rank, roles: ['Bot'],
    recent20: { games: 20, wins: 11, wr: 55, kda: 3.1, kp: 60, len: 1800 },
    season: { games: 120, wins: 60, wr: 50, kda: 2.9, kp: 58, len: 1790 },
    last20: Array.from({ length: 20 }, (_, i) => ({ champ: 'Jinx', name: 'Jinx', win: i % 2 === 0, k: 1, de: 2, a: 3 })),
    last3: [game(), game({ win: false, t: sec(NOW - 5 * 3600e3), champ: 'Ahri', name: 'Ahri', de: 0, role: 'Mid' }), game({ t: sec(NOW - 30 * 3600e3) })],
    week: [{ champ: 'MissFortune', name: 'Miss Fortune', w: 4, l: 2 }, { champ: 'Jinx', name: 'Jinx', w: 1, l: 3 }],
    mostPlayed: [{ champ: 'Jinx', name: 'Jinx', w: 40, l: 30 }],
    netWins: [[sec(NOW - 20 * DAY), 1], [sec(NOW - 19 * DAY), 2], [sec(NOW - 18 * DAY), 1], [sec(NOW - DAY), 3]],
    history: [0, 1, 2, 3].map(i => ({ t: sec(NOW - (10 - i) * DAY), tier: rank ? rank.tier : 'GOLD', division: rank ? rank.division : 'II', lp: 10 + i * 20 })),
    backfill: { pending: 0, total: 120 },
  }, extra);
}
const gold = { tier: 'GOLD', division: 'II', lp: 50, wins: 60, losses: 60, hotStreak: false };
const dia = { tier: 'DIAMOND', division: 'IV', lp: 12, wins: 80, losses: 70, hotStreak: true };
const master = { tier: 'MASTER', division: 'I', lp: 150, wins: 90, losses: 70, hotStreak: false };
const data = accounts => ({ generatedAt: '2026-11-28T11:30:00+00:00', ddragonVersion: '16.1.1', seasonStart: '2026-01-08', accounts });

test('ladder positions', () => {
  assert.strictEqual(page.absLp('IRON', 'IV', 0), 0);
  assert.strictEqual(page.absLp('GOLD', 'II', 50), 1450);
  assert.strictEqual(page.absLp('DIAMOND', 'I', 99), 2799);
  assert.strictEqual(page.absLp('MASTER', 'I', 150), 2950);
  assert.strictEqual(page.absLp('CHALLENGER', 'I', 900), 3700);
});

test('accounts are ranked highest first, unranked last', () => {
  const out = page.render(data([account('Low', gold), account('None', null), account('High', master), account('Mid', dia)]), NOW);
  const order = [...out.cards.matchAll(/<h2>([A-Za-z]+)</g)].map(m => m[1]);
  assert.deepStrictEqual(order, ['High', 'Mid', 'Low', 'None']);
  assert.match(out.lead, /High leads at Master with 150 LP/);
});

test('lead shows distance to Master when nobody is there yet', () => {
  const out = page.render(data([account('Mid', dia), account('Low', gold)]), NOW);
  assert.match(out.lead, /Mid leads at Diamond IV, 388 LP from Master/);
});

test('champion icons come from Data Dragon at the version in data.json', () => {
  const out = page.render(data([account('A', gold)]), NOW);
  assert.match(out.cards, /https:\/\/ddragon\.leagueoflegends\.com\/cdn\/16\.1\.1\/img\/champion\/MissFortune\.png/);
  assert.match(out.cards, /champion\/Ahri\.png/);
  assert.match(out.cards, /champion\/Jinx\.png/);
});

test('last three games carry a full statline', () => {
  const out = page.render(data([account('A', gold)]), NOW);
  assert.strictEqual((out.cards.match(/class="game"/g) || []).length, 3);
  assert.match(out.cards, /9\/3\/12/);          // kills / deaths / assists
  assert.match(out.cards, /<em>7\.00<\/em>/);   // (9+12)/3
  assert.match(out.cards, /<em>Perfect<\/em>/); // zero deaths
  assert.match(out.cards, /231 <em>7\.6\/m<\/em>/); // CS per minute: 231 / 30.5333
  assert.match(out.cards, /31\.3k/);            // damage
  assert.match(out.cards, /68%/);               // kill participation
  assert.match(out.cards, /30:32/);             // length
  assert.match(out.cards, /1 h ago/);
  assert.match(out.cards, /Victory/);
  assert.match(out.cards, /Defeat/);
});

test('past 7 days and season most played are shown with records', () => {
  const out = page.render(data([account('A', gold)]), NOW);
  assert.match(out.cards, /4–2/);
  assert.match(out.cards, /1–3/);
  assert.match(out.cards, /5W 5L/);
  assert.match(out.cards, /70 games/);
});

test('form deltas only appear once the season is longer than the recent window', () => {
  const long = page.render(data([account('A', gold)]), NOW).cards;
  assert.match(long, /class="delta/);
  const short = page.render(data([account('A', gold, { season: { games: 20, wins: 11, wr: 55, kda: 3.1, kp: 60, len: 1800 } })]), NOW).cards;
  assert.doesNotMatch(short, /class="delta/);
});

test('both graphs are drawn, with no NaN or undefined anywhere', () => {
  const out = page.render(data([account('A', gold), account('B', master), account('C', null)]), NOW);
  assert.strictEqual(out.charts.length, 6); // an LP graph and a season record graph for each of the three accounts
  assert.doesNotMatch(out.cards, /NaN|undefined|null/);
  const svgs = out.cards.match(/<svg[\s\S]*?<\/svg>/g);
  assert.strictEqual(svgs.length, 6);
  for (const svg of svgs) {
    assert.strictEqual((svg.match(/<path/g) || []).length, (svg.match(/<\/path>/g) || []).length);
    assert.match(svg, /viewBox="0 0 \d+ \d+"/);
  }
});

test('with one flat snapshot the LP graph still draws', () => {
  const a = account('A', gold, { history: [{ t: sec(NOW - 2 * 3600e3), tier: 'GOLD', division: 'II', lp: 50 }] });
  const chart = page.lpChart(a, 'c1', NOW);
  assert.match(chart.html, /<svg/);
  assert.doesNotMatch(chart.html, /NaN|Infinity/);
  const empty = page.lpChart(account('A', gold, { history: [] }), 'c2', NOW);
  assert.match(empty.html, /No ranked LP has been recorded/);
});

test('season record chart handles an all-losing season', () => {
  const a = account('A', gold, { netWins: [[sec(NOW - 3 * DAY), -1], [sec(NOW - 2 * DAY), -2], [sec(NOW - DAY), -3]] });
  const chart = page.recordChart(a, 'c3', NOW);
  assert.doesNotMatch(chart.html, /NaN|Infinity/);
  assert.match(chart.html, /−/); // a real minus sign on the axis
});

test('text from the data is escaped', () => {
  const evil = '<img src=x onerror=alert(1)>';
  const a = account('A', gold, { gameName: evil, epithet: evil, error: evil });
  const out = page.render(data([a]), NOW);
  assert.ok(!out.cards.includes(evil));
  assert.ok(!out.lead.includes(evil));
  assert.match(out.cards, /&lt;img src=x onerror=alert\(1\)&gt;/);
});

test('accounts with nothing to show get one plain message', () => {
  const blank = account('A', null, { season: null, recent20: null, last20: [], last3: [], week: [], mostPlayed: [], netWins: [], history: [], peak: null });
  const out = page.render(data([blank]), NOW);
  assert.match(out.cards, /Unranked/);
  assert.match(out.cards, /No ranked Solo\/Duo games found this season yet/);
  assert.doesNotMatch(out.cards, /<svg/);
  const loading = page.render(data([Object.assign({}, blank, { backfill: { pending: 40, total: 40 } })]), NOW);
  assert.match(loading.cards, /Loading this season/);
});

test('a pending backfill is announced', () => {
  const out = page.render(data([account('A', gold, { backfill: { pending: 120, total: 240 } })]), NOW);
  assert.match(out.lead, /120 older games to go/);
  assert.match(out.cards, /Still loading 120 older games/);
});
