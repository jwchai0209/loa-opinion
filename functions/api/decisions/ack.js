// POST /api/decisions/ack  {ids:[...], results:{id:"ok"|"failed"}} : 로컬이 적용 완료를 회신한다 (X-Sync-Token)
import { PREFIX, json, checkSync, configured } from "../../_shared.js";

export async function onRequestPost({ request, env }) {
  if (!configured(env)) return json({ error: "서버 설정(KV 바인딩, 비밀값)이 없다" }, 503);
  if (!checkSync(request, env)) return json({ error: "unauthorized" }, 401);
  let body;
  try {
    body = await request.json();
  } catch (e) {
    return json({ error: "JSON 이 아니다" }, 400);
  }
  const ids = Array.isArray(body && body.ids) ? body.ids.filter((x) => typeof x === "string") : [];
  const results = (body && body.results) || {};
  const want = new Set(ids);
  let removed = 0;
  let cursor;
  do {
    const page = await env.DECISIONS.list({ prefix: PREFIX, cursor });
    for (const k of page.keys) {
      const id = k.name.slice(k.name.lastIndexOf(":") + 1);
      if (want.has(id)) {
        await env.DECISIONS.delete(k.name);
        // 적용 기록은 30일만 남긴다
        await env.DECISIONS.put("done:" + id, JSON.stringify({ id, result: results[id] || "ok", at: new Date().toISOString() }),
          { expirationTtl: 60 * 60 * 24 * 30 });
        removed++;
      }
    }
    cursor = page.list_complete ? undefined : page.cursor;
  } while (cursor);
  return json({ ok: true, acked: removed });
}
