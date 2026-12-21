import assert from 'node:assert/strict';
import test from 'node:test';
import {
  performSimpleGachaDraw,
  performGacha10,
  performGacha100,
  calculateCombinationProbability,
} from './gacha.js';

process.env.EMOJI_STAR2 = 'star2';
process.env.EMOJI_STAR3 = 'star3';
process.env.EMOJI_STAR4 = 'star4';

// Math.random を決まった列に差し替えて fn を実行する。
function withRandom(values, fn) {
  const original = Math.random;
  let i = 0;
  Math.random = () => {
    assert.ok(i < values.length, '乱数が足りない');
    return values[i++];
  };
  try {
    return fn();
  } finally {
    Math.random = original;
  }
}

// 配分: 星2 88.5% / 星3 8.5% / 星4恒常 1.8%（97〜98.8）/ 星4PU 1.2%（98.8〜）
test('1回引き: 97〜98.8が恒常、98.8以上がPU', () => {
  const { results, constantCount, pickupCount } = withRandom(
    [0.969, 0.97, 0.9879, 0.988, 0.999],
    () => performSimpleGachaDraw(5),
  );
  assert.deepEqual(results, ['star3', 'star4', 'star4', 'star4', 'star4']);
  assert.equal(constantCount, 2);
  assert.equal(pickupCount, 2);
});

test('10連: 恒常とPUの内訳が逆転していない', () => {
  const values = [0.975, 0.99, ...Array(7).fill(0.1), 0.98];
  const draw = withRandom(values, () => performGacha10());
  assert.equal(draw.constantCount, 2); // 97.5 とラスト枠 98.0
  assert.equal(draw.pickupCount, 1); // 99.0
  assert.equal(draw.lastDrawType, 'constant');
});

test('10連: 星2が9枚ならラスト枠は星3以上確定', () => {
  const nine = Array(9).fill(0.1);
  assert.equal(withRandom([...nine, 0.5], () => performGacha10()).lastDrawType, 'star3');
  assert.equal(withRandom([...nine, 0.975], () => performGacha10()).lastDrawType, 'constant');
  assert.equal(withRandom([...nine, 0.99], () => performGacha10()).lastDrawType, 'pickup');
});

test('100連: 10連ごとの確定枠が効く', () => {
  const draw = withRandom(Array(100).fill(0.1), () => performGacha100());
  assert.equal(draw.results.length, 10);
  assert.ok(draw.results.every((row) => row.length === 10));
  assert.equal(draw.star2, 90);
  assert.equal(draw.star3, 10);
  assert.equal(draw.star4Constant, 0);
  assert.equal(draw.star4Pickup, 0);
});

test('組み合わせ確率: 恒常1.8%・PU1.2%で計算する', () => {
  const constant = calculateCombinationProbability([8, 1, 0, 0], 'constant');
  const pickup = calculateCombinationProbability([8, 1, 0, 0], 'pickup');
  assert.ok(Math.abs(constant / pickup - 1.5) < 1e-12);
});

test('組み合わせ確率: 星2が9枚のときラスト枠の星3は97%', () => {
  const prob = calculateCombinationProbability([9, 0, 0, 0], 'star3');
  assert.ok(Math.abs(prob - Math.pow(0.885, 9) * 0.97) < 1e-15);
});
