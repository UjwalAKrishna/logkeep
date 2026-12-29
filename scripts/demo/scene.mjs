// Start scene.py (logkeep and a scripted fake Docker API) and send it commands.
import { spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const REPO = fileURLToPath(new URL('../../', import.meta.url));
export const PORT = 18210;
export const URL_ = `http://127.0.0.1:${PORT}`;
export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function findPython() {
  const candidates = [
    process.env.PYTHON,
    path.join(REPO, '.venv', 'Scripts', 'python.exe'),
    path.join(REPO, '.venv', 'bin', 'python'),
  ];
  const python = candidates.find((file) => file && existsSync(file));
  if (!python) throw new Error('No .venv found. Create it as in CONTRIBUTING.md, or set PYTHON to an interpreter path.');
  return python;
}

export async function startScene(...options) {
  const args = ['scripts/demo/scene.py', '--port', String(PORT), '--docker-port', '18211', ...options];
  const child = spawn(findPython(), args, { cwd: REPO, stdio: ['pipe', 'ignore', 'inherit'], windowsHide: true });
  const exited = new Promise((resolve) => child.once('exit', resolve));
  const stop = async () => {
    if (child.exitCode === null) child.stdin.end('quit\n');
    await exited;
  };
  const api = async (name) => (await fetch(`${URL_}/api/${name}`)).json();
  const lines = async () => (await api('volume')).bars.reduce((sum, bar) => sum + bar.lines, 0);
  try {
    for (let attempt = 0; ; attempt++) {
      if (attempt > 150 || child.exitCode !== null) throw new Error('The demo scene did not start.');
      await sleep(200);
      try {
        if ((await lines()) >= 9000) break;
      } catch {
        // not listening yet
      }
    }
  } catch (error) {
    await stop();
    throw error;
  }
  return { say: (command) => child.stdin.write(`${command}\n`), stop, api };
}
