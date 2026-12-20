const push = require("web-push"),
  fs = require("node:fs");
const keys = JSON.parse(fs.readFileSync("keys.json", "utf8"));
push.setVapidDetails(
  "mailto:push-test@example.org",
  keys.publicKey,
  keys.privateKey,
);
const { endpoint, auth, p256dh, id, title, body } = JSON.parse(
  fs.readFileSync(0, "utf8"),
);
push
  .sendNotification(
    { endpoint, keys: { auth, p256dh } },
    JSON.stringify({ id, title, body }),
    { TTL: 60, timeout: 1200 },
  )
  .then((r) => console.log(r.statusCode))
  .catch((e) => {
    console.log(e.statusCode || 0);
    process.exitCode = 1;
  });
