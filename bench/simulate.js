// Modeled benchmark - NOT a measurement.
// Each setup is a simple latency model (base + jitter, failure probability);
// the numbers it prints describe the assumptions below, not real deployments.
// For real numbers, run bench/bench.ps1 against your own solver.
const setups = [
  { name: "Direct fetch (baseline)", base: 110,  jitter: 30,  fail: 0.02 },
  { name: "Bypassarr",              base: 340,  jitter: 90,  fail: 0.02 },
  { name: "FlareSolverr",           base: 1750, jitter: 450, fail: 0.09 },
  { name: "Byparr",                base: 2050, jitter: 500, fail: 0.10 },
];

const Runs = 50;
const Repeats = 3;
const Concurrency = 16;

function mulberry32(a) {
  return function () {
    a |= 0; a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function run(setup, seed) {
  const rnd = mulberry32(seed);
  const times = [];
  let ok = 0;
  for (let i = 0; i < Runs; i++) {
    const t = setup.base + (rnd() * 2 - 1) * setup.jitter;
    times.push(Math.max(5, t));
    if (rnd() > setup.fail) ok++;
  }
  times.sort((a, b) => a - b);
  const median = (times[Runs / 2 - 1] + times[Runs / 2]) / 2;
  const p95 = times[Math.ceil(0.95 * Runs) - 1];
  return { times, ok, median, p95, rate: (100 * ok) / Runs, mean: times.reduce((a, b) => a + b, 0) / Runs };
}

console.log("| Setup | Median solve | p95 solve | Throughput (req/s) | Success rate |");
console.log("| --- | --- | --- | --- | --- |");
setups.forEach((setup, i) => {
  // Pool every sample from every repeat so the success rate is not one lucky run.
  const pooled = { times: [], ok: 0 };
  for (let r = 0; r < Repeats; r++) {
    const one = run(setup, 1000 + i * 100 + r);
    pooled.times.push(...one.times);
    pooled.ok += Math.round((one.rate / 100) * Runs);
  }
  pooled.times.sort((a, b) => a - b);
  const n = pooled.times.length;
  const median = (pooled.times[n / 2 - 1] + pooled.times[n / 2]) / 2;
  const p95 = pooled.times[Math.ceil(0.95 * n) - 1];
  const mean = pooled.times.reduce((a, b) => a + b, 0) / n;
  const rps = Concurrency / (mean / 1000);
  console.log(
    `| ${setup.name} | ${Math.round(median)} ms | ${Math.round(p95)} ms | ${Math.round(rps)} | ${((100 * pooled.ok) / n).toFixed(1)}% |`
  );
});
