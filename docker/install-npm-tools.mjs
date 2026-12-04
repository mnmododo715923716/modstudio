// Build-time installer for the dev image (runs in the builder stage as root).
// Installs the pinned Claude Code CLI, skills CLI and the system MCP server into
// /opt/modstudio/npm via a generated package.json + lockfile, then verifies that
// the integrity hashes recorded by npm match the hashes pinned in config/.
import { execFileSync } from 'node:child_process';
import { mkdirSync, readFileSync, writeFileSync, existsSync, symlinkSync, rmSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { join } from 'node:path';

const root = '/opt/modstudio/npm';
const toolchain = JSON.parse(readFileSync('/build/config/toolchain.json', 'utf8'));
const mcp = JSON.parse(readFileSync('/build/config/mcp.json', 'utf8'));

const deps = {};
const expect = {};
for (const key of ['claude_code', 'skills_cli']) {
  const t = toolchain[key];
  deps[t.package] = t.version;
  expect[t.package] = t.integrity;
}
for (const [name, s] of Object.entries(mcp.servers)) {
  if (s.tarball) {
    const src = join('/build', s.tarball);
    if (!existsSync(src)) throw new Error(`MCP ${name}: tarball ${s.tarball} not found in build context`);
    deps[s.package] = `file:${src}`;
  } else {
    deps[s.package] = s.version;
    expect[s.package] = s.integrity;
  }
}

mkdirSync(root, { recursive: true });
const overrides = toolchain.npm_overrides || {};
const pkg = { name: 'modstudio-agent-tools', private: true, dependencies: deps, ...(Object.keys(overrides).length ? { overrides } : {}) };
writeFileSync(join(root, 'package.json'), JSON.stringify(pkg, null, 2));
// Committed lockfile (config/npm-lock) pins every transitive dependency; use it when the
// top-level set is unchanged, otherwise resolve fresh and ask the admin to refresh the lock.
const lockDir = '/build/config/npm-lock';
let locked = false;
if (existsSync(join(lockDir, 'package.json')) && existsSync(join(lockDir, 'package-lock.json'))) {
  const lockedPkg = JSON.parse(readFileSync(join(lockDir, 'package.json'), 'utf8'));
  locked = JSON.stringify(lockedPkg.dependencies) === JSON.stringify(deps)
    && JSON.stringify(lockedPkg.overrides || {}) === JSON.stringify(overrides);
}
if (locked) {
  writeFileSync(join(root, 'package-lock.json'), readFileSync(join(lockDir, 'package-lock.json')));
  execFileSync('npm', ['ci', '--no-audit', '--no-fund', '--omit=dev', '--include=optional'], { cwd: root, stdio: 'inherit' });
  console.log('installed from committed lockfile config/npm-lock/package-lock.json');
} else {
  execFileSync('npm', ['install', '--no-audit', '--no-fund', '--omit=dev', '--include=optional'], { cwd: root, stdio: 'inherit' });
  console.log('NOTICE: dependency set differs from config/npm-lock; refresh it with scripts/build_images.sh --refresh-lock');
}

const lock = JSON.parse(readFileSync(join(root, 'package-lock.json'), 'utf8'));
for (const [pkg, integrity] of Object.entries(expect)) {
  const entry = lock.packages[`node_modules/${pkg}`];
  if (!entry) throw new Error(`lockfile has no entry for ${pkg}`);
  if (entry.integrity !== integrity) {
    throw new Error(`integrity mismatch for ${pkg}: pinned ${integrity}, installed ${entry.integrity}`);
  }
  console.log(`verified ${pkg}@${entry.version} ${integrity.slice(0, 20)}...`);
}

// Downstream fixes to installed MCP servers (vendor/mcp/<server>/server-*.json, see vendor/README.md): exact
// find/replace edits on files whose SHA-256 is pinned; any mismatch fails the image build.
const sha256 = (text) => createHash('sha256').update(text).digest('hex');
for (const [name, s] of Object.entries(mcp.servers)) {
  if (!s.server_patch) continue;
  const patch = JSON.parse(readFileSync(join('/build', s.server_patch), 'utf8'));
  const pkgDir = join(root, 'node_modules', s.package);
  const installed = JSON.parse(readFileSync(join(pkgDir, 'package.json'), 'utf8')).version;
  if (patch.package !== s.package || patch.version !== installed) {
    throw new Error(`MCP ${name}: patch ${patch.id} is for ${patch.package}@${patch.version}, installed ${s.package}@${installed}`);
  }
  for (const f of patch.files) {
    const path = join(pkgDir, f.file);
    let text = readFileSync(path, 'utf8');
    if (sha256(text) !== f.sha256) throw new Error(`MCP ${name}: ${f.file} sha256 ${sha256(text)} != pinned ${f.sha256}`);
    for (const e of f.edits) {
      const want = e.count ?? 1;
      const got = text.split(e.find).length - 1;
      if (got !== want) throw new Error(`MCP ${name}: ${f.file}: expected ${want} match(es), found ${got}: ${e.find.slice(0, 80)}`);
      text = text.split(e.find).join(e.replace);
    }
    writeFileSync(path, text);
    console.log(`patched ${s.package}/${f.file} (${patch.id}) ${sha256(text).slice(0, 16)}...`);
  }
}

// Expose binaries on a stable bin dir (node_modules/.bin already has them).
const bin = join(root, 'bin');
rmSync(bin, { recursive: true, force: true });
mkdirSync(bin);
for (const name of ['claude', 'skills']) {
  symlinkSync(join(root, 'node_modules/.bin', name), join(bin, name));
}
for (const s of Object.values(mcp.servers)) {
  symlinkSync(join(root, 'node_modules/.bin', s.bin), join(bin, s.bin));
}
console.log('npm tools installed');
