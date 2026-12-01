// Kiểm tra VPS/container ra được máy chủ Zalo qua IPv4 và IPv6 không (Zalo đăng nhập/nghe tin cần đường này).
import https from "node:https";
import os from "node:os";

export function hasGlobalIpv6(ifaces = os.networkInterfaces()) {
    return Object.values(ifaces).flat().some((a) => a && a.family === "IPv6" && !a.internal && !/^fe80:/i.test(a.address));
}

function probe(host, family, timeoutMs) {
    return new Promise((resolve) => {
        const t0 = Date.now();
        const req = https.request({ host, path: "/", method: "HEAD", family, timeout: timeoutMs, autoSelectFamily: false }, (res) => {
            res.resume();
            resolve({ ok: true, status: res.statusCode, ms: Date.now() - t0 });
        });
        req.on("timeout", () => req.destroy(new Error("timeout")));
        req.on("error", (e) => resolve({ ok: false, error: String(e.code || e.message).slice(0, 80), ms: Date.now() - t0 }));
        req.end();
    });
}

let cache = null;
export async function netCheck({ host = "wpa.chat.zalo.me", timeoutMs = 6000, maxAgeMs = 60_000 } = {}) {
    if (cache && Date.now() - cache.at < maxAgeMs) return cache.result;
    const [v4, v6] = await Promise.all([probe(host, 4, timeoutMs), probe(host, 6, timeoutMs)]);
    const result = { host, containerIpv6: hasGlobalIpv6(), v4, v6, at: new Date().toISOString() };
    cache = { at: Date.now(), result };
    return result;
}
