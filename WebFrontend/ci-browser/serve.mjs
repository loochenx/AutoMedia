import { createGoFixture } from "./go-fixture.mjs";

const app = await createGoFixture(Number(process.env.AUTOMEDIA_E2E_PORT || 4173));
let closing = false;
async function close() {
  if (closing) return;
  closing = true;
  await app.dispose();
}
process.once("SIGTERM", close);
process.once("SIGINT", close);
try { await app.start(); } catch (e) { await close(); throw e; }
