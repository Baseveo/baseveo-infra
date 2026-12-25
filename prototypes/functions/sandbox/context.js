export async function answer(handler, request) {
  const user = request.headers.get("baseveo-user");
  const headers = new Headers(request.headers);
  headers.delete("baseveo-user");
  try {
    const response = await handler(new Request(request, { headers }), { user: user ? { id: user } : null });
    if (!(response instanceof Response)) throw new TypeError("the function returned no Response");
    return response;
  } catch (error) {
    console.error(error);
    return new Response(null, { status: 500, headers: { "baseveo-error": "function_error" } });
  }
}
