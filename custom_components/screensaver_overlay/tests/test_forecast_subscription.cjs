"use strict";

const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = readFileSync(path.join(__dirname, "../www/screensaver-overlay.js"), "utf8");
const lifecycle = source.slice(
  source.indexOf("  const usableForecastHours ="),
  source.indexOf("  const renderValues =")
);

function fixture() {
  let now = Date.parse("2026-11-29T16:30:00Z");
  let id = 0;
  const timers = new Map();
  const requests = [];
  const connection = {
    connected: true,
    subscribeMessage(callback, message) {
      return new Promise((resolve, reject) => {
        const request = { callback, message, resolve, reject, closed: false };
        request.ack = () => resolve(() => { request.closed = true; });
        requests.push(request);
      });
    },
  };
  const context = vm.createContext({
    Date: { now: () => now, parse: Date.parse },
    window: {
      setTimeout(callback) { timers.set(++id, callback); return id; },
      clearTimeout(timer) { timers.delete(timer); },
    },
    console: { warn() {}, debug() {} },
    updateForecast() {},
    getHass: () => ({ connection }),
    getWeatherEntity: () => context.entity,
    isBlockVisible: () => context.enabled,
    entity: "weather.test",
    enabled: true,
    isVisible: true,
  });
  const api = vm.runInContext(`
    const FORECAST_HOUR_MS = 60 * 60 * 1000;
    const HOURLY_FORECAST_RETRY_MS = 30000;
    let forecastSubscription = null, forecastRetryTimer, forecastWeatherEntity = null;
    let hourlyForecast = [];
    const forecastTimeCache = new Map();
    ${lifecycle}
    ({ subscribe: subscribeHourlyForecast, unsubscribe: unsubscribeHourlyForecast,
       resume: resumeHourlyForecast, count: () => hourlyForecast.length });
  `, context);
  return {
    ...api, context, connection, requests, timers,
    expireCache: () => { now += 2 * 60 * 60 * 1000; },
    retry: () => {
      const [timer, callback] = timers.entries().next().value;
      timers.delete(timer);
      callback();
    },
  };
}

const forecasts = [{ datetime: "2026-11-29T16:00:00Z" }];

test("retains cached hours on an empty update and retries on wake", async () => {
  const f = fixture();
  const first = f.subscribe();
  f.requests[0].ack();
  await first;
  f.requests[0].callback({ forecast: forecasts });
  assert.equal(f.timers.size, 0);
  f.requests[0].callback({ forecast: null });
  assert.equal(f.count(), 1);
  assert.equal(f.timers.size, 1);
  f.resume();
  f.resume();
  assert.equal(f.requests.length, 2);
  assert.equal(f.requests[0].closed, true);
  assert.equal(f.count(), 1);
  f.requests[1].ack();
  f.requests[1].callback({ forecast: forecasts });
  assert.equal(f.timers.size, 0);
});

test("retries failure and discards expired cached hours", async () => {
  const f = fixture();
  const first = f.subscribe();
  f.requests[0].callback({ forecast: forecasts });
  f.requests[0].reject(new Error("connection lost"));
  await first;
  assert.equal(f.count(), 1);
  f.expireCache();
  f.retry();
  assert.equal(f.requests.length, 2);
  assert.equal(f.count(), 0);
});

test("dismissal cancels retries and releases a late subscription", async () => {
  const f = fixture();
  const first = f.subscribe();
  f.context.isVisible = false;
  f.unsubscribe();
  assert.equal(f.timers.size, 0);
  f.requests[0].callback({ forecast: forecasts });
  f.requests[0].ack();
  await first;
  assert.equal(f.count(), 0);
  assert.equal(f.requests[0].closed, true);
});

test("changing weather entity clears the old cache and ignores old updates", async () => {
  const f = fixture();
  const first = f.subscribe();
  f.requests[0].ack();
  await first;
  f.requests[0].callback({ forecast: forecasts });
  f.context.entity = "weather.replacement";
  f.resume();
  assert.equal(f.requests[1].message.entity_id, "weather.replacement");
  f.requests[0].callback({ forecast: forecasts });
  assert.equal(f.count(), 0);
});

test("replaces the provisional clock once Home Assistant configuration is available", () => {
  const start = source.indexOf("  const ensureOverlayRendered =");
  const ensure = source.slice(start, source.indexOf("\n  };", start) + 5);
  let hasScreen = false;
  let renders = 0;
  const context = vm.createContext({
    config: null,
    getHass: () => ({}),
    content: { childElementCount: 1, querySelector: () => hasScreen },
    render: () => { renders++; hasScreen = true; },
  });
  const ensureRendered = vm.runInContext(`${ensure}\nensureOverlayRendered;`, context);
  ensureRendered();
  assert.equal(renders, 0);
  context.config = { entry_id: "example" };
  ensureRendered();
  assert.equal(renders, 1);
  ensureRendered();
  assert.equal(renders, 1);
});
