// 키워드 페이지의 비밀번호 확인.
// GET    /api/decisions/session : 세션 쿠키가 살아 있는지 본다 (200 또는 401)
// POST   /api/decisions/session : {password} 가 맞으면 세션 쿠키를 준다 (200 또는 401)
// DELETE /api/decisions/session : 세션 쿠키를 지운다
import { json, configured, safeEqual, issueSession, sessionCookie, clearSessionCookie,
  checkSession } from "../../_shared.js";

export async function onRequestGet({ request, env }) {
  if (!configured(env)) return json({ error: "서버 설정(KV 바인딩, 비밀값)이 없다" }, 503);
  if (!(await checkSession(request, env))) return json({ error: "unauthorized" }, 401);
  return json({ ok: true });
}

export async function onRequestPost({ request, env }) {
  if (!configured(env)) return json({ error: "서버 설정(KV 바인딩, 비밀값)이 없다" }, 503);
  let body;
  try {
    body = await request.json();
  } catch (e) {
    return json({ error: "JSON 이 아니다" }, 400);
  }
  const pw = body && typeof body.password === "string" ? body.password : "";
  if (!safeEqual(pw, env.ADMIN_PASSWORD || "")) return json({ error: "unauthorized" }, 401);
  const res = json({ ok: true });
  res.headers.append("set-cookie", sessionCookie(await issueSession(env)));
  return res;
}

export async function onRequestDelete() {
  const res = json({ ok: true });
  res.headers.append("set-cookie", clearSessionCookie());
  return res;
}
