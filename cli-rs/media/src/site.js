import {renameSync} from "node:fs";
const files = new Map();
for (const name of new Bun.Glob("**/*").scanSync({cwd:"build",onlyFiles:true})) {
  const file = Bun.file("build/" + name);
  const data = new Blob([await file.arrayBuffer()], {type:file.type});
  files.set("/" + name.replaceAll("\\", "/"), data);
}
const server = Bun.serve({
  hostname:"127.0.0.1", port:Number(process.env.PORT),
  fetch(req) {
    const host = req.headers.get("host");
    if (!["127.0.0.1:" + server.port, "localhost:" + server.port].includes(host))
      return new Response(null, {status:400});
    if (!["GET","HEAD"].includes(req.method)) return new Response(null, {status:405});
    let path;
    try { path = decodeURIComponent(new URL(req.url).pathname); }
    catch { return new Response(null, {status:400}); }
    const file = files.get(path.endsWith("/") ? path + "index.html" : path);
    if (!file) return new Response("Not found", {status:404});
    const headers = {"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff"};
    return new Response(file, {headers});
  }
});
process.stdin.on("end", () => process.exit(0));
process.stdin.resume();
const response = await fetch("http://127.0.0.1:" + server.port + "/");
const expected = Buffer.from(await files.get("/index.html").arrayBuffer());
if (!response.ok || !expected.equals(Buffer.from(await response.arrayBuffer()))) process.exit(1);
await Bun.write("ready.tmp", String(server.port));
renameSync("ready.tmp", "ready");
