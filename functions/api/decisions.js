// 키워드 결정 API. 결정은 KV(바인딩 DECISIONS)에 쌓이고, 로컬 실행이 받아 적용한 뒤 삭제한다.
// POST  쓰기(비밀번호 X-Write-Password = 비밀값 WRITE_PASSWORD)
// GET   대기 결정 목록 (토큰 X-Sync-Token = 비밀값 SYNC_TOKEN)
// PUT   적용 완료 회신 {ids:[...]} (같은 토큰)
const KINDS = ["add", "move", "delete", "remove"];
const NEEDS_GROUP = ["add", "move"];
const ID_RE = /^[0-9a-f-]{36}$/;
const MAX_PENDING = 500;

const reply = (body, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: {"content-type": "application/json; charset=utf-8", "cache-control": "no-store"},
});

// 해시 후 비교해 길이와 시간 차이로 새지 않게 한다. 비밀값이 비어 있으면 항상 거부한다.
async function same(given, secret) {
  if (!given || !secret) return false;
  const enc = new TextEncoder();
  const [a, b] = await Promise.all([given, secret].map(
    s => crypto.subtle.digest("SHA-256", enc.encode(s)).then(x => new Uint8Array(x))));
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

const clean = (v, max) => typeof v === "string" && v.trim().length > 0 && v.length <= max
  && !/[\u0000-\u001f]/.test(v) ? v.trim() : null;

export async function onRequest({request, env}) {
  const kv = env.DECISIONS;
  if (!kv) return reply({error: "KV 바인딩 DECISIONS 가 없다"}, 500);
  const h = name => request.headers.get(name);

  if (request.method === "POST") {
    if (!await same(h("x-write-password"), env.WRITE_PASSWORD)) return reply({error: "비밀번호가 틀렸다"}, 401);
    let body;
    try { body = await request.json(); } catch { return reply({error: "JSON 이 아니다"}, 400); }
    const kind = body.kind, term = clean(body.term, 40);
    const group = NEEDS_GROUP.includes(kind) ? clean(body.group, 40) : "";
    if (!KINDS.includes(kind) || !term || group === null) return reply({error: "kind, term, group 이 올바르지 않다"}, 400);
    if ((await kv.list({prefix: "d:", limit: MAX_PENDING})).keys.length >= MAX_PENDING)
      return reply({error: "대기 결정이 너무 많다. 로컬 실행으로 먼저 비운다"}, 429);
    const d = {id: crypto.randomUUID(), kind, term, group, at: new Date().toISOString()};
    await kv.put("d:" + d.id, "1", {metadata: d});  // 메타데이터로 두면 목록 한 번에 읽힌다
    return reply({id: d.id}, 201);
  }

  if (request.method === "GET" || request.method === "PUT") {
    if (!await same(h("x-sync-token"), env.SYNC_TOKEN)) return reply({error: "토큰이 틀렸다"}, 401);
    if (request.method === "GET") {
      const {keys} = await kv.list({prefix: "d:", limit: MAX_PENDING});
      return reply({decisions: keys.map(k => k.metadata).filter(Boolean)});
    }
    let body;
    try { body = await request.json(); } catch { return reply({error: "JSON 이 아니다"}, 400); }
    const ids = (Array.isArray(body.ids) ? body.ids : []).filter(i => typeof i === "string" && ID_RE.test(i));
    await Promise.all(ids.map(i => kv.delete("d:" + i)));
    return reply({deleted: ids.length});
  }

  return reply({error: "허용하지 않는 메서드"}, 405);
}
