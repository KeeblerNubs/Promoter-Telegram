'use strict';

const { app, BrowserWindow, ipcMain, shell } = require('electron');
const path = require('path');
const fs = require('fs');
const https = require('https');
const { spawn, spawnSync } = require('child_process');

const env = require('./env');

const PROJECT_ROOT = path.resolve(__dirname, '..');
const IS_WIN = process.platform === 'win32';
const ENV_PATH = path.join(PROJECT_ROOT, '.env');
const ENV_BACKUP_PATH = path.join(PROJECT_ROOT, '.env.bak');
const VENV_DIR = path.join(PROJECT_ROOT, '.venv');
const VENV_PYTHON = IS_WIN
  ? path.join(VENV_DIR, 'Scripts', 'python.exe')
  : path.join(VENV_DIR, 'bin', 'python');

let mainWindow = null;
let sessionProc = null;
let botProc = null;

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function send(channel, payload) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send(channel, payload);
  }
}

/** Python used to run project scripts: the venv if it exists, else the system Python. */
function projectPython() {
  if (fs.existsSync(VENV_PYTHON)) return VENV_PYTHON;
  return IS_WIN ? 'python' : 'python3';
}

/** Python used to create the venv (system Python). */
function systemPython() {
  return IS_WIN ? 'python' : 'python3';
}

/** Run a command and stream each output line to the renderer under `channel`. */
function runStreamed(channel, cmd, args, cwd) {
  return new Promise((resolve) => {
    send(channel, { type: 'line', text: `$ ${cmd} ${args.join(' ')}` });
    const child = spawn(cmd, args, { cwd, windowsHide: true, env: { ...process.env, PYTHONUTF8: '1' } });
    const pipe = (stream) => {
      let buf = '';
      stream.on('data', (chunk) => {
        buf += chunk.toString('utf8');
        let idx;
        while ((idx = buf.indexOf('\n')) >= 0) {
          send(channel, { type: 'line', text: buf.slice(0, idx).replace(/\r$/, '') });
          buf = buf.slice(idx + 1);
        }
      });
      stream.on('end', () => {
        if (buf) send(channel, { type: 'line', text: buf });
      });
    };
    pipe(child.stdout);
    pipe(child.stderr);
    child.on('error', (err) => {
      send(channel, { type: 'line', text: `Failed to start ${cmd}: ${err.message}` });
      resolve(1);
    });
    child.on('close', (code) => resolve(code));
  });
}

/** Kill a child process and its children (needed on Windows for the bot). */
function killTree(child) {
  if (!child || child.killed || child.exitCode !== null) return;
  if (IS_WIN) {
    spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true });
  } else {
    child.kill('SIGTERM');
  }
}

/** Calls Telegram's getMe to confirm a bot token is valid. The token is never logged. */
function checkBotToken(token) {
  return new Promise((resolve) => {
    if (!/^\d+:[A-Za-z0-9_-]{20,}$/.test(token)) {
      resolve({ ok: false, error: 'Token format looks wrong.' });
      return;
    }
    const req = https.get(`https://api.telegram.org/bot${token}/getMe`, { timeout: 15000 }, (res) => {
      let body = '';
      res.on('data', (c) => (body += c));
      res.on('end', () => {
        try {
          const data = JSON.parse(body);
          if (data.ok && data.result) {
            resolve({ ok: true, username: data.result.username || '' });
          } else {
            resolve({ ok: false, error: data.description || 'Telegram rejected the token.' });
          }
        } catch {
          resolve({ ok: false, error: 'Unexpected response from Telegram.' });
        }
      });
    });
    req.on('timeout', () => {
      req.destroy();
      resolve({ ok: false, error: 'Timed out contacting Telegram.' });
    });
    req.on('error', (err) => resolve({ ok: false, error: `Network error: ${err.code || err.message}` }));
  });
}

// ---------------------------------------------------------------------------
// IPC handlers
// ---------------------------------------------------------------------------

function registerIpc() {
  ipcMain.handle('app:status', () => ({
    root: PROJECT_ROOT,
    hasEnv: fs.existsSync(ENV_PATH),
    hasVenv: fs.existsSync(VENV_PYTHON),
    hasRequirements: fs.existsSync(path.join(PROJECT_ROOT, 'requirements.txt')),
    botRunning: Boolean(botProc && botProc.exitCode === null),
  }));

  ipcMain.handle('env:load', () => {
    if (!fs.existsSync(ENV_PATH)) return {};
    return env.parseEnv(fs.readFileSync(ENV_PATH, 'utf8'));
  });

  ipcMain.handle('env:save', (_event, state) => {
    const problems = env.validateSetup(state);
    if (problems.length) return { ok: false, problems };
    if (fs.existsSync(ENV_PATH)) fs.copyFileSync(ENV_PATH, ENV_BACKUP_PATH);
    fs.writeFileSync(ENV_PATH, env.buildEnv(state), { encoding: 'utf8', mode: 0o600 });
    return { ok: true, path: ENV_PATH };
  });

  ipcMain.handle('python:setup', async () => {
    const channel = 'setup:log';
    if (!fs.existsSync(VENV_PYTHON)) {
      const code = await runStreamed(channel, systemPython(), ['-m', 'venv', VENV_DIR], PROJECT_ROOT);
      if (code !== 0) return { ok: false, error: 'Could not create the Python virtual environment. Is Python 3.10+ installed?' };
    }
    const code = await runStreamed(
      channel,
      VENV_PYTHON,
      ['-m', 'pip', 'install', '-r', 'requirements.txt'],
      PROJECT_ROOT
    );
    return code === 0 ? { ok: true } : { ok: false, error: `pip install failed (exit ${code}). See the log.` };
  });

  ipcMain.handle('bot:validateToken', (_event, token) => checkBotToken(String(token || '').trim()));

  ipcMain.handle('session:start', (_event, { method, apiId, apiHash }) => {
    if (sessionProc) return { ok: false, error: 'A login is already in progress.' };
    const args = [path.join(PROJECT_ROOT, 'scripts', 'gui_session_bridge.py'), '--method', method === 'phone' ? 'phone' : 'qr'];
    // Credentials go through the environment, never the command line.
    sessionProc = spawn(projectPython(), args, {
      cwd: PROJECT_ROOT,
      windowsHide: true,
      env: { ...process.env, PYTHONUTF8: '1', API_ID: String(apiId), API_HASH: String(apiHash) },
    });
    const child = sessionProc;
    let buf = '';
    child.stdout.on('data', (chunk) => {
      buf += chunk.toString('utf8');
      let idx;
      while ((idx = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, idx).replace(/\r$/, '');
        buf = buf.slice(idx + 1);
        if (line.startsWith('@@EVENT ')) {
          try {
            send('session:event', JSON.parse(line.slice(8)));
          } catch {
            /* ignore malformed event */
          }
        } else if (line) {
          send('session:event', { type: 'log', text: line });
        }
      }
    });
    child.stderr.on('data', (chunk) => {
      const text = chunk.toString('utf8').trim();
      if (text) send('session:event', { type: 'log', text });
    });
    child.on('error', (err) => {
      send('session:event', { type: 'error', message: `Could not start Python: ${err.message}` });
      sessionProc = null;
    });
    child.on('close', (code) => {
      send('session:event', { type: 'closed', code });
      if (sessionProc === child) sessionProc = null;
    });
    return { ok: true };
  });

  ipcMain.handle('session:send', (_event, text) => {
    if (sessionProc && sessionProc.stdin.writable) {
      sessionProc.stdin.write(String(text) + '\n');
      return { ok: true };
    }
    return { ok: false, error: 'No login in progress.' };
  });

  ipcMain.handle('session:cancel', () => {
    if (sessionProc) killTree(sessionProc);
    sessionProc = null;
    return { ok: true };
  });

  ipcMain.handle('bot:start', () => {
    if (botProc && botProc.exitCode === null) return { ok: false, error: 'The bot is already running.' };
    if (!fs.existsSync(ENV_PATH)) return { ok: false, error: 'Save your settings first (no .env found).' };
    if (!fs.existsSync(VENV_PYTHON)) return { ok: false, error: 'Install the Python packages first.' };
    botProc = spawn(VENV_PYTHON, ['advanced_forwarder.py'], {
      cwd: PROJECT_ROOT,
      windowsHide: true,
      env: { ...process.env, PYTHONUTF8: '1' },
    });
    const child = botProc;
    send('bot:status', { running: true });
    const pipe = (stream) => {
      let buf = '';
      stream.on('data', (chunk) => {
        buf += chunk.toString('utf8');
        let idx;
        while ((idx = buf.indexOf('\n')) >= 0) {
          send('bot:log', buf.slice(0, idx).replace(/\r$/, ''));
          buf = buf.slice(idx + 1);
        }
      });
    };
    pipe(child.stdout);
    pipe(child.stderr);
    child.on('close', (code) => {
      send('bot:log', `[bot exited with code ${code}]`);
      send('bot:status', { running: false, code });
      if (botProc === child) botProc = null;
    });
    return { ok: true };
  });

  ipcMain.handle('bot:stop', () => {
    if (!botProc) return { ok: false, error: 'The bot is not running.' };
    killTree(botProc);
    return { ok: true };
  });

  ipcMain.handle('app:openFolder', () => shell.openPath(PROJECT_ROOT));
}

// ---------------------------------------------------------------------------
// Window
// ---------------------------------------------------------------------------

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 980,
    height: 760,
    title: 'Promoter Setup',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });
  mainWindow.loadFile(path.join(__dirname, 'renderer', 'index.html'));
  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

app.whenReady().then(() => {
  registerIpc();
  createWindow();
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on('window-all-closed', () => {
  killTree(sessionProc);
  killTree(botProc);
  if (process.platform !== 'darwin') app.quit();
});
