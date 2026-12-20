// 결정 API 공용 도우미. 비밀값은 Cloudflare 비밀값(env)에서만 읽는다.
export const KINDS = ["add", "move", "delete", "remove"];
export const PREFIX = "pending:";

export function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

// 길이가 달라도 시간이 새지 않게 해시 없이 전 길이를 훑는다.
export function safeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) return false;
  const n = Math.max(a.length, b.length);
  let diff = a.length ^ b.length;
  for (let i = 0; i < n; i++) diff |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  return diff === 0;
}

export function checkAdmin(request, env) {
  return safeEqual(request.headers.get("x-admin-password") || "", env.ADMIN_PASSWORD || "");
}

export function checkSync(request, env) {
  return safeEqual(request.headers.get("x-sync-token") || "", env.SYNC_TOKEN || "");
}

export function configured(env) {
  return !!(env.DECISIONS && env.ADMIN_PASSWORD && env.SYNC_TOKEN);
}
