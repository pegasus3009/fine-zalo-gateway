import test from "node:test";
import assert from "node:assert/strict";
import { loadImage } from "../src/send-image.mjs";
const png = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.alloc(16)]);
test("nhận base64 PNG, kể cả dạng data URL", async () => {
  const r = await loadImage({ contentBase64: "data:image/png;base64," + png.toString("base64") });
  assert.equal(r.type, "image/png"); assert.equal(r.ext, ".png");
});
test("từ chối tệp không phải ảnh", async () => {
  await assert.rejects(loadImage({ contentBase64: Buffer.from("hello world, not image").toString("base64") }), /Chỉ gửi được ảnh/);
});
test("chỉ nhận url https", async () => {
  await assert.rejects(loadImage({ url: "http://example.com/a.png" }), /https/);
});
test("tải url https và kiểm tra nội dung thật", async () => {
  const fake = async () => new Response(png, { status: 200, headers: { "content-length": String(png.length) } });
  const r = await loadImage({ url: "https://storage.example/a.png" }, fake);
  assert.equal(r.type, "image/png");
});
test("chặn ảnh quá 12MB", async () => {
  const fake = async () => new Response("x", { status: 200, headers: { "content-length": String(13 * 1024 * 1024) } });
  await assert.rejects(loadImage({ url: "https://s.example/big.png" }, fake), /quá lớn/);
});
test("thiếu dữ liệu", async () => { await assert.rejects(loadImage({}), /Thiếu/); });
