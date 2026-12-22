#!/usr/bin/env node
/**
 * Paneboard Real-UI Product Demo Recorder
 *
 * Launches the REAL Paneboard server (`serve.py`) against a clean, temporary seeded
 * environment (real temp git repos, sample Claude Code JSONL transcripts, sample
 * `.mcp.json`, and seeded `dock-data.local.json` — zero personal data or real user
 * paths), then records a crisp 1280x720 WebM walkthrough directly from the live app
 * using Playwright + Chrome CDP Page.startScreencast -> Canvas/MediaRecorder.
 *
 * Usage:
 *   node scripts/record_demo_video.mjs [--out <path>] [--poster <path>] [--port <num>] [--frames-dir <dir>]
 *
 * Environment overrides:
 *   CHROME_PATH      Path to Chrome/Chromium executable
 *   PLAYWRIGHT_PATH  Path to playwright / playwright-core module directory
 *   PYTHON_PATH      Path to Python executable (prefers ~/paneboard-venv when present)
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { execFileSync, spawn } from 'node:child_process';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { createRequire } from 'node:module';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..');
const require = createRequire(import.meta.url);

const WIDTH = 1280;
const HEIGHT = 720;
const FPS = 25;
const VIDEO_BITRATE = 6_000_000;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function parseArgs(argv) {
  const opts = {
    out: path.resolve(REPO_ROOT, 'docs/demo/paneboard-demo.webm'),
    poster: null,
    port: 18766,
    framesDir: null,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--out' && argv[i + 1]) opts.out = path.resolve(argv[++i]);
    else if (a === '--poster' && argv[i + 1]) opts.poster = path.resolve(argv[++i]);
    else if (a === '--port' && argv[i + 1]) opts.port = Number(argv[++i]) || 18766;
    else if (a === '--frames-dir' && argv[i + 1]) opts.framesDir = path.resolve(argv[++i]);
  }
  return opts;
}

function loadPlaywright() {
  const candidates = [
    process.env.PLAYWRIGHT_PATH,
    'playwright',
    'playwright-core',
    path.join(os.homedir(), '.agents', 'skills', 'playwright', 'node_modules', 'playwright'),
    path.join(os.homedir(), '.agents', 'skills', 'playwright', 'node_modules', 'playwright-core'),
  ].filter(Boolean);

  for (const mod of candidates) {
    try {
      const pw = require(mod);
      if (pw && pw.chromium) return pw;
    } catch {
      // try next candidate
    }
  }
  throw new Error(
    'Could not locate playwright/playwright-core. Set PLAYWRIGHT_PATH or install playwright.'
  );
}

function findChromeExecutable() {
  if (process.env.CHROME_PATH && fs.existsSync(process.env.CHROME_PATH)) {
    return process.env.CHROME_PATH;
  }

  const abDir = path.join(os.homedir(), '.agent-browser', 'browsers');
  if (fs.existsSync(abDir)) {
    try {
      const entries = fs
        .readdirSync(abDir)
        .filter((d) => d.startsWith('chrome-'))
        .sort()
        .reverse();
      for (const entry of entries) {
        const winBin = path.join(abDir, entry, 'chrome.exe');
        if (fs.existsSync(winBin)) return winBin;
        const linBin = path.join(abDir, entry, 'chrome');
        if (fs.existsSync(linBin)) return linBin;
        const macBin = path.join(
          abDir,
          entry,
          'Google Chrome for Testing.app',
          'Contents',
          'MacOS',
          'Google Chrome for Testing'
        );
        if (fs.existsSync(macBin)) return macBin;
      }
    } catch {
      // ignore
    }
  }

  const systemCandidates = [
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ];
  for (const p of systemCandidates) {
    if (fs.existsSync(p)) return p;
  }
  return undefined;
}

function findPythonExecutable() {
  if (process.env.PYTHON_PATH && fs.existsSync(process.env.PYTHON_PATH)) {
    return process.env.PYTHON_PATH;
  }
  const venvWin = path.join(os.homedir(), 'paneboard-venv', 'Scripts', 'python.exe');
  if (fs.existsSync(venvWin)) return venvWin;
  const venvPosix = path.join(os.homedir(), 'paneboard-venv', 'bin', 'python');
  if (fs.existsSync(venvPosix)) return venvPosix;
  return process.platform === 'win32' ? 'python' : 'python3';
}

function findFreePort(preferred) {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', () => {
      const srv2 = net.createServer();
      srv2.unref();
      srv2.on('error', reject);
      srv2.listen(0, '127.0.0.1', () => {
        const { port } = srv2.address();
        srv2.close(() => resolve(port));
      });
    });
    srv.listen(preferred, '127.0.0.1', () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

function repoIdFor(repoPath) {
  let abs = path.resolve(repoPath);
  if (process.platform === 'win32') abs = abs.toLowerCase();
  return 'r' + crypto.createHash('sha1').update(abs, 'utf8').digest('hex').slice(0, 10);
}

function encodeClaudeProject(repoPath) {
  const norm = path.resolve(repoPath).replace(/\\/g, '/').replace(/\/+$/, '');
  return norm.replace(/[^A-Za-z0-9]/g, '-');
}

function git(cwd, args, envExtra = {}) {
  return execFileSync('git', args, {
    cwd,
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'pipe'],
    env: {
      ...process.env,
      GIT_AUTHOR_NAME: 'Alex Rivera',
      GIT_AUTHOR_EMAIL: 'alex@example.com',
      GIT_COMMITTER_NAME: 'Alex Rivera',
      GIT_COMMITTER_EMAIL: 'alex@example.com',
      ...envExtra,
    },
  }).trim();
}

function isoAtOffset(msOffset) {
  return new Date(Date.now() + msOffset).toISOString();
}

function ymdOffset(dayOffset) {
  const d = new Date();
  d.setDate(d.getDate() + dayOffset);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function writeJsonl(filePath, rows) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, rows.map((r) => JSON.stringify(r)).join('\n') + '\n', 'utf8');
}

function buildClaudeTranscript({ cwd, branch, prompt, replyText, startedIso, updatedIso, usage, toolName }) {
  const mid1 = 'msg_' + crypto.randomBytes(8).toString('hex');
  const mid2 = 'msg_' + crypto.randomBytes(8).toString('hex');
  const tid = 'toolu_' + crypto.randomBytes(6).toString('hex');
  const midTs = new Date((Date.parse(startedIso) + Date.parse(updatedIso)) / 2).toISOString();

  return [
    {
      type: 'user',
      timestamp: startedIso,
      cwd,
      gitBranch: branch,
      message: { role: 'user', content: prompt },
    },
    {
      type: 'assistant',
      timestamp: midTs,
      cwd,
      gitBranch: branch,
      message: {
        id: mid1,
        role: 'assistant',
        model: 'claude-sonnet-4-6',
        content: [
          { type: 'text', text: 'Inspecting the repository state and preparing the change.' },
          { type: 'tool_use', id: tid, name: toolName || 'Edit', input: { path: 'src/index.ts' } },
        ],
        usage: {
          input_tokens: Math.round(usage.input * 0.45),
          output_tokens: Math.round(usage.output * 0.4),
          cache_creation_input_tokens: Math.round(usage.cacheCreation * 0.5),
          cache_read_input_tokens: Math.round(usage.cacheRead * 0.45),
        },
      },
    },
    {
      type: 'user',
      timestamp: midTs,
      cwd,
      gitBranch: branch,
      message: {
        role: 'user',
        content: [{ type: 'tool_result', tool_use_id: tid, content: replyText }],
      },
    },
    {
      type: 'assistant',
      timestamp: updatedIso,
      cwd,
      gitBranch: branch,
      message: {
        id: mid2,
        role: 'assistant',
        model: 'claude-sonnet-4-6',
        content: [{ type: 'text', text: replyText }],
        usage: {
          input_tokens: Math.round(usage.input * 0.55),
          output_tokens: Math.round(usage.output * 0.6),
          cache_creation_input_tokens: Math.round(usage.cacheCreation * 0.5),
          cache_read_input_tokens: Math.round(usage.cacheRead * 0.55),
        },
      },
    },
  ];
}

function createTempDemoRoot() {
  if (process.platform === 'win32') {
    const publicDir = 'C:\\Users\\Public';
    try {
      if (fs.existsSync(publicDir)) {
        return fs.mkdtempSync(path.join(publicDir, 'paneboard-demo-'));
      }
    } catch {
      // fall back to os.tmpdir()
    }
  }
  return fs.mkdtempSync(path.join(os.tmpdir(), 'paneboard-demo-'));
}

function createSeededDemoEnv(port) {
  const demoRoot = createTempDemoRoot();
  const demoHome = path.join(demoRoot, 'home');
  const demoData = path.join(demoRoot, 'data');
  const reposRoot = path.join(demoRoot, 'repos');
  const feRepo = path.join(reposRoot, 'app-frontend');
  const beRepo = path.join(reposRoot, 'app-backend');

  fs.mkdirSync(path.join(demoHome, 'AppData', 'Roaming'), { recursive: true });
  fs.mkdirSync(path.join(demoHome, 'AppData', 'Local'), { recursive: true });
  fs.mkdirSync(demoData, { recursive: true });
  fs.mkdirSync(feRepo, { recursive: true });
  fs.mkdirSync(beRepo, { recursive: true });

  // -------------------------------------------------------------------------
  // 1. Seed temp git repo: app-frontend (main, develop, feat/price)
  // -------------------------------------------------------------------------
  git(feRepo, ['init', '-b', 'main']);
  git(feRepo, ['config', 'core.pager', 'cat']);
  fs.writeFileSync(
    path.join(feRepo, 'README.md'),
    '# app-frontend\n\nResponsive web storefront.\n',
    'utf8'
  );
  fs.writeFileSync(
    path.join(feRepo, 'styles.css'),
    ':root { --accent: #4f7cff; --surface: #0b1020; }\n.price-tag { font-weight: 700; }\n',
    'utf8'
  );
  // Sample .mcp.json with unpinned npx + fake secret to verify redaction/masking in #/mcp
  fs.writeFileSync(
    path.join(feRepo, '.mcp.json'),
    JSON.stringify(
      {
        mcpServers: {
          github: {
            command: 'npx',
            args: ['@modelcontextprotocol/server-github'],
            env: {
              GITHUB_TOKEN: 'sk-demo-00000000000000000000000000003f',
            },
          },
          filesystem: {
            command: 'npx',
            args: ['-y', '@modelcontextprotocol/server-filesystem', '/workspace/app-frontend'],
          },
          playwright: {
            command: 'npx',
            args: ['@playwright/mcp', '--browser', 'chromium'],
          },
        },
      },
      null,
      2
    ),
    'utf8'
  );
  git(feRepo, ['add', '.']);
  const tInit = isoAtOffset(-36 * 3600 * 1000);
  git(feRepo, ['commit', '-m', 'Bootstrap app-frontend workspace'], {
    GIT_AUTHOR_DATE: tInit,
    GIT_COMMITTER_DATE: tInit,
  });

  // Prod commit on main -> "Done in prod"
  const tProd = isoAtOffset(-6 * 3600 * 1000);
  fs.writeFileSync(
    path.join(feRepo, 'themes.css'),
    '[data-theme="dark"] { --bg: #080b12; }\n[data-theme="light"] { --bg: #f6f8fc; }\n',
    'utf8'
  );
  git(feRepo, ['add', 'themes.css']);
  git(feRepo, ['commit', '-m', 'Add dark/light theme swatches'], {
    GIT_AUTHOR_DATE: tProd,
    GIT_COMMITTER_DATE: tProd,
  });
  const shaProd = git(feRepo, ['rev-parse', '--short=7', 'HEAD']);

  // Create develop at main
  git(feRepo, ['checkout', '-b', 'develop']);

  // Unmerged feature branch commit -> "Not merged"
  git(feRepo, ['checkout', '-b', 'feat/price']);
  const tUnmerged = isoAtOffset(-2 * 3600 * 1000);
  fs.writeFileSync(
    path.join(feRepo, 'styles.css'),
    ':root { --accent: #4f7cff; --surface: #0b1020; }\n@media (max-width: 640px) { .price-tag { font-size: 14px; } }\n',
    'utf8'
  );
  git(feRepo, ['add', 'styles.css']);
  git(feRepo, ['commit', '-m', 'Fix mobile price tag breakpoint'], {
    GIT_AUTHOR_DATE: tUnmerged,
    GIT_COMMITTER_DATE: tUnmerged,
  });
  const shaUnmerged = git(feRepo, ['rev-parse', '--short=7', 'HEAD']);

  // -------------------------------------------------------------------------
  // 2. Seed temp git repo: app-backend (main, develop + uncommitted audit note)
  // -------------------------------------------------------------------------
  git(beRepo, ['init', '-b', 'main']);
  git(beRepo, ['config', 'core.pager', 'cat']);
  fs.writeFileSync(path.join(beRepo, 'README.md'), '# app-backend\n\nLocal API service.\n', 'utf8');
  fs.writeFileSync(path.join(beRepo, 'server.py'), 'def health():\n    return {"ok": True}\n', 'utf8');
  git(beRepo, ['add', '.']);
  git(beRepo, ['commit', '-m', 'Bootstrap app-backend API'], {
    GIT_AUTHOR_DATE: tInit,
    GIT_COMMITTER_DATE: tInit,
  });

  // Dev commit on develop -> "Done in dev"
  git(beRepo, ['checkout', '-b', 'develop']);
  const tDev = isoAtOffset(-4 * 3600 * 1000);
  fs.writeFileSync(
    path.join(beRepo, 'budget.py'),
    'def pause_on_warn(pct):\n    return pct >= 80.0\n',
    'utf8'
  );
  git(beRepo, ['add', 'budget.py']);
  git(beRepo, ['commit', '-m', 'Wire token budget pause toggle'], {
    GIT_AUTHOR_DATE: tDev,
    GIT_COMMITTER_DATE: tDev,
  });
  const shaDev = git(beRepo, ['rev-parse', '--short=7', 'HEAD']);

  // Leave 1 uncommitted working-tree file so session 4 resolves as "Uncommitted"
  fs.writeFileSync(
    path.join(beRepo, 'mcp-audit.md'),
    '# MCP Config Audit\n\n- Flag unpinned npx packages\n- Verify masked token env vars\n',
    'utf8'
  );

  // -------------------------------------------------------------------------
  // 3. Seed user-level MCP configs (Claude Code + Gemini CLI) inside demoHome
  // -------------------------------------------------------------------------
  fs.writeFileSync(
    path.join(demoHome, '.claude.json'),
    JSON.stringify(
      {
        mcpServers: {
          context7: {
            command: 'npx',
            args: ['-y', '@upstash/context7-mcp'],
          },
        },
      },
      null,
      2
    ),
    'utf8'
  );
  fs.mkdirSync(path.join(demoHome, '.gemini'), { recursive: true });
  fs.writeFileSync(
    path.join(demoHome, '.gemini', 'settings.json'),
    JSON.stringify(
      {
        mcpServers: {
          memory: {
            command: 'npx',
            args: ['-y', '@modelcontextprotocol/server-memory'],
          },
        },
      },
      null,
      2
    ),
    'utf8'
  );

  // -------------------------------------------------------------------------
  // 4. Seed sample Claude Code JSONL transcripts (outcomes + insights + budget)
  // -------------------------------------------------------------------------
  const claudeProjectsRoot = path.join(demoHome, '.claude', 'projects');
  const feEnc = encodeClaudeProject(feRepo);
  const beEnc = encodeClaudeProject(beRepo);

  // Ensure all 4 today sessions stay within today's local calendar day so dailyTokens hits ~85% (WARN)
  const now = Date.now();
  const localMidnight = new Date();
  localMidnight.setHours(0, 5, 0, 0);
  const clampToday = (msAgo) => new Date(Math.max(localMidnight.getTime(), now - msAgo)).toISOString();

  const sessionsSeed = [
    {
      pdir: feEnc,
      sid: '11111111-1111-4111-8111-111111111101',
      cwd: feRepo,
      branch: 'feat/price',
      prompt: 'Fix mobile price tag breakpoint',
      replyText: `Updated responsive styles and committed.\n[feat/price ${shaUnmerged}] Fix mobile price tag breakpoint`,
      startedIso: clampToday(125 * 60 * 1000),
      updatedIso: clampToday(115 * 60 * 1000),
      usage: { input: 68000, output: 19000, cacheCreation: 58000, cacheRead: 210000 },
      toolName: 'Edit',
    },
    {
      pdir: beEnc,
      sid: '22222222-2222-4222-8222-222222222202',
      cwd: beRepo,
      branch: 'develop',
      prompt: 'Wire token budget pause toggle',
      replyText: `Added pause-on-warn helper and committed to develop.\n[develop ${shaDev}] Wire token budget pause toggle`,
      startedIso: clampToday(245 * 60 * 1000),
      updatedIso: clampToday(235 * 60 * 1000),
      usage: { input: 54000, output: 16000, cacheCreation: 50000, cacheRead: 165000 },
      toolName: 'Write',
    },
    {
      pdir: feEnc,
      sid: '33333333-3333-4333-8333-333333333303',
      cwd: feRepo,
      branch: 'main',
      prompt: 'Add dark/light theme swatches',
      replyText: `Shipped contrast-checked theme variables on main.\n[main ${shaProd}] Add dark/light theme swatches`,
      startedIso: clampToday(365 * 60 * 1000),
      updatedIso: clampToday(355 * 60 * 1000),
      usage: { input: 48000, output: 15000, cacheCreation: 42000, cacheRead: 140000 },
      toolName: 'Edit',
    },
    {
      pdir: beEnc,
      sid: '44444444-4444-4444-8444-444444444404',
      cwd: beRepo,
      branch: 'develop',
      prompt: 'Audit MCP config flags',
      replyText: 'Drafted mcp-audit.md with unpinned npx checks and token masking notes. Ready for review before committing.',
      startedIso: clampToday(25 * 60 * 1000),
      updatedIso: clampToday(15 * 60 * 1000),
      usage: { input: 24000, output: 9000, cacheCreation: 22000, cacheRead: 75000 },
      toolName: 'Read',
    },
    // Earlier this week (2 days ago) for nice multi-day bar charts in Insights
    {
      pdir: feEnc,
      sid: '55555555-5555-4555-8555-555555555505',
      cwd: feRepo,
      branch: 'main',
      prompt: 'Bootstrap workspace layout tokens',
      replyText: `Initialized workspace layout tokens on main.\n[main ${shaProd}] Add dark/light theme swatches`,
      startedIso: isoAtOffset(-50 * 3600 * 1000),
      updatedIso: isoAtOffset(-49 * 3600 * 1000),
      usage: { input: 92000, output: 24000, cacheCreation: 74000, cacheRead: 310000 },
      toolName: 'Bash',
    },
  ];

  for (const s of sessionsSeed) {
    const outPath = path.join(claudeProjectsRoot, s.pdir, `${s.sid}.jsonl`);
    writeJsonl(outPath, buildClaudeTranscript(s));
  }

  // -------------------------------------------------------------------------
  // 5. Seed paneboard.config.json & dock-data.local.json
  // -------------------------------------------------------------------------
  const configPath = path.join(demoRoot, 'paneboard.config.json');
  fs.writeFileSync(
    configPath,
    JSON.stringify(
      {
        host: '127.0.0.1',
        port,
        dataDir: demoData,
        sources: {
          git: { repos: [feRepo, beRepo] },
          claudeSessions: { root: claudeProjectsRoot },
          agy: { root: path.join(demoHome, '.gemini') },
        },
        budgets: {
          dailyTokens: 500000,
          weeklyTokens: 2500000,
          pauseOnCap: false,
        },
        terminals: {
          enabled: true,
          maxSessions: 6,
        },
      },
      null,
      2
    ),
    'utf8'
  );

  const feRepoId = repoIdFor(feRepo);
  const beRepoId = repoIdFor(beRepo);
  const defaultShell = process.platform === 'win32' ? 'shell:pwsh' : 'shell:zsh';

  const today = ymdOffset(0);
  const dockState = {
    user: { name: 'Alex Rivera' },
    theme: 'dark',
    focusLen: 25,
    focusGoal: 120,
    projects: [
      { id: 'p1', name: 'Storefront UI', color: '#7c9cff', status: 'On track', pinned: true },
      { id: 'p2', name: 'API Gateway', color: '#5eead4', status: 'In progress', pinned: true },
      { id: 'p3', name: 'MCP Audit', color: '#ffb86b', status: 'In review', pinned: true },
      { id: 'p4', name: 'Release v1.0', color: '#c4a1ff', status: 'Planning', pinned: false },
    ],
    tasks: [
      { id: 't1', title: 'Review mobile price tag breakpoint PR', project: 'p1', priority: 'high', due: today, done: false, doneAt: null },
      { id: 't2', title: 'Verify token budget pause banner', project: 'p2', priority: 'urgent', due: today, done: false, doneAt: null },
      { id: 't3', title: 'Pin unversioned npx MCP server', project: 'p3', priority: 'high', due: ymdOffset(1), done: false, doneAt: null },
      { id: 't4', title: 'Smoke test 6 WCAG AA themes', project: 'p1', priority: 'normal', due: ymdOffset(2), done: false, doneAt: null },
      { id: 't5', title: 'Ship dark/light swatch tokens', project: 'p1', priority: 'high', due: today, done: true, doneAt: today },
      { id: 't6', title: 'Add HMAC audit chain verification', project: 'p2', priority: 'normal', due: ymdOffset(-1), done: true, doneAt: ymdOffset(-1) },
      { id: 't7', title: 'Document local-only 127.0.0.1 binding', project: 'p4', priority: 'normal', due: ymdOffset(-2), done: true, doneAt: ymdOffset(-2) },
    ],
    events: [
      { id: 'ev1', title: 'Frontend standup', date: ymdOffset(1), time: '09:30', dur: 15, kind: 'meeting', who: 'Storefront UI' },
      { id: 'ev2', title: 'Security & MCP review', date: ymdOffset(1), time: '11:00', dur: 30, kind: 'meeting', who: 'Maya, Devin' },
      { id: 'ev3', title: 'Deep work: Outcomes QA', date: ymdOffset(1), time: '14:00', dur: 90, kind: 'focus', who: 'Release v1.0' },
      { id: 'ev4', title: 'Release v1.0 checklist', date: ymdOffset(2), time: '10:30', dur: 45, kind: 'meeting', who: 'Elena, Maya' },
    ],
    team: [
      { id: 'm1', name: 'Maya Chen', role: 'Design lead', status: 'online', note: 'Checking WCAG contrast ratios', color: '#7c9cff' },
      { id: 'm2', name: 'Devin Patel', role: 'Systems engineer', status: 'focus', note: 'Testing PTY containment', color: '#5eead4' },
      { id: 'm3', name: 'Elena Novak', role: 'Product manager', status: 'online', note: 'Prepping v1.0 launch notes', color: '#ffb86b' },
    ],
    focus: { date: today, minutes: 75, sessions: 3 },
    focusLog: [9.5, 11.5, 10.0, 13.0, 12.5, 14.0, 13.5, 8.5],
    ui: {
      filter: 'all',
      q: '',
      project: '',
      notifSeen: true,
      calSel: today,
      usagePeriod: 'week',
      usageLimits: { claude: {}, agy: {} },
    },
    favorites: {
      profile: { user: '', name: 'Alex Rivera', bio: 'Local-first developer tools & multi-agent workflows' },
      items: [
        {
          id: 'fav1',
          cat: 'cli',
          title: 'cli/cli',
          owner: 'cli',
          repo: 'cli',
          url: 'https://github.com/cli/cli',
          note: 'GitHub official CLI',
          pinned: true,
          addedAt: isoAtOffset(-86400 * 1000),
        },
        {
          id: 'fav2',
          cat: 'cli',
          title: 'BurntSushi/ripgrep',
          owner: 'BurntSushi',
          repo: 'ripgrep',
          url: 'https://github.com/BurntSushi/ripgrep',
          note: 'Fast recursive search',
          pinned: true,
          addedAt: isoAtOffset(-86400 * 1000),
        },
      ],
    },
    launchGroups: [
      {
        id: 'lg-fe-morning',
        name: 'FE morning',
        layout: 2,
        items: [
          { adapter: defaultShell, repo: feRepoId },
          { adapter: defaultShell, repo: beRepoId },
        ],
      },
      {
        id: 'lg-release-check',
        name: 'Release check',
        layout: 2,
        items: [
          { adapter: defaultShell, repo: feRepoId },
          { adapter: defaultShell, repo: feRepoId },
        ],
      },
    ],
    pinnedCommands: [
      { id: 'pc-status', label: 'Git status (short)', command: 'git status -sb', hint: 'any shell' },
      { id: 'pc-log', label: 'Recent commits', command: 'git log --oneline -n 5', hint: 'any shell' },
      { id: 'pc-branch', label: 'List branches', command: 'git branch -vv', hint: 'any shell' },
    ],
    outcomeTags: {},
  };

  fs.writeFileSync(
    path.join(demoData, 'dock-data.local.json'),
    JSON.stringify(
      {
        version: 1,
        rev: 1,
        updatedAt: new Date().toISOString(),
        state: dockState,
      },
      null,
      2
    ),
    'utf8'
  );

  return {
    demoRoot,
    demoHome,
    demoData,
    configPath,
    feRepo,
    beRepo,
    feRepoId,
    beRepoId,
    shaProd,
    shaDev,
    shaUnmerged,
  };
}

function startPaneboardServer(envInfo, port) {
  const pythonBin = findPythonExecutable();
  const servePy = path.join(REPO_ROOT, 'serve.py');
  console.log('Python executable:', pythonBin);
  console.log('Launching real serve.py on port:', port);

  const child = spawn(pythonBin, [servePy], {
    cwd: REPO_ROOT,
    stdio: ['ignore', 'pipe', 'pipe'],
    env: {
      ...process.env,
      PANEBOARD_CONFIG: envInfo.configPath,
      PANEBOARD_DATA_DIR: envInfo.demoData,
      PANEBOARD_PORT: String(port),
      PANEBOARD_TERMINALS: '1',
      USERPROFILE: envInfo.demoHome,
      HOME: envInfo.demoHome,
      APPDATA: path.join(envInfo.demoHome, 'AppData', 'Roaming'),
      LOCALAPPDATA: path.join(envInfo.demoHome, 'AppData', 'Local'),
      USERNAME: 'demo',
      USER: 'demo',
      PYTHONUTF8: '1',
    },
  });

  const logs = [];
  child.stdout.on('data', (d) => logs.push(String(d)));
  child.stderr.on('data', (d) => logs.push(String(d)));
  return { child, logs };
}

async function waitForServer(baseUrl, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const r = await fetch(`${baseUrl}/api/terminals/status`, { cache: 'no-store' });
      if (r.ok) {
        const j = await r.json();
        if (j && j.enabled === true) return j;
      }
    } catch {
      // retry
    }
    await sleep(250);
  }
  throw new Error(`Timed out waiting for Paneboard server at ${baseUrl}`);
}

async function warmServerEndpoints(baseUrl) {
  // Pre-warm Outcomes, Insights, Usage, Budget, MCP so zero "warming..." spinners appear on video
  for (let i = 0; i < 15; i++) {
    const [oc, ins, usg, bud, mcp] = await Promise.all([
      fetch(`${baseUrl}/api/sessions/outcomes?days=30`).then((r) => r.json()).catch(() => null),
      fetch(`${baseUrl}/api/session-insights?days=30`).then((r) => r.json()).catch(() => null),
      fetch(`${baseUrl}/api/usage-summary?period=week`).then((r) => r.json()).catch(() => null),
      fetch(`${baseUrl}/api/budget`).then((r) => r.json()).catch(() => null),
      fetch(`${baseUrl}/api/mcp`).then((r) => r.json()).catch(() => null),
    ]);
    const ready =
      oc && Array.isArray(oc.items) &&
      ins && ins.status !== 'warming' &&
      usg && usg.status !== 'warming' &&
      bud && bud.status !== 'warming' &&
      mcp && Array.isArray(mcp.clients);
    if (ready) {
      return { oc, ins, usg, bud, mcp };
    }
    await sleep(350);
  }
  return {};
}

async function apiPost(baseUrl, csrfToken, routePath, body) {
  const r = await fetch(`${baseUrl}${routePath}`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Paneboard-Token': csrfToken,
      Origin: baseUrl,
    },
    body: JSON.stringify(body),
  });
  const j = await r.json().catch(() => null);
  return { ok: r.ok, status: r.status, j };
}

async function sendWithConfirm(baseUrl, tok, sid, text) {
  let res = await apiPost(baseUrl, tok, `/api/terminals/${encodeURIComponent(sid)}/send`, {
    text,
    enter: true,
  });
  if (res.ok && res.j && res.j.needs_confirm && res.j.token) {
    res = await apiPost(baseUrl, tok, `/api/terminals/${encodeURIComponent(sid)}/send`, {
      text,
      enter: true,
      confirm_token: res.j.token,
    });
  }
  if (!res.ok || !res.j || !res.j.sent) {
    throw new Error(
      `sendWithConfirm failed for ${sid} ("${text}"): status=${res.status} body=${JSON.stringify(res.j)}`
    );
  }
  return res.j;
}

async function waitForShellOutput(baseUrl, sid, timeoutMs = 6000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const r = await fetch(`${baseUrl}/api/terminals/${encodeURIComponent(sid)}/read?since=0`)
      .then((x) => x.json())
      .catch(() => null);
    const lines = (r && r.screen && Array.isArray(r.screen.lines) ? r.screen.lines.join('\n') : '').trim();
    const chunks = r && Array.isArray(r.chunks) ? r.chunks.length : 0;
    if (lines.length > 0 || chunks > 0) return r;
    await sleep(250);
  }
  return null;
}

async function setupDemoTerminals(baseUrl, termStatus, feRepoId, personalRegexes) {
  const csrfRes = await fetch(`${baseUrl}/api/csrf`).then((r) => r.json());
  const tok = csrfRes && csrfRes.token;
  if (!tok) throw new Error('Could not obtain CSRF token from /api/csrf');

  const adapters = Array.isArray(termStatus.adapters) ? termStatus.adapters : [];
  const preferredOrder = ['shell:pwsh', 'shell:powershell', 'shell:zsh', 'shell:bash', 'shell:cmd'];
  let shellId = '';
  for (const id of preferredOrder) {
    if (adapters.some((a) => a.id === id && a.installed)) {
      shellId = id;
      break;
    }
  }
  if (!shellId) {
    const first = adapters.find((a) => a.installed);
    if (!first) throw new Error('No installed shell adapter found in /api/terminals/status');
    shellId = first.id;
  }

  // Launch 2 live shells in app-frontend so Layout 2, Broadcast, AND Relay (same-repo peer!) all work live
  const s1Res = await apiPost(baseUrl, tok, '/api/terminals', { adapter: shellId, repo: feRepoId });
  const s2Res = await apiPost(baseUrl, tok, '/api/terminals', { adapter: shellId, repo: feRepoId });
  if (!s1Res.ok || !s2Res.ok) {
    throw new Error(
      `Failed to launch demo terminals: s1=${s1Res.status} ${JSON.stringify(s1Res.j)} s2=${s2Res.status} ${JSON.stringify(s2Res.j)}`
    );
  }
  const sid1 = s1Res.j.session.id;
  const sid2 = s2Res.j.session.id;
  console.log('Launched live managed sessions:', sid1, sid2, 'adapter:', shellId);

  // Wait for both shells to emit their initial prompt before sending prompt customization
  await Promise.all([waitForShellOutput(baseUrl, sid1), waitForShellOutput(baseUrl, sid2)]);
  await sleep(600);

  const isPs = shellId === 'shell:pwsh' || shellId === 'shell:powershell';
  const isCmd = shellId === 'shell:cmd';

  // Confirm prompt-rewrite + screen clear via strict-mode confirm_token so no host temp paths ever render
  for (const sid of [sid1, sid2]) {
    if (isPs) {
      await sendWithConfirm(baseUrl, tok, sid, 'function prompt { "PS ~/app-frontend> " }');
      await sleep(450);
      await sendWithConfirm(baseUrl, tok, sid, 'Clear-Host');
    } else if (isCmd) {
      await sendWithConfirm(baseUrl, tok, sid, 'prompt ~/app-frontend$G');
      await sleep(450);
      await sendWithConfirm(baseUrl, tok, sid, 'cls');
    } else {
      await sendWithConfirm(baseUrl, tok, sid, 'PS1="~/app-frontend$ "');
      await sleep(450);
      await sendWithConfirm(baseUrl, tok, sid, 'clear');
    }
  }

  await sleep(800);

  // Verify screen buffers are completely free of host temp paths; clear once more if needed
  for (const sid of [sid1, sid2]) {
    const r = await fetch(`${baseUrl}/api/terminals/${encodeURIComponent(sid)}/read?since=0`)
      .then((x) => x.json())
      .catch(() => null);
    const screenText = r && r.screen && Array.isArray(r.screen.lines) ? r.screen.lines.join('\n') : '';
    if (personalRegexes.some((rx) => rx.test(screenText))) {
      await sendWithConfirm(baseUrl, tok, sid, isPs ? 'Clear-Host' : isCmd ? 'cls' : 'clear');
      await sleep(600);
    }
  }

  // Run real git commands (with --no-pager so less never opens) to fill both 32-row VT screens cleanly
  const pane1Cmds = isPs
    ? [
        'git --no-pager log --stat -n 3',
        'git --no-pager branch -vv',
        'Get-ChildItem -Name',
        'git status -sb',
      ]
    : [
        'git --no-pager log --stat -n 3',
        'git --no-pager branch -vv',
        'ls',
        'git status -sb',
      ];
  const pane2Cmds = [
    'git --no-pager log --stat -n 2',
    'git --no-pager show --stat HEAD',
    'git --no-pager log --graph --oneline --decorate --all -n 6',
    'git status -sb',
  ];

  for (const cmd of pane1Cmds) {
    await sendWithConfirm(baseUrl, tok, sid1, cmd);
    await sleep(360);
  }
  for (const cmd of pane2Cmds) {
    await sendWithConfirm(baseUrl, tok, sid2, cmd);
    await sleep(360);
  }

  // Wait until both sessions settle to idle (so Relay target is ready too!)
  const deadline = Date.now() + 10000;
  while (Date.now() < deadline) {
    await sleep(400);
    const listRes = await fetch(`${baseUrl}/api/terminals`).then((r) => r.json()).catch(() => null);
    const sessions = (listRes && listRes.sessions) || [];
    const st1 = (sessions.find((s) => s.id === sid1) || {}).status;
    const st2 = (sessions.find((s) => s.id === sid2) || {}).status;
    if (st1 === 'idle' && st2 === 'idle') break;
  }

  // Confirm screen buffers are populated and clean before opening the browser
  for (const sid of [sid1, sid2]) {
    const r = await fetch(`${baseUrl}/api/terminals/${encodeURIComponent(sid)}/read?since=0`)
      .then((x) => x.json())
      .catch(() => null);
    const lines = r && r.screen && Array.isArray(r.screen.lines) ? r.screen.lines : [];
    const nonEmpty = lines.filter((l) => l.trim()).length;
    console.log(`Session ${sid} screen non-empty rows: ${nonEmpty}/${lines.length}`);
  }

  return { sid1, sid2, shellId, csrfToken: tok };
}

function loadPersonalRegexes() {
  // Same sources as scripts/check_personal_strings.py: env PERSONAL_STRINGS, else the gitignored
  // .personal-strings.local at the repo root. Neither is in the public repo.
  let raw = process.env.PERSONAL_STRINGS || '';
  if (!raw.trim()) {
    const p = path.join(REPO_ROOT, '.personal-strings.local');
    if (!fs.existsSync(p)) return [];
    raw = fs.readFileSync(p, 'utf8');
  }
  return raw
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith('#'))
    .map((pat) => new RegExp(pat, 'i'));
}

async function assertZeroPersonalStrings(page, sceneLabel, regexes) {
  if (!regexes.length) return;
  const text = await page.evaluate(() => document.body.innerText || '');
  for (const rx of regexes) {
    const m = rx.exec(text);
    if (m) {
      const idx = m.index;
      const before = text.slice(Math.max(0, idx - 32), idx).replace(/\s+/g, ' ');
      const after = text.slice(idx + m[0].length, idx + m[0].length + 32).replace(/\s+/g, ' ');
      const elemHint = await page.evaluate((patSrc) => {
        const re = new RegExp(patSrc, 'i');
        const nodes = document.querySelectorAll('pre, code, article, section, td, p, span, li');
        for (const el of nodes) {
          if (el.children.length === 0 && re.test(el.textContent || '')) {
            return `${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}${el.className ? '.' + String(el.className).trim().replace(/\s+/g, '.') : ''}`;
          }
        }
        return 'unknown-element';
      }, rx.source);
      throw new Error(
        `Personal-string guard tripped on scene "${sceneLabel}" in <${elemHint}> (pattern: ${rx}, context: "...${before}<MATCH>${after}...")`
      );
    }
  }
}

async function injectDemoOverlay(page) {
  await page.evaluate(() => {
    if (document.getElementById('__demoOverlayRoot')) return;

    const style = document.createElement('style');
    style.id = '__demoOverlayStyle';
    style.textContent = `
      #__demoCursor {
        position: fixed;
        left: 0;
        top: 0;
        width: 24px;
        height: 24px;
        pointer-events: none;
        z-index: 2147483647;
        transform: translate3d(-100px, -100px, 0);
        filter: drop-shadow(0 3px 6px rgba(0, 0, 0, 0.55));
        will-change: transform;
      }
      #__demoRipple {
        position: fixed;
        left: 0;
        top: 0;
        width: 34px;
        height: 34px;
        margin-left: -17px;
        margin-top: -17px;
        border-radius: 50%;
        border: 2.5px solid #82a2ff;
        background: rgba(130, 162, 255, 0.22);
        pointer-events: none;
        z-index: 2147483646;
        opacity: 0;
        transform: translate3d(-100px, -100px, 0) scale(0.35);
      }
      #__demoRipple.pop {
        animation: __demoPop 420ms cubic-bezier(0.2, 0.8, 0.2, 1) forwards;
      }
      @keyframes __demoPop {
        0% { opacity: 0.95; transform: translate3d(var(--rx), var(--ry), 0) scale(0.35); }
        100% { opacity: 0; transform: translate3d(var(--rx), var(--ry), 0) scale(1.65); }
      }
      #__demoCaption {
        position: fixed;
        left: 18px;
        bottom: 18px;
        z-index: 2147483640;
        pointer-events: none;
        display: flex;
        align-items: center;
        gap: 12px;
        max-width: 640px;
        padding: 10px 16px;
        border-radius: 14px;
        background: rgba(9, 13, 24, 0.9);
        color: #f4f7ff;
        border: 1px solid rgba(130, 162, 255, 0.38);
        box-shadow: 0 12px 32px rgba(0, 0, 0, 0.48);
        backdrop-filter: blur(12px);
        -webkit-backdrop-filter: blur(12px);
        font-family: "Manrope", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        opacity: 0;
        transform: translateY(10px);
        transition: opacity 260ms ease, transform 260ms ease;
      }
      #__demoCaption.show {
        opacity: 1;
        transform: translateY(0);
      }
      #__demoCaption .cap-step {
        flex: none;
        font-family: "JetBrains Mono", "Cascadia Mono", monospace;
        font-size: 11px;
        font-weight: 700;
        letter-spacing: 0.06em;
        padding: 4px 8px;
        border-radius: 8px;
        background: linear-gradient(135deg, #4f7cff, #2dd4bf);
        color: #061024;
      }
      #__demoCaption .cap-title {
        font-size: 13.5px;
        font-weight: 800;
        line-height: 1.25;
        letter-spacing: -0.01em;
        color: #ffffff;
      }
      #__demoCaption .cap-sub {
        font-size: 11.5px;
        font-weight: 500;
        color: #b8c4de;
        margin-top: 2px;
      }
      .__demoPulse {
        box-shadow: 0 0 0 3px rgba(130, 162, 255, 0.82) !important;
        transition: box-shadow 260ms ease;
      }
    `;
    document.head.appendChild(style);

    const root = document.createElement('div');
    root.id = '__demoOverlayRoot';

    const cursor = document.createElement('div');
    cursor.id = '__demoCursor';
    cursor.innerHTML =
      '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">' +
      '<path d="M4.2 2.6L19.4 12.1L12.1 13.5L9.1 20.6L4.2 2.6Z" fill="#ffffff" stroke="#0b1020" stroke-width="1.8" stroke-linejoin="round"/>' +
      '</svg>';

    const ripple = document.createElement('div');
    ripple.id = '__demoRipple';

    const cap = document.createElement('div');
    cap.id = '__demoCaption';
    cap.innerHTML =
      '<span class="cap-step" id="__demoCapStep">01 / 06</span>' +
      '<div><div class="cap-title" id="__demoCapTitle"></div><div class="cap-sub" id="__demoCapSub"></div></div>';

    root.appendChild(ripple);
    root.appendChild(cursor);
    root.appendChild(cap);
    document.body.appendChild(root);

    window.__demoPos = { x: 640, y: 360 };
    cursor.style.transform = 'translate3d(640px, 360px, 0)';
  });
}

async function setCaption(page, step, title, subtitle) {
  await page.evaluate(
    ({ step, title, subtitle }) => {
      const cap = document.getElementById('__demoCaption');
      if (!cap) return;
      cap.classList.remove('show');
      setTimeout(() => {
        document.getElementById('__demoCapStep').textContent = step;
        document.getElementById('__demoCapTitle').textContent = title;
        document.getElementById('__demoCapSub').textContent = subtitle;
        cap.classList.add('show');
      }, 100);
    },
    { step, title, subtitle }
  );
  await sleep(180);
}

async function setOverlayVisible(page, visible) {
  await page.evaluate((v) => {
    const root = document.getElementById('__demoOverlayRoot');
    if (root) root.style.display = v ? '' : 'none';
  }, visible);
}

async function smoothScrollTo(page, targetY, durationMs = 520) {
  await page.evaluate(
    ({ targetY, durationMs }) =>
      new Promise((resolve) => {
        const startY = window.scrollY;
        const delta = targetY - startY;
        if (Math.abs(delta) < 2) return resolve();
        const t0 = performance.now();
        function ease(t) {
          return t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
        }
        function step(now) {
          const p = Math.min(1, (now - t0) / durationMs);
          window.scrollTo(0, startY + delta * ease(p));
          if (p < 1) requestAnimationFrame(step);
          else resolve();
        }
        requestAnimationFrame(step);
      }),
    { targetY, durationMs }
  );
}

async function smoothScrollIntoView(page, selector, offsetFromTop = 90, durationMs = 500) {
  const targetY = await page.evaluate(
    ({ selector, offsetFromTop }) => {
      const el = document.querySelector(selector);
      if (!el) return window.scrollY;
      const rect = el.getBoundingClientRect();
      return Math.max(0, window.scrollY + rect.top - offsetFromTop);
    },
    { selector, offsetFromTop }
  );
  await smoothScrollTo(page, targetY, durationMs);
}

async function moveCursorToPoint(page, x, y, durationMs = 340) {
  await page.evaluate(
    ({ x, y, durationMs }) =>
      new Promise((resolve) => {
        const cur = document.getElementById('__demoCursor');
        if (!cur) return resolve();
        const from = window.__demoPos || { x: 640, y: 360 };
        const t0 = performance.now();
        function ease(t) {
          return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
        }
        function step(now) {
          const p = Math.min(1, (now - t0) / durationMs);
          const e = ease(p);
          const cx = from.x + (x - from.x) * e;
          const cy = from.y + (y - from.y) * e;
          cur.style.transform = `translate3d(${cx.toFixed(1)}px, ${cy.toFixed(1)}px, 0)`;
          if (p < 1) {
            requestAnimationFrame(step);
          } else {
            window.__demoPos = { x, y };
            resolve();
          }
        }
        requestAnimationFrame(step);
      }),
    { x, y, durationMs }
  );
}

async function triggerRipple(page, x, y) {
  await page.evaluate(
    ({ x, y }) => {
      const rip = document.getElementById('__demoRipple');
      if (!rip) return;
      rip.classList.remove('pop');
      rip.style.setProperty('--rx', `${x.toFixed(1)}px`);
      rip.style.setProperty('--ry', `${y.toFixed(1)}px`);
      void rip.offsetWidth;
      rip.classList.add('pop');
    },
    { x, y }
  );
}

async function moveCursorToSelector(page, selector, durationMs = 340) {
  const loc = page.locator(selector).first();
  await loc.waitFor({ state: 'visible', timeout: 8000 });
  const box = await loc.boundingBox();
  if (!box) throw new Error(`Element not visible for cursor move: ${selector}`);
  const x = box.x + box.width / 2;
  const y = box.y + box.height / 2;
  await moveCursorToPoint(page, x, y, durationMs);
  return { x, y };
}

async function cursorClick(page, selector, { moveMs = 300, settleMs = 90 } = {}) {
  const pt = await moveCursorToSelector(page, selector, moveMs);
  await sleep(settleMs);
  await triggerRipple(page, pt.x, pt.y);
  await page.locator(selector).first().click();
  await sleep(140);
}

async function pulseElement(page, selector, durationMs = 1000) {
  await page.evaluate(
    ({ selector, durationMs }) => {
      const el = document.querySelector(selector);
      if (!el) return;
      el.classList.add('__demoPulse');
      setTimeout(() => el.classList.remove('__demoPulse'), durationMs);
    },
    { selector, durationMs }
  );
}

async function verifyVideoPlayback(browser, videoPath, mimeType, framesDir) {
  const bytes = fs.readFileSync(videoPath);
  const headHex = Array.from(bytes.subarray(0, 12))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join(' ');

  const isWebm =
    bytes.length >= 4 &&
    bytes[0] === 0x1a &&
    bytes[1] === 0x45 &&
    bytes[2] === 0xdf &&
    bytes[3] === 0xa3;
  if (!isWebm) {
    throw new Error(`Invalid WebM magic bytes: ${headHex}`);
  }

  const vCtx = await browser.newContext({ viewport: { width: WIDTH, height: HEIGHT } });
  const vPage = await vCtx.newPage();
  const fileUrl = pathToFileURL(videoPath).href;
  await vPage.setContent(
    `<body style="margin:0;background:#000"><video id="v" muted playsinline preload="metadata" style="width:${WIDTH}px;height:${HEIGHT}px"></video></body>`
  );

  const meta = await vPage.evaluate(
    async ({ fileUrl, b64, mimeType }) => {
      const v = document.getElementById('v');
      async function loadSrc(src) {
        return new Promise((resolve, reject) => {
          v.onloadedmetadata = () => resolve();
          v.onerror = () => reject(new Error('video error ' + (v.error ? v.error.code : 'unknown')));
          v.src = src;
        });
      }
      try {
        await loadSrc(fileUrl);
      } catch {
        const bin = atob(b64);
        const arr = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
        await loadSrc(URL.createObjectURL(new Blob([arr], { type: mimeType })));
      }

      let dur = v.duration;
      if (!Number.isFinite(dur)) {
        v.currentTime = 1e6;
        await new Promise((r) => {
          v.onseeked = r;
          setTimeout(r, 900);
        });
        dur = v.duration;
        v.currentTime = 0;
        await new Promise((r) => {
          v.onseeked = r;
          setTimeout(r, 500);
        });
      }

      await v.play();
      await new Promise((r) => setTimeout(r, 350));
      const playedTime = v.currentTime;
      v.pause();

      return {
        duration: Number.isFinite(dur) ? +dur.toFixed(2) : null,
        width: v.videoWidth,
        height: v.videoHeight,
        playedTime: +playedTime.toFixed(2),
        readyState: v.readyState,
      };
    },
    { fileUrl, b64: bytes.toString('base64'), mimeType }
  );

  // Optionally extract 6 evenly spaced verification PNG frames directly from the recorded WebM
  const extractedFrames = [];
  if (framesDir && meta.duration && meta.duration > 5) {
    fs.mkdirSync(framesDir, { recursive: true });
    const ratios = [0.05, 0.22, 0.42, 0.6, 0.78, 0.93];
    for (let i = 0; i < ratios.length; i++) {
      const targetT = Math.min(meta.duration - 0.3, Math.max(0.4, meta.duration * ratios[i]));
      await vPage.evaluate(async (t) => {
        const v = document.getElementById('v');
        v.currentTime = t;
        await new Promise((r) => {
          v.onseeked = r;
          setTimeout(r, 700);
        });
      }, targetT);
      await sleep(120);
      const fp = path.join(framesDir, `frame-${String(i + 1).padStart(2, '0')}-${Math.round(targetT)}s.png`);
      await vPage.screenshot({ path: fp, type: 'png' });
      extractedFrames.push(fp);
    }
  }

  await vCtx.close();
  return {
    sizeBytes: bytes.length,
    container: 'webm',
    headHex,
    extractedFrames,
    ...meta,
  };
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  fs.mkdirSync(path.dirname(opts.out), { recursive: true });
  if (opts.poster) {
    fs.mkdirSync(path.dirname(opts.poster), { recursive: true });
  }

  const personalRegexes = loadPersonalRegexes();
  const port = await findFreePort(opts.port);
  const baseUrl = `http://127.0.0.1:${port}`;
  const envInfo = createSeededDemoEnv(port);
  const { child: serverProc, logs: serverLogs } = startPaneboardServer(envInfo, port);

  let browser = null;
  let outStream = null;
  let totalChunks = 0;

  try {
    const termStatus = await waitForServer(baseUrl);
    console.log('Real Paneboard server ready:', baseUrl, 'mode:', termStatus.mode, 'repos:', (termStatus.repos || []).map((r) => r.name).join(', '));

    await warmServerEndpoints(baseUrl);
    const { sid1, sid2 } = await setupDemoTerminals(baseUrl, termStatus, envInfo.feRepoId, personalRegexes);

    const { chromium } = loadPlaywright();
    const executablePath = findChromeExecutable();
    console.log('Chrome executable:', executablePath || '(Playwright default)');
    console.log('Output video:', opts.out);

    browser = await chromium.launch({
      executablePath,
      headless: true,
      args: [
        '--no-sandbox',
        '--disable-background-timer-throttling',
        '--disable-renderer-backgrounding',
        '--disable-backgrounding-occluded-windows',
        '--allow-file-access-from-files',
      ],
    });

    outStream = fs.createWriteStream(opts.out);

    // Context 1: Real Paneboard web app (dark OS preference -> Night / Auto)
    const appCtx = await browser.newContext({
      viewport: { width: WIDTH, height: HEIGHT },
      deviceScaleFactor: 1,
      colorScheme: 'dark',
    });
    const appPage = await appCtx.newPage();

    // Context 2: Foreground Canvas + MediaRecorder page
    const recCtx = await browser.newContext({
      viewport: { width: WIDTH, height: HEIGHT },
      deviceScaleFactor: 1,
    });
    const recPage = await recCtx.newPage();
    await recPage.setContent(
      `<!doctype html><html><body style="margin:0;background:#080b12"><canvas id="c" width="${WIDTH}" height="${HEIGHT}"></canvas></body></html>`
    );

    await recPage.exposeFunction('__writeVideoChunk', (b64) => {
      const buf = Buffer.from(b64, 'base64');
      if (buf.length > 0) {
        outStream.write(buf);
        totalChunks++;
      }
    });

    // Load real app at #/home first and let state/sessions/budget settle cleanly
    await appPage.addInitScript(() => {
      try {
        localStorage.setItem('paneboard.tmLayout', '2');
      } catch {}
    });

    await appPage.goto(`${baseUrl}/#/home`, { waitUntil: 'networkidle' });
    await appPage.evaluate(() => (document.fonts ? document.fonts.ready : Promise.resolve()));
    await appPage.waitForSelector('#nav a[href="#/terminals"]', { timeout: 10000 });
    await sleep(700);
    await assertZeroPersonalStrings(appPage, 'Home initial', personalRegexes);

    // Pre-capture clean hero poster PNG from #/terminals (real split panes with live git output, zero overlays)
    if (opts.poster) {
      await appPage.locator('#nav a[href="#/terminals"]').click();
      await appPage.waitForSelector('#tmPanes .tm-pane', { timeout: 10000 });
      // Wait for both split panes to receive and draw their non-empty terminal screens
      await appPage.waitForFunction(
        () => {
          const pres = Array.from(document.querySelectorAll('#tmPanes pre.tm-pout'));
          return pres.length >= 2 && pres.every((p) => (p.textContent || '').trim().length > 20);
        },
        null,
        { timeout: 10000 }
      );
      await sleep(500);
      await smoothScrollIntoView(appPage, '#hTmS', 20, 0);
      await sleep(250);
      await assertZeroPersonalStrings(appPage, 'Terminals poster', personalRegexes);
      await appPage.screenshot({ path: opts.poster, type: 'png' });
      console.log('Poster saved:', opts.poster);

      // Pre-warm Outcomes tracker & MCP in browser memory (so Scene 3 & 4 have zero spinner wait)
      await appPage.locator('#nav a[href="#/sessions"]').click();
      await appPage.waitForSelector('[data-act="ssTab"][data-t="outcomes"]', { timeout: 10000 });
      await appPage.locator('[data-act="ssTab"][data-t="outcomes"]').click();
      await appPage.waitForSelector('.oc-card', { timeout: 20000 });
      await appPage.locator('[data-act="ssTab"][data-t="transcripts"]').click();
      await sleep(150);

      await appPage.locator('#nav a[href="#/mcp"]').click();
      await appPage.waitForSelector('.mc-card', { timeout: 15000 });
      await sleep(150);

      // Return to #/home cleanly before starting the recording
      await appPage.locator('#nav a[href="#/home"]').click();
      await appPage.waitForSelector('#hToday', { timeout: 8000 });
      await smoothScrollTo(appPage, 0, 0);
      await sleep(450);
    }

    await injectDemoOverlay(appPage);
    await setCaption(
      appPage,
      '01 / 06',
      'Paneboard — Local-First Workspace Overview',
      'Live tasks, token budget alerts & read-only session telemetry on 127.0.0.1'
    );
    await sleep(220);

    // Seed recorder canvas with initial frame so frame 0 is never black
    const cdp = await appCtx.newCDPSession(appPage);
    const { data: firstJpeg } = await cdp.send('Page.captureScreenshot', {
      format: 'jpeg',
      quality: 92,
    });

    const chosenMime = await recPage.evaluate(
      async ({ firstJpeg, width, height, fps, bitrate }) => {
        const canvas = document.getElementById('c');
        const ctx2d = canvas.getContext('2d', { alpha: false });
        ctx2d.fillStyle = '#080b12';
        ctx2d.fillRect(0, 0, width, height);

        async function decodeJpeg(b64) {
          const resp = await fetch('data:image/jpeg;base64,' + b64);
          const blob = await resp.blob();
          return createImageBitmap(blob);
        }

        window.__latestBitmap = await decodeJpeg(firstJpeg);
        ctx2d.drawImage(window.__latestBitmap, 0, 0, width, height);

        window.__updateFrame = async (b64) => {
          const bmp = await decodeJpeg(b64);
          if (window.__latestBitmap && window.__latestBitmap.close) {
            window.__latestBitmap.close();
          }
          window.__latestBitmap = bmp;
        };

        const candidates = ['video/webm;codecs=vp8', 'video/webm;codecs=vp9', 'video/webm'];
        const mime = candidates.find((m) => MediaRecorder.isTypeSupported(m)) || 'video/webm';

        const stream = canvas.captureStream(0);
        const track = stream.getVideoTracks()[0];
        const rec = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: bitrate });

        const pendingWrites = [];
        rec.ondataavailable = (ev) => {
          if (!ev.data || ev.data.size === 0) return;
          const p = ev.data.arrayBuffer().then((ab) => {
            const u8 = new Uint8Array(ab);
            let bin = '';
            for (let i = 0; i < u8.length; i += 8192) {
              bin += String.fromCharCode(...u8.subarray(i, i + 8192));
            }
            return window.__writeVideoChunk(btoa(bin));
          });
          pendingWrites.push(p);
        };

        const stopped = new Promise((resolve) => {
          rec.onstop = async () => {
            await Promise.all(pendingWrites);
            resolve();
          };
        });

        window.__stopRecording = async () => {
          clearInterval(window.__drawTimer);
          if (rec.state !== 'inactive') rec.stop();
          await stopped;
        };

        rec.start(500);
        if (track.requestFrame) track.requestFrame();
        window.__drawTimer = setInterval(() => {
          if (window.__latestBitmap) {
            ctx2d.drawImage(window.__latestBitmap, 0, 0, width, height);
            if (track.requestFrame) track.requestFrame();
          }
        }, Math.round(1000 / fps));

        return mime;
      },
      { firstJpeg, width: WIDTH, height: HEIGHT, fps: FPS, bitrate: VIDEO_BITRATE }
    );

    console.log('Recording started with codec:', chosenMime);

    let decoding = false;
    let queuedFrame = null;
    let screencastFrames = 0;

    async function flushFrame(data) {
      if (decoding) {
        queuedFrame = data;
        return;
      }
      decoding = true;
      try {
        await recPage.evaluate((b64) => window.__updateFrame(b64), data);
        screencastFrames++;
      } catch {
        // ignore after shutdown
      } finally {
        decoding = false;
        if (queuedFrame) {
          const next = queuedFrame;
          queuedFrame = null;
          flushFrame(next);
        }
      }
    }

    cdp.on('Page.screencastFrame', ({ data, sessionId }) => {
      cdp.send('Page.screencastFrameAck', { sessionId }).catch(() => {});
      flushFrame(data);
    });

    await cdp.send('Page.startScreencast', {
      format: 'jpeg',
      quality: 92,
      maxWidth: WIDTH,
      maxHeight: HEIGHT,
      everyNthFrame: 1,
    });

    const tStart = Date.now();

    // =========================================================================
    // SCENE 1 — Home & Workspace Overview (~4.0s)
    // =========================================================================
    await sleep(950);
    await moveCursorToSelector(appPage, '.chips', 260);
    await sleep(550);
    await smoothScrollTo(appPage, 240, 380);
    await sleep(750);
    await smoothScrollTo(appPage, 0, 300);
    await sleep(200);

    // =========================================================================
    // SCENE 2 — Terminals: Real 1|2 Split Panes, High-Risk Typed-ID Confirm,
    //           Broadcast, Opt-in Pane Relay & External Terminals (~16s)
    // =========================================================================
    await setCaption(
      appPage,
      '02 / 06',
      'Managed Terminals — Split Panes & Safety Gates',
      'Real 1 | 2 split PTY panes, typed-ID high-risk confirm, Broadcast & Relay'
    );
    await cursorClick(appPage, '#nav a[href="#/terminals"]', { moveMs: 240, settleMs: 60 });
    await appPage.waitForSelector('#tmPanes .tm-pane', { timeout: 10000 });
    await sleep(350);
    await smoothScrollIntoView(appPage, '#hTmS', 22, 360);
    await sleep(800);
    await assertZeroPersonalStrings(appPage, 'Terminals split panes', personalRegexes);

    // Trigger REAL high-risk typed-ID confirm dialog (`git push --force origin main`)
    const paneInputSel = `.tm-pin[data-psid="${sid1}"]`;
    const paneSendSel = `[data-tm="paneSend"][data-sid="${sid1}"]`;
    await cursorClick(appPage, paneInputSel, { moveMs: 200, settleMs: 50 });
    await appPage.locator(paneInputSel).pressSequentially('git push --force origin main', { delay: 22 });
    await sleep(160);
    await cursorClick(appPage, paneSendSel, { moveMs: 180, settleMs: 50 });

    // Wait for real tmConfirmOpen alertdialog and type the exact session ID into #tmCfSid
    await appPage.waitForSelector('#tmCfSid', { state: 'visible', timeout: 8000 });
    await sleep(450);
    await cursorClick(appPage, '#tmCfSid', { moveMs: 180, settleMs: 50 });
    await appPage.locator('#tmCfSid').pressSequentially(sid1, { delay: 34 });
    await pulseElement(appPage, '.tm-modal .btn.danger', 800);
    await sleep(600);
    // Cancel safely after showing the typed-ID unlock so the pane stays clean
    await cursorClick(appPage, '.tm-modal .btn.primary', { moveMs: 180, settleMs: 50 });
    await sleep(250);

    // Broadcast preview across both live panes
    await cursorClick(appPage, '[data-tm="bcToggle"]', { moveMs: 200, settleMs: 50 });
    await appPage.waitForSelector('#tmBcIn', { state: 'visible', timeout: 5000 });
    await cursorClick(appPage, '#tmBcIn', { moveMs: 180, settleMs: 40 });
    await appPage.locator('#tmBcIn').pressSequentially('git branch --show-current', { delay: 20 });
    await cursorClick(appPage, '[data-tm="bcPreview"]', { moveMs: 180, settleMs: 50 });
    await sleep(750);
    await cursorClick(appPage, '#tmBc [data-tm="bcToggle"]', { moveMs: 180, settleMs: 50 });
    await sleep(180);

    // Opt-in Pane Relay handoff draft (same-repo peer panes)
    if (await appPage.locator('[data-tm="rlToggle"]').isVisible()) {
      await cursorClick(appPage, '[data-tm="rlToggle"]', { moveMs: 200, settleMs: 50 });
      await appPage.waitForSelector('[data-tm="rlDraft"]', { state: 'visible', timeout: 5000 });
      await cursorClick(appPage, '[data-tm="rlDraft"]', { moveMs: 180, settleMs: 50 });
      await appPage.waitForSelector('#tmRlText', { state: 'visible', timeout: 6000 });
      await sleep(850);
      await cursorClick(appPage, '#tmRl [data-tm="rlToggle"]', { moveMs: 180, settleMs: 50 });
      await sleep(180);
    }

    // External terminals + one-line shell-hook drawer
    await smoothScrollIntoView(appPage, '#hTmE', 40, 380);
    await sleep(450);
    await cursorClick(appPage, '.tm-ext-hook summary', { moveMs: 200, settleMs: 50 });
    await sleep(850);
    await assertZeroPersonalStrings(appPage, 'Terminals external', personalRegexes);

    // =========================================================================
    // SCENE 3 — Sessions: Real Outcomes Tracker (~7.5s)
    // =========================================================================
    await setCaption(
      appPage,
      '03 / 06',
      'Sessions — Read-Only Outcomes Tracker',
      'Correlates transcripts to real git commits (Done in prod · Done in dev · Not merged)'
    );
    await cursorClick(appPage, '#nav a[href="#/sessions"]', { moveMs: 220, settleMs: 60 });
    await appPage.waitForSelector('[data-act="ssTab"][data-t="outcomes"]', { timeout: 10000 });
    await sleep(180);
    await cursorClick(appPage, '[data-act="ssTab"][data-t="outcomes"]', { moveMs: 200, settleMs: 60 });
    // Ensure the Outcomes tab actually activated (in case a background render replaced the DOM mid-click)
    const ocActive = await appPage
      .locator('[data-act="ssTab"][data-t="outcomes"]')
      .getAttribute('aria-pressed')
      .catch(() => null);
    if (ocActive !== 'true') {
      await appPage.locator('[data-act="ssTab"][data-t="outcomes"]').click();
    }
    await appPage.waitForSelector('.oc-card', { timeout: 20000 });
    await sleep(800);
    await assertZeroPersonalStrings(appPage, 'Sessions outcomes', personalRegexes);

    await cursorClick(appPage, '[data-act="ocStatus"][data-v="unmerged"]', { moveMs: 180, settleMs: 50 });
    await sleep(600);
    await cursorClick(appPage, '[data-act="ocStatus"][data-v="in_prod"]', { moveMs: 180, settleMs: 50 });
    await sleep(600);
    await cursorClick(appPage, '[data-act="ocStatus"][data-v=""]', { moveMs: 160, settleMs: 50 });
    await sleep(250);

    // Manual local status override on first outcome card
    if (await appPage.locator('#ocSel0').isVisible()) {
      await moveCursorToSelector(appPage, '#ocSel0', 200);
      await appPage.locator('#ocSel0').selectOption('in_review');
      await pulseElement(appPage, '#ocSel0', 750);
      await sleep(750);
    }

    // =========================================================================
    // SCENE 4 — Insights (Token Budget + Pause Launches) & Read-only MCP (~8.5s)
    // =========================================================================
    await setCaption(
      appPage,
      '04 / 06',
      'Insights Token Budget & Read-Only MCP',
      'Pause terminal launches at budget warn, inspect masked MCP configs & snippets'
    );
    await cursorClick(appPage, '#nav a[href="#/insights"]', { moveMs: 220, settleMs: 60 });
    await appPage.waitForSelector('#hBud', { timeout: 10000 });
    await sleep(250);
    await smoothScrollIntoView(appPage, '#hBud', 24, 380);
    await sleep(700);
    await assertZeroPersonalStrings(appPage, 'Insights budget', personalRegexes);

    // Toggle live Pause new launches -> Resume launches
    if (await appPage.locator('[data-w4="bpToggle"]').isVisible()) {
      await cursorClick(appPage, '[data-w4="bpToggle"]', { moveMs: 200, settleMs: 60 });
      await pulseElement(appPage, '.w4-bp-row', 800);
      await sleep(850);
      await cursorClick(appPage, '[data-w4="bpToggle"]', { moveMs: 180, settleMs: 50 });
      await sleep(250);
    }

    // Switch to Read-only MCP inventory
    await cursorClick(appPage, '#nav a[href="#/mcp"]', { moveMs: 220, settleMs: 60 });
    await appPage.waitForSelector('.mc-card', { timeout: 10000 });
    await sleep(850);
    await assertZeroPersonalStrings(appPage, 'MCP inventory', personalRegexes);

    // Scroll to Add a server snippet generator and switch client formats
    await smoothScrollIntoView(appPage, '#hMcA', 24, 380);
    await sleep(350);
    if (await appPage.locator('[data-mcp="pick"]').first().isVisible()) {
      await cursorClick(appPage, '[data-mcp="pick"]', { moveMs: 200, settleMs: 50 });
      await appPage.waitForSelector('#mcSnip', { timeout: 6000 });
      await smoothScrollIntoView(appPage, '#mcSnip', 200, 320);
      await sleep(600);
      if (await appPage.locator('[data-mcp="sc"][data-c="codex"]').isVisible()) {
        await cursorClick(appPage, '[data-mcp="sc"][data-c="codex"]', { moveMs: 180, settleMs: 50 });
        await sleep(600);
      }
    }

    // =========================================================================
    // SCENE 5 — Favourites (Launch Groups & Pinned Commands) (~5.0s)
    // =========================================================================
    await setCaption(
      appPage,
      '05 / 06',
      'Favourites — Launch Groups & Pinned Commands',
      'One-click multi-pane presets ("FE morning") & classifier-checked commands'
    );
    await cursorClick(appPage, '#nav a[href="#/favorites"]', { moveMs: 220, settleMs: 60 });
    await appPage.waitForSelector('#hLg', { timeout: 8000 });
    await sleep(220);
    await smoothScrollIntoView(appPage, '#hLg', 20, 380);
    await sleep(650);
    await assertZeroPersonalStrings(appPage, 'Favorites launch groups', personalRegexes);

    if (await appPage.locator('[data-w4="lgLaunch"]').first().isVisible()) {
      await moveCursorToSelector(appPage, '[data-w4="lgLaunch"]', 200);
      await pulseElement(appPage, '[data-w4="lgLaunch"]', 750);
      await sleep(550);
    }
    await smoothScrollIntoView(appPage, '#hPc', 40, 360);
    await sleep(850);

    // =========================================================================
    // SCENE 6 — Settings: Safety & Audit + Live 6-Shade Switcher (~7.5s)
    // =========================================================================
    await setCaption(
      appPage,
      '06 / 06',
      'Safety Controls & Six WCAG AA Shades',
      'Locked localhost security · Night · Day · Dusk · Midnight · Sand · Auto'
    );
    await cursorClick(appPage, '#nav a[href="#/settings"]', { moveMs: 220, settleMs: 60 });
    await appPage.waitForSelector('.th-grid', { timeout: 8000 });
    await sleep(350);
    await smoothScrollTo(appPage, 160, 320);
    await sleep(450);
    await assertZeroPersonalStrings(appPage, 'Settings safety & themes', personalRegexes);

    // Cycle live through Day -> Dusk -> Midnight -> Sand -> Auto (Night)
    const shadeOrder = ['light', 'dusk', 'midnight', 'sand', 'auto'];
    for (let i = 0; i < shadeOrder.length; i++) {
      const val = shadeOrder[i];
      const lblSel = `label.th-opt:has(input[name="theme"][value="${val}"])`;
      await cursorClick(appPage, lblSel, { moveMs: 180, settleMs: 50 });
      await sleep(i === shadeOrder.length - 1 ? 900 : 700);
    }

    const elapsedSec = ((Date.now() - tStart) / 1000).toFixed(2);
    console.log(`Walkthrough finished in ${elapsedSec}s (${screencastFrames} screencast frames)`);

    await cdp.send('Page.stopScreencast');
    await sleep(200);
    await recPage.evaluate(() => window.__stopRecording());
    await new Promise((resolve) => outStream.end(resolve));
    outStream = null;
    console.log(`Video written (${totalChunks} chunks) -> ${opts.out}`);

    await appCtx.close();
    await recCtx.close();

    // Verify WebM playback in Chromium (+ extract inspection frames if requested)
    const stats = await verifyVideoPlayback(browser, opts.out, chosenMime, opts.framesDir);
    console.log('Video verification:', JSON.stringify(stats, null, 2));

    if (stats.width !== WIDTH || stats.height !== HEIGHT) {
      throw new Error(`Unexpected video dimensions: ${stats.width}x${stats.height}`);
    }
    if (!stats.duration || stats.duration < 30) {
      throw new Error(`Recorded video duration too short: ${stats.duration}s`);
    }
    if (stats.readyState < 2) {
      throw new Error(`Video did not reach playable readyState: ${stats.readyState}`);
    }

    await setOverlayVisible(appPage, true).catch(() => {});
  } catch (err) {
    console.error('Demo recording failed:', err);
    if (serverLogs.length) {
      console.error('--- serve.py logs ---\n' + serverLogs.join('').slice(-2000));
    }
    throw err;
  } finally {
    if (outStream) {
      await new Promise((resolve) => outStream.end(resolve));
    }
    if (browser) {
      await browser.close().catch(() => {});
    }
    // Cleanly terminate temporary serve.py and remove temporary seeded directory
    if (serverProc && !serverProc.killed) {
      try {
        serverProc.kill('SIGTERM');
      } catch {}
      await sleep(400);
      if (serverProc.exitCode === null) {
        try {
          if (process.platform === 'win32') {
            execFileSync('taskkill', ['/PID', String(serverProc.pid), '/T', '/F'], {
              stdio: 'ignore',
            });
          } else {
            serverProc.kill('SIGKILL');
          }
        } catch {}
      }
    }
    try {
      fs.rmSync(envInfo.demoRoot, { recursive: true, force: true });
      console.log('Cleaned up temporary demo environment:', envInfo.demoRoot);
    } catch (e) {
      console.warn('Warning: could not fully clean temp dir:', envInfo.demoRoot, e.message);
    }
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
