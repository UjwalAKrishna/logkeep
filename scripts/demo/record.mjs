// Record the real web UI on a scripted session: assets/demo.mp4, assets/demo.gif,
// and website/demo.mp4, poster.jpg and ui.webp.
import { spawn } from 'node:child_process';
import { copyFile, mkdir, mkdtemp, rm, stat } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { loadPlaywright } from './lib.mjs';
import { REPO, URL_, sleep, startScene } from './scene.mjs';

const SIZE = { width: 1920, height: 1080 };
const ZOOM = 1.5; // keeps the text of the UI readable in a small player
const [MIN_SECONDS, MAX_SECONDS] = [30, 60];
const MP4_LIMIT = 10_000_000;
const GIF_LIMIT = 5_000_000;
const GIF_ATTEMPTS = [
  { fps: 10, width: 960 },
  { fps: 8, width: 960 },
  { fps: 8, width: 800 },
  { fps: 6, width: 800 },
];

function run(cmd, args) {
  return new Promise((resolve, reject) => {
    const child = spawn(cmd, args, { stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
    let out = '';
    let err = '';
    child.stdout.on('data', (chunk) => (out += chunk));
    child.stderr.on('data', (chunk) => (err += chunk));
    child.on('error', (error) => reject(new Error(`${cmd} could not start (is it on PATH?): ${error.message}`)));
    child.on('close', (code) => (code === 0 ? resolve(out) : reject(new Error(`${cmd} exited with ${code}:\n${err.trim()}`))));
  });
}
const ffmpeg = (...args) => run('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-y', ...args]);

/** Caption bar, title cards and a visible pointer, drawn over the page. Runs in the page. */
function overlay(zoom) {
  addEventListener('DOMContentLoaded', () => {
    const root = document.documentElement;
    root.style.zoom = zoom;
    root.style.height = `${innerHeight / zoom - 62}px`;
    const add = (styles) => {
      const node = document.createElement('div');
      Object.assign(node.style, { position: 'fixed', zIndex: 99, fontFamily: 'system-ui, "Segoe UI", sans-serif' }, styles);
      root.append(node);
      return node;
    };
    const caption = add({
      left: 0, right: 0, bottom: 0, height: '62px', display: 'flex', alignItems: 'center', justifyContent: 'center',
      background: '#05070b', borderTop: '2px solid #4f7df0', color: '#fff', fontSize: '22px', fontWeight: 560,
    });
    const pointer = add({
      width: '18px', height: '18px', margin: '-9px 0 0 -9px', borderRadius: '50%', background: 'rgb(255 144 104 / .75)',
      border: '2px solid #fff', pointerEvents: 'none', left: '640px', top: '420px', transition: 'left .5s ease, top .5s ease',
    });
    const card = add({
      inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: '26px',
      background: '#0b0e14', color: '#e6ebf3', textAlign: 'center', transition: 'opacity .3s',
    });
    window.demo = {
      caption: (text) => (caption.textContent = text),
      point: (x, y) => Object.assign(pointer.style, { left: `${x / zoom}px`, top: `${y / zoom}px` }),
      card: (rows) => {
        card.style.opacity = rows ? 1 : 0;
        card.style.pointerEvents = 'none';
        if (!rows) return;
        card.replaceChildren(...rows.map(([text, size, color, mono]) => {
          const row = document.createElement('div');
          row.textContent = text;
          Object.assign(row.style, {
            fontSize: `${size}px`, color, fontWeight: mono ? 400 : 620, maxWidth: '1150px', lineHeight: 1.35,
            fontFamily: mono ? 'Consolas, ui-monospace, monospace' : 'inherit',
          });
          return row;
        }));
      },
    };
    window.demo.card([['logkeep', 76, '#ffffff'], ['Docker logs that survive redeploys.', 32, '#b9c4d6']]);
  });
}

async function perform(page, scene, shot) {
  const caption = (text) => page.evaluate((value) => window.demo.caption(value), text);
  const click = async (locator) => {
    const box = await locator.boundingBox();
    await page.evaluate(([x, y]) => window.demo.point(x, y), [box.x + Math.min(box.width / 2, 90), box.y + box.height / 2]);
    await sleep(650);
    await locator.click();
  };
  const service = (name) => page.locator('nav button', { hasText: name });

  await sleep(2600);
  await caption('Every container on this host, stored per Compose service');
  await page.evaluate(() => window.demo.card(null));
  await sleep(3200);
  await click(service(/^web/));
  await sleep(1600);
  await caption('Redeploy: Docker deletes the old container and its logs');
  await sleep(1800);
  scene.say('deploy');
  await sleep(2600);
  await caption('In logkeep the old lines stay, and the deploy is marked');
  await sleep(4200);
  scene.say('fail');
  await sleep(700);
  await caption('A new error, right after the deploy');
  await page.evaluate(() => window.demo.point(-100, 640));
  await sleep(3600);
  await page.screenshot({ path: shot });
  await click(page.locator('#tab-errors'));
  await caption('Each distinct error once. The first of its kind can send an alert');
  await sleep(4200);
  await click(service(/^All services/));
  await click(page.locator('#tab-logs'));
  await click(page.locator('#query'));
  await page.evaluate(() => window.demo.point(1500, 640));
  await caption('Search all services');
  await page.keyboard.type('"provider timeout"', { delay: 70 });
  await page.keyboard.press('Enter');
  await sleep(2800);
  await caption('Select a result to see what happened around it');
  await click(page.locator('.line .at').nth(4));
  await sleep(3600);
  await click(page.locator('#to-end'));
  await click(service(/^All services/));
  await sleep(700);
  scene.say('oom');
  await sleep(600);
  await caption('Restarts, out-of-memory kills and exit codes are marked too');
  await sleep(4000);
  await page.evaluate(() =>
    window.demo.card([
      ['logkeep', 60, '#ffffff'],
      ['One container. No configuration.', 30, '#b9c4d6'],
      ['ghcr.io/ujwalakrishna/logkeep', 30, '#8fb0ff', true],
      ['https://logkeep.pages.dev', 24, '#e6ebf3'],
    ]),
  );
  await sleep(3800);
}

const mb = (bytes) => `${(bytes / 1e6).toFixed(2)} MB`;

async function main() {
  const { chromium } = loadPlaywright();
  const work = await mkdtemp(path.join(os.tmpdir(), 'logkeep-video-'));
  const assets = path.join(REPO, 'assets');
  await mkdir(assets, { recursive: true });
  const scene = await startScene('--rate', '2');
  let browser;
  try {
    browser = await chromium.launch();
    const opened = Date.now();
    const context = await browser.newContext({
      viewport: SIZE, colorScheme: 'dark', bypassCSP: true, recordVideo: { dir: work, size: SIZE },
    });
    const page = await context.newPage();
    page.on('pageerror', (error) => console.error(`page error: ${error.message}`));
    await page.addInitScript(overlay, ZOOM);
    await page.goto(URL_);
    await page.waitForSelector('.line');
    const lead = (Date.now() - opened) / 1000;
    await perform(page, scene, path.join(work, 'ui.png'));
    await context.close();
    const video = await page.video().path();

    const mp4 = path.join(assets, 'demo.mp4');
    await ffmpeg('-i', video, '-ss', lead.toFixed(2), '-an', '-vf', 'fps=30,format=yuv420p', '-c:v', 'libx264',
      '-preset', 'slow', '-crf', '23', '-movflags', '+faststart', mp4);
    const draft = path.join(work, 'demo.gif');
    const palette = path.join(work, 'palette.png');
    let gif;
    for (gif of GIF_ATTEMPTS) {
      const filter = `fps=${gif.fps},scale=${gif.width}:-2:flags=lanczos`;
      await ffmpeg('-i', mp4, '-vf', `${filter},palettegen=stats_mode=full`, '-frames:v', '1', '-update', '1', palette);
      await ffmpeg('-i', mp4, '-i', palette, '-lavfi', `${filter}[v];[v][1:v]paletteuse=dither=none:diff_mode=rectangle`, draft);
      gif.size = (await stat(draft)).size;
      if (gif.size < GIF_LIMIT) break;
    }
    await copyFile(draft, path.join(assets, 'demo.gif'));

    await copyFile(mp4, path.join(REPO, 'website', 'demo.mp4'));
    await ffmpeg('-ss', '20', '-i', mp4, '-frames:v', '1', '-vf', 'scale=1280:-1', '-q:v', '7', path.join(REPO, 'website', 'poster.jpg'));

    // Without the caption bar at the bottom.
    await ffmpeg('-i', path.join(work, 'ui.png'), '-vf', 'crop=1920:986:0:0,scale=1440:-2', '-quality', '82', path.join(REPO, 'website', 'ui.webp'));
    const seconds = Number(await run('ffprobe', ['-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', mp4]));
    const { size } = await stat(mp4);
    console.log(`demo.mp4: ${seconds.toFixed(1)} s, ${mb(size)}\ndemo.gif: ${gif.width} px, ${gif.fps} fps, ${mb(gif.size)}`);
    if (seconds < MIN_SECONDS || seconds > MAX_SECONDS) throw new Error('The video must be 30-60 s long.');
    if (size >= MP4_LIMIT || gif.size >= GIF_LIMIT) throw new Error('demo.mp4 or demo.gif is too large.');
  } finally {
    await browser?.close();
    await scene.stop();
    await rm(work, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
  }
}

main().catch((error) => {
  console.error(`record: ${error.message}`);
  process.exitCode = 1;
});
