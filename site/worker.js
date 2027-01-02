// The site is files only, except for this: Safari plays a video only from a server that answers ranges, and Workers'
// static assets do not. So the video goes through here, and everything else does not.
export default {
  async fetch(request, env) {
    const whole = await env.ASSETS.fetch(new Request(request.url, { method: request.method }));
    const headers = new Headers(whole.headers);
    headers.set("Accept-Ranges", "bytes");
    const asked = /^bytes=(\d*)-(\d*)$/.exec(request.headers.get("Range") ?? "");
    if (!whole.ok || request.method !== "GET" || !asked || asked[1] + asked[2] === "") {
      return new Response(whole.body, { status: whole.status, headers });
    }
    const bytes = await whole.arrayBuffer(), size = bytes.byteLength;
    const from = asked[1] === "" ? Math.max(size - +asked[2], 0) : +asked[1];
    const to = asked[1] === "" || asked[2] === "" ? size - 1 : Math.min(+asked[2], size - 1);
    if (from > to) return new Response(null, { status: 416, headers: { "Content-Range": `bytes */${size}` } });
    headers.set("Content-Range", `bytes ${from}-${to}/${size}`);
    headers.set("Content-Length", String(to - from + 1));
    return new Response(bytes.slice(from, to + 1), { status: 206, headers });
  },
};
