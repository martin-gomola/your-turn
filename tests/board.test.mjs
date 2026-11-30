import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../src/yourturn/static/app.js', import.meta.url), 'utf8');
const context = vm.createContext({ URLSearchParams, URL });
vm.runInContext('function chatKey(chat) { return chat.key || chat.id; }\n' +
  source.slice(source.indexOf('const AWAY_DIGEST_MS'), source.indexOf('// End pure triage helpers.')) +
  '\nObject.assign(this, { buildRunTrees, boardStepKind, boardStepMeta, boardRunUrgency, isActiveBoardRun, sortBoardRuns,' +
  ' filterBoardTree, foldSettledSteps, markSuperseded, runDescendants, stepStripItems, stepStripState, planSpineSummary, planSpineRollup,' +
  ' boardUrl, boardReturnQuery, parseBoardState, canUndoDismissedReminder, canBoardHistoryBack });', context);

const ids = (chats) => Array.from(chats, (chat) => chat.id);
const descendantIds = (run) => Array.from(run.descendants, (each) => each.key);
const everyChatOnce = (tree, chats) => {
  const seen = [...ids(tree.standalone), ...tree.runs.flatMap((run) => ids(run.allChats))].sort();
  assert.deepEqual(seen, ids(chats).sort());
  for (const chat of chats) assert.ok(tree.rootByKey.has(chat.id), chat.id);
};

test('runs nest every level under the root in session-start order, undated last, ties by key', () => {
  const chats = [
    { id: 'root', cwd: '/r', started_at: '0' },
    { id: 'late', cwd: '/x', parent_id: 'root', started_at: '3' },
    { id: 'early', cwd: '/x', parent_id: 'root', started_at: '1' },
    { id: 'undated-b', cwd: '/x', parent_id: 'root' },
    { id: 'undated-a', cwd: '/x', parent_id: 'root', started_at: '' },
    { id: 'tie-b', cwd: '/x', parent_id: 'root', started_at: '2' },
    { id: 'tie-a', cwd: '/x', parent_id: 'root', started_at: '2' },
    { id: 'grandchild', cwd: '/x', parent_id: 'early', started_at: '4' },
    { id: 'solo', cwd: '/s', started_at: '5' },
  ];
  const tree = context.buildRunTrees(chats);
  assert.equal(tree.runs.length, 1);
  const [run] = tree.runs;
  assert.equal(run.key, 'root');
  assert.deepEqual(descendantIds(run), ['early', 'tie-a', 'tie-b', 'late', 'grandchild', 'undated-a', 'undated-b']);
  const grandchild = run.descendants.find((each) => each.key === 'grandchild');
  assert.deepEqual([grandchild.parentKey, grandchild.depth], ['early', 2]);
  assert.equal(run.descendants.find((each) => each.key === 'early').depth, 1);
  assert.deepEqual(ids(run.allChats), ['root', ...descendantIds(run)]);
  assert.equal(tree.rootByKey.get('grandchild'), 'root');
  assert.equal(tree.byKey.get('solo').id, 'solo');
  assert.deepEqual(ids(tree.standalone), ['solo']);
  everyChatOnce(tree, chats);
});

test('a two-node parent loop breaks at its earliest-started member', () => {
  const chats = [
    { id: 'b', cwd: '/x', parent_id: 'a', started_at: '2' },
    { id: 'a', cwd: '/x', parent_id: 'b', started_at: '1' },
  ];
  const tree = context.buildRunTrees(chats);
  assert.deepEqual(Array.from(tree.runs, (run) => run.key), ['a']);
  assert.deepEqual(descendantIds(tree.runs[0]), ['b']);
  assert.equal(tree.parents.has('a'), false);
  everyChatOnce(tree, chats);
});

test('a three-node loop, and a chain leading into it, resolve to one root with every chat once', () => {
  const chats = [
    { id: 'a', cwd: '/x', parent_id: 'b', started_at: '3' },
    { id: 'b', cwd: '/x', parent_id: 'c', started_at: '2' },
    { id: 'c', cwd: '/x', parent_id: 'a', started_at: '1' },
    { id: 'tail', cwd: '/x', parent_id: 'a', started_at: '4' },
    { id: 'u', cwd: '/x', parent_id: 'v' },
    { id: 'v', cwd: '/x', parent_id: 'u' },
  ];
  const tree = context.buildRunTrees(chats);
  assert.deepEqual(Array.from(tree.runs, (run) => run.key), ['c', 'u']);
  const [run, undated] = tree.runs;
  assert.deepEqual(Array.from(run.descendants, (each) => [each.key, each.depth]), [['b', 1], ['a', 2], ['tail', 3]]);
  // Undated members tie on start, so the loop breaks at the lowest key.
  assert.deepEqual(descendantIds(undated), ['v']);
  for (const id of ['a', 'b', 'tail']) assert.equal(tree.rootByKey.get(id), 'c');
  everyChatOnce(tree, chats);
});

test('orphaned workers stay standalone and repo-matched children keep their inferred provenance', () => {
  const chats = [
    { id: 'boss', cwd: '/r', started_at: '1' },
    { id: 'relay', cwd: '/r/.relay/a', started_at: '2' },
    { id: 'named', cwd: '/x', parent_id: 'boss', started_at: '3' },
    { id: 'lost', cwd: '/r/.delegate-code/b', parent_id: 'gone', started_at: '4' },
    { id: 'aged', cwd: '/old/.relay/c', started_at: '5' },
  ];
  const tree = context.buildRunTrees(chats);
  assert.deepEqual(Array.from(tree.runs[0].descendants, (each) => [each.key, each.inferred]), [['relay', true], ['named', false]]);
  assert.deepEqual(ids(tree.standalone), ['lost', 'aged']);
  assert.deepEqual([...tree.inferred], ['relay']);
  everyChatOnce(tree, chats);
});

test('unknown, idle and unrecognized statuses never read as done', () => {
  for (const status of ['unknown', 'idle', undefined, 'mystery']) assert.equal(context.boardStepKind({ status }), 'unknown', String(status));
  assert.equal(context.boardStepKind({ status: 'done' }), 'done');
  assert.equal(context.boardStepKind({ status: 'interrupted' }), 'stopped');
  assert.equal(context.boardStepKind({ status: 'working' }), 'working');
  assert.equal(context.boardStepKind({ status: 'working', quiet: true }), 'quiet');
  assert.equal(context.boardStepKind({ status: 'done', check_state: 'failed' }), 'failed');
  assert.equal(context.boardStepKind({ status: 'done' }, { isNewResult: () => true }), 'new');
  assert.equal(context.boardStepKind({ status: 'done', needs_you: true }), 'waiting');
  assert.equal(context.boardStepKind({ status: 'done', needs_you: true, superseded: true }), 'done');
});

test('a step that needs you keeps its failed or unchecked check visible', () => {
  for (const check_state of ['failed', 'unchecked']) {
    assert.deepEqual({ ...context.boardStepMeta({ status: 'done', needs_you: true, check_state }, null) }, { kind: 'waiting', checkState: check_state });
  }
  // A later passing parent check clears a superseded worker's unchecked state, looked up through ctx.parents.
  const boss = { id: 'boss', status: 'done', turn_ended_at: '2026-11-27T12:00:00Z', check_passed_at: '2026-11-27T11:30:00Z' };
  const worker = { id: 'w', status: 'done', check_state: 'unchecked', turn_ended_at: '2026-11-27T11:00:00Z' };
  assert.equal(context.boardStepMeta(worker, undefined, { parents: new Map([['w', boss]]) }).checkState, '');
  assert.equal(context.boardStepMeta(worker, null).checkState, 'unchecked');
});

const run = (key, root, descendants = []) => ({ key, root, descendants: descendants.map((chat) => ({ chat, key: chat.id })),
  allChats: [root, ...descendants] });
const settled = (id, extra = {}) => ({ id, status: 'done', updated_at: '1', ...extra });

test('runs sort by urgency tier, then most recent activity, then key', () => {
  const ctx = { isNewResult: (chat) => Boolean(chat.fresh) };
  const runs = [
    run('settled', settled('s'), [settled('s1', { superseded: true })]),
    run('fresh', settled('f', { fresh: true })),
    run('worker-done', settled('d'), [settled('d1')]),
    run('working', settled('w'), [settled('w1', { status: 'working', superseded: true })]),
    run('quiet', settled('q'), [settled('q1', { status: 'working', quiet: true, superseded: true })]),
    run('failed', settled('x'), [settled('x1', { check_state: 'failed', superseded: true })]),
    run('needs-b', settled('n', { needs_you: true, updated_at: '5' })),
    run('needs-a', settled('m', { needs_you: true, turn_ended_at: '5', updated_at: '' })),
    run('needs-new', settled('o', { needs_you: true, updated_at: '9' })),
  ];
  const sorted = context.sortBoardRuns(runs, ctx);
  assert.deepEqual(Array.from(sorted, (each) => each.key),
    ['needs-new', 'needs-a', 'needs-b', 'failed', 'quiet', 'working', 'fresh', 'worker-done', 'settled']);
  assert.deepEqual(Array.from(sorted, (each) => context.boardRunUrgency(each, ctx)), [0, 0, 0, 0, 1, 2, 3, 3, 4]);
  assert.equal(runs[0].key, 'settled');
  assert.deepEqual(Array.from(runs, (each) => context.isActiveBoardRun(each, ctx)), [false, true, true, true, true, true, true, true, true]);
  // A finished root alone does not keep a run active; a finished, unsuperseded worker does.
  assert.equal(context.isActiveBoardRun(run('r', settled('r'), [settled('r1', { superseded: true })])), false);
  assert.equal(context.isActiveBoardRun(run('r', settled('r'), [settled('r1')])), true);
});

const boardTree = () => context.buildRunTrees([
  { id: 'boss', cwd: '/r', project: 'alpha', title: 'Ship it', status: 'done', started_at: '1', updated_at: '2' },
  { id: 'worker', cwd: '/x', parent_id: 'boss', project: 'beta', title: 'Fix csv parser', status: 'done', started_at: '2', updated_at: '3' },
  { id: 'old', cwd: '/o', project: 'alpha', title: 'Old run', status: 'done', started_at: '1', updated_at: '1' },
  { id: 'old-w', cwd: '/x', parent_id: 'old', project: 'alpha', title: 'Old worker', status: 'done', superseded: true, started_at: '2' },
  { id: 'solo', cwd: '/s', project: 'gamma', title: 'Lone chat', status: 'done', started_at: '3' },
]);

test('filterBoardTree scopes runs and standalone chats and counts every scope unfiltered', () => {
  const tree = boardTree();
  const active = context.filterBoardTree(tree);
  assert.deepEqual(Array.from(active.runs, (each) => each.key), ['boss']);
  assert.equal(active.standalone.length, 0);
  assert.deepEqual({ ...active.counts }, { active: 1, all: 2, standalone: 1 });
  assert.equal(active.matchedKeys.size, 0);
  assert.equal(active.emptyReason, '');
  assert.deepEqual(Array.from(context.filterBoardTree(tree, { scope: 'all' }).runs, (each) => each.key), ['boss', 'old']);
  const standalone = context.filterBoardTree(tree, { scope: 'standalone' });
  assert.deepEqual([ids(standalone.standalone), standalone.runs.length], [['solo'], 0]);
});

test('a descendant hit keeps its whole run visible and names the matching chats', () => {
  const tree = boardTree();
  const byQuery = context.filterBoardTree(tree, { query: 'csv' });
  assert.deepEqual(Array.from(byQuery.runs, (each) => each.key), ['boss']);
  assert.deepEqual([...byQuery.matchedKeys], ['worker']);
  const byProject = context.filterBoardTree(tree, { scope: 'all', project: 'alpha' });
  assert.deepEqual(Array.from(byProject.runs, (each) => each.key), ['boss', 'old']);
  assert.deepEqual([...byProject.matchedKeys].sort(), ['boss', 'old', 'old-w']);
  assert.deepEqual(ids(context.filterBoardTree(tree, { scope: 'standalone', query: 'lone' }).standalone), ['solo']);
  const byChildProject = context.filterBoardTree(tree, { scope: 'all', project: 'beta' });
  assert.deepEqual(Array.from(byChildProject.runs, (each) => each.key), ['boss']);
  assert.deepEqual([...byChildProject.matchedKeys], ['worker']);
});

const whole = '2026-11-27T11:00:00Z';
const fraction = '2026-11-27T11:00:00.500Z';

test('fractional-second starts order by instant, not by string', () => {
  const tree = context.buildRunTrees([
    { id: 'root', cwd: '/r', started_at: '2026-11-27T10:00:00Z' },
    { id: 'a-later', cwd: '/x', parent_id: 'root', started_at: fraction },
    { id: 'b-earlier', cwd: '/x', parent_id: 'root', started_at: whole },
  ]);
  assert.deepEqual(descendantIds(tree.runs[0]), ['b-earlier', 'a-later']);
  // The loop breaks at the member that started first in time, though its string sorts after the other.
  const loop = context.buildRunTrees([
    { id: 'a', cwd: '/x', parent_id: 'b', started_at: fraction },
    { id: 'b', cwd: '/x', parent_id: 'a', started_at: whole },
  ]);
  assert.deepEqual(Array.from(loop.runs, (each) => each.key), ['b']);
});

test('same-tier runs sort by latest instant across fractional and whole seconds', () => {
  const runs = [
    run('older', settled('o', { updated_at: whole })),
    run('newer', settled('n', { updated_at: '2026-11-27T10:59:59Z' }), [settled('n1', { updated_at: fraction, superseded: true })]),
  ];
  assert.deepEqual(Array.from(context.sortBoardRuns(runs), (each) => each.key), ['newer', 'older']);
});

test('a broken parent loop does not leave its new root superseded', () => {
  const chats = context.markSuperseded([
    { id: 'a', cwd: '/x', parent_id: 'b', status: 'done', needs_you: true, started_at: '1', turn_ended_at: '2026-11-27T11:00:00Z' },
    { id: 'b', cwd: '/x', parent_id: 'a', status: 'done', started_at: '2', turn_ended_at: '2026-11-27T12:00:00Z' },
  ]);
  assert.deepEqual(chats.map((chat) => chat.superseded), [false, false]);
  const view = context.filterBoardTree(context.buildRunTrees(chats));
  assert.deepEqual(Array.from(view.runs, (each) => each.key), ['a']);
  assert.equal(context.boardRunUrgency(view.runs[0]), 0);
});

test('a very deep chain builds without overflowing the stack', () => {
  const chats = Array.from({ length: 20000 }, (_, i) => ({ id: `c${i}`, cwd: '/x', parent_id: i ? `c${i - 1}` : '', started_at: String(i).padStart(5, '0') }));
  const tree = context.buildRunTrees(chats);
  assert.equal(tree.runs.length, 1);
  assert.equal(tree.runs[0].descendants.length, 19999);
  assert.equal(tree.rootByKey.get('c19999'), 'c0');
  assert.equal(tree.runs[0].descendants.at(-1).depth, 19999);
});

test('filterBoardTree names why a scope is empty', () => {
  const tree = boardTree();
  assert.equal(context.filterBoardTree(tree, { query: 'nothing-here' }).emptyReason, 'no_matches');
  assert.equal(context.filterBoardTree(tree, { scope: 'standalone', project: 'alpha' }).emptyReason, 'no_matches');
  const quiet = context.buildRunTrees([{ id: 'r', status: 'done' }, { id: 'c', parent_id: 'r', status: 'done', superseded: true }]);
  assert.equal(context.filterBoardTree(quiet).emptyReason, 'no_active_runs');
  assert.equal(context.filterBoardTree(quiet, { scope: 'all' }).emptyReason, '');
  assert.equal(context.filterBoardTree(quiet, { scope: 'standalone' }).emptyReason, 'no_standalone');
  const empty = context.buildRunTrees([{ id: 'lone', status: 'done' }]);
  assert.equal(context.filterBoardTree(empty).emptyReason, 'no_runs');
  assert.equal(context.filterBoardTree(empty, { scope: 'all' }).emptyReason, 'no_runs');
  assert.equal(context.filterBoardTree(empty, { scope: 'standalone' }).emptyReason, '');
});

test('more than three settled steps fold; active, failed and matched steps stay visible', () => {
  const step = (key, kind, checkState = '') => ({ key, kind, checkState });
  const few = [step('a', 'done'), step('b', 'done'), step('c', 'done', 'unchecked'), step('d', 'working')];
  const flat = context.foldSettledSteps(few);
  assert.equal(flat.visible, few);
  assert.deepEqual([flat.folded.length, flat.uncheckedCount], [0, 0]);
  const many = [step('a', 'done', 'unchecked'), step('b', 'working'), step('c', 'done'), step('d', 'done', 'failed'),
    step('e', 'done'), step('f', 'waiting', 'unchecked'), step('g', 'done', 'unchecked'), step('h', 'done'), step('i', 'unknown')];
  const folded = context.foldSettledSteps(many, new Set(['h']));
  assert.deepEqual(Array.from(folded.visible, (each) => each.key), ['b', 'd', 'f', 'h', 'i']);
  assert.deepEqual(Array.from(folded.folded, (each) => each.key), ['a', 'c', 'e', 'g']);
  assert.equal(folded.uncheckedCount, 2);
  // Matching steps can keep the foldable count at three, which stays flat.
  assert.equal(context.foldSettledSteps(many, new Set(['a', 'h'])).folded.length, 0);
});

const strip = (kind, checkState = '', key = kind) => ({ key, kind, checkState });
const keys = (steps) => Array.from(steps, (each) => each.key);

test('stepStripItems keeps short runs whole and collapses older settled steps first', () => {
  const few = Array.from({ length: 8 }, (_, i) => strip('done', '', `s${i}`));
  const flat = context.stepStripItems(few);
  assert.equal(flat.segments, few);
  assert.equal(flat.overflow, 0);
  const steps = [strip('done', '', 'a'), strip('waiting', '', 'b'), strip('done', '', 'c'), strip('done', 'failed', 'd'),
    strip('done', '', 'e'), strip('working', '', 'f'), strip('done', '', 'g'), strip('unknown', '', 'h'), strip('new', '', 'i'),
    strip('done', '', 'j')];
  const collapsed = context.stepStripItems(steps);
  assert.deepEqual(keys(collapsed.segments), ['b', 'd', 'e', 'f', 'g', 'h', 'i', 'j']);
  assert.equal(collapsed.overflow, 2);
  // More exceptions than room: the latest ones stay, in order.
  const busy = Array.from({ length: 10 }, (_, i) => strip(i % 2 ? 'working' : 'failed', '', `x${i}`));
  const capped = context.stepStripItems([strip('done', '', 'old'), ...busy], 8);
  assert.deepEqual(keys(capped.segments), keys(busy.slice(-8)));
  assert.equal(capped.overflow, 3);
  // No room at all hides every segment rather than all-or-nothing through slice(-0).
  const none = context.stepStripItems(few, 0);
  assert.deepEqual([none.segments.length, none.overflow], [0, 8]);
});

test('planSpineRollup keeps a failed check visible on a step that needs you', () => {
  assert.deepEqual({ ...context.planSpineRollup([strip('waiting', 'failed')]) }, { text: '0 of 1 done · 1 needs you · 1 failed check', tone: 'waiting' });
  assert.deepEqual({ ...context.planSpineRollup([strip('done'), strip('new'), strip('failed', 'failed'), strip('working', 'failed'), strip('unknown')]) },
    { text: '2 of 5 done · 2 failed check', tone: 'failed' });
  assert.deepEqual({ ...context.planSpineRollup([strip('done'), strip('quiet'), strip('stopped')]) },
    { text: '1 of 3 done · 1 stopped · 1 quiet', tone: 'stopped' });
  assert.deepEqual({ ...context.planSpineRollup([]) }, { text: '0 of 0 done', tone: '' });
});

test('stepStripState colors only exceptions and never reads unknown as an exception', () => {
  const states = [strip('done'), strip('unknown'), strip('done', 'failed'), strip('failed'), strip('stopped'),
    strip('waiting', 'failed'), strip('waiting'), strip('quiet'), strip('working'), strip('new')].map((step) => context.stepStripState(step));
  assert.deepEqual(states, ['done', 'done', 'failed', 'failed', 'failed', 'failed', 'waiting', 'waiting', 'working', 'new']);
});

test('planSpineSummary counts finished steps honestly', () => {
  assert.deepEqual({ ...context.planSpineSummary([]) }, { total: 0, finished: 0, percent: 0, hasExceptions: false });
  const summary = context.planSpineSummary([strip('done'), strip('new'), strip('done', 'failed'), strip('unknown'), strip('working'),
    strip('done', 'unchecked')]);
  assert.deepEqual({ ...summary }, { total: 6, finished: 3, percent: 50, hasExceptions: true });
  assert.equal(context.planSpineSummary([strip('done'), strip('working')]).hasExceptions, false);
});

test('runDescendants returns a root run as built and a nested parent its own subtree with relative depth', () => {
  const tree = context.buildRunTrees([
    { id: 'root', cwd: '/r', started_at: '1' },
    { id: 'mid', cwd: '/x', parent_id: 'root', started_at: '2' },
    { id: 'side', cwd: '/x', parent_id: 'root', started_at: '3' },
    { id: 'leaf', cwd: '/x', parent_id: 'mid', started_at: '4' },
    { id: 'deep', cwd: '/x', parent_id: 'leaf', started_at: '5' },
  ]);
  assert.equal(context.runDescendants(tree, 'root'), tree.runs[0].descendants);
  assert.deepEqual(Array.from(context.runDescendants(tree, 'mid'), (each) => [each.key, each.depth]), [['leaf', 1], ['deep', 2]]);
  assert.deepEqual(context.runDescendants(tree, 'deep').length, 0);
  assert.deepEqual(context.runDescendants(tree, 'missing').length, 0);
});

test('boardUrl leaves defaults out and encodes scope, project and search', () => {
  assert.equal(context.boardUrl(), '/board');
  assert.equal(context.boardUrl({ scope: 'active', project: '', query: '   ' }), '/board');
  assert.equal(context.boardUrl({ scope: 'all' }), '/board?scope=all');
  assert.equal(context.boardUrl({ scope: 'standalone', project: 'my app', query: ' a&b ' }), '/board?scope=standalone&project=my+app&q=a%26b');
});

test('boardReturnQuery always names the Board and carries only non-default state', () => {
  assert.equal(context.boardReturnQuery(), '&view=board');
  assert.equal(context.boardReturnQuery({ scope: 'active', project: 'x/y', query: 'fix' }), '&view=board&project=x%2Fy&q=fix');
  assert.equal('/?thread=codex:1' + context.boardReturnQuery({ scope: 'all' }), '/?thread=codex:1&view=board&scope=all');
});

test('parseBoardState clamps an unknown scope and round-trips boardUrl and boardReturnQuery', () => {
  assert.deepEqual({ ...context.parseBoardState('') }, { scope: 'active', project: '', query: '' });
  assert.deepEqual({ ...context.parseBoardState('?scope=bogus&project=p') }, { scope: 'active', project: 'p', query: '' });
  const state = { scope: 'standalone', project: 'my app', query: 'a&b' };
  assert.deepEqual({ ...context.parseBoardState(context.boardUrl(state).split('?')[1]) }, state);
  assert.deepEqual({ ...context.parseBoardState(new URLSearchParams('thread=k' + context.boardReturnQuery(state))) }, state);
});

test('canUndoDismissedReminder never clobbers a newer reminder or a dismissal another tab changed', () => {
  assert.equal(context.canUndoDismissedReminder({ attention_key: 'a1' }, 'a1', 'a1'), true);
  assert.equal(context.canUndoDismissedReminder(undefined, 'a1', 'a1'), true); // The chat left the snapshot.
  assert.equal(context.canUndoDismissedReminder({}, 'a1', 'a1'), true); // The request was answered.
  assert.equal(context.canUndoDismissedReminder({ attention_key: 'a2' }, 'a1', 'a1'), false); // A newer request.
  assert.equal(context.canUndoDismissedReminder({ attention_key: 'a1' }, 'a1', undefined), false); // Restored elsewhere.
  assert.equal(context.canUndoDismissedReminder({ attention_key: 'a1' }, 'a1', 'a2'), false); // Re-dismissed elsewhere.
  assert.equal(context.canUndoDismissedReminder({ attention_key: 'a1' }, '', ''), false);
});

test('canBoardHistoryBack steps back only to the same Board view on this site', () => {
  const origin = 'http://localhost:8787';
  assert.equal(context.canBoardHistoryBack('http://localhost:8787/board', origin, '/board'), true);
  assert.equal(context.canBoardHistoryBack('http://localhost:8787/board?scope=all&q=x', origin, '/board?scope=all&q=x'), true);
  assert.equal(context.canBoardHistoryBack('https://example.com/board', origin, '/board'), false); // Another site.
  assert.equal(context.canBoardHistoryBack('', origin, '/board'), false); // Pasted or typed: no referrer.
  assert.equal(context.canBoardHistoryBack('http://localhost:8787/board?scope=all', origin, '/board'), false); // Another view.
  assert.equal(context.canBoardHistoryBack('http://localhost:8787/?thread=x', origin, '/board'), false);
  assert.equal(context.canBoardHistoryBack('not a url', origin, '/board'), false);
});

test('superseded finished workers read as settled, not unseen new results', () => {
  const ctx = { isNewResult: () => true };
  assert.equal(context.boardStepKind({ status: 'done', superseded: true }, ctx), 'done');
  assert.equal(context.boardStepKind({ status: 'done', superseded: false }, ctx), 'new');
  // A superseded worker with a failed check still reports failed.
  assert.equal(context.boardStepKind({ status: 'done', superseded: true, check_state: 'failed' }, ctx), 'failed');
  // A settled root whose workers are all superseded leaves Active runs even when workers were never opened.
  const settledRun = {
    root: { id: 'r', status: 'done' },
    descendants: [{ chat: { id: 'w', status: 'done', superseded: true } }],
  };
  settledRun.allChats = [settledRun.root, settledRun.descendants[0].chat];
  assert.equal(context.boardRunUrgency(settledRun, { isNewResult: (chat) => chat.id === 'w' }), 4);
  assert.equal(context.isActiveBoardRun(settledRun, { isNewResult: (chat) => chat.id === 'w' }), false);
  // A dismissed reminder reads as "dismissed" (not "unknown") and stays neutral in the strip; a failed check still wins.
  assert.equal(context.boardStepKind({ status: 'waiting', needs_you: true }, { needsAttention: () => false }), 'dismissed');
  assert.equal(context.boardStepKind({ status: 'waiting', needs_you: true, check_state: 'failed' }, { needsAttention: () => false }), 'failed');
  assert.equal(context.stepStripState({ kind: 'dismissed', checkState: '' }), 'done');
});
