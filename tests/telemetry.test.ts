import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'

test('provider scripts require both live and Vercel, first party events stay independent', () => {
  const layout = readFileSync('src/app/layout.tsx', 'utf8')
  assert.ok(layout.includes("const vercelTelemetry = liveTelemetry && process.env.VERCEL === '1'"))
  assert.match(layout, /\{vercelTelemetry && <>\s*<Analytics \/>\s*<SpeedInsights \/>\s*<\/>\}/)
  assert.equal(layout.match(/<(Analytics|SpeedInsights)\b/g)?.length, 2)
  assert.match(layout, /\{liveTelemetry && <ActionEvents \/>\}/)
  assert.match(layout, /\{liveTelemetry && <SiteScripts /)
})
