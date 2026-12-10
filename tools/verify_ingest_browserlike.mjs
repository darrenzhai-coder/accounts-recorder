// Lead 复现：用 Node 的 fetch + FormData + Blob（与浏览器同族的 undici 实现）
// 打真实的 /api/ingest，看浏览器式请求是否与手工拼的 multipart 表现不同。
// 用法: cd D:\Desktop\AIWorkArea\jizhang 然后  node tools/verify_ingest_browserlike.mjs 8062
import { readFileSync } from 'node:fs';
import { readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';

const PORT = process.argv[2] || '8062';
const BASE = `http://127.0.0.1:${PORT}`;
const SRC = join(process.cwd(), '26.9');

const files = readdirSync(SRC)
  .filter((n) => /\.(xlsx|csv)$/i.test(n))
  .map((n) => join(SRC, n));
console.log('源文件:', files.map((f) => f.split(/[\\/]/).pop()));

async function show(label, res) {
  const text = await res.text();
  let parsed = null;
  try { parsed = JSON.parse(text); } catch { /* 非 JSON */ }
  const summary = parsed && parsed.summary
    ? `total=${parsed.summary.total} expense=${parsed.summary.expense?.sum}`
    : '';
  console.log(`${label}  → HTTP ${res.status}  ${summary}`);
  if (!res.ok) console.log('   正文:', text.slice(0, 400));
  return parsed;
}

// 1) JSON {"paths":[...]} —— 勾选本地探测项时走这条
const jsonRes = await fetch(`${BASE}/api/ingest`, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ paths: files }),
});
const run = await show('JSON paths（两个文件）', jsonRes);
if (run && run.run_id) {
  const detail = await fetch(`${BASE}/api/run/${run.run_id}?freq=day`);
  const payload = await detail.json();
  console.log(`   GET /api/run/${run.run_id} → HTTP ${detail.status}  txns=${payload.txns ? payload.txns.length : 'n/a'}`);
}

// 2) GET /api/sources 拿到的 path 再回传（完全照前端的 selectedPaths）
const sourcesRes = await fetch(`${BASE}/api/sources`);
const sources = await sourcesRes.json();
console.log(`GET /api/sources → HTTP ${sourcesRes.status}, items=${(sources.items || []).length}`);
const paths = (sources.items || []).map((i) => i.path);
console.log('  items[].path =', paths.map((p) => p.split(/[\\/]/).pop()));
if (paths.length) {
  const r2 = await fetch(`${BASE}/api/ingest`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ paths }),
  });
  await show('JSON（用 /api/sources 的 path）', r2);
}

// 3) 浏览器式 multipart：FormData + Blob + filename
for (const f of files) {
  const buf = readFileSync(f);
  const form = new FormData();
  form.append('files', new Blob([buf]), f.split(/[\\/]/).pop());
  const res = await fetch(`${BASE}/api/ingest`, { method: 'POST', body: form });
  await show(`FormData 单文件 ${f.split(/[\\/]/).pop().slice(0, 24)}`, res);
}

// 4) 浏览器式 multipart：两个文件一起
{
  const form = new FormData();
  for (const f of files) {
    form.append('files', new Blob([readFileSync(f)]), f.split(/[\\/]/).pop());
  }
  const res = await fetch(`${BASE}/api/ingest`, { method: 'POST', body: form });
  await show('FormData 两个文件一起', res);
}

// 5) 侦察：是否 8021 端口真在监听（用户可能开着另一个实例）
try {
  const health = await fetch(`http://127.0.0.1:8021/api/health`);
  console.log(`\n侦察 8021（用户默认端口）→ HTTP ${health.status} ${await health.text()}`);
} catch (e) {
  console.log(`\n侦察 8021 → 无服务（${e.message}）`);
}
