// GET /api/decisions/pending : 웹이 아직 적용 전인 결정을 받아 미리보기로 그린다 (세션 쿠키 또는 X-Admin-Password)
import { json, checkAdmin, checkSession, configured, listPending } from "../../_shared.js";

export async function onRequestGet({ request, env }) {
  if (!configured(env)) return json({ error: "서버 설정(KV 바인딩, 비밀값)이 없다" }, 503);
  if (!checkAdmin(request, env) && !(await checkSession(request, env)))
    return json({ error: "unauthorized" }, 401);
  return json({ decisions: await listPending(env) });
}
