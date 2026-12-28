// GET  /api/decisions  : 로컬이 대기 결정을 받아간다 (X-Sync-Token)
// POST /api/decisions  : 웹이 결정을 보낸다 (세션 쿠키 또는 X-Admin-Password)
import { KINDS, GROUP_KINDS, GROUP_LABEL_MAX, MOVES_MAX, PREFIX, BULK_OPS, BULK_MAX, json, checkAdmin, checkSync,
  checkSession, configured, listPending } from "../../_shared.js";

export async function onRequestGet({ request, env }) {
  if (!configured(env)) return json({ error: "서버 설정(KV 바인딩, 비밀값)이 없다" }, 503);
  if (!checkSync(request, env)) return json({ error: "unauthorized" }, 401);
  return json({ decisions: await listPending(env) });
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
  const isGroup = GROUP_KINDS.includes(kind);
  let moves = null, bulk = null;
  if (kind === "terms_bulk") {
    const raw = Array.isArray(body.terms) ? body.terms : [];
    const terms = raw.filter((t) => typeof t === "string").map((t) => t.trim())
      .filter((t) => t && t.length <= 40);
    if (!terms.length || terms.length !== raw.length || terms.length > BULK_MAX)
      return json({ error: "terms 는 1~" + BULK_MAX + "개, 각 1~40자" }, 400);
    if (!BULK_OPS.includes(body.op)) return json({ error: "op 는 " + BULK_OPS.join("/") }, 400);
    if (body.op !== "delete" && (!group || group.length > 40))
      return json({ error: "terms_bulk 추가, 이동은 group 이 필요하다" }, 400);
    bulk = { op: body.op, terms: [...new Set(terms)] };
  } else if (kind === "terms_move") {
    const raw = Array.isArray(body.moves) ? body.moves : [];
    moves = raw.filter((m) => m && typeof m.term === "string" && typeof m.from === "string")
      .map((m) => ({ term: m.term.trim(), from: m.from.trim() }))
      .filter((m) => m.term && m.term.length <= 40 && m.from && m.from.length <= 40);
    if (!moves.length || moves.length !== raw.length || moves.length > MOVES_MAX)
      return json({ error: "moves 는 1~" + MOVES_MAX + "개, 각 term(1~40자)과 from 이 있어야 한다" }, 400);
  } else if (!term || term.length > 40) {
    return json({ error: "term 은 1~40자" }, 400);
  }
  if ((kind === "group_add" || kind === "group_rename") && term.length > GROUP_LABEL_MAX)
    return json({ error: "그룹 이름은 1~" + GROUP_LABEL_MAX + "자" }, 400);
  const needGroup = ["add", "move", "group_rename", "group_delete", "terms_move", "group_reparent"].includes(kind);
  const parent = body && typeof body.parent === "string" ? body.parent.trim() : "";
  if (kind === "group_reparent" && (parent.length > 40 || parent === group))
    return json({ error: "새 상위 분류가 올바르지 않다" }, 400);
  if (needGroup && (!group || group.length > 40))
    return json({ error: kind + " 는 group 이 필요하다" }, 400);
  if (kind === "group_add" && group.length > 40) return json({ error: "상위 분류 id 가 너무 길다" }, 400);
  const id = crypto.randomUUID();
  const at = new Date().toISOString();
  const keepGroup = needGroup || (kind === "group_add" && group);
  const label = moves ? moves.length + "개 키워드" : bulk ? bulk.terms.length + "개 키워드" : term;
  const rec = { id, kind, term: label, group: keepGroup || (bulk && bulk.op !== "delete") ? group : "", at };
  if (moves) rec.moves = moves;
  if (bulk) { rec.op = bulk.op; rec.terms = bulk.terms; }
  if (kind === "group_add") rec.new_id = "w" + id.replace(/-/g, "").slice(0, 12);
  if (kind === "group_reparent") rec.parent = parent;
  if (isGroup) rec.target = "group";
  await env.DECISIONS.put(PREFIX + at + ":" + id, JSON.stringify(rec));
  return json({ ok: true, decision: rec }, 201);
}
