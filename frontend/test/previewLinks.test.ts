import assert from 'node:assert/strict'
import test from 'node:test'
import { localPreviewUrl } from '../src/previewLinks.ts'

test('terminal loopback links become preview URLs, wildcard binds at their loopback address',()=>{
  // The query and fragment choose the view the agent named, so they survive.
  // `localhost` stays a name: the daemon resolves it to the address actually serving.
  assert.equal(localPreviewUrl('http://localhost:5173/app?debug=1#top'),'http://localhost:5173/app?debug=1#top')
  assert.equal(localPreviewUrl('http://LOCALHOST:5173/'),'http://localhost:5173/')
  assert.equal(localPreviewUrl('http://127.0.0.1:48933/report.html?year=2026&view=yoy'),'http://127.0.0.1:48933/report.html?year=2026&view=yoy')
  assert.equal(localPreviewUrl('http://[::]:5173/#/settings'),'http://[::1]:5173/#/settings')
  assert.equal(localPreviewUrl('http://0.0.0.0:8000/'),'http://127.0.0.1:8000/')
  assert.equal(localPreviewUrl('https://example.com/'),null)
  assert.equal(localPreviewUrl('file:///tmp/index.html'),null)
})
