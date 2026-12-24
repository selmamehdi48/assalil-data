import { readFile, writeFile } from "node:fs/promises";
import { createSign } from "node:crypto";

const topic = "essalil-new-episodes";
const stateFile = "notification-state.json";
const timeout = () => AbortSignal.timeout(20_000);
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

function newer(candidate, previous) {
  return candidate.published > previous.published ||
    (candidate.published === previous.published && candidate.id > previous.id);
}

async function accessToken(credentials) {
  const now = Math.floor(Date.now() / 1000);
  const encode = value => Buffer.from(JSON.stringify(value)).toString("base64url");
  const header = encode({alg:"RS256",typ:"JWT"});
  const claims = encode({
    iss:credentials.client_email,
    scope:"https://www.googleapis.com/auth/firebase.messaging",
    aud:"https://oauth2.googleapis.com/token",
    iat:now,exp:now+3600,
  });
  const assertion = header+"."+claims;
  const signature = createSign("RSA-SHA256").update(assertion).sign(credentials.private_key,"base64url");
  const response = await fetch("https://oauth2.googleapis.com/token", {
    method:"POST", headers:{"Content-Type":"application/x-www-form-urlencoded"},
    body:new URLSearchParams({grant_type:"urn:ietf:params:oauth:grant-type:jwt-bearer",
      assertion:assertion+"."+signature}), signal:timeout(),
  });
  if (!response.ok) throw Error("FCM authentication HTTP "+response.status);
  const token = (await response.json()).access_token;
  if (!token) throw Error("FCM authentication returned no token");
  return token;
}

// Real episode alerts must be visible even if the app's background handler
// cannot run. Keep data-only messages available for the diagnostic test.
function buildMessage(data, env = process.env) {
  const isTest = data.kind === "notification_test";
  const isEpisode = data.kind === "catalogue_updated";
  const showNotification = isEpisode || (isTest && env.NOTIFY_TEST_MODE !== "data");

  return {
    ...(isTest && env.FCM_TEST_TOKEN ? {token:env.FCM_TEST_TOKEN.trim()} : {topic}),
    data,
    ...(showNotification ? {notification:{
      title:"حلقة جديدة من السليل",
      body:isTest ? "اختبار وصول إشعارات السليل — اختبار النظام" : "حلقة جديدة متاحة الآن للاستماع."
    }} : {}),
    android:{priority:"HIGH",ttl:"86400s",
      ...(showNotification ? {notification:{
        channel_id:"episodes",
        tag:isTest ? "essalil-fcm-test" : "essalil-episode-"+data.episode_id,
        icon:"logo",color:"#014A2C",default_sound:true
      }} : {})}
  };
}

async function send(credentials, data) {
  if (credentials.project_id !== "essalil-notifications" || !credentials.client_email || !credentials.private_key) {
    throw Error("FCM service account must belong to the Essalil Firebase project");
  }
  const token = await accessToken(credentials);
  const response = await fetch("https://fcm.googleapis.com/v1/projects/essalil-notifications/messages:send", {
    method:"POST",headers:{Authorization:"Bearer "+token,"Content-Type":"application/json"},
    body:JSON.stringify({message:buildMessage(data)}),
    signal:timeout(),
  });
  if (!response.ok) throw Error("FCM message HTTP "+response.status);
  console.log("FCM accepted the message for "+(data.kind === "notification_test" && process.env.FCM_TEST_TOKEN ? "the test device" : topic));
}

async function waitForProduction(head) {
  for (let attempt = 0; attempt < 15; attempt++) {
    try {
      const response = await fetch("https://assalil-data.pages.dev/latest.json", {
        headers:{"Cache-Control":"no-cache"},signal:timeout(),
      });
      if (response.ok) {
        const live = await response.json();
        if (live.id === head.id && live.catalogue_version === head.catalogue_version &&
            live.status === "available") return;
      }
    } catch {
      // The Pages deployment may still be propagating.
    }
    if (attempt < 14) await sleep(15_000);
  }
  throw Error("New catalogue did not reach production before the notification deadline");
}

async function main() {
  const test = process.env.NOTIFY_TEST === "true";
  const raw = process.env.FCM_SERVICE_ACCOUNT;
  if (!raw) {
    if (test) throw Error("Missing FCM_SERVICE_ACCOUNT GitHub secret");
    console.log("FCM credentials not configured; WorkManager fallback stays active");
    return;
  }
  let credentials;
  try { credentials = JSON.parse(raw); }
  catch { throw Error("FCM service account secret is not valid JSON"); }
  if (test) {
    await send(credentials,{kind:"notification_test"});
    return;
  }
  const head = JSON.parse(await readFile("public/latest.json","utf8"));
  const previous = JSON.parse(await readFile(stateFile,"utf8"));
  if (head.status !== "available" || !Number.isSafeInteger(head.id) || !newer(head,previous)) {
    console.log("No new playable episode to notify");
    return;
  }
  await waitForProduction(head);
  await send(credentials,{kind:"catalogue_updated",episode_id:String(head.id),published:head.published});
  await writeFile(stateFile,JSON.stringify({id:head.id,published:head.published},null,2)+"\n");
}
main().catch(error => {
  console.error(error.message);
  process.exitCode=1;
});
