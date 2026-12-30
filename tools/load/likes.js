// Many people like one post at once. Run it with `make load-likes`.
//
// Each request changes one row: a person's first request likes, the next takes it back.
import { SharedArray } from 'k6/data';
import { check } from 'k6';
import exec from 'k6/execution';
import http from 'k6/http';

const { PROFILE, SOCIAL, POST } = __ENV;
const RATE = Number(__ENV.RATE);
const users = new SharedArray('users', () =>
  open(__ENV.TOKENS).trim().split('\n').map((line) => JSON.parse(line)),
);

export const options = {
  scenarios: {
    likes: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: `${__ENV.SECONDS}s`,
      preAllocatedVUs: Math.max(20, RATE),
      maxVUs: RATE * 2,
    },
  },
  setupTimeout: '3m',
  summaryTrendStats: ['med', 'p(95)', 'p(99)'],
};

function headers(user, acting) {
  return {
    'Content-Type': 'application/json',
    'X-CSRF-Token': user.csrf_token,
    'X-Acting-Profile-Id': acting || '',
    Cookie: `access_token=${user.access_token}`,
  };
}

// The same people as in profile.js, so either script can run first.
export function setup() {
  return users.map((user, number) => {
    const handle = `load_musician_${number}`;
    const body = {
      type: 'musician',
      handle,
      display_name: `Load musician ${number}`,
      city: 'Noida',
      country: 'IN',
      share_to_feed: false,
    };
    http.post(`${PROFILE}/v1/profiles`, JSON.stringify(body), { headers: headers(user) });
    return http.get(`${PROFILE}/v1/profiles/by-handle/${handle}`).json('id');
  });
}

export default function (profiles) {
  const turn = exec.scenario.iterationInTest;
  const person = turn % users.length;
  const method = Math.floor(turn / users.length) % 2 ? 'DELETE' : 'PUT';
  const reply = http.request(method, `${SOCIAL}/v1/likes/post/${POST}`, null, {
    headers: headers(users[person], profiles[person]),
    tags: { name: 'like' },
  });
  check(reply, { answered: (r) => r.status === 204 });
}

export function handleSummary({ metrics }) {
  const time = metrics['http_req_duration'].values;
  return {
    stdout: JSON.stringify({
      done: metrics.iterations.values.count,
      not_sent: metrics.dropped_iterations ? metrics.dropped_iterations.values.count : 0,
      errors: 1 - metrics.checks.values.rate,
      p50: time.med,
      p95: time['p(95)'],
      p99: time['p(99)'],
    }),
  };
}
