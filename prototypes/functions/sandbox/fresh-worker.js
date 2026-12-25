import handler from "/function/index.ts";
import { answer } from "/platform/context.js";

self.onmessage = async ({ data: { url, ...init } }) => {
  const response = await answer(handler, new Request(url, init));
  const body = response.body ? await response.arrayBuffer() : null;
  self.postMessage({ status: response.status, headers: [...response.headers], body });
};
self.postMessage("ready");
