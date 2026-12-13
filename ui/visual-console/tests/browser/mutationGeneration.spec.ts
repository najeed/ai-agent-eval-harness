import { expect, test } from '@playwright/test';
import { writeFile } from 'node:fs/promises';

test('mutation generation reports its stage, validates seeds and preserves backend variant identity', async ({ page }, testInfo) => {
  await page.coverage.startJSCoverage({ resetOnNavigation: false });
  const baseline = { metadata: { id: 'base', name: 'Baseline', industry: 'generic' }, industry: 'generic',
    workflow: { nodes: [{ id: 'n', task_description: 'Inspect this request' }], edges: [] } };
  const variant = { ...baseline, metadata: { ...baseline.metadata, id: 'base_mutated_backend_identity' } };
  let saved: any;
  let generationCalls = 0;
  await page.route('**/api/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/api/v1/mutate') {
      generationCalls++;
      expect(request.postDataJSON().seed).toBe(0);
      await new Promise(resolve => setTimeout(resolve, 500));
      await route.fulfill({ json: { status: 'success', operation: 'scenario_generation', delivery_status: 'NOT_EXECUTED', mutated: variant } });
      return;
    }
    if (path === '/api/scenarios' && request.method() === 'POST') {
      saved = request.postDataJSON();
      await route.fulfill({ json: { id: saved.metadata.id } });
      return;
    }
    const payload = path === '/api/auth/me'
      ? { authenticated: true, user: { id: 'test', role: 'Admin', permissions: ['*'] } }
      : path === '/api/v1/mutations'
        ? { mutations: [{ id: 'typo', label: 'Typo', vector: 'INPUT', operation: 'corrupt', tier: 'T0', source: 'core', target_field: 'task_description', description: 'Typo generation' }] }
        : path === '/api/scenarios' ? { scenarios: [{ ...baseline, id: 'base' }] }
          : path === '/api/scenarios/base' ? { scenario: baseline }
            : path === '/api/v1/doctor' ? { status: 'healthy', simulator_count: 20, catalog_size: 1, pid: 1 }
              : { status: 'ok', nav: [], items: [] };
    await route.fulfill({ json: payload });
  });
  await page.goto('/mutator');
  const generate = page.getByRole('button', { name: 'Generate Scenario Variant' });
  await expect(generate).toBeEnabled();
  const seed = page.getByPlaceholder('42');
  for (const invalid of ['-1', '9007199254740992']) {
    await seed.fill(invalid);
    await generate.click();
    await expect(page.getByText('Seed must be a nonnegative safe integer.')).toBeVisible();
  }
  expect(generationCalls).toBe(0);
  await seed.fill('0');
  await generate.click();
  await expect(page.getByRole('button', { name: 'Generating Variant...' })).toBeVisible();
  await expect(page.getByText(/Generated · Not executed · Not verified/)).toBeVisible();
  await page.getByRole('button', { name: 'Save Mutated Copy to Scenario Library' }).click();
  await expect(page.getByText(/Mutated scenario saved to library/)).toBeVisible();
  expect(saved.metadata.id).toBe(variant.metadata.id);
  const mutationCoverage = await page.coverage.stopJSCoverage();
  await page.coverage.startJSCoverage();
  await page.goto('/settings');
  await expect(page.getByText('20 Registered', { exact: true })).toBeVisible();
  const coverage = [...mutationCoverage, ...await page.coverage.stopJSCoverage()]
    .filter(entry => /\/(AdversarialMutator|Settings)\.tsx$/.test(entry.url));
  await writeFile(testInfo.outputPath('coverage.json'), JSON.stringify(coverage));
});
