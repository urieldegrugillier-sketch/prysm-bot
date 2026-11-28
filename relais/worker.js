// Relais Telegram -> GitHub Actions (Cloudflare Worker, gratuit)
// Variables / secrets à définir dans Cloudflare :
//   TELEGRAM_TOKEN, WEBHOOK_SECRET, RELAIS_SECRET, GH_TOKEN (secrets)
//   GH_REPO (variable, ex. "urieldegrugillier-sketch/prysm-bot")
// KV namespace lié sous le nom : KV

const GH_API = "https://api.github.com";

async function declencher(env) {
  const r = await fetch(`${GH_API}/repos/${env.GH_REPO}/actions/workflows/bot.yml/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "prysm-relais",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: "main", inputs: { mode: "clics" } }),
  });
  return r.status;
}

async function repondreCallback(env, id) {
  // Arrête tout de suite l'animation du bouton côté Telegram
  await fetch(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/answerCallbackQuery`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ callback_query_id: id }),
  });
}

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);

    // 1. Webhook Telegram
    if (url.pathname === "/tg" && req.method === "POST") {
      if (req.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) {
        return new Response("forbidden", { status: 403 });
      }
      const upd = await req.json();
      const cle = "u:" + String(upd.update_id).padStart(12, "0");
      await env.KV.put(cle, JSON.stringify(upd), { expirationTtl: 172800 });
      if (upd.callback_query) ctx.waitUntil(repondreCallback(env, upd.callback_query.id));
      ctx.waitUntil(declencher(env));
      return new Response("ok");
    }

    // 2. Lecture des updates par le bot
    const auth = req.headers.get("Authorization") === `Bearer ${env.RELAIS_SECRET}`;
    if (url.pathname === "/updates" && req.method === "GET") {
      if (!auth) return new Response("forbidden", { status: 403 });
      const liste = await env.KV.list({ prefix: "u:" });
      const updates = [];
      for (const k of liste.keys) {
        const v = await env.KV.get(k.name);
        if (v) updates.push(JSON.parse(v));
      }
      updates.sort((a, b) => a.update_id - b.update_id);
      return new Response(JSON.stringify(updates), { headers: { "Content-Type": "application/json" } });
    }

    // 3. Accusé de réception : supprime les updates déjà traités
    if (url.pathname === "/ack" && req.method === "POST") {
      if (!auth) return new Response("forbidden", { status: 403 });
      const { upto } = await req.json();
      const liste = await env.KV.list({ prefix: "u:" });
      for (const k of liste.keys) {
        if (parseInt(k.name.slice(2), 10) <= upto) await env.KV.delete(k.name);
      }
      return new Response("ok");
    }

    return new Response("prysm-relais");
  },
};
