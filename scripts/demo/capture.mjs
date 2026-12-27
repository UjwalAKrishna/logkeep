// Run the reading commands on a scripted session and write website/demo-data.json from their output.
import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { runCommand, writeDemoData } from './capture-helpers.mjs';
import { REPO, findPython, sleep, startScene } from './scene.mjs';

const data = await mkdtemp(path.join(os.tmpdir(), 'logkeep-demo-'));
const output = {};
const scene = await startScene('--data', data, '--rate', '2');
try {
  await sleep(3000);
  scene.say('deploy');
  await sleep(2500);
  scene.say('fail');
  await sleep(1500);
  scene.say('oom');
  await sleep(1500);
  const logkeep = async (name, ...args) => {
    const result = await runCommand(findPython(), ['-m', 'logkeep', ...args, '--data', data], { cwd: REPO });
    if (result.code !== 0) throw new Error(`logkeep ${args.join(' ')}: exit code ${result.code}\n${result.output}`);
    output[name] = result.output.replaceAll('\r\n', '\n');
  };
  await logkeep('logs', 'logs', 'shop/web', '-n', '12');
  await logkeep('search', 'search', 'timeout', '--since', '6h', '-n', '5');
  await logkeep('events', 'events', '-n', '5');
  await logkeep('errors', 'errors');
} finally {
  await scene.stop();
  await rm(data, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
}

// The social card has room for about eight lines, so it starts right before the deploy.
const from = output.logs.split('\n').findIndex((line) => line.includes('--- deploy')) - 2;

await writeDemoData(path.join(REPO, 'website', 'demo-data.json'), {
  product: 'logkeep',
  tagline: 'Docker logs that survive redeploys.',
  install: 'docker compose up -d',
  url: 'https://logkeep.pages.dev',
  accent: '#7ea1ff',
  og: { command: 'logkeep logs shop/web', text: output.logs.split('\n').slice(from, from + 8).join('\n') },
  scenes: [
    {
      title: 'Logs across a deploy',
      caption: 'The lines before the marker come from a container that no longer exists.',
      hold: 6000,
      steps: [
        { type: 'command', text: 'logkeep logs shop/web -n 12' },
        { type: 'output', text: output.logs },
      ],
    },
    {
      title: 'Search',
      caption: 'All services at once, over any time range that is still stored.',
      hold: 5000,
      steps: [
        { type: 'command', text: 'logkeep search timeout --since 6h -n 5' },
        { type: 'output', text: output.search },
      ],
    },
    {
      title: 'Events and errors',
      caption: 'Markers of all services, and every distinct error with its first occurrence.',
      hold: 7000,
      steps: [
        { type: 'command', text: 'logkeep events -n 5' },
        { type: 'output', text: output.events },
        { type: 'pause', ms: 2500 },
        { type: 'command', text: 'logkeep errors' },
        { type: 'output', text: output.errors },
      ],
    },
  ],
});
for (const text of Object.values(output)) process.stdout.write(`${text}\n`);
