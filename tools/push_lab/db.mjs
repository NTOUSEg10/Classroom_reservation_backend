import { PGlite } from "@electric-sql/pglite";
import { PGLiteSocketServer } from "@electric-sql/pglite-socket";
import { btree_gist } from "@electric-sql/pglite/contrib/btree_gist";
import { readFileSync } from "node:fs";
const db = await PGlite.create({ extensions: { btree_gist } });
const exec = async (f) =>
  db.exec(readFileSync("back/supabase/" + f + ".sql", "utf8"));
if (!(await db.query("select to_regclass('public.profiles') as p")).rows[0].p)
  await exec("schema");
if (!(await db.query("select count(*) as c from rooms")).rows[0].c)
  await exec("seed");
const server = new PGLiteSocketServer({
  db,
  host: "127.0.0.1",
  port: 55439,
  maxConnections: 1,
});
await server.start();
console.log("Ready");
async function stop() {
  await server.stop();
  await db.close();
  process.exit(0);
}
process.on("SIGTERM", stop);
process.on("SIGINT", stop);
