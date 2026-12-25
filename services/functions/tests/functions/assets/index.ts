export default async () => new Response(await Deno.readTextFile(new URL("./assets/mail/hello.html", import.meta.url)));
