import assert from 'node:assert/strict'
import test from 'node:test'
import { getSocialWorkerGuideCorrection } from '../src/lib/social-worker-guide-correction'

test('social worker correction separates notification conditions and eligibility', () => {
  const revision = getSocialWorkerGuideCorrection('social-worker-guide')
  assert.ok(revision)
  assert.match(revision.body, /설정된 시간 동안 움직임이 감지되지 않았을 때/)
  assert.match(revision.body, /직접 도움을 요청하는 기능은 이와 별개/)
  assert.match(revision.body, /무료로 받을 수 있다고 단정할 수 없습니다/)
  assert.match(revision.body, /https:\/\/www\.hyodolshop\.com\//)
  assert.equal(getSocialWorkerGuideCorrection('another-guide'), undefined)
})
