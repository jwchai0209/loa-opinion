// GET  /api/decisions  : 로컬이 대기 결정을 받아간다 (X-Sync-Token)
// POST /api/decisions  : 웹이 결정을 보낸다 (세션 쿠키 또는 X-Admin-Password)
import { KINDS, GROUP_KINDS, GROUP_LABEL_MAX, PREFIX, json, checkAdmin, checkSync, checkSession,
  configured } from "../../_shared.js";

export async function onRequestGet({ request, env }) {
  if (!configured(env)) return json({ error: "서버 설정(KV 바인딩, 비밀값)이 없다" }, 503);
  if (!checkSync(request, env)) return json({ error: "unauthorized" }, 401);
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
  return json({ decisions: items });
}

export async function onRequestPost({ request, env }) {
  if (!configured(env)) return json({ error: "서버 설정(KV 바인딩, 비밀값)이 없다" }, 503);
  if (!checkAdmin(request, env) && !(await checkSession(request, env)))
    return json({ error: "unauthorized" }, 401);
  let body;
  try {
    body = await request.json();
  } catch (e) {
    return json({ error: "JSON 이 아니다" }, 400);
  }
  const kind = body && body.kind;
  const term = body && typeof body.term === "string" ? body.term.trim() : "";
  const group = body && typeof body.group === "string" ? body.group.trim() : "";
  if (!KINDS.includes(kind)) return json({ error: "kind 는 " + KINDS.join("/") }, 400);
  if (!term || term.length > 40) return json({ error: "term 은 1~40자" }, 400);
  const isGroup = GROUP_KINDS.includes(kind);
  if ((kind === "group_add" || kind === "group_rename") && term.length > GROUP_LABEL_MAX)
    return json({ error: "그룹 이름은 1~" + GROUP_LABEL_MAX + "자" }, 400);
  const needGroup = kind === "add" || kind === "move" || kind === "group_rename" || kind === "group_delete";
  if (needGroup && (!group || group.length > 40))
    return json({ error: kind + " 는 group 이 필요하다" }, 400);
  const id = crypto.randomUUID();
  const at = new Date().toISOString();
  const rec = { id, kind, term, group: needGroup ? group : "", at };
  if (isGroup) rec.target = "group";
  await env.DECISIONS.put(PREFIX + at + ":" + id, JSON.stringify(rec));
  return json({ ok: true, decision: rec }, 201);
}
