// How long searching takes, at fixed rates. Run by scripts/load_search.py.
import { SharedArray } from 'k6/data';
import { check } from 'k6';
import exec from 'k6/execution';
import http from 'k6/http';

const RATES = __ENV.RATES.split(',').map(Number);
const SECONDS = Number(__ENV.SECONDS);
const people = new SharedArray('people', () => JSON.parse(open(__ENV.PEOPLE)));
const words = 'loud quiet slow fast old new broken red summer winter street basement wedding tour'.split(' ');
// No instruments: a search for one shows only musicians, and there are only posts here.
const things = 'jazz metal band studio concert vinyl pedal rehearsal'.split(' ');

const scenarios = {};
const thresholds = {};
RATES.forEach((rate, index) => {
  scenarios[`at_${rate}`] = {
    executor: 'constant-arrival-rate',
    rate,
    timeUnit: '1s',
    duration: `${SECONDS}s`,
    startTime: `${index * (SECONDS + 3)}s`,
    preAllocatedVUs: Math.max(20, rate),
    maxVUs: rate * 5,
  };
  // k6 keeps numbers for one scenario only if a threshold asks for them.
  for (const kind of ['new', 'known']) {
    thresholds[`http_req_duration{scenario:at_${rate},kind:${kind}}`] = ['p(99)>=0'];
  }
  thresholds[`checks{scenario:at_${rate}}`] = ['rate>=0'];
  thresholds[`iterations{scenario:at_${rate}}`] = ['count>=0'];
});
export const options = { scenarios, thresholds, summaryTrendStats: ['med', 'p(95)', 'p(99)'] };

const pick = (list) => list[Math.floor(Math.random() * list.length)];

export default function () {
  // Each person in turn, so that nobody searches more than 30 times a minute.
  const turn = exec.scenario.iterationInTest;
  const who = people[turn % people.length];
  // Half of all searches were made before by somebody, so the model is not asked.
  const isNew = turn % 2 === 0;
  const query = `${pick(words)} ${pick(things)}${isNew ? ` ${__ENV.RUN}x${exec.vu.idInTest}x${turn}` : ''}`;
  const reply = http.get(`${__ENV.SEARCH}/v1/search?q=${encodeURIComponent(query)}`, {
    headers: { Cookie: `access_token=${who.access_token}`, 'X-Acting-Profile-Id': who.profile_id },
    tags: { kind: isNew ? 'new' : 'known' },
  });
  check(reply, {
    complete: (r) => r.status === 200 && r.json('items').length === 20 && r.json('mode') === 'hybrid',
  });
}
