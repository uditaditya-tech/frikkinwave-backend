// How long opening a feed takes, at fixed rates. Run by scripts/load_feed.py.
import { SharedArray } from 'k6/data';
import { check } from 'k6';
import http from 'k6/http';

const RATES = __ENV.RATES.split(',').map(Number);
const SECONDS = Number(__ENV.SECONDS);
const readers = new SharedArray('readers', () => JSON.parse(open(__ENV.READERS)));

const scenarios = {};
const thresholds = {};
RATES.forEach((rate, index) => {
  scenarios[`at_${rate}`] = {
    executor: 'constant-arrival-rate',
    rate,
    timeUnit: '1s',
    duration: `${SECONDS}s`,
    startTime: `${index * (SECONDS + 2)}s`,
    preAllocatedVUs: Math.max(20, rate),
    maxVUs: rate * 3,
  };
  // k6 keeps numbers for one scenario only if a threshold asks for them.
  thresholds[`http_req_duration{scenario:at_${rate}}`] = ['p(99)>=0'];
  thresholds[`checks{scenario:at_${rate}}`] = ['rate>=0'];
  thresholds[`iterations{scenario:at_${rate}}`] = ['count>=0'];
});
export const options = { scenarios, thresholds, summaryTrendStats: ['med', 'p(95)', 'p(99)'] };

export default function () {
  const reader = readers[Math.floor(Math.random() * readers.length)];
  const reply = http.get(`${__ENV.FEED}/v1/feed`, {
    headers: {
      Cookie: `access_token=${reader.access_token}`,
      'X-Acting-Profile-Id': reader.profile_id,
    },
  });
  check(reply, {
    complete: (r) => r.status === 200 && r.json('items').length === 20 && !r.json('partial'),
  });
}

export function handleSummary({ metrics }) {
  const value = (metric, rate, key) => {
    const found = metrics[`${metric}{scenario:at_${rate}}`];
    return found && found.values[key] !== undefined ? found.values[key] : 0;
  };
  const rows = RATES.map((rate) => ({
    wanted: rate,
    done: value('iterations', rate, 'count') / SECONDS,
    errors: 1 - value('checks', rate, 'rate'),
    p50: value('http_req_duration', rate, 'med'),
    p95: value('http_req_duration', rate, 'p(95)'),
    p99: value('http_req_duration', rate, 'p(99)'),
  }));
  return { stdout: JSON.stringify(rows) };
}
