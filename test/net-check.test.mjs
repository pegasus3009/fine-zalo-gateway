import test from "node:test";
import assert from "node:assert/strict";
import { hasGlobalIpv6 } from "../src/net-check.mjs";

test("chỉ có IPv6 link-local / loopback thì coi như container không có IPv6", () => {
    assert.equal(hasGlobalIpv6({ lo: [{ family: "IPv6", address: "::1", internal: true }], eth0: [{ family: "IPv4", address: "172.18.0.2", internal: false }, { family: "IPv6", address: "fe80::1", internal: false }] }), false);
});
test("có địa chỉ IPv6 ULA/global thì có IPv6", () => {
    assert.equal(hasGlobalIpv6({ eth1: [{ family: "IPv6", address: "fd4e:f1e0:0:1::3", internal: false }] }), true);
});
