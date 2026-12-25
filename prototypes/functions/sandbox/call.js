// The trusted entry point of a function whose context is reused.
import handler from "/function/index.ts";
import { answer } from "/platform/context.js";

Deno.serve({ path: "/run/call/in.sock", onListen() {} }, (request) => answer(handler, request));
