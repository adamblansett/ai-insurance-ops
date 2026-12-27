import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium, defineConfig } from '@playwright/test';

const configDir = path.dirname(fileURLToPath(import.meta.url));

function resolveChromiumExecutablePath(): string | undefined {
  if (process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH) {
    return process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
  }
  try {
    if (fs.existsSync(chromium.executablePath())) {
      return undefined;
    }
  } catch {
    // Fall through to system browser lookup when Playwright browser cache is absent.
  }
  for (const candidate of [
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ]) {
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return undefined;
}

function resolveBackendPython(): string {
  const venvUnix = path.resolve(configDir, '../backend/.venv/bin/python');
  if (fs.existsSync(venvUnix)) {
    return venvUnix;
  }
  const venvWin = path.resolve(configDir, '../backend/.venv/Scripts/python.exe');
  if (fs.existsSync(venvWin)) {
    return venvWin;
  }
  return 'python3';
}

const executablePath = resolveChromiumExecutablePath();
const skipWebServer =
  process.env.E2E_SKIP_WEBSERVER === 'true' || Boolean(process.env.E2E_BASE_URL);
const backendPython = resolveBackendPython();

export default defineConfig({
  testDir: './e2e',
  timeout: 30_000,
  fullyParallel: false,
  retries: process.env.CI ? 1 : 0,
  use: {
    baseURL: process.env.E2E_BASE_URL || 'http://127.0.0.1:5173',
    trace: 'on-first-retry',
    launchOptions: executablePath ? { executablePath } : undefined,
  },
  webServer: skipWebServer
    ? undefined
    : [
        {
          command: `rm -f e2e_playwright.db && "${backendPython}" -m uvicorn app.main:app --host 127.0.0.1 --port 8000`,
          cwd: '../backend',
          url: 'http://127.0.0.1:8000/api/v1/health/ready',
          reuseExistingServer: !process.env.CI,
          timeout: 60_000,
          env: {
            ...process.env,
            DATABASE_URL: 'sqlite+aiosqlite:///./e2e_playwright.db',
            AUTO_CREATE_TABLES: 'true',
            SEED_DEMO_DATA: 'true',
            LLM_DEFAULT_PROVIDER: 'mock',
            TASK_EXECUTION_MODE: 'inline',
          },
        },
        {
          command: 'npx vite --host 127.0.0.1 --port 5173 --strictPort',
          url: 'http://127.0.0.1:5173',
          reuseExistingServer: !process.env.CI,
          timeout: 60_000,
        },
      ],
  projects: [
    {
      name: 'chromium',
      use: { browserName: 'chromium' },
    },
  ],
});
