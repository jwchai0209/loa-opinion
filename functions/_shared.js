// 결정 API 공용 도우미. 비밀값은 Cloudflare 비밀값(env)에서만 읽는다.
export const KINDS = ["add", "move", "delete", "remove", "group_add", "group_rename", "group_delete",
  "terms_move", "group_reparent", "terms_bulk"];
// terms_bulk 는 분류에 속하지 않은 키워드(후보, 신규 발견) 여러 개를 한 번에: op(add/move/delete), terms=[...], group.
// group_add 는 서버가 new_id(w + 16진수)를 정해 돌려준다. 적용 전에도 그 id 로 키워드를 미리 넣을 수 있다.
export const BULK_OPS = ["add", "move", "delete"];
export const BULK_MAX = 1000;
// 그룹 결정은 term 자리에 그룹 이름을, group 자리에 그룹 id 를 싣는다.
// group_add 의 group 은 상위 대분류 id(중분류를 만들 때만). terms_move 는 moves=[{term, from}] 와 대상 group.
// group_reparent 는 group(옮길 분류 id)과 parent(새 상위 대분류 id, 빈 값이면 대분류로)를 싣는다.
export const GROUP_KINDS = ["group_add", "group_rename", "group_delete", "terms_move", "group_reparent"];

// 대기 결정 목록 (시각 순). GET /api/decisions 와 /api/decisions/pending 이 같이 쓴다.
export async function listPending(env) {
  const items = [];
  let cursor;
  do {
    const page = await env.DECISIONS.list({ prefix: PREFIX, cursor });
    for (const k of page.keys) {
      const v = await env.DECISIONS.get(k.name, "json");
      if (v) items.push(v);
    }
    cursor = page.list_complete ? undefined : page.cursor;
  } while (cursor);
  items.sort((a, b) => (a.at < b.at ? -1 : a.at > b.at ? 1 : 0));
  return items;
}
export const MOVES_MAX = 200;
export const GROUP_LABEL_MAX = 20;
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

// ---- 웹 세션: 비밀번호 확인 뒤 브라우저가 열려 있는 동안 유지되는 쿠키
// 값은 "발급시각.서명" 이다. 서명 키는 ADMIN_PASSWORD 라 비밀번호를 바꾸면 기존 세션이 모두 풀린다.
// 쿠키에 만료를 두지 않아 브라우저를 닫으면 사라진다. 서버 쪽에서도 7일이 지나면 받지 않는다.
export const SESSION_COOKIE = "loa_admin";
const SESSION_MAX_MS = 7 * 24 * 60 * 60 * 1000;

async function hmacHex(key, msg) {
  const k = await crypto.subtle.importKey("raw", new TextEncoder().encode(key),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", k, new TextEncoder().encode(msg));
  return [...new Uint8Array(sig)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function issueSession(env) {
  const at = String(Date.now());
  return at + "." + (await hmacHex(env.ADMIN_PASSWORD, "loa-admin." + at));
}

export function sessionCookie(value) {
  // Path=/api: 결정 API 로만 간다. Max-Age 가 없어 브라우저를 닫으면 지워진다.
  return `${SESSION_COOKIE}=${value}; Path=/api; HttpOnly; Secure; SameSite=Strict`;
}

export function clearSessionCookie() {
  return `${SESSION_COOKIE}=; Path=/api; HttpOnly; Secure; SameSite=Strict; Max-Age=0`;
}

function readCookie(request, name) {
  const raw = request.headers.get("cookie") || "";
  for (const part of raw.split(";")) {
    const i = part.indexOf("=");
    if (i > 0 && part.slice(0, i).trim() === name) return part.slice(i + 1).trim();
  }
  return "";
}

export async function checkSession(request, env) {
  const v = readCookie(request, SESSION_COOKIE);
  const dot = v.indexOf(".");
  if (dot <= 0 || !env.ADMIN_PASSWORD) return false;
  const at = v.slice(0, dot);
  const age = Date.now() - Number(at);
  if (!/^\d+$/.test(at) || age < 0 || age > SESSION_MAX_MS) return false;
  return safeEqual(v.slice(dot + 1), await hmacHex(env.ADMIN_PASSWORD, "loa-admin." + at));
}
