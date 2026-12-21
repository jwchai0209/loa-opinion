// GitHub 예약 실행(schedule)이 시작되지 않아, Cloudflare cron 이 매시간 Hourly Run 을
// workflow_dispatch 로 부른다. 토큰은 Worker 비밀값 GH_TOKEN 에만 둔다.
// 정시 실행을 멈추는 스위치는 그대로 저장소 변수 LOA_HOURLY_ENABLED 다
// (워크플로가 source=cron 실행은 그 변수가 true 일 때만 돈다).

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(dispatch(env, event.cron));
  },
};

async function dispatch(env, cron) {
  if (!env.GH_TOKEN) {
    console.error("GH_TOKEN 비밀값이 없다. 호출하지 않는다");
    return;
  }
  const url = `https://api.github.com/repos/${env.GH_REPO}/actions/workflows/${env.GH_WORKFLOW}/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "loa-hourly-dispatch",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: env.GH_REF, inputs: { publish: "true", source: "cron" } }),
  });
  if (res.status !== 204) {
    const body = (await res.text()).slice(0, 500);
    // 던져야 Cloudflare 의 Cron 이벤트 기록에 실패로 남는다
    throw new Error(`workflow_dispatch 실패 ${res.status} (${cron}): ${body}`);
  }
  console.log(`workflow_dispatch 보냄 (${cron})`);
}
