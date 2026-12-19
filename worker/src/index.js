// Fixed public address for the home dashboard. The NUC runs a Cloudflare quick
// tunnel whose address changes on every restart; it reports the current one
// here, and this Worker forwards password-checked visitors to it.

const COOKIE = "inv_auth";
const SESSION_DAYS = 30;
const TUNNEL_RE = /^https:\/\/[a-z0-9-]+\.trycloudflare\.com$/;

const enc = new TextEncoder();
const hex = buf => [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, "0")).join("");

async function hmac(key, msg) {
  const k = await crypto.subtle.importKey("raw", enc.encode(key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return hex(await crypto.subtle.sign("HMAC", k, enc.encode(msg)));
}

// compare via HMAC so timing doesn't leak how much of a secret matched
async function same(a, b, key) {
  return (await hmac(key, String(a))) === (await hmac(key, String(b)));
}

async function signedIn(req, env) {
  const m = (req.headers.get("Cookie") || "").match(new RegExp(`${COOKIE}=(\\d+)\\.([0-9a-f]+)`));
  if (!m || Number(m[1]) < Date.now()) return false;
  return same(m[2], await hmac(env.SESSION_KEY, m[1]), env.SESSION_KEY);
}

const page = (body, status = 200, headers = {}) => new Response(`<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Home power</title>
<style>
  :root { --bg:#f5f6f8; --card:#fff; --ink:#0f172a; --muted:#64748b; --accent:#2563eb; --bad:#dc2626; }
  @media (prefers-color-scheme: dark) { :root { --bg:#0b1020; --card:#151b2e; --ink:#e5e7eb; --muted:#94a3b8; --accent:#60a5fa; --bad:#f87171; } }
  body { margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg); color:var(--ink);
         font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif; padding:16px; box-sizing:border-box; }
  .card { background:var(--card); padding:28px; border-radius:16px; width:100%; max-width:340px; box-shadow:0 4px 24px rgba(0,0,0,.08); }
  h1 { font-size:20px; margin:0 0 6px; } p { color:var(--muted); margin:0 0 18px; font-size:14.5px; }
  input,button { width:100%; box-sizing:border-box; font:inherit; padding:12px 14px; border-radius:10px; }
  input { border:1px solid #cbd5e1; background:transparent; color:inherit; margin-bottom:12px; }
  button { border:0; background:var(--accent); color:#fff; font-weight:600; cursor:pointer; }
  .err { color:var(--bad); font-size:14px; margin:-4px 0 12px; }
</style></head><body><div class="card">${body}</div></body></html>`,
  { status, headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", ...headers } });

const loginForm = (err = "") => page(`<h1>Home power</h1><p>Enter the dashboard password.</p>
  <form method="post" action="/_login">${err ? `<div class="err">${err}</div>` : ""}
  <input type="password" name="password" autocomplete="current-password" autofocus required>
  <button>Open dashboard</button></form>`, err ? 401 : 200);

function ago(ms) {
  const m = Math.round(ms / 60000);
  return m < 60 ? `${m} min ago` : m < 2880 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} days ago`;
}

const when = (ms, tz) => new Date(ms).toLocaleString("en-US", { timeZone: tz || "UTC", weekday: "short", hour: "numeric", minute: "2-digit" });

async function telegram(env, text) {
  await fetch(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/sendMessage`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ chat_id: env.TELEGRAM_CHAT_ID, text }),
  });
}

export default {
  // every 10 minutes: the NUC checks in every 6, so silence means home is offline.
  // Sent from here because the NUC can't send anything while home is offline.
  async scheduled(event, env) {
    if (!env.TELEGRAM_TOKEN) return;
    const cur = JSON.parse((await env.TUNNEL.get("current")) || "null");
    if (!cur) return;
    const stale = Date.now() - cur.seen > 15 * 60000;
    const alerted = await env.TUNNEL.get("offline_alert");
    if (stale && !alerted) {
      await telegram(env, `📴 Home is offline\nNo word from the NUC since ${when(cur.seen, env.TIMEZONE)}. Power or home internet may be out.`);
      await env.TUNNEL.put("offline_alert", String(cur.seen));
    } else if (!stale && alerted) {
      await telegram(env, `✅ Home is back online (silent since ${when(Number(alerted), env.TIMEZONE)})`);
      await env.TUNNEL.delete("offline_alert");
    }
  },

  async fetch(req, env) {
    const url = new URL(req.url);
    if (!env.SESSION_KEY || !env.UPDATE_KEY) return new Response("not set up", { status: 503 });

    // the NUC reports its current tunnel address (and checks in every few minutes)
    if (url.pathname === "/_tunnel" && req.method === "POST") {
      const auth = req.headers.get("Authorization") || "";
      if (!(await same(auth, `Bearer ${env.UPDATE_KEY}`, env.SESSION_KEY))) return new Response("no", { status: 403 });
      const { url: tunnel } = await req.json().catch(() => ({}));
      if (!TUNNEL_RE.test(tunnel || "")) return new Response("bad url", { status: 400 });
      await env.TUNNEL.put("current", JSON.stringify({ url: tunnel, seen: Date.now() }));
      return new Response("ok");
    }

    // the NUC can't reliably look up its own tunnel address, so it asks us to try it
    if (url.pathname === "/_check" && req.method === "POST") {
      const auth = req.headers.get("Authorization") || "";
      if (!(await same(auth, `Bearer ${env.UPDATE_KEY}`, env.SESSION_KEY))) return new Response("no", { status: 403 });
      const { url: tunnel } = await req.json().catch(() => ({}));
      if (!TUNNEL_RE.test(tunnel || "")) return new Response("bad url", { status: 400 });
      let alive = false;
      try {
        const res = await fetch(tunnel + "/", { headers: { "X-Proxy-Key": env.UPDATE_KEY } });
        alive = res.status !== 530;   // 530 = no tunnel at this address
      } catch {}
      return Response.json({ alive });
    }

    // never let an unset password mean "no password"
    if (!env.DASH_PASSWORD)
      return page("<h1>Not set up yet</h1><p>The dashboard password hasn't been set.</p>", 503);

    if (url.pathname === "/_login" && req.method === "POST") {
      const form = await req.formData().catch(() => null);
      const pw = form?.get("password") || "";
      if (!(await same(pw, env.DASH_PASSWORD, env.SESSION_KEY))) {
        await new Promise(r => setTimeout(r, 1000));   // slow down guessing
        return loginForm("Wrong password.");
      }
      const exp = String(Date.now() + SESSION_DAYS * 864e5);
      const cookie = `${COOKIE}=${exp}.${await hmac(env.SESSION_KEY, exp)}; Path=/; Max-Age=${SESSION_DAYS * 86400}; HttpOnly; Secure; SameSite=Lax`;
      return new Response(null, { status: 303, headers: { Location: "/", "Set-Cookie": cookie } });
    }

    if (url.pathname === "/_logout") {
      return new Response(null, { status: 303, headers: { Location: "/", "Set-Cookie": `${COOKIE}=; Path=/; Max-Age=0; Secure` } });
    }

    if (!(await signedIn(req, env))) {
      return url.pathname === "/" ? loginForm() : new Response("sign in first", { status: 401 });
    }
    if (req.method !== "GET" && req.method !== "HEAD") return new Response("read only", { status: 405 });

    const cur = JSON.parse((await env.TUNNEL.get("current")) || "null");
    const offline = why => page(`<h1>Home is offline</h1><p>${why}</p>
      <p>The NUC or the home internet is probably down. This page will work again once it's back.</p>
      <button onclick="location.reload()">Try again</button>`, 503);
    if (!cur) return offline("The NUC hasn't checked in yet.");

    const headers = new Headers(req.headers);
    headers.delete("Cookie");
    headers.set("X-Proxy-Key", env.UPDATE_KEY);   // the NUC side refuses requests without it
    try {
      const res = await fetch(cur.url + url.pathname + url.search, { method: req.method, headers, redirect: "manual" });
      if (res.status === 530 || res.status === 502) throw new Error(`tunnel ${res.status}`);
      const out = new Response(res.body, res);
      out.headers.set("Cache-Control", "no-store");
      return out;
    } catch {
      return offline(`Last heard from home ${ago(Date.now() - cur.seen)}.`);
    }
  },
};
