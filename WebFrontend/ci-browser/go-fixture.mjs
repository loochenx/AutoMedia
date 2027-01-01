// Real Go process, disposable storage, loopback only. Never import a NAS .env.
import { spawn } from "node:child_process";
import { once } from "node:events";
import { cp, mkdtemp, mkdir, rm } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { setTimeout as sleep } from "node:timers/promises";

export async function loopbackPort() {
  const server = createServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const { port } = server.address();
  await new Promise((resolve, reject) => server.close(err => err ? reject(err) : resolve()));
  return port;
}

export async function createGoFixture(port) {
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw Error("Invalid fixture port");
  const root = await mkdtemp(join(tmpdir(), "automedia-browser-"));
  const addr = "127.0.0.1:" + port, origin = "http://" + addr;
  const binary = fileURLToPath(new URL("../../dist/automedia", import.meta.url));
  const web = join(root, "web");
  // A concurrent local rebuild must not delete chunks beneath a running shard.
  try { await cp(fileURLToPath(new URL("../dist/", import.meta.url)), web, {recursive:true}); }
  catch (e) { await rm(root, {recursive:true,force:true}); throw e; }
  let child, exited;
  return {
    origin,
    async start() {
      if (child) throw Error("Fixture already started");
      await mkdir(join(root, "media"), { recursive:true });
      child = spawn(binary, [], { cwd: root, stdio: ["ignore", "pipe", "pipe"], env: {
        PATH: process.env.PATH, HOME: root, TMPDIR: root, TZ: "UTC",
        AUTOMEDIA_ADDR: addr, AUTOMEDIA_DATA_DIR: join(root, "data"), AUTOMEDIA_WEB_DIST: web,
        AUTOMEDIA_LOCAL_STRM_ROOT: join(root, "media"), AUTOMEDIA_SHADOW_MODE: "true",
        AUTOMEDIA_ADMIN_USERNAME: "ci-member", AUTOMEDIA_ADMIN_PASSWORD: "ci-browser-fixture-only",
        HTTP_PROXY: "http://127.0.0.1:9", HTTPS_PROXY: "http://127.0.0.1:9", NO_PROXY: "127.0.0.1,localhost",
      }});
      let logs = "", fatal;
      const log = chunk => { logs = (logs + chunk.toString()).slice(-8000); };
      child.stdout.on("data", log); child.stderr.on("data", log);
      child.once("error", err => { fatal = err; });
      exited = new Promise(resolve => child.once("close", resolve));
      for (let n = 0; n < 100; n++) {
        if (fatal || child.exitCode !== null || child.signalCode) throw Error("Fixture startup failed: " + (fatal ?? logs));
        // This line is emitted after THIS process bound the port, not an unrelated listener.
        if (logs.includes("AutoMedia v7 Go runtime starting")) {
          try {
            if ((await fetch(origin + "/readyz", { signal: AbortSignal.timeout(1000) })).ok) return;
          } catch { /* bounded wait for this listener */ }
        }
        await sleep(100);
      }
      throw Error("Fixture did not become ready: " + logs);
    },
    async stop() {
      if (!child) return;
      child.kill("SIGTERM");
      const timeout = setTimeout(() => child?.kill("SIGKILL"), 5000);
      try { await exited; } finally { clearTimeout(timeout); child = undefined; }
    },
    // Test-only: seed known terminal rows after migrations in this fixture's
    // own temporary DB, with the process stopped. No app endpoint or NAS path.
    async seedTerminalJobs(rows) {
      if (child) throw Error("Fixture must be stopped before seeding");
      const { DatabaseSync } = await import("node:sqlite");
      const db = new DatabaseSync(join(root, "data", "runtime.db"));
      try {
        db.exec("BEGIN");
        const insert = db.prepare("INSERT INTO job_run(id,job_kind,status,created_at,updated_at) VALUES(?,?,?,'2027-01-01','2027-01-01')");
        for (const row of rows) {
          if (!["succeeded","failed","cancelled"].includes(row.status)) throw Error("Only terminal history fixture rows are allowed");
          insert.run(row.id,row.kind,row.status);
        }
        db.exec("COMMIT");
      } finally { db.close(); }
    },
    async dispose() {
      await this.stop();
      await rm(root, { recursive:true, force:true });
    },
  };
}
