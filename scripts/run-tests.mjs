import { execFileSync, spawn } from 'node:child_process';
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import assert from 'node:assert/strict';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import vm from 'node:vm';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, '..');

let passed = 0;
let failed = 0;

function runTest(name, fn) {
  return (async () => {
    try {
      await fn();
      console.log(`✓ ${name}`);
      passed++;
    } catch (err) {
      console.error(`✗ ${name}`);
      console.error(err);
      failed++;
    }
  })();
}

async function main() {
  console.log('Running Watchdog Antigravity Test Suite...\n');

  function loadPanelBundleCode() {
    const vmCode = fs.readFileSync(path.join(rootDir, 'sidecars/panel/view-model.js'), 'utf8').replace(/^export\s+/gm, '');
    const appCode = fs.readFileSync(path.join(rootDir, 'sidecars/panel/app.js'), 'utf8');
    return `${vmCode}\n${appCode}`;
  }

  // =========================================================================
  // 1. View-Model Unit Tests (sidecars/panel/view-model.js)
  // =========================================================================
  await runTest('sidecars/panel/view-model.js: selectActiveRepo, normalizeWsUri, auditAction, jobView, helpers', async () => {
    const vmUrl = pathToFileURL(path.join(rootDir, 'sidecars/panel/view-model.js')).href;
    const vmodel = await import(vmUrl);

    // selectActiveRepo
    assert.equal(vmodel.selectActiveRepo({ activeRepos: [], jobs: [] }), null);
    const parentWsTest = vmodel.selectActiveRepo(
      {
        activeRepos: [
          { repoPath: '/Users/test/other-repo', repoName: 'other-repo' },
          { repoPath: '/Users/test/#KdG/AI Sandbox/antigravity-watchdog', repoName: 'antigravity-watchdog' },
        ],
        jobs: [],
      },
      { workspaceUris: ['file:///Users/test/%23KdG/AI%20Sandbox'] }
    );
    assert.equal(parentWsTest?.repoName, 'antigravity-watchdog');

    // normalizeWsUri (including lowercase Windows drive letters)
    assert.equal(vmodel.normalizeWsUri('file:///Users/sefa/%23KdG/Sandbox/'), '/Users/sefa/#KdG/Sandbox');
    assert.equal(vmodel.normalizeWsUri('file:///C:/Users/test/workspace/'), 'C:/Users/test/workspace');
    assert.equal(vmodel.normalizeWsUri('file:///c%3A/Users/test/workspace/'), 'C:/Users/test/workspace');
    assert.equal(vmodel.normalizeWsUri('/plain/path/with/trailing/slash///'), '/plain/path/with/trailing/slash');
    assert.equal(vmodel.normalizeWsUri(''), '');

    // auditAction
    const actionNone = vmodel.auditAction({ activeRepos: [], jobs: [] }, null);
    assert.equal(actionNone.kind, 'none');
    assert.equal(actionNone.disabled, true);

    // sameRepo empty guard
    const jobA = { id: '1', repo_path: '' };
    const repoA = { repoPath: '/data/repoA' };
    const actionEmptyRepo = vmodel.auditAction({ jobs: [jobA] }, repoA);
    assert.equal(actionEmptyRepo.matchingJob, null);

    // [skip-watchdog] manual review override
    const skipRepo = {
      repoPath: '/data/repoB',
      head: { sha: 'abcdef1234567890', shortSha: 'abcdef1', subject: 'docs: update [skip-watchdog]' },
    };
    const skipAction = vmodel.auditAction({ jobs: [] }, skipRepo);
    assert.equal(skipAction.isAuditSkipped, true);
    assert.equal(skipAction.isAppliedFix, false);
    assert.equal(skipAction.kind, 'audit');
    assert.equal(skipAction.disabled, false);
    assert.ok(skipAction.label.includes('Run Review'));

    // jobView
    const jv = vmodel.jobView({ id: '1', short_sha: 'abc1234', status: 'completed', verdict: 'FIXED_ON_BRANCH', fixes_committed: true });
    assert.equal(jv.hasFixToApply, true);
    assert.deepEqual(jv.badge, { kind: 'fix', label: 'Ready' });

    const jvPass = vmodel.jobView({ id: '2', short_sha: 'def5678', status: 'completed', verdict: 'PASS' });
    assert.equal(jvPass.isPassed, true);
    assert.equal(jvPass.badge, null);

    const jvNeeds = vmodel.jobView({ id: '3', short_sha: 'ghi9012', status: 'completed', verdict: 'NEEDS_ATTENTION' });
    assert.deepEqual(jvNeeds.badge, { kind: 'warn', label: 'Issues' });

    const jvQueuedWithReport = vmodel.jobView({ id: '4', short_sha: 'jkl3456', status: 'queued', verdict: 'PENDING', report_path: '/tmp/future-report.md' });
    assert.equal(jvQueuedWithReport.hasReport, false, 'jobView must not expose report button before completion');

    // stripEmojis & timeAgo
    assert.equal(vmodel.stripEmojis('🚀 Ship it! ✨'), 'Ship it!');
    assert.equal(vmodel.timeAgo('invalid-date'), '');
    assert.equal(vmodel.timeAgo(new Date(Date.now() - 120_000).toISOString()), '2m ago');

    // partitionJobs
    const parts = vmodel.partitionJobs({ jobs: [{ id: 'a', short_sha: '1', archived: false }, { id: 'b', short_sha: '2', archived: true }] });
    assert.equal(parts.recent.length, 1);
    assert.equal(parts.archived.length, 1);

    // pathsOverlap boundary checks
    assert.equal(vmodel.pathsOverlap('/work/app', '/work/app-v2'), false);
    assert.equal(vmodel.pathsOverlap('/work/app', '/work/app/sub'), true);
    assert.equal(vmodel.pathsOverlap('/work/app/', '/work/app'), true);

    // Single source of truth: view-model.js is inlined ahead of app.js by main.mjs, not duplicated in app.js
    const appSrc = fs.readFileSync(path.join(rootDir, 'sidecars/panel/app.js'), 'utf8');
    const mainSrc = fs.readFileSync(path.join(rootDir, 'sidecars/panel/main.mjs'), 'utf8');
    assert.ok(!/(?:^|\n)function\s+selectActiveRepo\b/.test(appSrc), 'app.js must not duplicate selectActiveRepo from view-model.js');
    assert.ok(!/(?:^|\n)function\s+auditAction\b/.test(appSrc), 'app.js must not duplicate auditAction from view-model.js');
    assert.ok(!/const\s+SKIP_TAGS\s*=/.test(appSrc), 'app.js must not duplicate SKIP_TAGS from view-model.js');
    assert.ok(mainSrc.includes("readLocal('view-model.js')") && mainSrc.includes("readLocal('app.js')"), 'main.mjs must inline view-model.js ahead of app.js');
  });

  // =========================================================================
  // 2. Panel DOM Structure & Syntax Verification
  // =========================================================================
  await runTest('sidecars/panel: index.html markup integrity and JS syntax validation', async () => {
    const indexHtml = fs.readFileSync(path.join(rootDir, 'sidecars/panel/index.html'), 'utf8');

    // Classic script tag for /app.js so Antigravity sidecar-gateway preserves cookies
    assert.ok(!/<script\s+type="module"\s+src="\/app\.js/.test(indexHtml), 'index.html must use classic script tag for /app.js');
    assert.ok(/id="btn-refresh-goal"/.test(indexHtml), 'index.html must include #btn-refresh-goal');
    assert.ok(/id="goal-text"/.test(indexHtml), 'index.html must include #goal-text');
    assert.ok(/id="proposals-list"/.test(indexHtml), 'index.html must include #proposals-list');
    assert.ok(/id="btn-run-audit"/.test(indexHtml), 'index.html must include #btn-run-audit');

    // Verify syntax of panel files
    execFileSync(process.execPath, ['--check', path.join(rootDir, 'sidecars/panel/app.js')]);
    execFileSync(process.execPath, ['--check', path.join(rootDir, 'sidecars/panel/main.mjs')]);
    execFileSync(process.execPath, ['--check', path.join(rootDir, 'sidecars/panel/view-model.js')]);
    execFileSync(process.execPath, ['--check', path.join(rootDir, 'sidecars/panel/standalone_sdk.mjs')]);
  });

  // =========================================================================
  // 3. Standalone SDK Security & Route Dispatching (standalone_sdk.mjs)
  // =========================================================================
  await runTest('sidecars/panel/standalone_sdk.mjs: token issuance, loopback protection, 401 unauthenticated guard', async () => {
    const sdkUrl = pathToFileURL(path.join(rootDir, 'sidecars/panel/standalone_sdk.mjs')).href;
    const { SidecarApp } = await import(sdkUrl);
    const prevEnvToken = process.env.WATCHDOG_PANEL_TOKEN;
    const expectedToken = 'standalone-sdk-test-token';
    process.env.WATCHDOG_PANEL_TOKEN = expectedToken;
    const testApp = new SidecarApp();
    testApp.page('/', () => '<html><body>Antigravity Panel</body></html>');
    testApp.api('/api/test-secure', () => ({ ok: true }));
    testApp.api('/api/dashboard', () => ({ ok: true, activeRepos: [] }));
    testApp.api('/api/sync', () => ({ ok: true }));
    testApp.api('/api/sync', () => ({ ok: true }), 'GET');
    testApp.api('/api/git-state', () => ({ ok: true }));
    testApp.api('/api/git-state', () => ({ ok: true }), 'GET');
    const testServer = await testApp.run();
    const testPort = testServer.address().port;

    try {
      // 1. GET / without valid ?token= must NOT leak sidecar_token cookie
      const getNoToken = await fetch(`http://127.0.0.1:${testPort}/`);
      assert.equal(getNoToken.status, 200);
      assert.equal(getNoToken.headers.get('set-cookie') || '', '', 'GET / without ?token= must not issue sidecar_token cookie');

      const getWrongToken = await fetch(`http://127.0.0.1:${testPort}/?token=wrong`);
      assert.equal(getWrongToken.status, 200);
      assert.equal(getWrongToken.headers.get('set-cookie') || '', '', 'GET / with wrong ?token= must not issue sidecar_token cookie');

      const getValidToken = await fetch(`http://127.0.0.1:${testPort}/?token=${expectedToken}`);
      assert.equal(getValidToken.status, 200);
      const setCookie = getValidToken.headers.get('set-cookie') || '';
      assert.ok(setCookie.includes(`sidecar_token=${expectedToken}`), 'GET / with valid ?token= must issue sidecar_token cookie');
      const tokenMatch = setCookie.match(/sidecar_token=([^;]+)/);
      const cookieToken = tokenMatch ? tokenMatch[1] : null;
      assert.equal(cookieToken, expectedToken, 'sidecar_token cookie value must match token');

      // 1b. Mutating /api/sync and /api/git-state require token on both GET and POST
      for (const route of ['/api/sync', '/api/git-state']) {
        for (const method of ['GET', 'POST']) {
          const unauthRes = await fetch(`http://127.0.0.1:${testPort}${route}`, {
            method,
            headers: method === 'POST' ? { 'Content-Type': 'application/json' } : {},
            body: method === 'POST' ? '{}' : undefined,
          });
          assert.equal(unauthRes.status, 401, `${method} ${route} without token must return 401`);
          const authRes = await fetch(`http://127.0.0.1:${testPort}${route}`, {
            method,
            headers: {
              ...(method === 'POST' ? { 'Content-Type': 'application/json' } : {}),
              'x-sidecar-token': cookieToken,
            },
            body: method === 'POST' ? '{}' : undefined,
          });
          assert.equal(authRes.status, 200, `${method} ${route} with valid token must return 200`);
        }
      }

      // 2. Safe read endpoint /api/dashboard allowed without token
      const dashRes = await fetch(`http://127.0.0.1:${testPort}/api/dashboard`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      assert.equal(dashRes.status, 200);

      // 3. Mutating endpoint without token returns 401
      const mutResNoToken = await fetch(`http://127.0.0.1:${testPort}/api/test-secure`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      assert.equal(mutResNoToken.status, 401);

      // 4. Mutating endpoint with valid cookie token succeeds (200)
      const mutResCookie = await fetch(`http://127.0.0.1:${testPort}/api/test-secure`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Cookie': `sidecar_token=${cookieToken}`,
        },
        body: JSON.stringify({}),
      });
      assert.equal(mutResCookie.status, 200);

      // 5. Mutating endpoint with valid header token succeeds (200)
      const mutResHeader = await fetch(`http://127.0.0.1:${testPort}/api/test-secure`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'x-sidecar-token': cookieToken,
        },
        body: JSON.stringify({}),
      });
      assert.equal(mutResHeader.status, 200);

      // 6. /api/open-file is not a safe endpoint, requires auth token
      testApp.api('/api/open-file', () => ({ ok: true }));
      const openResNoToken = await fetch(`http://127.0.0.1:${testPort}/api/open-file`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      assert.equal(openResNoToken.status, 401, '/api/open-file must require token authentication');

      // 7. Non-loopback Host header returns 401 (preventing DNS rebinding)
      for (const badHost of ['attacker.com', 'localhost.attacker.com', '127.0.0.1.attacker.com', 'attacker.com:60242']) {
        const rebindStatus = await new Promise((resolve, reject) => {
          const req = http.request({
            hostname: '127.0.0.1',
            port: testPort,
            path: '/api/dashboard',
            method: 'POST',
            headers: {
              'Host': badHost,
              'Content-Type': 'application/json',
              'x-sidecar-token': cookieToken,
            },
          }, (res) => {
            resolve(res.statusCode);
          });
          req.on('error', reject);
          req.end(JSON.stringify({}));
        });
        assert.equal(rebindStatus, 401, `Non-loopback Host header (${badHost}) must be rejected with 401`);
      }

      // 8. Valid cookie succeeds even when stale x-sidecar-token header is present
      const mutResStaleHeaderWithCookie = await fetch(`http://127.0.0.1:${testPort}/api/test-secure`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'x-sidecar-token': 'stale-token',
          'Cookie': `sidecar_token=${cookieToken}`,
        },
        body: JSON.stringify({}),
      });
      assert.equal(mutResStaleHeaderWithCookie.status, 200, 'Valid cookie must authorize even alongside stale header token');

      // 9. Malformed JSON body returns 400
      const badJsonRes = await fetch(`http://127.0.0.1:${testPort}/api/test-secure`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'x-sidecar-token': cookieToken,
        },
        body: '{bad json',
      });
      assert.equal(badJsonRes.status, 400, 'Malformed JSON body must return 400');

      // 10. Cross-origin Origin header & mismatched localhost port rejected with 403
      const corsEvilRes = await fetch(`http://127.0.0.1:${testPort}/api/dashboard`, {
        method: 'GET',
        headers: { 'Origin': 'http://evil.example' },
      });
      assert.equal(corsEvilRes.status, 403, 'Cross-origin Origin header must be rejected with 403');

      const corsWrongPortRes = await fetch(`http://127.0.0.1:${testPort}/api/dashboard`, {
        method: 'GET',
        headers: { 'Origin': 'http://127.0.0.1:3000' },
      });
      assert.equal(corsWrongPortRes.status, 403, 'Mismatched localhost Origin port must be rejected with 403');

      const corsSamePortRes = await fetch(`http://127.0.0.1:${testPort}/api/dashboard`, {
        method: 'POST',
        headers: { 'Origin': `http://127.0.0.1:${testPort}`, 'Content-Type': 'application/json' },
        body: '{}',
      });
      assert.equal(corsSamePortRes.status, 200, 'Matching localhost Origin port must be allowed');

      const sameSiteFetchRes = await fetch(`http://127.0.0.1:${testPort}/api/dashboard`, {
        method: 'POST',
        headers: { 'Sec-Fetch-Site': 'same-site', 'Content-Type': 'application/json' },
        body: '{}',
      });
      assert.equal(sameSiteFetchRes.status, 403, 'Sec-Fetch-Site: same-site must be rejected with 403');

      // 11. Non-application/json POST with body rejected with 415
      const textPostRes = await fetch(`http://127.0.0.1:${testPort}/api/test-secure`, {
        method: 'POST',
        headers: {
          'Content-Type': 'text/plain',
          'x-sidecar-token': cookieToken,
        },
        body: JSON.stringify({}),
      });
      assert.equal(textPostRes.status, 415, 'Non-application/json POST body must return 415');
    } finally {
      if (prevEnvToken === undefined) {
        delete process.env.WATCHDOG_PANEL_TOKEN;
      } else {
        process.env.WATCHDOG_PANEL_TOKEN = prevEnvToken;
      }
      testServer.close();
    }
  });

  // =========================================================================
  // 4. Host Bridge Logic in main.mjs (Process Spawn, Atomics.wait, State Lock)
  // =========================================================================
  await runTest('sidecars/panel/main.mjs: cross-platform file opening, Atomics.wait sleep, PID lock safety', async () => {
    const mainMjsRaw = fs.readFileSync(path.join(rootDir, 'sidecars/panel/main.mjs'), 'utf8');

    // Cross-platform open-file spawn logic
    assert.ok(mainMjsRaw.includes("process.platform === 'win32'"), 'main.mjs must check win32');
    assert.ok(mainMjsRaw.includes("child.on('error', () => {})"));
    assert.ok(mainMjsRaw.includes("child.unref()"));
    assert.ok(mainMjsRaw.includes("DANGEROUS_OPEN_EXTENSIONS"), 'main.mjs must define dangerous extensions list');
    assert.ok(mainMjsRaw.includes("isPathInside"), 'main.mjs must check workspace confinement');
    assert.ok(mainMjsRaw.includes("Timed out waiting for state lock:"), 'saveStatePatch must throw explicit timeout error');
    assert.ok(mainMjsRaw.includes("async function runGit"), 'main.mjs must declare runGit as async');
    assert.ok(mainMjsRaw.includes("async function runPythonCtl"), 'main.mjs must declare runPythonCtl as async');
    assert.ok(!mainMjsRaw.includes("normResolved.includes('/.antigravity/')"), 'main.mjs must not use loose substring matching for .antigravity');
    assert.ok(mainMjsRaw.includes("isPathInside(WATCHDOG_DIR, resolved)"), 'isAllowedArtifactPath must anchor to WATCHDOG_DIR');
    assert.ok(mainMjsRaw.includes("join(root, '.antigravity')"), 'isAllowedArtifactPath must anchor to active workspace .antigravity');

    // Non-busy wait using Atomics.wait
    assert.ok(!mainMjsRaw.includes('while (Date.now() - start <'), 'main.mjs must not contain synchronous busy-wait spin loops');
    assert.ok(mainMjsRaw.includes('Atomics.wait(sleepBuffer, 0, 0, ms)'), 'main.mjs must use Atomics.wait for sleep');
    assert.ok(mainMjsRaw.includes('syncSleep(25)'), 'saveStatePatch must use syncSleep(25)');
    assert.ok(mainMjsRaw.includes('syncSleep(20)'), 'saveStatePatch must use syncSleep(20)');
    assert.ok(mainMjsRaw.includes('syncSleep(15)'), 'loadState must use syncSleep(15)');

    // Actual Atomics.wait execution check
    const sleepBuffer = new Int32Array(new SharedArrayBuffer(4));
    const t0 = Date.now();
    Atomics.wait(sleepBuffer, 0, 0, 25);
    const elapsed = Date.now() - t0;
    assert.ok(elapsed >= 15, `Atomics.wait must pause execution without spin-waiting (elapsed: ${elapsed}ms)`);

    // Lock file PID recording and verification
    assert.ok(mainMjsRaw.includes("writeFileSync(join(lockDir, 'pid'), String(process.pid), 'utf8')"));
    assert.ok(mainMjsRaw.includes('process.kill(pid, 0)'));
    assert.ok(mainMjsRaw.includes("rmSync(lockDir, { recursive: true, force: true })"));

    // Ensure host in api/health is strictly 'antigravity'
    assert.ok(mainMjsRaw.includes("host: 'antigravity'"), 'api/health must report host as antigravity');

    // Functional verification of isPathInside and symlink escape prevention
    const tmpTestDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wd-test-conf-'));
    try {
      const insideFile = path.join(tmpTestDir, 'safe.txt');
      fs.writeFileSync(insideFile, 'safe');
      const outsideFile = path.join(os.tmpdir(), `outside-target-${Date.now()}.txt`);
      fs.writeFileSync(outsideFile, 'secret');

      const symlinkToOutside = path.join(tmpTestDir, 'sym-outside.txt');
      const symlinkToInside = path.join(tmpTestDir, 'sym-inside.txt');
      try {
        fs.symlinkSync(outsideFile, symlinkToOutside);
        fs.symlinkSync(insideFile, symlinkToInside);
      } catch {}

      const isPathInsideMatch = mainMjsRaw.match(/function getRealPath[\s\S]*?function isPathInside\([^)]*\)\s*\{[\s\S]*?\n\}/);
      assert.ok(isPathInsideMatch, 'isPathInside function must be extractable from main.mjs');
      const testIsPathInside = new Function('resolve', 'relative', 'isAbsolute', 'existsSync', 'realpathSync', `
        ${isPathInsideMatch[0]}
        return isPathInside;
      `)(path.resolve, path.relative, path.isAbsolute, fs.existsSync, fs.realpathSync);

      assert.equal(testIsPathInside(tmpTestDir, insideFile), true, 'Direct child file must be inside');
      assert.equal(testIsPathInside(tmpTestDir, outsideFile), false, 'Outside file must not be inside');
      if (fs.existsSync(symlinkToOutside)) {
        assert.equal(testIsPathInside(tmpTestDir, symlinkToOutside), false, 'Symlink pointing outside workspace must NOT be considered inside');
        assert.equal(testIsPathInside(tmpTestDir, symlinkToInside), true, 'Symlink pointing inside workspace must be considered inside');
      }
      fs.rmSync(outsideFile, { force: true });
    } finally {
      fs.rmSync(tmpTestDir, { recursive: true, force: true });
    }

    // Functional verification of isAllowedArtifactPath
    const isAllowedMatch = mainMjsRaw.match(/function isAllowedArtifactPath\([^)]*\)\s*\{[\s\S]*?\n\}/);
    assert.ok(isAllowedMatch, 'isAllowedArtifactPath function must be extractable from main.mjs');
    const mockWatchdogDir = path.join(os.tmpdir(), 'watchdog-mock');
    const mockWorkspace = path.join(os.tmpdir(), 'ws-mock');
    const testIsAllowedArtifactPath = new Function('resolve', 'join', 'isPathInside', 'getActiveWorkspacePaths', 'WATCHDOG_DIR', `
      ${isAllowedMatch[0]}
      return isAllowedArtifactPath;
    `)(path.resolve, path.join, (parent, target) => {
      const rel = path.relative(path.resolve(parent), path.resolve(target));
      return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
    }, () => [mockWorkspace], mockWatchdogDir);

    assert.equal(testIsAllowedArtifactPath(path.join(mockWatchdogDir, 'report.md')), true, 'WATCHDOG_DIR .md must be allowed');
    assert.equal(testIsAllowedArtifactPath(path.join(mockWorkspace, '.antigravity', 'plan.json')), true, 'Workspace .antigravity .json must be allowed');
    assert.equal(testIsAllowedArtifactPath(path.join(mockWorkspace, 'src', 'fake.md')), false, 'Workspace outside .antigravity must be disallowed');
    assert.equal(testIsAllowedArtifactPath('/arbitrary/path/with/.antigravity/fake.md'), false, 'Arbitrary path with .antigravity substring must be disallowed');
    assert.equal(testIsAllowedArtifactPath(path.join(mockWorkspace, '.antigravity', 'evil.sh')), false, 'Non-md/json must be disallowed');
    assert.equal(testIsAllowedArtifactPath(path.join(mockWatchdogDir, 'ls_env.json')), false, 'ls_env.json must be disallowed');
    assert.equal(testIsAllowedArtifactPath(path.join(mockWatchdogDir, 'state.json')), false, 'state.json must be disallowed');
    assert.equal(testIsAllowedArtifactPath(path.join(mockWatchdogDir, 'worktrees', 'repo-abc', 'credentials.json')), false, 'worktree JSON files must be disallowed');
    assert.equal(testIsAllowedArtifactPath(path.join(mockWatchdogDir, 'worktrees', 'repo-abc', 'README.md')), false, 'worktree Markdown files must be disallowed');
    assert.equal(testIsAllowedArtifactPath(path.join(mockWatchdogDir, 'logs', 'agent.json')), false, 'log files must be disallowed');

    const isWorktreeMatch = mainMjsRaw.match(/function isWatchdogWorktreePath\([^)]*\)\s*\{[\s\S]*?\n\}/);
    assert.ok(isWorktreeMatch, 'isWatchdogWorktreePath must be extractable from main.mjs');
    const testIsWatchdogWorktreePath = new Function(`${isWorktreeMatch[0]}; return isWatchdogWorktreePath;`)();
    assert.equal(testIsWatchdogWorktreePath('C:\\Users\\dev\\.gemini\\antigravity\\watchdog\\worktrees\\repo-abc'), true, 'Windows backslash watchdog worktree path must be detected');
    assert.equal(testIsWatchdogWorktreePath('C:\\Users\\dev\\.gemini\\antigravity\\.antigravity\\worktrees\\repo-abc'), true, 'Windows backslash .antigravity worktree path must be detected');
    assert.equal(testIsWatchdogWorktreePath('/Users/dev/project/my-app'), false, 'Normal repo path must not match worktree check');

    // Verify Fix 12 idle reconciliation predicates skip spawning Python when nothing is active
    const reconcilePredsMatch = mainMjsRaw.match(/function needsJobReconcile[\s\S]*?function needsSynthesisReconcile\([^)]*\)\s*\{[\s\S]*?\n\}/);
    assert.ok(reconcilePredsMatch, 'needsJobReconcile/needsExecutionReconcile/needsSynthesisReconcile must be extractable from main.mjs');
    const { needsJobReconcile, needsExecutionReconcile, needsSynthesisReconcile } = new Function(
      'existsSync', 'readFileSync',
      `${reconcilePredsMatch[0]}; return { needsJobReconcile, needsExecutionReconcile, needsSynthesisReconcile };`
    )(fs.existsSync, fs.readFileSync);

    const recTmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wd-rec-pred-'));
    try {
      assert.equal(needsJobReconcile({ jobs: [{ status: 'completed', verdict: 'PASS' }], active_watchdog_conversations: [] }), false);
      assert.equal(needsJobReconcile({ jobs: [{ status: 'running' }] }), true);
      assert.equal(needsJobReconcile({ jobs: [{ status: 'completed', verdict: 'FIXED_ON_BRANCH', fixes_committed: false, fixes_applied: false }] }), true);

      const execIdle = path.join(recTmp, 'exec-idle.json');
      const execRun = path.join(recTmp, 'exec-run.json');
      const synthIdle = path.join(recTmp, 'synth-idle.json');
      const synthRun = path.join(recTmp, 'synth-run.json');
      fs.writeFileSync(execIdle, JSON.stringify({ executions: { p1: { status: 'completed' } } }));
      fs.writeFileSync(execRun, JSON.stringify({ executions: { p1: { status: 'running' } } }));
      fs.writeFileSync(synthIdle, JSON.stringify({ status: 'ready' }));
      fs.writeFileSync(synthRun, JSON.stringify({ status: 'synthesizing' }));

      assert.equal(needsExecutionReconcile(execIdle), false);
      assert.equal(needsExecutionReconcile(execRun), true);
      assert.equal(needsExecutionReconcile(path.join(recTmp, 'missing.json')), false);
      assert.equal(needsSynthesisReconcile(synthIdle), false);
      assert.equal(needsSynthesisReconcile(synthRun), true);
      assert.equal(needsSynthesisReconcile(path.join(recTmp, 'missing-synth.json')), false);
    } finally {
      fs.rmSync(recTmp, { recursive: true, force: true });
    }
  });

  // =========================================================================
  // 5. Frontend Panel app.js Runtime Simulation in VM Sandbox
  // =========================================================================
  await runTest('sidecars/panel/app.js: DOM synchronization, debounce guard, alreadyRunning mutex, AgentAPI response unwrap', async () => {
    const appJsCode = loadPanelBundleCode();

    const elements = new Map();
    function createMockElement(id) {
      const el = {
        id,
        textContent: '',
        value: '',
        title: '',
        hidden: false,
        disabled: false,
        classList: {
          classes: new Set(),
          add(c) { this.classes.add(c); },
          remove(c) { this.classes.delete(c); },
          toggle(c, v) { if (v) this.classes.add(c); else this.classes.delete(c); },
          contains(c) { return this.classes.has(c); },
        },
        dataset: {},
        style: { setProperty() {} },
        setAttribute() {},
        removeAttribute() {},
        querySelector() { return null; },
        querySelectorAll() { return []; },
        addEventListener() {},
        innerHTML: '',
      };
      elements.set(id, el);
      return el;
    }

    const domIds = [
      'select-repo', 'repo-name', 'repo-branch', 'commit-sha', 'commit-subject', 'commit-time',
      'commit-tag-badge', 'btn-run-audit', 'btn-run-audit-text', 'btn-run-audit-icon',
      'input-audit-comment', 'audits-count', 'archived-count', 'archive-details', 'jobs-list',
      'archived-jobs-list', 'btn-sync', 'toast', 'tab-btn-audits', 'tab-btn-next-steps',
      'tab-pane-audits', 'tab-pane-next-steps', 'tab-badge-audits', 'tab-badge-proposals',
      'btn-refresh-goal', 'btn-edit-goal', 'btn-refresh-proposals', 'btn-cancel-synthesis-header',
      'goal-text', 'ns-goal-text', 'input-goal', 'proposals-list', 'ns-goal-edit-form', 'ns-goal-view',
      'report-card', 'btn-close-report', 'btn-send-report-chat', 'modal-btn-execute', 'plan-modal',
    ];
    for (const id of domIds) {
      createMockElement(id);
    }

    const mockStorage = new Map();
    const storageObj = {
      getItem(k) { return mockStorage.get(k) || null; },
      setItem(k, v) { mockStorage.set(k, String(v)); },
      removeItem(k) { mockStorage.delete(k); },
    };

    let startConvCalls = 0;
    let executeApiResponse = { ok: true, dispatched: true, title: 'Plan 1' };

    const sandbox = {
      window: null,
      document: {
        getElementById(id) {
          if (!elements.has(id)) createMockElement(id);
          return elements.get(id);
        },
        addEventListener() {},
        documentElement: createMockElement('html'),
        hidden: false,
        querySelector(sel) {
          if (sel === '#modal-btn-execute') return elements.get('modal-btn-execute');
          return null;
        },
        querySelectorAll: () => [],
      },
      location: {
        href: 'plugin://watchdog--panel-12345/?token=test-token&conversationId=test-conv-1',
        search: '?token=test-token&conversationId=test-conv-1',
      },
      sessionStorage: storageObj,
      localStorage: storageObj,
      URLSearchParams,
      setTimeout,
      clearTimeout,
      Promise,
      Date,
      JSON,
      Math,
      Number,
      String,
      Boolean,
      Array,
      Set,
      Map,
      addEventListener() {},
      removeEventListener() {},
      getComputedStyle: () => ({ getPropertyValue: () => '#0b0f19' }),
      matchMedia: () => ({ matches: false }),
      console: { log() {}, warn() {}, error() {} },
      navigator: { clipboard: { writeText: async () => {} } },
      sidecar: {
        isStandalone: false,
        conversationId: 'test-conv-1',
        getWorkspaceUris: async () => ['file:///Users/sefa/Documents/Code/Watchdog/antigravity-watchdog'],
        onWorkspaceChange: () => {},
        agent: {
          startConversation: async () => {
            startConvCalls++;
            return { response: { newConversation: { conversationId: 'antigravity-agent-conv-456' } } };
          },
        },
        fetch: async (url, options = {}) => {
          if (url.includes('/api/next-steps/execute')) {
            return { ok: true, status: 200, json: async () => executeApiResponse };
          }
          if (url.includes('/api/dashboard')) {
            return {
              ok: true,
              status: 200,
              json: async () => ({
                ok: true,
                activeRepos: [
                  {
                    repoPath: '/Users/sefa/Documents/Code/Watchdog/antigravity-watchdog',
                    repoName: 'antigravity-watchdog',
                    branch: 'main',
                    head: {
                      sha: '976b62cc0dfa774281bc29dae0a30afc4e79f5aa',
                      shortSha: '976b62c',
                      subject: 'feat: native Antigravity architecture',
                      relativeTime: 'just now',
                      timestamp: Date.now() / 1000,
                    },
                    youngestCommit: {
                      sha: '976b62cc0dfa774281bc29dae0a30afc4e79f5aa',
                      short_sha: '976b62c',
                      subject: 'feat: native Antigravity architecture',
                      relative_time: 'just now',
                      timestamp: Date.now() / 1000,
                    },
                    recentCommits: [],
                    fixBranches: [],
                    reports: [],
                    goal: null,
                    proposals: [],
                    executions: {},
                  },
                ],
                jobs: [],
              }),
            };
          }
          return { ok: true, status: 200, json: async () => ({ ok: true }) };
        },
      },
    };
    sandbox.window = sandbox;

    vm.createContext(sandbox);
    vm.runInContext(appJsCode, sandbox);

    // Call init / syncGit
    await sandbox.init();
    await new Promise((r) => setTimeout(r, 50));

    const commitSubjectEl = elements.get('commit-subject');
    assert.ok(commitSubjectEl.textContent.includes('feat: native Antigravity architecture'));
    const repoNameEl = elements.get('repo-name');
    assert.equal(repoNameEl.textContent, 'antigravity-watchdog');

    // Test executePlan alreadyRunning mutex
    executeApiResponse = {
      ok: false,
      alreadyRunning: true,
      conversationId: 'existing-conv',
      error: 'Plan is already executing in an active agent conversation.',
    };
    await sandbox.executePlan('prop-1');
    assert.equal(startConvCalls, 0, 'startConversation must NOT be called when plan is already running');
    const toastEl = elements.get('toast');
    assert.ok(toastEl.textContent.includes('Plan is already executing'));

    // Test executePlan successful backend dispatch
    toastEl.textContent = '';
    executeApiResponse = {
      ok: true,
      dispatched: true,
      conversationId: 'backend-spawned-conv-777',
      title: 'Test Plan',
    };
    await sandbox.executePlan('prop-1');
    assert.equal(startConvCalls, 0, 'startConversation must NOT be called when backend dispatched: true');
    assert.ok(toastEl.textContent.includes('Agent conversation started'));

    // Test isColorLight (hex, rgb, color(srgb ...))
    assert.equal(sandbox.isColorLight('color(srgb 0.98 0.98 0.99)'), true);
    assert.equal(sandbox.isColorLight('color(srgb 0.04 0.06 0.10)'), false);
    assert.equal(sandbox.isColorLight('#ffffff'), true);
    assert.equal(sandbox.isColorLight('#0b0f19'), false);

    // Test parseInlineMd security (block protocol-relative // links, enforce rel="noopener noreferrer", no inline onclick)
    const mdProtoRel = sandbox.parseInlineMd('[bad](//evil.example/steal) and [good](https://example.com)');
    assert.ok(!mdProtoRel.includes('href="//evil.example'), 'Protocol-relative // link must not become an anchor');
    assert.ok(mdProtoRel.includes('rel="noopener noreferrer"'), 'External links must include rel="noopener noreferrer"');
    const mdFileLink = sandbox.parseInlineMd('[file](file:///Users/test/a.md)');
    assert.ok(mdFileLink.includes('class="file-link"') && !mdFileLink.includes('onclick='), 'file:// link must avoid inline onclick');

    // Test renderMarkdown formatting & XSS escaping (Fix 13)
    const renderedMd = sandbox.renderMarkdown([
      '# Title <script>alert(1)</script>',
      '> [!NOTE]',
      '> Important note',
      '| Col | Val |',
      '| --- | --- |',
      '| a | `b` |',
      '- [x] Done task',
      '```js',
      'const x = "<b>bold</b>";',
      '```',
      '[xss](javascript:alert(1))',
    ].join('\n'));
    assert.ok(renderedMd.includes('<h1>Title &lt;script&gt;alert(1)&lt;/script&gt;</h1>'), 'Heading must escape script tags');
    assert.ok(renderedMd.includes('<div class="md-alert-title">Note</div>'), 'GitHub alert blockquote must render alert title');
    assert.ok(renderedMd.includes('<table class="md-table"><tbody>') && renderedMd.includes('<td><code>b</code></td>'), 'Markdown table must render cells');
    assert.ok(renderedMd.includes('type="checkbox" disabled checked'), 'Checklist item must render checked box');
    assert.ok(renderedMd.includes('&lt;b&gt;bold&lt;/b&gt;'), 'Fenced code block must HTML-escape tags');
    assert.ok(!renderedMd.includes('href="javascript:'), 'javascript: link must be neutralized');
  });

  // =========================================================================
  // 6. Python Controller Concurrency, Pathing, and Transcripts (watchdog_ctl.py)
  // =========================================================================
  await runTest('scripts/watchdog_ctl.py: StateLock concurrency, path normalization, plan execution mutex, worktree reconciliation', async () => {
    const pyOutput = execFileSync('python3', [
      '-c',
      `
import sys, os, time, json, threading, tempfile, shutil, subprocess
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, ${JSON.stringify(rootDir)})
import scripts.watchdog_ctl as ctl

with tempfile.TemporaryDirectory() as tmp_appdata_str:
    tmp_appdata = Path(tmp_appdata_str)
    tmp_wd = tmp_appdata / "watchdog"
    ctl.APP_DATA_DIR = tmp_appdata
    ctl.WATCHDOG_DIR = tmp_wd
    ctl.STATE_FILE = tmp_wd / "state.json"
    ctl.LOCK_FILE = tmp_wd / "state.lock"
    ctl.STATE_LOCK_DIR = tmp_wd / "state.json.lock"
    ctl.WORKTREES_DIR = tmp_wd / "worktrees"
    ctl.LOGS_DIR = tmp_wd / "logs"
    ctl.ENV_CACHE_FILE = tmp_wd / "ls_env.json"

    # 1. StateLock Concurrency
    errors = []
    def worker(w_id):
        try:
            for _ in range(5):
                with ctl.StateLock():
                    st = ctl.load_state()
                    st["__test_counter__"] = st.get("__test_counter__", 0) + 1
                    ctl.save_state(st)
                    time.sleep(0.002)
        except Exception as ex:
            errors.append(str(ex))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()

    if errors:
        print(f"FAILED StateLock concurrency: {errors}", file=sys.stderr)
        sys.exit(1)

    with ctl.StateLock():
        final_st = ctl.load_state()
        assert final_st.get("__test_counter__") == 20, f"Expected 20, got {final_st.get('__test_counter__')}"
        final_st.pop("__test_counter__", None)
        ctl.save_state(final_st)

    # Test StateLock explicit TimeoutError on contention
    old_max_retries = getattr(ctl.StateLock, "MAX_RETRIES", None)
    if old_max_retries is not None:
        ctl.StateLock.MAX_RETRIES = 8
    timed_out_raised = False
    try:
        ctl.STATE_LOCK_DIR.mkdir(parents=True, exist_ok=True)
        (ctl.STATE_LOCK_DIR / "pid").write_text(str(os.getpid()), encoding="utf-8")
        def try_lock():
            global timed_out_raised
            try:
                with ctl.StateLock():
                    pass
            except TimeoutError:
                timed_out_raised = True
        t_lock = threading.Thread(target=try_lock)
        t_lock.start()
        t_lock.join()
    finally:
        shutil.rmtree(ctl.STATE_LOCK_DIR, ignore_errors=True)
    assert timed_out_raised is True, "StateLock must raise TimeoutError on contention timeout"

    # Test StateLock explicit TimeoutError on file lock contention
    timed_out_file_lock = False
    try:
        with open(ctl.LOCK_FILE, "a+") as f_held:
            if ctl.fcntl is not None:
                ctl.fcntl.flock(f_held.fileno(), ctl.fcntl.LOCK_EX)
            def try_flock():
                global timed_out_file_lock
                try:
                    with ctl.StateLock():
                        pass
                except TimeoutError:
                    timed_out_file_lock = True
            t_flock = threading.Thread(target=try_flock)
            t_flock.start()
            t_flock.join()
            if ctl.fcntl is not None:
                ctl.fcntl.flock(f_held.fileno(), ctl.fcntl.LOCK_UN)
    finally:
        if old_max_retries is not None:
            ctl.StateLock.MAX_RETRIES = old_max_retries
    assert timed_out_file_lock is True, "StateLock must raise TimeoutError on file lock contention"

    # 2. Path normalization & Windows compatibility
    assert ctl.is_same_repo_path("/path/to/repo/", "/path/to/repo") is True
    assert ctl.is_same_repo_path("C:\\\\repo\\\\sub", "C:/repo/sub") is True
    assert ctl.is_same_repo_path(None, "/path") is False
    assert ctl.is_same_repo_path("/path", None) is False

    for candidate in ["C:", "C:\\\\", "C:/", "file:///C:/", "file:///C:", "/C:/", "/C:", "file://localhost/C:", "file://localhost/C:/"]:
        for other in ["C:", "C:\\\\", "C:/", "file:///C:/", "file:///C:", "/C:/", "/C:"]:
            assert ctl.is_same_repo_path(candidate, other) is True, f"Failed match {candidate} vs {other}"

    # 3. Process liveness verification
    assert ctl.is_pid_alive(os.getpid()) is True
    assert ctl.is_pid_alive(99999999) is False
    assert ctl.is_pid_alive(0) is False
    assert ctl.is_pid_alive(-5) is False

    # 4. Plan ID '#' stripping (isolated in temp dir)
    tmp_plan_repo = tmp_appdata / "plan_repo"
    tmp_plan_repo.mkdir()
    rec = ctl.mark_execution_running(tmp_plan_repo, "#2", "test-conv", "Test Title")
    assert rec["planId"] == "2", f"Expected planId '2', got {rec['planId']}"
    cancelled = ctl.cancel_execution(tmp_plan_repo, "#2")
    assert cancelled["ok"] is True

    # 5. Antigravity Brain Transcript settling & activity checks
    with tempfile.TemporaryDirectory() as tmp_brain:
        brain_dir = Path(tmp_brain)
        old_brain = ctl.BRAIN_DIR
        ctl.BRAIN_DIR = brain_dir
        try:
            test_conv_id = "test-conv-active-check"
            log_dir = brain_dir / test_conv_id / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            t_file = log_dir / "transcript.jsonl"

            # Recent PLANNER_RESPONSE without tool calls -> active
            t_file.write_text(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": []}) + "\\n", encoding="utf-8")
            assert ctl.is_conversation_active(test_conv_id, max_age_seconds=900) is True

            # Tool calls present -> active
            t_file.write_text(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "test"}]}) + "\\n", encoding="utf-8")
            assert ctl.is_conversation_active(test_conv_id, max_age_seconds=900) is True

            # GENERIC status ERROR (e.g. failing test output) -> still active
            t_file.write_text(json.dumps({"type": "GENERIC", "status": "ERROR", "content": "1 test failed"}) + "\\n", encoding="utf-8")
            assert ctl.is_conversation_active(test_conv_id, max_age_seconds=900) is True

            # PLANNER_RESPONSE status ERROR -> inactive
            t_file.write_text(json.dumps({"type": "PLANNER_RESPONSE", "status": "ERROR", "tool_calls": []}) + "\\n", encoding="utf-8")
            assert ctl.is_conversation_active(test_conv_id, max_age_seconds=900) is False

            # Status CANCELLED -> inactive
            t_file.write_text(json.dumps({"type": "GENERIC", "status": "CANCELLED"}) + "\\n", encoding="utf-8")
            assert ctl.is_conversation_active(test_conv_id, max_age_seconds=900) is False

            # Stale PLANNER_RESPONSE (> 600s) -> inactive
            t_file.write_text(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": []}) + "\\n", encoding="utf-8")
            stale_time_dead = time.time() - 650
            os.utime(t_file, (stale_time_dead, stale_time_dead))
            assert ctl.is_conversation_active(test_conv_id, max_age_seconds=900) is False
        finally:
            ctl.BRAIN_DIR = old_brain

    # 6. Reconcile job finding report in detached worktree
    with tempfile.TemporaryDirectory() as tmp_repo, tempfile.TemporaryDirectory() as tmp_wt:
        r_dir = Path(tmp_repo)
        w_dir = Path(tmp_wt)
        sha = "1234567890abcdef"
        short_sha = sha[:7]
        
        wt_report = w_dir / f"review-{short_sha}.md"
        wt_report.write_text(f"# Watchdog Audit Report -- {short_sha}\\n\\n- **Verdict**: PASS\\n\\n## 1. Executive Summary\\nAll tests passed successfully in worktree.", encoding="utf-8")
        
        job = {
            "id": f"test-{short_sha}",
            "repo_path": str(r_dir),
            "worktree_path": str(w_dir),
            "sha": sha,
            "short_sha": short_sha,
            "status": "running",
            "conversation_id": "test-conv-wt"
        }
        modified = ctl.reconcile_job(job)
        assert modified is True
        assert job["status"] == "completed"
        assert job["verdict"] == "PASS"
        assert (r_dir / ".antigravity" / "audits" / f"review-{short_sha}.md").exists()

    # 7. Goal inspection and discovery
    with tempfile.TemporaryDirectory() as tmp_goal_repo:
        gr_dir = Path(tmp_goal_repo)
        (gr_dir / "README.md").write_text("# Project Apollo\\n\\nGoal: Launch rocket into orbit reliably.", encoding="utf-8")
        g_res = ctl.load_goal(gr_dir)
        assert "rocket" in g_res.get("goal", "").lower() or len(g_res.get("goal", "")) > 0

        s_res = ctl.save_goal_override(gr_dir, "Land astronauts safely")
        assert s_res.get("goal") == "Land astronauts safely"
        assert s_res.get("source") == "User Override"

    # 8. Deep codebase analysis
    res_codebase = ctl.deep_analyze_codebase(Path(${JSON.stringify(rootDir)}))
    self_matches = [t for t in res_codebase.get("todos", []) if "watchdog_ctl.py" in t.get("file", "")]
    assert not self_matches, f"TODO scanner should not self-match: {self_matches}"

    with tempfile.TemporaryDirectory() as tmp_prune:
        pr_root = Path(tmp_prune)
        (pr_root / "src").mkdir()
        (pr_root / "src" / "index.js").write_text("// TODO: legitimate task\\nconsole.log(1)", encoding="utf-8")
        (pr_root / "node_modules").mkdir()
        (pr_root / "node_modules" / "bad.js").write_text("// TODO: should be ignored\\n", encoding="utf-8")
        (pr_root / ".antigravity").mkdir()
        (pr_root / ".antigravity" / "hidden.js").write_text("// TODO: should be ignored\\n", encoding="utf-8")
        pr_codebase = ctl.deep_analyze_codebase(pr_root)
        assert any("src/index.js" in f or "src\\\\index.js" in f for f in pr_codebase["all_source_files"]), "src/index.js must be found"
        assert not any("node_modules" in f for f in pr_codebase["all_source_files"]), "node_modules must be pruned"
        assert not any(".antigravity" in f for f in pr_codebase["all_source_files"]), ".antigravity must be pruned"

    # 9. Next Steps Proposal Target Files Integrity (in isolated temp git repo, never mutating real repo)
    def _git(repo_dir, *args):
        return subprocess.run(["git", *args], cwd=repo_dir, check=True, capture_output=True, text=True)

    ns_repo = tmp_appdata / "ns_repo"
    (ns_repo / "src").mkdir(parents=True)
    (ns_repo / "sidecars" / "panel").mkdir(parents=True)
    (ns_repo / "README.md").write_text("# Demo App\\n\\nAutomated CLI & UI toolkit.", encoding="utf-8")
    (ns_repo / "PRODUCT.md").write_text("# Product\\n\\n## Product Purpose\\nDeliver reliable workflows.\\n", encoding="utf-8")
    (ns_repo / "package.json").write_text(json.dumps({"name": "demo-app", "scripts": {"test": "npm test"}, "devDependencies": {"typescript": "^5.0.0"}}), encoding="utf-8")
    (ns_repo / "package-lock.json").write_text("{}", encoding="utf-8")
    (ns_repo / "src" / "index.ts").write_text("export const ok = true;\\n", encoding="utf-8")
    (ns_repo / "sidecars" / "panel" / "app.js").write_text("console.log('ui');\\n", encoding="utf-8")
    (ns_repo / ".env").write_text("API_KEY=sk-secret1234567890abcdef\\n", encoding="utf-8")
    _git(ns_repo, "init")
    _git(ns_repo, "checkout", "-B", "main")
    _git(ns_repo, "config", "user.email", "test@example.com")
    _git(ns_repo, "config", "user.name", "Test User")
    _git(ns_repo, "add", ".")
    _git(ns_repo, "commit", "-m", "feat: add panel and lockfile")

    proposals_res = ctl.synthesize_next_steps(ns_repo, force=True)
    assert proposals_res.get("ok") is True
    assert len(proposals_res.get("proposals", [])) == 4, f"Expected 4 proposals, got {len(proposals_res.get('proposals', []))}"
    for prop in proposals_res.get("proposals", []):
        for aff in prop.get("affectedFiles", []):
            assert not aff.endswith("package-lock.json"), f"Lockfile must not be selected as affectedFile: {aff}"
            assert not aff.endswith(".env"), f"Secret .env file must not be selected: {aff}"
            assert (ns_repo / aff).exists(), f"Proposed affected file does not exist: {aff}"

    # 10. Transcript extraction formats (USER_INPUT, USER, and Task subagent messages)
    with tempfile.TemporaryDirectory() as tmp_t_dir:
        t_conv = "test-conv-format-extraction"
        t_log_dir = Path(tmp_t_dir) / t_conv / ".system_generated" / "logs"
        t_log_dir.mkdir(parents=True)
        t_file = t_log_dir / "transcript.jsonl"
        t_file.write_text(
            json.dumps({"type": "USER_INPUT", "content": "Direct user input prompt"}) + "\\n" +
            json.dumps({"type": "USER", "content": "<USER_REQUEST>Tagged user request</USER_REQUEST>"}) + "\\n" +
            json.dumps({"type": "SYSTEM_MESSAGE", "content": "[Message] content=<original_task>\\nTask: Subagent task prompt\\n</original_task>"}) + "\\n",
            encoding="utf-8"
        )
        old_b = ctl.BRAIN_DIR
        ctl.BRAIN_DIR = Path(tmp_t_dir)
        try:
            reqs = ctl.get_conversation_user_requests(t_conv, limit=10)
            assert "Direct user input prompt" in reqs
            assert "Tagged user request" in reqs
            assert any("Subagent task prompt" in r for r in reqs)
        finally:
            ctl.BRAIN_DIR = old_b

    # 11. CLI subcommand aliases (queue-commit, synthesize, get-goal, set-goal)
    py_bin = sys.executable
    ctl_script = str(Path(${JSON.stringify(rootDir)}) / "scripts" / "watchdog_ctl.py")
    cli_env = {**os.environ, "ANTIGRAVITY_APP_DATA_DIR": tmp_appdata_str, "WATCHDOG_DISABLE_AGENTAPI": "1", "PYTHONDONTWRITEBYTECODE": "1"}

    proc_q = subprocess.run([py_bin, ctl_script, "queue-commit", "--help"], capture_output=True, text=True, env=cli_env)
    assert proc_q.returncode == 0
    assert "--notes" in proc_q.stdout

    proc_s = subprocess.run([py_bin, ctl_script, "synthesize", "--help"], capture_output=True, text=True, env=cli_env)
    assert proc_s.returncode == 0

    proc_g = subprocess.run([py_bin, ctl_script, "get-goal", "--help"], capture_output=True, text=True, env=cli_env)
    assert proc_g.returncode == 0

    proc_sg = subprocess.run([py_bin, ctl_script, "set-goal", "--help"], capture_output=True, text=True, env=cli_env)
    assert proc_sg.returncode == 0
    assert "--goal" in proc_sg.stdout

    cli_goal_repo = tmp_appdata / "cli_goal_repo"
    cli_goal_repo.mkdir()
    _git(cli_goal_repo, "init")
    _git(cli_goal_repo, "checkout", "-B", "main")
    _git(cli_goal_repo, "config", "user.email", "test@example.com")
    _git(cli_goal_repo, "config", "user.name", "Test User")
    (cli_goal_repo / "README.md").write_text("# Test Repo\\n", encoding="utf-8")
    _git(cli_goal_repo, "add", ".")
    _git(cli_goal_repo, "commit", "-m", "initial commit")

    proc_set_g = subprocess.run(
        [py_bin, ctl_script, "set-goal", "--repo", str(cli_goal_repo), "--goal", "Test CLI Goal", "--json"],
        capture_output=True,
        text=True,
        env=cli_env,
    )
    assert proc_set_g.returncode == 0, f"set-goal failed: {proc_set_g.stderr}"
    set_g_json = json.loads(proc_set_g.stdout)
    assert set_g_json.get("ok") is True

    proc_get_g = subprocess.run(
        [py_bin, ctl_script, "get-goal", "--repo", str(cli_goal_repo), "--json"],
        capture_output=True,
        text=True,
        env=cli_env,
    )
    assert proc_get_g.returncode == 0, f"get-goal failed: {proc_get_g.stderr}"
    get_g_json = json.loads(proc_get_g.stdout)
    assert get_g_json.get("ok") is True
    assert get_g_json.get("goal", {}).get("goal") == "Test CLI Goal"

    proc_pre_json = subprocess.run(
        [py_bin, ctl_script, "--json", "get-goal", "--repo", str(cli_goal_repo)],
        capture_output=True,
        text=True,
        env=cli_env,
    )
    assert proc_pre_json.returncode == 0, f"pre-subcommand --json get-goal failed: {proc_pre_json.stderr}"
    assert json.loads(proc_pre_json.stdout).get("ok") is True

    # 12. queue_commit [skip-watchdog] force vs non-force, conversation URI boundary & PLANNER_RESPONSE filtering, apply_fix_branch
    import sqlite3

    skip_repo = tmp_appdata / "skip_repo"
    skip_repo.mkdir()
    _git(skip_repo, "init")
    _git(skip_repo, "checkout", "-B", "main")
    _git(skip_repo, "config", "user.email", "test@example.com")
    _git(skip_repo, "config", "user.name", "Test User")
    (skip_repo / "app.py").write_text("print('hello')\\n", encoding="utf-8")
    _git(skip_repo, "add", ".")
    _git(skip_repo, "commit", "-m", "init code")
    (skip_repo / "app.py").write_text("print('updated')\\n", encoding="utf-8")
    _git(skip_repo, "add", ".")
    _git(skip_repo, "commit", "-m", "chore: trivial update [skip-watchdog]")

    skipped_res = ctl.queue_commit(skip_repo, "HEAD", force=False, dispatch_now=False)
    assert skipped_res is None, f"Expected None when [skip-watchdog] without force, got {skipped_res}"
    forced_res = ctl.queue_commit(skip_repo, "HEAD", force=True, dispatch_now=False)
    assert isinstance(forced_res, dict) and forced_res.get("status") == "queued", f"Expected queued job with force=True, got {forced_res}"

    tmp_docs = tmp_appdata / "Documents"
    tmp_sub_repo = tmp_docs / "Code" / "MyRepo"
    tmp_sub_repo.mkdir(parents=True)
    tmp_db = tmp_appdata / "test_conv_summaries.db"
    conn = sqlite3.connect(str(tmp_db))
    conn.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INTEGER, last_modified_time TEXT, project_id TEXT, workspace_uris TEXT)"
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("conv-shared-ancestor", "Shared workspace", "Preview text", 3, "2026-01-01T00:00:00Z", "", json.dumps([tmp_docs.resolve().as_uri()])),
    )
    conn.commit()
    conn.close()

    old_db, old_proj, old_brain = ctl.CONVERSATION_SUMMARIES_DB, ctl.PROJECTS_DIR, ctl.BRAIN_DIR
    ctl.CONVERSATION_SUMMARIES_DB = tmp_db
    ctl.PROJECTS_DIR = tmp_appdata / "empty_projects"
    tmp_brain2 = tmp_appdata / "brain2"
    ctl.BRAIN_DIR = tmp_brain2
    try:
        matched_convs = ctl.get_project_conversations(tmp_sub_repo)
        assert not any(c.get("id") == "conv-shared-ancestor" for c in matched_convs), f"Shared ancestor should not match: {matched_convs}"

        conv_log_dir = tmp_brain2 / "conv-filter-test" / ".system_generated" / "logs"
        conv_log_dir.mkdir(parents=True)
        (conv_log_dir / "transcript.jsonl").write_text(
            json.dumps({"type": "USER_INPUT", "content": "Valid user prompt"}) + "\\n" +
            json.dumps({"type": "PLANNER_RESPONSE", "content": "<USER_REQUEST>Should be ignored</USER_REQUEST>"}) + "\\n",
            encoding="utf-8",
        )
        filtered_reqs = ctl.get_conversation_user_requests("conv-filter-test", limit=10)
        assert filtered_reqs == ["Valid user prompt"], f"Unexpected filtered requests: {filtered_reqs}"
    finally:
        ctl.CONVERSATION_SUMMARIES_DB = old_db
        ctl.PROJECTS_DIR = old_proj
        ctl.BRAIN_DIR = old_brain

    fix_repo = tmp_appdata / "fix_repo"
    fix_repo.mkdir()
    _git(fix_repo, "init")
    _git(fix_repo, "checkout", "-B", "main")
    _git(fix_repo, "config", "user.email", "test@example.com")
    _git(fix_repo, "config", "user.name", "Test User")
    (fix_repo / "base.txt").write_text("base\\n", encoding="utf-8")
    _git(fix_repo, "add", ".")
    _git(fix_repo, "commit", "-m", "base commit")
    base_sha = _git(fix_repo, "rev-parse", "HEAD").stdout.strip()
    _git(fix_repo, "checkout", "-b", f"fix/watchdog-{base_sha[:7]}")
    (fix_repo / "fix.txt").write_text("fixed\\n", encoding="utf-8")
    _git(fix_repo, "add", ".")
    _git(fix_repo, "commit", "-m", "fix: clean patch")
    _git(fix_repo, "checkout", "main")

    base_short = base_sha[:7]
    fix_audits_dir = fix_repo / ".antigravity" / "audits"
    fix_audits_dir.mkdir(parents=True, exist_ok=True)
    (fix_audits_dir / f"review-{base_short}.json").write_text(
        json.dumps({"verdict": "FIXED_ON_BRANCH", "fixes_committed": True, "fix_branch": f"fix/watchdog-{base_short}"}),
        encoding="utf-8",
    )
    with ctl.StateLock():
        st_fix = ctl.load_state()
        st_fix.setdefault("jobs", []).insert(0, {
            "id": f"{ctl.repo_slug(fix_repo)}-{base_short}",
            "repo_path": str(fix_repo),
            "sha": base_sha,
            "short_sha": base_short,
            "status": "completed",
            "verdict": "FIXED_ON_BRANCH",
            "fixes_committed": True,
            "fixes_applied": False,
            "fix_branch": f"fix/watchdog-{base_short}",
        })
        ctl.save_state(st_fix)

    apply_ok = ctl.apply_fix_branch(fix_repo, base_sha, mode="cherry-pick")
    assert apply_ok.get("ok") is True, f"Expected apply_fix_branch success, got {apply_ok}"
    assert (fix_repo / "fix.txt").exists(), "Expected fix.txt to be cherry-picked onto main"

    st_after_fix = ctl.load_state()
    applied_job = next(j for j in st_after_fix["jobs"] if j["short_sha"] == base_short)
    ctl.reconcile_job(applied_job, st_after_fix)
    assert applied_job.get("fixes_applied") is True, f"reconcile_job must preserve fixes_applied=True: {applied_job}"
    assert applied_job.get("fixes_committed") is False, f"reconcile_job must keep fixes_committed=False: {applied_job}"
    assert applied_job.get("fix_branch") is None, f"reconcile_job must keep fix_branch=None: {applied_job}"

    (fix_repo / "conflict.txt").write_text("line1\\n", encoding="utf-8")
    _git(fix_repo, "add", ".")
    _git(fix_repo, "commit", "-m", "conflict base")
    c_base_sha = _git(fix_repo, "rev-parse", "HEAD").stdout.strip()
    _git(fix_repo, "checkout", "-b", f"fix/watchdog-{c_base_sha[:7]}")
    (fix_repo / "conflict.txt").write_text("fix branch line1\\n", encoding="utf-8")
    _git(fix_repo, "add", ".")
    _git(fix_repo, "commit", "-m", "fix: conflicting change")
    _git(fix_repo, "checkout", "main")
    (fix_repo / "conflict.txt").write_text("main branch line1\\n", encoding="utf-8")
    _git(fix_repo, "add", ".")
    _git(fix_repo, "commit", "-m", "main conflicting change")

    apply_conflict = ctl.apply_fix_branch(fix_repo, c_base_sha, mode="cherry-pick")
    assert apply_conflict.get("ok") is False, f"Expected conflict failure, got {apply_conflict}"
    assert _git(fix_repo, "status", "--porcelain").stdout.strip() == "", "Working tree must be clean after conflict abort"
    assert not (fix_repo / ".git" / "CHERRY_PICK_HEAD").exists(), "CHERRY_PICK_HEAD must be cleared"

    # Regression test: build_watchdog_prompt must resolve a concrete audit report path even when report_path is None
    q_job = ctl.queue_commit(fix_repo, sha="HEAD", dispatch_now=False, force=True)
    assert q_job is not None, "Expected queue_commit to return job"
    assert q_job.get("report_path") is None, "New queued job should have report_path=None until report exists"
    q_prompt = ctl.build_watchdog_prompt(q_job)
    expected_report = str(fix_repo / ".antigravity" / "audits" / f"review-{q_job['short_sha']}.md")
    assert f"Target Audit Report Path**: \`{expected_report}\`" in q_prompt, f"Prompt missing concrete report path: {q_prompt}"
    assert "Target Audit Report Path**: \`None\`" not in q_prompt, "Prompt must never instruct writing report to None"

    # 13. Job lifecycle: complete_job, pending chain, sync_git_history, continue_job
    life = tmp_appdata / "life_repo"
    life.mkdir()
    _git(life, "init")
    _git(life, "checkout", "-B", "main")
    _git(life, "config", "user.email", "test@example.com")
    _git(life, "config", "user.name", "Test User")
    (life / "a.py").write_text("x = 1\\n", encoding="utf-8")
    _git(life, "add", ".")
    _git(life, "commit", "-m", "life one")
    life_sha1 = _git(life, "rev-parse", "HEAD").stdout.strip()
    (life / "a.py").write_text("x = 2\\n", encoding="utf-8")
    _git(life, "add", ".")
    _git(life, "commit", "-m", "life two")
    life_sha2 = _git(life, "rev-parse", "HEAD").stdout.strip()

    def _job(short):
        return next(j for j in ctl.load_state()["jobs"] if j["short_sha"] == short)

    # 13a. complete_job PASS with no fix commits: report written, worktree and fix branch cleaned up
    q1 = ctl.queue_commit(life, life_sha1, dispatch_now=False, force=True)
    assert q1 and q1["status"] == "queued"
    wt1 = Path(q1["worktree_path"])
    assert wt1.exists(), "queue_commit must prepare the isolated worktree"
    res1 = ctl.complete_job(life, life_sha1, "PASS", "all good")
    assert res1["verdict"] == "PASS" and res1["fixes_committed"] is False
    j1 = _job(life_sha1[:7])
    assert j1["status"] == "completed" and j1["verdict"] == "PASS" and j1["fix_branch"] is None
    assert (life / ".antigravity" / "audits" / f"review-{life_sha1[:7]}.md").exists()
    assert (life / ".antigravity" / "audits" / f"review-{life_sha1[:7]}.json").exists()
    assert not wt1.exists(), "worktree must be removed when no fixes were committed"
    assert _git(life, "branch", "--list", f"fix/watchdog-{life_sha1[:7]}").stdout.strip() == ""

    # 13b. complete_job reporting PASS while the worktree has commits upgrades to FIXED_ON_BRANCH
    q2 = ctl.queue_commit(life, life_sha2, dispatch_now=False, force=True)
    wt2 = Path(q2["worktree_path"])
    _git(wt2, "config", "user.email", "test@example.com")
    _git(wt2, "config", "user.name", "Test User")
    (wt2 / "a.py").write_text("x = 3\\n", encoding="utf-8")
    _git(wt2, "add", ".")
    _git(wt2, "commit", "-m", "fix: audit fix [auto-review]")

    # a commit arriving mid-audit is remembered as pending
    with ctl.StateLock():
        st_p = ctl.load_state()
        st_p["repos"].setdefault(str(life), {})["pending_sha"] = life_sha1
        st_p["repos"][str(life)]["pending_base_sha"] = life_sha2
        ctl.save_state(st_p)

    # sync_git_history must not erase the pending marker (even across /var vs /private/var symlink paths)
    ctl.sync_git_history([str(life)])
    synced_life_meta = next(v for k, v in ctl.load_state()["repos"].items() if ctl.is_same_repo_path(k, life))
    assert synced_life_meta.get("pending_sha") == life_sha1, "sync_git_history dropped pending_sha"

    with patch.object(ctl, "spawn_detached_agent", return_value=False):
        res2 = ctl.complete_job(life, life_sha2, "PASS", "fixed something")
    assert res2["verdict"] == "FIXED_ON_BRANCH" and res2["fixes_committed"] is True, res2
    j2 = _job(life_sha2[:7])
    assert j2["fix_branch"] == f"fix/watchdog-{life_sha2[:7]}"
    assert _git(life, "branch", "--list", j2["fix_branch"]).stdout.strip() != ""
    after_life_meta = next(v for k, v in ctl.load_state()["repos"].items() if ctl.is_same_repo_path(k, life))
    assert "pending_sha" not in after_life_meta, "complete_job must consume pending_sha"

    # 13c. continue_job: failed spawn stays retryable (interrupted), successful spawn runs
    with ctl.StateLock():
        st_c = ctl.load_state()
        st_c["jobs"].insert(0, {
            "id": "continue-me",
            "repo_path": str(life),
            "repo_name": "life_repo",
            "sha": "c" * 40,
            "short_sha": "ccccccc",
            "status": "interrupted",
            "verdict": "PENDING",
            "worktree_path": str(tmp_appdata / "nowhere"),
            "fix_branch": "fix/watchdog-ccccccc",
            "report_path": None,
        })
        ctl.save_state(st_c)
    with patch.object(ctl, "spawn_detached_agent", return_value=False):
        cont_fail = ctl.continue_job(life, job_id="continue-me")
    assert cont_fail.get("ok") is False, cont_fail
    assert next(j for j in ctl.load_state()["jobs"] if j["id"] == "continue-me")["status"] == "interrupted"
    with patch.object(ctl, "spawn_detached_agent", return_value=True):
        cont_ok = ctl.continue_job(life, job_id="continue-me")
    assert cont_ok.get("ok") is True, cont_ok
    assert next(j for j in ctl.load_state()["jobs"] if j["id"] == "continue-me")["status"] == "running"

    print("PYTHON_TESTS_OK")
      `,
    ], { encoding: 'utf8' });
    assert.ok(pyOutput.includes('PYTHON_TESTS_OK'));
  });

  // =========================================================================
  // 7. Real server integration: spawn main.mjs and hit its HTTP routes
  // =========================================================================
  await runTest('sidecars/panel/main.mjs: live HTTP routes (auth, confinement, trigger mutex, reconcile ownership)', async () => {
    const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'wd-int-'));
    const appData = path.join(tmpRoot, 'appdata');
    const fakeHome = path.join(tmpRoot, 'home');
    const repo = path.join(tmpRoot, 'repo');
    const wdDir = path.join(appData, 'watchdog');
    for (const d of [appData, fakeHome, repo, wdDir]) fs.mkdirSync(d, { recursive: true });
    const git = (...args) => execFileSync('git', args, { cwd: repo, encoding: 'utf8' });
    git('init');
    git('checkout', '-B', 'main');
    git('config', 'user.email', 't@example.com');
    git('config', 'user.name', 'T');
    fs.writeFileSync(path.join(repo, 'app.js'), 'console.log(1)\n');
    git('add', '.');
    git('commit', '-m', 'init');
    const realRepo = fs.realpathSync(repo);
    const headSha = git('rev-parse', 'HEAD').trim();

    // Seed a queued job that never started (must be interrupted by the Python reconciler)
    // and a completed, already-applied fix (must NOT be reverted by any reconciler).
    fs.mkdirSync(path.join(realRepo, '.antigravity', 'audits'), { recursive: true });
    fs.writeFileSync(
      path.join(realRepo, '.antigravity', 'audits', 'review-aaaaaaa.json'),
      JSON.stringify({ verdict: 'FIXED_ON_BRANCH', fixes_committed: true, fix_branch: 'fix/watchdog-aaaaaaa' })
    );
    const oldIso = new Date(Date.now() - 3600_000).toISOString();
    fs.writeFileSync(path.join(wdDir, 'state.json'), JSON.stringify({
      auto_dispatch: true,
      skip_docs_only: true,
      repos: {},
      jobs: [
        { id: 'stale-queued', repo_path: realRepo, short_sha: 'bbbbbbb', sha: 'b'.repeat(40), status: 'queued', queued_at: oldIso, verdict: 'PENDING' },
        { id: 'applied', repo_path: realRepo, short_sha: 'aaaaaaa', sha: 'a'.repeat(40), status: 'completed', verdict: 'FIXED_ON_BRANCH', fixes_applied: true, fixes_committed: false, fix_branch: null },
      ],
    }));
    fs.writeFileSync(path.join(wdDir, 'ls_env.json'), '{"ANTIGRAVITY_CSRF_TOKEN":"secret"}');
    fs.writeFileSync(path.join(wdDir, 'public-note.md'), '# note');

    const token = 'int-test-token';
    const child = spawn(process.execPath, [path.join(rootDir, 'sidecars/panel/main.mjs')], {
        env: {
        ...process.env,
        HOME: fakeHome,
        ANTIGRAVITY_APP_DATA_DIR: appData,
        WATCHDOG_PANEL_TOKEN: token,
        WATCHDOG_PANEL_PORT: '0',
        WATCHDOG_REPO: realRepo,
        ANTIGRAVITY_SIDECAR_WEB_PORT: '',
        WATCHDOG_DISABLE_AGENTAPI: '1',
        PYTHONDONTWRITEBYTECODE: '1',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    try {
      const baseUrl = await new Promise((resolve, reject) => {
        let buf = '';
        const timer = setTimeout(() => reject(new Error(`server did not start: ${buf}`)), 15000);
        child.stdout.on('data', (d) => {
          buf += d;
          const m = buf.match(/WATCHDOG_PANEL_URL=(http:\/\/127\.0\.0\.1:\d+)\//);
          if (m) { clearTimeout(timer); resolve(m[1]); }
        });
        child.on('exit', (code) => reject(new Error(`server exited early (${code}): ${buf}`)));
      });
      const call = async (route, body = {}, { auth = true, method = 'POST' } = {}) => {
        const res = await fetch(`${baseUrl}${route}`, {
          method,
          headers: { 'Content-Type': 'application/json', ...(auth ? { 'x-sidecar-token': token } : {}) },
          body: method === 'GET' ? undefined : JSON.stringify(body),
        });
        let json = {};
        try { json = await res.json(); } catch {}
        return { status: res.status, json };
      };
      const readState = () => JSON.parse(fs.readFileSync(path.join(wdDir, 'state.json'), 'utf8'));

      // health
      const health = await call('/api/health', {}, { auth: false, method: 'GET' });
      assert.equal(health.status, 200);
      assert.equal(health.json.host, 'antigravity');

      // dashboard: discovers the repo and the Python reconciler owns job transitions
      const dash = await call('/api/dashboard', { repoPath: realRepo }, { auth: false });
      assert.equal(dash.status, 200);
      assert.equal(dash.json.ok, true);
      assert.equal(dash.json.activeRepos[0].repoPath, realRepo);
      assert.equal(dash.json.activeRepos[0].head.sha, headSha);
      const jobsAfter = readState().jobs;
      assert.equal(jobsAfter.find((j) => j.id === 'stale-queued').status, 'interrupted', 'stale queued job must be interrupted by the Python reconciler');
      const applied = jobsAfter.find((j) => j.id === 'applied');
      assert.equal(applied.fixes_applied, true, 'applied fix must stay applied after reconcile');
      assert.equal(applied.fixes_committed, false, 'applied fix must not regain fixes_committed');
      assert.equal(applied.fix_branch, null, 'applied fix must not regain a deleted fix branch');

      // auth: GET / only issues cookie with valid ?token=, and mutating routes need a token
      const rawHomeNoTok = await fetch(`${baseUrl}/`);
      assert.equal(rawHomeNoTok.status, 200);
      assert.equal(rawHomeNoTok.headers.get('set-cookie') || '', '', 'GET / without ?token= must not set sidecar_token cookie');
      const rawHomeWithTok = await fetch(`${baseUrl}/?token=${token}`);
      assert.equal(rawHomeWithTok.status, 200);
      assert.ok((rawHomeWithTok.headers.get('set-cookie') || '').includes(`sidecar_token=${token}`), 'GET /?token= must set sidecar_token cookie');

      assert.equal((await call('/api/sync', {}, { method: 'GET', auth: false })).status, 401, 'GET /api/sync without token must return 401');
      assert.equal((await call('/api/sync', { repoPath: realRepo }, { method: 'GET' })).status, 200, 'GET /api/sync with token must return 200');
      assert.equal((await call('/api/git-state', { repoPath: realRepo }, { auth: false })).status, 401, 'POST /api/git-state without token must return 401');
      assert.equal((await call('/api/git-state', { repoPath: realRepo })).status, 200, 'POST /api/git-state with token must return 200');

      assert.equal((await call('/api/archive-job', { jobId: 'applied' }, { auth: false })).status, 401);
      const arch = await call('/api/archive-job', { jobId: 'applied', archived: true });
      assert.equal(arch.status, 200);
      assert.equal(readState().jobs.find((j) => j.id === 'applied').archived, true);

      // confinement: credentials cache, state, worktrees, and logs are never served; top-level watchdog artifacts are
      const env = await call('/api/report', { reportPath: path.join(wdDir, 'ls_env.json') });
      assert.equal(env.json.exists, false, 'ls_env.json must not be readable');
      const st = await call('/api/report', { reportPath: path.join(wdDir, 'state.json') });
      assert.equal(st.json.exists, false, 'state.json must not be readable');
      fs.mkdirSync(path.join(wdDir, 'worktrees', 'repo-1234567'), { recursive: true });
      fs.writeFileSync(path.join(wdDir, 'worktrees', 'repo-1234567', 'credentials.json'), '{"secret":"leak"}');
      const wtCreds = await call('/api/report', { reportPath: path.join(wdDir, 'worktrees', 'repo-1234567', 'credentials.json') });
      assert.equal(wtCreds.json.exists, false, 'worktree JSON files must not be readable via /api/report');
      const note = await call('/api/report', { reportPath: path.join(wdDir, 'public-note.md') });
      assert.equal(note.json.exists, true);

      // workspace poisoning: root is rejected even with a valid token
      await call('/api/active-workspace', { repoPath: '/' });
      const ws = await call('/api/active-workspace', {}, { method: 'GET', auth: false });
      assert.ok(!ws.json.workspaceUris.includes('/'), 'root must never become an active workspace');

      // trigger -> queued job, second trigger must not double-audit
      const trig = await call('/api/trigger', { repoPath: realRepo, sha: 'HEAD' });
      assert.equal(trig.status, 200);
      assert.equal(trig.json.ok, true, JSON.stringify(trig.json));
      assert.equal(trig.json.job.status, 'queued');
      assert.equal(trig.json.job.report_path ?? null, null, 'queued job has no report yet');
      const trig2 = await call('/api/trigger', { repoPath: realRepo, sha: 'HEAD' });
      assert.equal(trig2.json.alreadyRunning, true, 'second trigger must hit the running mutex');

      // mark-running persists status and conversation id
      await call('/api/mark-running', { jobId: trig.json.job.id, conversationId: 'conv-int-1' });
      const marked = readState().jobs.find((j) => j.id === trig.json.job.id);
      assert.equal(marked.status, 'running');
      assert.equal(marked.conversation_id, 'conv-int-1');

      // unsafe sha rejected with 400 on trigger & apply-fix
      const badTrig = await call('/api/trigger', { repoPath: realRepo, sha: '--output=/tmp/pwn' });
      assert.equal(badTrig.status, 400, 'Unsafe leading-dash sha on /api/trigger must return 400');
      const badApply = await call('/api/apply-fix', { repoPath: realRepo, sha: '../bad' });
      assert.equal(badApply.status, 400, 'Unsafe sha on /api/apply-fix must return 400');

      // saveStatePatch safety: corrupt state is backed up before recovery, and I/O read errors return 500
      const stateFile = path.join(wdDir, 'state.json');
      fs.writeFileSync(stateFile, '{corrupt');
      const corruptArch = await call('/api/archive-job', { jobId: 'applied', archived: false });
      assert.equal(corruptArch.status, 200, 'Corrupt state.json should recover after backup');
      const backupFiles = fs.readdirSync(wdDir).filter((f) => f.startsWith('state.json.corrupt.'));
      assert.ok(backupFiles.length >= 1, 'Corrupt state.json backup file must be created');
      assert.equal(fs.readFileSync(path.join(wdDir, backupFiles[0]), 'utf8'), '{corrupt');
      assert.ok(Array.isArray(readState().jobs), 'Recovered state.json must be valid JSON');

      fs.rmSync(stateFile, { force: true });
      fs.mkdirSync(stateFile);
      const readErrArch = await call('/api/archive-job', { jobId: 'applied', archived: true });
      assert.equal(readErrArch.status, 500, 'Unreadable state.json (EISDIR) must return HTTP 500 instead of succeeding');
      assert.equal(fs.statSync(stateFile).isDirectory(), true, 'Unreadable state.json directory must not be overwritten');
    } finally {
      child.kill();
      fs.rmSync(tmpRoot, { recursive: true, force: true });
    }
  });

  // =========================================================================
  // 8. Controller Git Isolation, Fix-Branch Safety, & Complete Verification
  // =========================================================================
  await runTest('scripts/watchdog_ctl.py: Git option injection, worktree safety, fix-branch guards, complete_job', async () => {
    const pyOut = execFileSync('python3', [
      '-c',
      `
import sys, os, json, subprocess, tempfile, shutil, threading, time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, ${JSON.stringify(rootDir)})
import scripts.watchdog_ctl as ctl

def _git(repo_dir, *args):
    return subprocess.run(["git", *args], cwd=repo_dir, check=True, capture_output=True, text=True)

with tempfile.TemporaryDirectory() as tmp_str:
    tmp = Path(tmp_str)
    ctl.APP_DATA_DIR = tmp
    ctl.WATCHDOG_DIR = tmp / "watchdog"
    ctl.STATE_FILE = ctl.WATCHDOG_DIR / "state.json"
    ctl.LOCK_FILE = ctl.WATCHDOG_DIR / "state.lock"
    ctl.STATE_LOCK_DIR = ctl.WATCHDOG_DIR / "state.json.lock"
    ctl.WORKTREES_DIR = ctl.WATCHDOG_DIR / "worktrees"
    ctl.LOGS_DIR = ctl.WATCHDOG_DIR / "logs"
    ctl.ENV_CACHE_FILE = ctl.WATCHDOG_DIR / "ls_env.json"

    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "checkout", "-B", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "app.py").write_text("x = 1\\n", encoding="utf-8")
    (repo / ".gitignore").write_text("node_modules/\\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    sha1 = _git(repo, "rev-parse", "HEAD").stdout.strip()
    short1 = sha1[:7]

    # 1. Reject Git option injection across revision-accepting functions
    evil_rev = "--output=/tmp/should_not_exist"
    assert ctl.get_commit_info(repo, evil_rev) is None
    assert ctl.is_docs_only_commit(repo, evil_rev) is False
    assert ctl.queue_commit(repo, evil_rev, dispatch_now=False, force=True) is None
    assert ctl.apply_fix_branch(repo, evil_rev)["ok"] is False
    assert not Path("/tmp/should_not_exist").exists()

    # 2. prepare_worktree skips unignored .venv symlink, allows ignored node_modules, and preserves commits when reset=False
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "pkg.js").write_text("// ok\\n", encoding="utf-8")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "marker").write_text("unignored\\n", encoding="utf-8")
    wt_path, fb, _ = ctl.prepare_worktree(repo, sha1, reset=True)
    assert (wt_path / "node_modules").is_symlink(), "Gitignored node_modules should be symlinked"
    assert not (wt_path / ".venv").exists(), "Unignored .venv must NOT be symlinked into worktree"

    _git(wt_path, "config", "user.email", "t@example.com")
    _git(wt_path, "config", "user.name", "T")
    (wt_path / "app.py").write_text("x = 2\\n", encoding="utf-8")
    _git(wt_path, "add", "app.py")
    _git(wt_path, "commit", "-m", "fix: in worktree [auto-review]")
    wt_head_before = _git(wt_path, "rev-parse", "HEAD").stdout.strip()
    ctl.prepare_worktree(repo, sha1, reset=False)
    assert _git(wt_path, "rev-parse", "HEAD").stdout.strip() == wt_head_before, "prepare_worktree(reset=False) must preserve existing fix commits"

    # 3. apply_fix_branch safety guards
    # 3a. Dirty tracked file blocks apply
    (repo / "app.py").write_text("dirty = True\\n", encoding="utf-8")
    dirty_res = ctl.apply_fix_branch(repo, sha1)
    assert dirty_res["ok"] is False and "uncommitted" in dirty_res["error"].lower()
    _git(repo, "checkout", "--", "app.py")

    # 3b. Detached HEAD blocks apply
    _git(repo, "checkout", "--detach", sha1)
    det_res = ctl.apply_fix_branch(repo, sha1)
    assert det_res["ok"] is False and "detached" in det_res["error"].lower()
    _git(repo, "checkout", "main")

    # 3c. In-progress CHERRY_PICK_HEAD blocks apply
    cp_head = repo / ".git" / "CHERRY_PICK_HEAD"
    cp_head.write_text(sha1 + "\\n", encoding="utf-8")
    inprog_res = ctl.apply_fix_branch(repo, sha1)
    assert inprog_res["ok"] is False and "in-progress" in inprog_res["error"].lower()
    cp_head.unlink()

    # 3d. Untracked file collision blocks apply
    (wt_path / "new_fix.py").write_text("ok = True\\n", encoding="utf-8")
    _git(wt_path, "add", "new_fix.py")
    _git(wt_path, "commit", "-m", "fix: add new_fix.py [auto-review]")
    (repo / "new_fix.py").write_text("user untracked content\\n", encoding="utf-8")
    coll_res = ctl.apply_fix_branch(repo, sha1)
    assert coll_res["ok"] is False and "untracked" in coll_res["error"].lower()
    assert (repo / "new_fix.py").read_text(encoding="utf-8") == "user untracked content\\n"
    (repo / "new_fix.py").unlink()

    # 3e. Apply cleanly, then move main ahead with another commit and verify _is_fix_branch_applied via git cherry
    (repo / "other.py").write_text("other = 1\\n", encoding="utf-8")
    _git(repo, "add", "other.py")
    _git(repo, "commit", "-m", "unrelated main commit")
    main_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "cherry-pick", f"{sha1}..{fb}")
    assert ctl._is_fix_branch_applied(repo, sha1, fb) is True, "_is_fix_branch_applied must detect cherry-picked fix commits"

    # 3f. Stale/non-ancestor fix branch must be rejected
    _git(repo, "checkout", "-b", f"fix/watchdog-{main_before[:7]}", sha1)
    _git(repo, "checkout", "main")
    stale_res = ctl.apply_fix_branch(repo, main_before)
    assert stale_res["ok"] is False and "not based on commit" in stale_res["error"].lower()

    # 4. complete_job rejects FIXED_ON_BRANCH when 0 commits exist on branch
    (repo / "app.py").write_text("x = 10\\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat: next commit")
    sha2 = _git(repo, "rev-parse", "HEAD").stdout.strip()
    ctl.queue_commit(repo, sha2, dispatch_now=False, force=True)
    running_job = ctl.get_running_job(repo)
    assert running_job is not None and running_job["sha"] == sha2, f"Expected running/queued job for {sha2}, got {running_job}"
    comment_res = ctl.send_comment_to_running_audit(repo_root=repo, comment="Verify edge cases")
    assert comment_res.get("ok") is True, f"send_comment_to_running_audit failed: {comment_res}"
    comp_res = ctl.complete_job(repo, sha2, "FIXED_ON_BRANCH", "claimed fix", bugs_count=1, fixes_committed=True)
    assert comp_res["verdict"] == "NEEDS_ATTENTION", f"Expected downgrade when 0 commits exist: {comp_res}"
    assert comp_res["fixes_committed"] is False
    assert comp_res["fix_branch"] is None
    assert ctl.get_running_job(repo) is None
    no_comment_res = ctl.send_comment_to_running_audit(repo_root=repo, comment="No active job")
    assert no_comment_res.get("ok") is False

    # 5. Windows worktree path exclusion (Fix 10)
    assert ctl._is_watchdog_worktree_path("C:\\\\Users\\\\dev\\\\.gemini\\\\antigravity\\\\watchdog\\\\worktrees\\\\repo-123") is True
    assert ctl._is_watchdog_worktree_path("C:\\\\Users\\\\dev\\\\code\\\\app") is False

    # 6. send_comment_to_running_audit repo scoping and completed job-id rejection (Fix 5)
    repo_b = tmp / "repo_b"
    repo_b.mkdir()
    _git(repo_b, "init")
    _git(repo_b, "checkout", "-B", "main")
    _git(repo_b, "config", "user.email", "t@example.com")
    _git(repo_b, "config", "user.name", "T")
    (repo_b / "b.py").write_text("b = 1\\n", encoding="utf-8")
    _git(repo_b, "add", ".")
    _git(repo_b, "commit", "-m", "feat: repo b commit")
    sha_b = _git(repo_b, "rev-parse", "HEAD").stdout.strip()
    job_b = ctl.queue_commit(repo_b, sha_b, dispatch_now=False, force=True)
    assert job_b is not None
    wrong_repo_comment = ctl.send_comment_to_running_audit(repo_root=repo, comment="Must not hit repo B")
    assert wrong_repo_comment.get("ok") is False, f"Expected failure when queried repo is idle: {wrong_repo_comment}"
    b_job_after = next(j for j in ctl.load_state()["jobs"] if j["id"] == job_b["id"])
    assert not b_job_after.get("user_comment"), "Repo B job must not receive Repo A comment"
    completed_job_id = f"{ctl.repo_slug(repo)}-{sha2[:7]}"
    done_comment = ctl.send_comment_to_running_audit(repo_root=repo, comment="Dead job note", job_id=completed_job_id)
    assert done_comment.get("ok") is False, f"Completed job_id must not accept comments: {done_comment}"
    ctl.complete_job(repo_b, sha_b, "PASS", "done")

    # 7. continue_job must not fall back to unrelated commits when --sha or --job-id misses (Fix 9)
    miss_sha = ctl.continue_job(repo_root=repo, sha="deadbee")
    assert miss_sha.get("ok") is False, f"continue_job with unknown sha must fail: {miss_sha}"
    miss_id = ctl.continue_job(repo_root=repo, job_id="nonexistent-job-id")
    assert miss_id.get("ok") is False, f"continue_job with unknown job_id must fail: {miss_id}"

    # 8. sync_git_history preserves existing repos added concurrently during scan (Fix 11)
    repo_c = tmp / "repo_c"
    repo_c.mkdir()
    orig_inspect = ctl.inspect_repo_details
    injected = {"done": False}
    def inspect_with_concurrent_add(r):
        res = orig_inspect(r)
        if not injected["done"] and ctl.is_same_repo_path(r, repo):
            injected["done"] = True
            with ctl.StateLock():
                st_c = ctl.load_state()
                st_c.setdefault("repos", {})[str(repo_c)] = {"name": "repo_c", "baseline_sha": "abc"}
                ctl.save_state(st_c)
        return res
    with patch.object(ctl, "inspect_repo_details", side_effect=inspect_with_concurrent_add):
        ctl.sync_git_history([str(repo)])
    repos_after_sync = ctl.load_state()["repos"]
    assert any(ctl.is_same_repo_path(k, repo_c) for k in repos_after_sync), f"Concurrently added repo_c was dropped: {repos_after_sync}"

    # 9. execute_plan_in_agent mutex reservation, rollback, and reconcile CAS (Fix 7)
    ns_dir = repo / ".antigravity" / "next_steps"
    ns_dir.mkdir(parents=True, exist_ok=True)
    plan_file = ns_dir / "plan-1-test.md"
    plan_file.write_text("# Implementation Plan: Test\\n", encoding="utf-8")
    (ns_dir / "proposals.json").write_text(json.dumps({
        "proposals": [{
            "id": "prop-1-test",
            "title": "Test Concurrent Execution",
            "planFile": ".antigravity/next_steps/plan-1-test.md",
            "planPath": str(plan_file),
        }]
    }), encoding="utf-8")

    # 9a. Failed spawn rolls back reserved slot
    with patch.object(ctl, "spawn_plan_agent", return_value=None):
        fail_exec = ctl.execute_plan_in_agent(repo, "prop-1-test", spawn_agent=True)
        assert fail_exec.get("ok") is True and fail_exec.get("execution") is None
    assert "prop-1-test" not in ctl.load_execution_state(repo).get("executions", {}), "Failed spawn must roll back reserved running slot"

    # 9b. Two concurrent callers: only one spawns, second hits alreadyRunning
    spawn_calls = []
    barrier = threading.Event()
    def slow_spawn(r, t, md):
        spawn_calls.append(t)
        barrier.wait(timeout=2.0)
        return "conv-concurrent-1"
    results = []
    def run_exec():
        results.append(ctl.execute_plan_in_agent(repo, "prop-1-test", spawn_agent=True))
    with patch.object(ctl, "spawn_plan_agent", side_effect=slow_spawn), patch.object(ctl, "is_conversation_active", return_value=True):
        t1 = threading.Thread(target=run_exec)
        t2 = threading.Thread(target=run_exec)
        t1.start()
        time.sleep(0.1)
        t2.start()
        t2.join(timeout=3.0)
        barrier.set()
        t1.join(timeout=3.0)
    assert len(spawn_calls) == 1, f"Expected exactly 1 spawn_plan_agent call under concurrency, got {len(spawn_calls)}"
    assert any(r.get("ok") is True and r.get("conversationId") == "conv-concurrent-1" for r in results), results
    assert any(r.get("alreadyRunning") is True for r in results), results

    # 9c. reconcile_executions CAS does not overwrite a newer startedAt written while reconciling
    orig_is_active = ctl.is_conversation_active
    def bump_started_at(cid, max_age_seconds=900):
        ctl.mark_execution_running(repo, "prop-1-test", "conv-newer-2", "Test Concurrent Execution")
        return False
    with patch.object(ctl, "is_conversation_active", side_effect=bump_started_at):
        rec_out = ctl.reconcile_executions(repo)
    assert rec_out["executions"]["prop-1-test"]["status"] == "running", "reconcile_executions must not clobber newer execution start"
    assert rec_out["executions"]["prop-1-test"]["conversationId"] == "conv-newer-2"

    # 9d. Modular prompt path points to scripts/watchdog_ctl.py entrypoint (Fix 16)
    prompt_out = ctl.build_watchdog_prompt(job_b)
    assert f"{chr(34)}{ctl.CTL_SCRIPT_PATH}{chr(34)} complete" in prompt_out, f"Expected CTL_SCRIPT_PATH in prompt: {prompt_out}"
    assert "scripts/watchdog_ctl.py" in str(ctl.CTL_SCRIPT_PATH)

print("GIT_FIX_SAFETY_OK")
      `,
    ], { encoding: 'utf8', env: { ...process.env, WATCHDOG_DISABLE_AGENTAPI: '1', PYTHONDONTWRITEBYTECODE: '1' } });
    assert.ok(pyOut.includes('GIT_FIX_SAFETY_OK'));
  });

  // =========================================================================
  // 9. State Recovery, Read-Only SQLite, Brain Traversal, & Next Steps Engine
  // =========================================================================
  await runTest('scripts/watchdog_ctl.py: state recovery, read-only SQLite, brain confinement, Next Steps resilience', async () => {
    const pyOut = execFileSync('python3', [
      '-c',
      `
import sys, os, json, sqlite3, subprocess, tempfile
from pathlib import Path

sys.path.insert(0, ${JSON.stringify(rootDir)})
import scripts.watchdog_ctl as ctl

def _git(repo_dir, *args):
    return subprocess.run(["git", *args], cwd=repo_dir, check=True, capture_output=True, text=True)

with tempfile.TemporaryDirectory() as tmp_str:
    tmp = Path(tmp_str)
    ctl.APP_DATA_DIR = tmp
    ctl.WATCHDOG_DIR = tmp / "watchdog"
    ctl.STATE_FILE = ctl.WATCHDOG_DIR / "state.json"
    ctl.LOCK_FILE = ctl.WATCHDOG_DIR / "state.lock"
    ctl.STATE_LOCK_DIR = ctl.WATCHDOG_DIR / "state.json.lock"
    ctl.WORKTREES_DIR = ctl.WATCHDOG_DIR / "worktrees"
    ctl.LOGS_DIR = ctl.WATCHDOG_DIR / "logs"
    ctl.ENV_CACHE_FILE = ctl.WATCHDOG_DIR / "ls_env.json"
    ctl.WATCHDOG_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Corrupt state.json backup & recovery + schema sanitization
    ctl.STATE_FILE.write_text("{corrupt json", encoding="utf-8")
    recovered = ctl.load_state()
    assert isinstance(recovered["jobs"], list) and isinstance(recovered["repos"], dict)
    backups = list(ctl.WATCHDOG_DIR.glob("state.json.corrupt.*"))
    assert len(backups) == 1, f"Expected corrupt state backup, found {backups}"

    ctl.STATE_FILE.write_text(json.dumps({"repos": "bad", "jobs": ["not-a-dict", {"id": "ok"}]}), encoding="utf-8")
    sanitized = ctl.load_state()
    assert sanitized["repos"] == {}
    assert sanitized["jobs"] == [{"id": "ok"}]

    # 2. Brain path traversal guard & secret redaction in transcripts
    brain = tmp / "brain"
    outside_secret = tmp / "outside_secret.jsonl"
    outside_secret.write_text(json.dumps({"type": "USER_INPUT", "content": "LEAKED"}) + "\\n", encoding="utf-8")
    conv_dir = brain / "conv-safe-1" / ".system_generated" / "logs"
    conv_dir.mkdir(parents=True)
    (conv_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "content": "Fix auth using key sk-abcdefghijklmnopqrstuvwxyz123456 and Bearer secretTokenValue12345"}) + "\\n",
        encoding="utf-8",
    )
    old_brain = ctl.BRAIN_DIR
    ctl.BRAIN_DIR = brain
    try:
        assert ctl._resolve_brain_conv_dir("../outside_secret") is None
        assert ctl.get_conversation_user_requests("../outside_secret") == []
        assert ctl.is_conversation_active("../../etc") is False
        reqs = ctl.get_conversation_user_requests("conv-safe-1")
        assert len(reqs) == 1
        assert "sk-abcdefghijklmnopqrstuvwxyz" not in reqs[0]
        assert "secretTokenValue12345" not in reqs[0]
        assert "[REDACTED]" in reqs[0]
    finally:
        ctl.BRAIN_DIR = old_brain

    # 3. Logic-only repository still yields exactly 4 proposals + synthesis mutex + malformed proposals.json recovery
    logic_repo = tmp / "logic_repo"
    (logic_repo / "lib").mkdir(parents=True)
    (logic_repo / "lib" / "core.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    _git(logic_repo, "init")
    _git(logic_repo, "checkout", "-B", "main")
    _git(logic_repo, "config", "user.email", "t@example.com")
    _git(logic_repo, "config", "user.name", "T")
    _git(logic_repo, "add", ".")
    _git(logic_repo, "commit", "-m", "init core")

    ns_res = ctl.synthesize_next_steps(logic_repo, force=True)
    assert len(ns_res.get("proposals", [])) == 4, f"Logic-only repo must produce 4 proposals: {len(ns_res.get('proposals', []))}"

    ns_dir = logic_repo / ".antigravity" / "next_steps"
    proposals_file = ns_dir / "proposals.json"
    proposals_mtime_before_goal = proposals_file.stat().st_mtime
    ctl.atomic_write_json(ns_dir / "synthesis_state.json", {
        "status": "synthesizing",
        "startedAt": ctl.now_iso(),
        "baselineProposalsMtime": proposals_mtime_before_goal,
        "commitSha": "a" * 40,
        "shortSha": "aaaaaaa",
    })

    # A goal update during synthesis must not rewrite stale proposals or appear to complete synthesis.
    goal_res = ctl.save_goal_override(logic_repo, "Keep active synthesis running")
    assert proposals_file.stat().st_mtime == proposals_mtime_before_goal
    proposal_data = json.loads(proposals_file.read_text(encoding="utf-8"))
    proposal_data["goal"] = goal_res
    ctl.atomic_write_json(proposals_file, proposal_data)
    chk_goal_race = ctl.check_synthesis_status(logic_repo)
    assert chk_goal_race["synthesizing"] is True, f"Goal synchronization must not finish synthesis: {chk_goal_race}"

    mutex_res = ctl.dispatch_synthesis_agent(logic_repo)
    assert mutex_res.get("alreadyRunning") is True, f"Expected alreadyRunning mutex, got {mutex_res}"

    ctl.complete_synthesis(logic_repo)
    completed_proposals = json.loads(proposals_file.read_text(encoding="utf-8"))
    assert completed_proposals["goal"]["goal"] == goal_res["goal"], "Latest goal must be synchronized after synthesis completes"

    # Malformed proposals.json when synthesizer is stopped transitions cleanly to failed
    (ns_dir / "proposals.json").write_text("{broken json", encoding="utf-8")
    ctl.atomic_write_json(ns_dir / "synthesis_state.json", {
        "status": "synthesizing",
        "startedAt": "2020-01-01T00:00:00+00:00",
        "conversationId": "missing-conv",
    })
    chk_bad = ctl.check_synthesis_status(logic_repo)
    assert chk_bad["synthesizing"] is False
    assert chk_bad["status"] == "failed"

    # 4. Read-only SQLite handling (missing table / existing DB)
    db_file = tmp / "conv.db"
    sqlite3.connect(str(db_file)).close()
    old_db = ctl.CONVERSATION_SUMMARIES_DB
    ctl.CONVERSATION_SUMMARIES_DB = db_file
    try:
        assert ctl.get_project_conversations(logic_repo) == []
    finally:
        ctl.CONVERSATION_SUMMARIES_DB = old_db

    # 5. deep_analyze_codebase skips vendor/ and Pods/ directories (Fix 15)
    vendor_dir = logic_repo / "vendor"
    vendor_dir.mkdir(exist_ok=True)
    (vendor_dir / "lib.py").write_text("# TODO: vendor noise\\n", encoding="utf-8")
    pods_dir = logic_repo / "Pods"
    pods_dir.mkdir(exist_ok=True)
    (pods_dir / "pod.js").write_text("// FIXME: pod noise\\n", encoding="utf-8")
    ca_res = ctl.deep_analyze_codebase(logic_repo)
    assert not any("vendor/" in p or "Pods/" in p for p in ca_res["all_source_files"]), f"vendor/Pods must be skipped: {ca_res['all_source_files']}"
    assert not any("vendor noise" in t["text"] or "pod noise" in t["text"] for t in ca_res["todos"]), f"vendor/Pods TODOs must be skipped: {ca_res['todos']}"

    # 6. prune_stale_worktrees protects running jobs, removes abandoned dirs, and unlinks symlinks safely (Fix 13)
    protected_wt = ctl.WORKTREES_DIR / "active-wt"
    abandoned_wt = ctl.WORKTREES_DIR / "abandoned-wt"
    outside_target = tmp / "outside-keep"
    protected_wt.mkdir(parents=True, exist_ok=True)
    abandoned_wt.mkdir(parents=True, exist_ok=True)
    outside_target.mkdir(parents=True, exist_ok=True)
    (outside_target / "important.txt").write_text("keep", encoding="utf-8")
    sym_wt = ctl.WORKTREES_DIR / "sym-escape"
    os.symlink(str(outside_target), str(sym_wt))
    with ctl.StateLock():
        st_pw = ctl.default_state()
        st_pw["jobs"] = [{"id": "run-wt", "status": "running", "worktree_path": str(protected_wt)}]
        ctl.save_state(st_pw)
    prune_res = ctl.prune_stale_worktrees(max_age_hours=0.0)
    assert protected_wt.exists(), "Running job worktree must remain protected even at max_age_hours=0"
    assert not abandoned_wt.exists(), "Abandoned worktree must be removed"
    assert not sym_wt.is_symlink(), "Symlink inside WORKTREES_DIR must be unlinked"
    assert (outside_target / "important.txt").exists(), "Symlink target outside WORKTREES_DIR must never be deleted"

    # 7. invoke_agentapi stubbing, --title sanitization, language_server prefix, and error logging (Fix 13)
    bin_dir = tmp / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub_bin = bin_dir / "agentapi"
    ls_stub_bin = bin_dir / "language_server_macos"
    stub_code = """#!/usr/bin/env python3
import json, sys
if "fail-cmd" in sys.argv:
    print("simulated agentapi failure", file=sys.stderr)
    sys.exit(2)
print(json.dumps({"argv": sys.argv[1:]}))
"""
    for sb in (stub_bin, ls_stub_bin):
        sb.write_text(stub_code, encoding="utf-8")
        os.chmod(str(sb), 0o755)
    old_disable = os.environ.get("WATCHDOG_DISABLE_AGENTAPI")
    old_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE")
    try:
        os.environ["WATCHDOG_DISABLE_AGENTAPI"] = "1"
        assert ctl.invoke_agentapi(["new-conversation", "hi"], cwd=logic_repo) is None
        os.environ["WATCHDOG_DISABLE_AGENTAPI"] = "0"
        os.environ["ANTIGRAVITY_AGENTAPI_EXE"] = str(stub_bin)
        p_ok = ctl.invoke_agentapi(["new-conversation", "--title=Line1" + chr(10) + "Line2", "prompt body"], cwd=logic_repo)
        assert p_ok is not None and p_ok.returncode == 0
        parsed_argv = json.loads(p_ok.stdout)["argv"]
        assert parsed_argv[1] == "--title=Line1 Line2", f"Expected newline-sanitized title: {parsed_argv}"
        os.environ["ANTIGRAVITY_AGENTAPI_EXE"] = str(ls_stub_bin)
        p_ls = ctl.invoke_agentapi(["send-message", "cid-1", "hello"], cwd=logic_repo)
        assert p_ls is not None and json.loads(p_ls.stdout)["argv"][0] == "agentapi"
        p_err = ctl.invoke_agentapi(["fail-cmd"], cwd=logic_repo)
        assert p_err is not None and p_err.returncode == 2
        assert "simulated agentapi failure" in (ctl.LOGS_DIR / "agentapi.log").read_text(encoding="utf-8")
    finally:
        if old_disable is None:
            os.environ.pop("WATCHDOG_DISABLE_AGENTAPI", None)
        else:
            os.environ["WATCHDOG_DISABLE_AGENTAPI"] = old_disable
        if old_exe is None:
            os.environ.pop("ANTIGRAVITY_AGENTAPI_EXE", None)
        else:
            os.environ["ANTIGRAVITY_AGENTAPI_EXE"] = old_exe

print("STATE_AND_NS_OK")
      `,
    ], { encoding: 'utf8', env: { ...process.env, WATCHDOG_DISABLE_AGENTAPI: '1', PYTHONDONTWRITEBYTECODE: '1' } });
    assert.ok(pyOut.includes('STATE_AND_NS_OK'));
  });

  // =========================================================================
  // 10. Sidecar Native vs Standalone Mode (Preload Preservation)
  // =========================================================================
  await runTest('sidecars/panel/main.mjs: native mode preserves /preload.js while standalone mode inlines fallback', async () => {
    const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'wd-native-'));
    const fakeSdkDir = path.join(tmpRoot, 'node_modules', 'sidecar_sdk');
    const appData = path.join(tmpRoot, 'appdata');
    fs.mkdirSync(fakeSdkDir, { recursive: true });
    fs.mkdirSync(appData, { recursive: true });

    fs.writeFileSync(path.join(fakeSdkDir, 'package.json'), JSON.stringify({ name: 'sidecar_sdk', type: 'module', main: 'index.mjs' }));
    fs.writeFileSync(path.join(tmpRoot, 'hooks.mjs'), `
      export async function resolve(spec, ctx, next) {
        if (spec === 'sidecar_sdk') return { url: ${JSON.stringify(pathToFileURL(path.join(fakeSdkDir, 'index.mjs')).href)}, shortCircuit: true };
        return next(spec, ctx);
      }
    `);
    fs.writeFileSync(path.join(tmpRoot, 'register.mjs'), `import { register } from 'node:module';\nregister(${JSON.stringify(pathToFileURL(path.join(tmpRoot, 'hooks.mjs')).href)});\n`);
    fs.writeFileSync(path.join(fakeSdkDir, 'index.mjs'), `
      export class Response {
        constructor(body, opts = {}) { this.body = body; this.contentType = opts.contentType || 'text/plain'; this.status = opts.status || 200; this.headers = opts.headers; }
      }
      export class SidecarApp {
        constructor() { this.pages = new Map(); this.apis = new Map(); }
        page(p, h) { this.pages.set(p, h); }
        api(p, h, m = 'POST') { if (!this.apis.has(p)) this.apis.set(p, new Map()); this.apis.get(p).set(m, h); }
        async run() {
          const html = await this.pages.get('/')();
          const hasPreloadRoute = this.apis.has('/preload.js') || this.pages.has('/preload.js');
          console.log(JSON.stringify({
            hasNativePreloadTag: html.includes('<script src="/preload.js"></script>'),
            hasFallbackGuard: html.includes('if (!window.sidecar)'),
            overrodePreloadRoute: hasPreloadRoute,
          }));
          process.exit(0);
        }
      }
    `);

    try {
      const out = execFileSync(process.execPath, ['--import', pathToFileURL(path.join(tmpRoot, 'register.mjs')).href, path.join(rootDir, 'sidecars/panel/main.mjs')], {
        cwd: tmpRoot,
        encoding: 'utf8',
        env: {
          ...process.env,
          ANTIGRAVITY_SIDECAR_WEB_PORT: '19999',
          ANTIGRAVITY_APP_DATA_DIR: appData,
          NODE_PATH: path.join(tmpRoot, 'node_modules'),
          PYTHONDONTWRITEBYTECODE: '1',
        },
      });
      const parsed = JSON.parse(out.trim());
      assert.equal(parsed.hasNativePreloadTag, true, 'Native mode must preserve <script src="/preload.js"></script>');
      assert.equal(parsed.hasFallbackGuard, true, 'Native mode must include guarded fallback after native preload');
      assert.equal(parsed.overrodePreloadRoute, false, 'Native mode must NOT register /preload.js route');
    } finally {
      fs.rmSync(tmpRoot, { recursive: true, force: true });
    }
  });

  // =========================================================================
  // 11. Frontend applyFix Double-Click Mutex & Repo-Switch Cleanup
  // =========================================================================
  await runTest('sidecars/panel/app.js: applyFix double-click mutex and resetRepoTransientUI cleanup', async () => {
    const appJsCode = loadPanelBundleCode();
    const elements = new Map();
    const mkEl = (id) => {
      const el = {
        id, textContent: '', value: '', title: '', hidden: false, disabled: false,
        classList: { classes: new Set(), add(c) { this.classes.add(c); }, remove(c) { this.classes.delete(c); }, toggle(c, v) { if (v) this.classes.add(c); else this.classes.delete(c); } },
        dataset: {}, style: { setProperty() {} }, setAttribute() {}, getAttribute: () => '', removeAttribute() {},
        querySelector: () => null, querySelectorAll: () => [], addEventListener() {}, innerHTML: '',
      };
      elements.set(id, el);
      return el;
    };
    for (const id of ['report-card', 'ns-goal-edit-form', 'ns-goal-view', 'plan-modal', 'toast']) mkEl(id);

    let applyCalls = 0;
    let triggerCalls = 0;
    let cancelSynthCalls = [];
    let resolveApply;
    let triggerResponse = { ok: true };
    let resolveRefresh = null;
    const elementsMap = elements;
    const sandbox = {
      window: null,
      document: {
        getElementById: (id) => elementsMap.get(id) || mkEl(id),
        addEventListener() {},
        documentElement: mkEl('html'),
        hidden: false,
        querySelector: () => null,
        querySelectorAll: () => [],
      },
      location: { href: 'http://127.0.0.1:9999/?token=t', search: '?token=t' },
      sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
      localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
      URLSearchParams, setTimeout, clearTimeout, Promise, Date, JSON, Math, Number, String, Boolean, Array, Set, Map,
      addEventListener() {}, removeEventListener() {},
      getComputedStyle: () => ({ getPropertyValue: () => '#0b0f19' }),
      matchMedia: () => ({ matches: false }),
      console: { log() {}, warn() {}, error() {} },
      sidecar: {
        getWorkspaceUris: async () => [],
        fetch: async (url, opts = {}) => {
          if (url.includes('/api/apply-fix')) {
            applyCalls++;
            return await new Promise((res) => { resolveApply = res; });
          }
          if (url.includes('/api/trigger')) {
            triggerCalls++;
            return { ok: true, status: 200, json: async () => triggerResponse };
          }
          if (url.includes('/api/next-steps/refresh')) {
            return await new Promise((res) => { resolveRefresh = res; });
          }
          if (url.includes('/api/next-steps/cancel')) {
            cancelSynthCalls.push(opts.body);
            return { ok: true, status: 200, json: async () => ({ ok: true, proposals: [] }) };
          }
          return { ok: true, status: 200, json: async () => ({ ok: true, activeRepos: [], jobs: [] }) };
        },
      },
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(appJsCode, sandbox);

    const btn = mkEl('apply-btn');
    const p1 = sandbox.applyFix('/tmp/repo', 'abc1234', btn);
    const p2 = sandbox.applyFix('/tmp/repo', 'abc1234', btn);
    assert.equal(applyCalls, 1, 'Concurrent applyFix calls must be blocked by mutex');
    assert.equal(btn.disabled, true, 'Trigger button must be disabled while applyFix is in-flight');
    resolveApply({ ok: true, status: 200, json: async () => ({ ok: true, branch: 'main', message: 'Applied' }) });
    await Promise.all([p1, p2]);
    assert.equal(btn.disabled, false, 'Trigger button must be re-enabled after applyFix settles');

    // Theme media-query change updates data-theme when no inline --background is present
    let mqlChangeHandler = null;
    const htmlEl = elements.get('html');
    htmlEl.getAttribute = (k) => (k === 'data-theme' ? htmlEl._theme || '' : '');
    htmlEl.setAttribute = (k, v) => { if (k === 'data-theme') htmlEl._theme = v; };
    htmlEl.style.getPropertyValue = () => '';
    const themeSandbox = {
      ...sandbox,
      window: null,
      matchMedia: () => ({
        matches: true,
        addEventListener(ev, fn) { if (ev === 'change') mqlChangeHandler = fn; },
      }),
      getComputedStyle: () => ({ getPropertyValue: () => '#f8fafc' }),
    };
    themeSandbox.window = themeSandbox;
    vm.createContext(themeSandbox);
    vm.runInContext(appJsCode, themeSandbox);
    assert.equal(htmlEl._theme, 'light');
    mqlChangeHandler({ matches: false });
    assert.equal(htmlEl._theme, 'dark', 'OS dark mode switch must update data-theme to dark');
    mqlChangeHandler({ matches: true });
    assert.equal(htmlEl._theme, 'light', 'OS light mode switch must update data-theme to light');

    elements.get('report-card').hidden = false;
    elements.get('ns-goal-edit-form').hidden = false;
    elements.get('ns-goal-view').hidden = true;
    elements.get('plan-modal').hidden = false;
    sandbox.resetRepoTransientUI();
    assert.equal(elements.get('report-card').hidden, true);
    assert.equal(elements.get('ns-goal-edit-form').hidden, true);
    assert.equal(elements.get('ns-goal-view').hidden, false);
    assert.equal(elements.get('plan-modal').hidden, true);

    // Fix 4: runAudit must refuse when latest commit is already audited (action.kind === 'none')
    const repoA = {
      repoPath: '/tmp/repo-a',
      repoName: 'repo-a',
      branch: 'main',
      head: { sha: 'aaaa1111', shortSha: 'aaaa111', subject: 'init' },
      youngestCommit: { sha: 'aaaa1111', shortSha: 'aaaa111', subject: 'init' },
      proposals: [],
      executions: {},
      synthesizing: false,
    };
    const repoB = {
      repoPath: '/tmp/repo-b',
      repoName: 'repo-b',
      branch: 'main',
      head: { sha: 'bbbb2222', shortSha: 'bbbb222', subject: 'feat b' },
      youngestCommit: { sha: 'bbbb2222', shortSha: 'bbbb222', subject: 'feat b' },
      proposals: [],
      executions: {},
      synthesizing: false,
    };
    sandbox.renderDashboard({
      ok: true,
      activeRepos: [repoA, repoB],
      jobs: [{ id: 'j-done', repo_path: '/tmp/repo-a', sha: 'aaaa1111', short_sha: 'aaaa111', status: 'completed', verdict: 'PASS' }],
    });
    elements.get('input-audit-comment').value = 'accidental enter press';
    triggerCalls = 0;
    await sandbox.runAudit();
    assert.equal(triggerCalls, 0, 'runAudit must not call /api/trigger for already-audited commit');
    assert.equal(elements.get('input-audit-comment').value, 'accidental enter press', 'Comment input must not be cleared when trigger is skipped');

    // Fix 6 client: failed alreadyRunning comment delivery must keep comment text
    sandbox.renderDashboard({
      ok: true,
      activeRepos: [repoA, repoB],
      jobs: [{ id: 'j-run', repo_path: '/tmp/repo-a', sha: 'aaaa1111', short_sha: 'aaaa111', status: 'running', verdict: 'PENDING' }],
    });
    // Force trigger branch by simulating an un-synced active running job server-side
    sandbox.renderDashboard({ ok: true, activeRepos: [repoA, repoB], jobs: [] });
    elements.get('input-audit-comment').value = 'keep this note on error';
    triggerResponse = { ok: false, alreadyRunning: true, commentSent: false, shortSha: 'aaaa111', error: 'Delivery failed' };
    await sandbox.runAudit();
    assert.equal(triggerCalls, 1);
    assert.equal(elements.get('input-audit-comment').value, 'keep this note on error', 'Failed comment forwarding must preserve comment input');

    // Fix 8: switching repos during synthesis refresh hides Stop on Repo B and avoids cancelling Repo B
    sandbox.renderDashboard({ ok: true, activeRepos: [repoA, repoB], jobs: [] });
    const refreshPromise = sandbox.refreshProposals(false);
    await new Promise((r) => setTimeout(r, 10));
    sandbox.renderDashboard({ ok: true, activeRepos: [repoB], jobs: [] });
    assert.equal(elements.get('btn-cancel-synthesis-header').hidden, true, 'Stop button must be hidden on non-refreshing Repo B');
    assert.equal(elements.get('btn-refresh-proposals').classList.classes.has('spinning'), false, 'Refresh spinner must be removed on Repo B');
    await sandbox.cancelNextStepsRefresh();
    assert.equal(cancelSynthCalls.length, 0, 'Cancelling while viewing Repo B must not send cancel for Repo B');
    resolveRefresh({ ok: true, status: 'ready', proposals: [{ id: 'prop-1', title: 'Done' }] });
    await refreshPromise;
  });

  // =========================================================================
  // Summary
  // =========================================================================
  console.log(`\n========================================`);
  console.log(`Results: ${passed} passed, ${failed} failed`);
  console.log(`========================================\n`);

  process.exit(failed > 0 ? 1 : 0);
}

main().catch((err) => {
  console.error('Fatal test runner error:', err);
  process.exit(1);
});
