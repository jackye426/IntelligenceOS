import { PGlite } from '@electric-sql/pglite';
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import test from 'node:test';

const setup = readFileSync(new URL('../../scripts/personal_x_archive_setup.sql', import.meta.url), 'utf8');
const tables = ['personal_x_accounts', 'personal_x_posts', 'personal_x_metrics'];
const objects = [...tables, 'personal_x_posts_latest'];

for (const legacyDefaults of [false, true]) {
 test(`personal X mirror preserves observations and private grants (${legacyDefaults ? 'legacy broad' : 'no automatic'} defaults)`, async () => {
  const db = new PGlite();
  try {
   await db.exec(`CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role BYPASSRLS;
    GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;`);
   if (legacyDefaults) {
    await db.exec('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO anon, authenticated, service_role;');
   }
   await db.exec(setup);

   for (const table of tables) {
    const {rows} = await db.query('SELECT relrowsecurity FROM pg_class WHERE oid=$1::regclass', [`public.${table}`]);
    assert.equal(rows[0].relrowsecurity, true, `RLS on ${table}`);
   }
   const {rows: viewOptions} = await db.query("SELECT reloptions FROM pg_class WHERE oid='public.personal_x_posts_latest'::regclass");
   assert.ok(viewOptions[0].reloptions.includes('security_invoker=true'));

   for (const object of objects) {
    const allowed = object === 'personal_x_posts_latest' ? ['SELECT'] : ['SELECT', 'INSERT', 'UPDATE'];
    for (const role of ['anon', 'authenticated', 'service_role']) {
     for (const operation of ['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER', 'MAINTAIN']) {
      const {rows} = await db.query('SELECT has_table_privilege($1,$2,$3) AS permitted', [role, `public.${object}`, operation]);
      assert.equal(rows[0].permitted, role === 'service_role' && allowed.includes(operation), `${role} ${operation} ${object}`);
     }
    }
   }

   await db.exec(`SET ROLE service_role;
    INSERT INTO personal_x_accounts VALUES ('swyx','123','page_cap','polled','2026-12-03T17:00:00Z');
    INSERT INTO personal_x_posts VALUES
      ('123','swyx','123','2026-12-01T10:00:00Z','https://x.com/swyx/status/123','Synthetic observed post','original'),
      ('124','swyx','123','2026-12-02T10:00:00Z','https://x.com/swyx/status/124','Synthetic post without metrics','quote');
    INSERT INTO personal_x_metrics VALUES
      ('123','2026-12-02','2026-12-02T17:00:00Z','twitterapi.io','{"likeCount":3}'),
      ('123','2026-12-03','2026-12-03T17:00:00Z','twitterapi.io','{"viewCount":0,"likeCount":4}');
    INSERT INTO personal_x_accounts VALUES ('swyx','123','page_cap','possible_gap','2026-12-02T17:00:00Z')
      ON CONFLICT(handle) DO UPDATE SET checked_at=excluded.checked_at,last_status=excluded.last_status;
    INSERT INTO personal_x_metrics VALUES ('123','2026-12-03','2026-12-03T16:00:00Z','older-source','{"likeCount":2}')
      ON CONFLICT(post_id,day) DO UPDATE SET captured_at=excluded.captured_at,source=excluded.source,public_counts=excluded.public_counts;`);

   const {rows: accounts} = await db.query('SELECT last_status, checked_at::text FROM personal_x_accounts');
   assert.equal(accounts[0].last_status, 'polled');
   assert.match(accounts[0].checked_at, /^2026-12-03 17:00:00/);
   const {rows: posts} = await db.query('SELECT id, metrics_source, public_counts, metrics_captured_at::text, metric_day::text FROM personal_x_posts_latest ORDER BY id');
   assert.deepEqual(posts[0].public_counts, {viewCount: 0, likeCount: 4});
   assert.equal(posts[0].metrics_source, 'twitterapi.io');
   assert.match(posts[0].metrics_captured_at, /^2026-12-03 17:00:00/);
   assert.equal(posts[0].metric_day, '2026-12-03');
   assert.equal(posts[1].public_counts, null);
   assert.equal(posts[1].metrics_source, null);
   assert.equal(posts[1].metrics_captured_at, null);
   assert.equal(posts[1].metric_day, null);
   await assert.rejects(db.query("DELETE FROM personal_x_metrics WHERE post_id='123'"), /permission denied/);
   await db.exec('RESET ROLE');

   for (const role of ['anon', 'authenticated']) {
    await db.exec(`SET ROLE ${role}`);
    for (const object of objects) {
     await assert.rejects(db.query(`SELECT * FROM ${object}`), /permission denied/);
    }
    await assert.rejects(db.query("INSERT INTO personal_x_accounts VALUES ('denied',null,null,'polled',now())"), /permission denied/);
    await db.exec('RESET ROLE');
   }
  } finally {
   await db.close();
  }
 });
}
