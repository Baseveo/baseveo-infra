// The trusted entry point of a function with "context": "request": a worker answers one call and
// is thrown away. The next one is started ahead.
const start = () => {
  const worker = new Worker("file:///platform/fresh-worker.js", { type: "module" });
  const ready = new Promise((resolve, reject) => {
    worker.onmessage = resolve;
    worker.onerror = (event) => { event.preventDefault(); reject(new Error(event.message)); };
  });
  ready.catch(() => {});
  return { worker, ready };
};
let next = start();

Deno.serve({ path: "/run/call/in.sock", onListen() {} }, async (request) => {
  const { worker, ready } = next;
  try {
    await ready;
    const body = request.body ? await request.arrayBuffer() : null;
    const result = await new Promise((resolve, reject) => {
      worker.onmessage = (event) => resolve(event.data);
      worker.onerror = (event) => { event.preventDefault(); reject(new Error(event.message)); };
      worker.postMessage({ url: request.url, method: request.method, headers: [...request.headers], body });
    });
    return new Response(result.body, result);
  } catch (error) {
    console.error(error);
    return new Response(null, { status: 500, headers: { "baseveo-error": "function_error" } });
  } finally {
    worker.terminate();
    next = start();
  }
});
