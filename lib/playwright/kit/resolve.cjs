// The test process's half of E2E_RESOLVE (lib/playwright/kit/wrap.mjs):
// Chromium's --host-resolver-rules cover the browser, but a test's
// `request` and `page.request` are sent by Node. Loaded with
// NODE_OPTIONS=--require, so Playwright's workers get it too: each mapped
// host's lookups answer the mapped address, and the port is kept.
"use strict";
const dns = require("node:dns");
const net = require("node:net");

const map = new Map();
for (const pair of (process.env.E2E_RESOLVE ?? "").split(/[\s,]+/).filter(Boolean)) {
  const [host, address] = pair.split("=");
  if (host && address && net.isIP(address)) map.set(host.toLowerCase(), address);
}

if (map.size) {
  const answer = (address, options) => {
    const family = net.isIP(address);
    return options && options.all ? [{address, family}] : {address, family};
  };

  const lookup = dns.lookup;
  dns.lookup = function (hostname, options, callback) {
    const address = typeof hostname === "string" && map.get(hostname.toLowerCase());
    if (!address) return lookup.apply(this, arguments);
    if (typeof options === "function") [callback, options] = [options, {}];
    if (typeof options === "number") options = {family: options};
    const found = answer(address, options);
    process.nextTick(() =>
      options && options.all ? callback(null, found) : callback(null, found.address, found.family)
    );
    return {};
  };

  const promised = dns.promises.lookup;
  dns.promises.lookup = async function (hostname, options) {
    const address = typeof hostname === "string" && map.get(hostname.toLowerCase());
    if (!address) return promised.apply(this, arguments);
    return answer(address, typeof options === "number" ? {family: options} : options);
  };
}
