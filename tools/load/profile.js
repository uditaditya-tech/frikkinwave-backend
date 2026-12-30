// Finds how many requests per second Profile can take. Run it with `make load`.
//
// Requests start at a fixed rate, even when answers become slow, as real people do.
// Each rate runs on its own, so the result shows where it stops keeping up.
import { SharedArray } from 'k6/data';
import { check } from 'k6';
import exec from 'k6/execution';
import http from 'k6/http';

const URL = __ENV.URL;
const RATES = __ENV.RATES.split(',').map(Number);
const SECONDS = Number(__ENV.SECONDS);
const PAUSE = 3; // between rates, so that one does not slow the next
const BANDS = 50;
const users = new SharedArray('users', () =>
  open(__ENV.TOKENS).trim().split('\n').map((line) => JSON.parse(line)),
);

const scenarios = {};
const thresholds = {};
RATES.forEach((rate, index) => {
  scenarios[`at_${rate}`] = {
    executor: 'constant-arrival-rate',
    rate,
    timeUnit: '1s',
    duration: `${SECONDS}s`,
    startTime: `${index * (SECONDS + PAUSE)}s`,
    preAllocatedVUs: Math.max(20, Math.ceil(rate / 4)),
    maxVUs: rate * 2,
  };
  // k6 keeps numbers for one scenario only if a threshold asks for them.
  thresholds[`http_req_duration{scenario:at_${rate}}`] = ['p(99)>=0'];
  thresholds[`checks{scenario:at_${rate}}`] = ['rate>=0'];
  thresholds[`iterations{scenario:at_${rate}}`] = ['count>=0'];
  thresholds[`dropped_iterations{scenario:at_${rate}}`] = ['count>=0'];
});
export const options = {
  scenarios,
  thresholds,
  setupTimeout: '3m',
  summaryTrendStats: ['med', 'p(95)', 'p(99)'],
};

function as(user, name) {
  return {
    headers: {
      'Content-Type': 'application/json',
      'X-CSRF-Token': user.csrf_token,
      Cookie: `access_token=${user.access_token}`,
    },
    tags: { name },
  };
}

function create(user, type, number) {
  const body = {
    type,
    handle: `load_${type}_${number}`,
    display_name: `Load ${type} ${number}`,
    city: 'Noida',
    country: 'IN',
    share_to_feed: false,
  };
  return ['POST', `${URL}/v1/profiles`, JSON.stringify(body), as(user, 'setup')];
}

// Makes the data once. A second run finds it already there.
export function setup() {
  const send = (requests) => {
    for (let start = 0; start < requests.length; start += 20) {
      for (const reply of http.batch(requests.slice(start, start + 20))) {
        if (reply.status !== 201 && reply.status !== 409) {
          exec.test.abort(`setup got ${reply.status}: ${reply.body}`);
        }
      }
    }
  };
  send(users.map((user, number) => create(user, 'musician', number)));
  send(users.slice(0, BANDS).map((user, number) => create(user, 'band', number)));
  const find = (type, count) => {
    const ids = [];
    for (let number = 0; number < count; number += 1) {
      ids.push(http.get(`${URL}/v1/profiles/by-handle/load_${type}_${number}`).json('id'));
    }
    return ids;
  };
  return { musicians: find('musician', users.length), bands: find('band', BANDS) };
}

const pick = (list) => list[Math.floor(Math.random() * list.length)];

export default function (data) {
  const number = Math.floor(Math.random() * users.length);
  const user = users[number];
  const dice = Math.random();
  let reply;
  if (dice < 0.6) {
    reply = http.get(`${URL}/v1/profiles/${pick(data.musicians)}`, as(user, 'profile'));
  } else if (dice < 0.75) {
    const handle = `load_musician_${Math.floor(Math.random() * users.length)}`;
    reply = http.get(`${URL}/v1/profiles/by-handle/${handle}`, as(user, 'by handle'));
  } else if (dice < 0.9) {
    reply = http.get(`${URL}/v1/bands/${pick(data.bands)}/members`, as(user, 'members'));
  } else if (dice < 0.95) {
    reply = http.get(`${URL}/v1/me/profiles`, as(user, 'mine'));
  } else {
    const mine = `${URL}/v1/profiles/${data.musicians[number]}`;
    const version = http.get(mine, as(user, 'before an edit')).json('version');
    const body = JSON.stringify({ version, bio: `Edited ${Date.now()}` });
    reply = http.patch(mine, body, as(user, 'edit'));
    // 409: the same person was picked twice at once, which is refused on purpose.
    check(reply, { answered: (r) => r.status === 200 || r.status === 409 });
    return;
  }
  check(reply, { answered: (r) => r.status === 200 });
}

export function handleSummary({ metrics }) {
  const value = (metric, rate, key) => {
    const found = metrics[`${metric}{scenario:at_${rate}}`];
    return found && found.values[key] !== undefined ? found.values[key] : 0;
  };
  const rows = RATES.map((rate) => {
    const time = (key) => value('http_req_duration', rate, key).toFixed(0);
    return [
      rate,
      (value('iterations', rate, 'count') / SECONDS).toFixed(0),
      value('dropped_iterations', rate, 'count'),
      `${((1 - value('checks', rate, 'rate')) * 100).toFixed(2)}%`,
      time('med'),
      time('p(95)'),
      time('p(99)'),
    ];
  });
  const table = [['wanted/s', 'done/s', 'not sent', 'errors', 'p50 ms', 'p95 ms', 'p99 ms'], ...rows];
  return {
    stdout: `\n${table.map((row) => row.map((cell) => String(cell).padStart(9)).join('')).join('\n')}\n`,
  };
}
