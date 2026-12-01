// Посредник к Gemini API на Cloudflare Workers (бесплатный тариф: 100 000 запросов в день).
//
// Зачем: Google определяет IP сервера как неподдерживаемую страну
// («User location is not supported»), запросы через Cloudflare идут с его адресов.
//
// Кого пускает: только адреса из ALLOWED_IPS (IP сервера, через запятую) или запросы
// с заголовком x-relay-secret = RELAY_SECRET, если секрет задан. Остальным — 403.
// Пересылает только пути Gemini API (/v1beta/…, /v1/…) и не передаёт Google адрес сервера.
//
// Деплой (из папки deploy):
//   npx wrangler deploy --var ALLOWED_IPS:<ip сервера>
// В .env сервиса: GEMINI_BASE_URL=https://gemini-relay.<подпоследний-домен>.workers.dev

const UPSTREAM = "https://generativelanguage.googleapis.com";
const DROP = ["host", "x-relay-secret", "cf-connecting-ip", "cf-ipcountry", "cf-ray", "cf-visitor",
              "x-forwarded-for", "x-forwarded-proto", "x-real-ip", "true-client-ip"];

export default {
  async fetch(request, env) {
    const allowed = (env.ALLOWED_IPS || "").split(",").map((s) => s.trim()).filter(Boolean);
    const ip = request.headers.get("cf-connecting-ip") || "";
    const bySecret = env.RELAY_SECRET && request.headers.get("x-relay-secret") === env.RELAY_SECRET;
    if (!bySecret && !allowed.includes(ip)) {
      return new Response("forbidden", { status: 403 });
    }
    const url = new URL(request.url);
    if (!url.pathname.startsWith("/v1beta/") && !url.pathname.startsWith("/v1/")) {
      return new Response("not found", { status: 404 });
    }
    const headers = new Headers(request.headers);
    for (const h of DROP) headers.delete(h);
    return fetch(UPSTREAM + url.pathname + url.search, {
      method: request.method,
      headers,
      body: ["GET", "HEAD"].includes(request.method) ? undefined : request.body,
    });
  },
};
