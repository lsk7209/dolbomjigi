import assert from 'node:assert/strict'
import { readFile, readdir } from 'node:fs/promises'
import test from 'node:test'
import { createClient } from '@libsql/client'
import { drizzle } from 'drizzle-orm/libsql'
import { renderToStaticMarkup } from 'react-dom/server'
import * as schema from '../src/db/schema'
import home from '../src/app/page'
import support from '../src/app/support/page'

test('home and support each expose one main region containing the page heading', async () => {
  const state = globalThis as unknown as { _db: unknown }
  const previous = state._db
  const client = createClient({ url: ':memory:' })
  try {
    const files = (await readdir('drizzle')).filter(name => /^\d+.*\.sql$/.test(name)).sort()
    for (const file of files) {
      await client.executeMultiple(await readFile(`drizzle/${file}`, 'utf8'))
    }
    state._db = drizzle(client, { schema })
    for (const page of [home, support]) {
      const html = renderToStaticMarkup(await page())
      assert.equal(html.match(/<main\b/g)?.length ?? 0, 1, page.name)
      assert.match(html, /<main\b[^>]*>[\s\S]*<h1\b[\s\S]*<\/h1>[\s\S]*<\/main>/, page.name)
    }
  } finally {
    state._db = previous
    client.close()
  }
})
