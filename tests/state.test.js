import test from 'node:test';
import assert from 'node:assert/strict';
import { beats, defaultDeaths, initialState, transition } from '../demo/beats.js';

test('roadshow advances in order and stops at closing', () => {
  let state = initialState();
  for (let index = 0; index < beats.length + 2; index += 1) state = transition(state, { type: 'NEXT' });
  assert.equal(state.beat, beats.length - 1);
  assert.equal(state.level, 3);
  assert.equal(state.open, true);
});

test('roadshow can move backwards and reset', () => {
  let state = transition(initialState(), { type: 'NEXT' });
  state = transition(state, { type: 'NEXT' });
  state = transition(state, { type: 'PREVIOUS' });
  assert.equal(state.beat, 1);
  assert.deepEqual(transition(state, { type: 'RESET' }), initialState());
});

test('free mode reveals only one level at a time', () => {
  let state = transition(initialState('free'), { type: 'REVEAL' });
  assert.equal(state.level, 1);
  state = transition(state, { type: 'REVEAL' });
  assert.equal(state.level, 2);
  state = transition(state, { type: 'REVEAL' });
  state = transition(state, { type: 'REVEAL' });
  assert.equal(state.level, 3);
});

test('death count and close behavior are local and resettable', () => {
  let state = transition(initialState('free'), { type: 'DEATH' });
  assert.equal(state.deaths, defaultDeaths + 1);
  state = transition(state, { type: 'CLOSE' });
  assert.equal(state.open, false);
  state = transition(state, { type: 'RESET' });
  assert.equal(state.deaths, defaultDeaths);
  assert.equal(state.level, 1);
  assert.equal(state.open, true);
});
