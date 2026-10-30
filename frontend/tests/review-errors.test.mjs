import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
import { parse, compileScript, compileTemplate } from '@vue/compiler-sfc'
import { transformSync } from 'esbuild'
const require = createRequire(import.meta.url)
function harness(api) {
  const filename = new URL('../src/views/Review.vue', import.meta.url)
  const { descriptor } = parse(readFileSync(filename, 'utf8'))
  const script = compileScript(descriptor, { id: 'review' })
  assert.deepEqual(compileTemplate({ source: descriptor.template.content, filename: filename.pathname, id: 'review', compilerOptions: { bindingMetadata: script.bindings } }).errors, [])
  const module = { exports: {} }
  runInNewContext(transformSync(script.content, { loader: 'ts', format: 'cjs' }).code, {
    module, exports: module.exports,
    require(name) {
      if (name === 'vue') return { ...require('vue'), onMounted() {} }
      if (name === 'vue-router') return { useRouter: () => ({ push() {} }) }
      if (name === '@/api') return api
      if (name === 'element-plus') return { ElMessage: { error() {} } }
      if (name === '@element-plus/icons-vue') return {}
      throw new Error(name)
    },
  })
  return module.exports.default.setup({}, { expose() {} })
}
test('review failure is visible and a successful retry clears the error', async () => {
  let fail = true
  const state = harness({ getOutcomeBySector: async () => {
    if (fail) throw { response: { status: 500 } }
    return { data: { items: [{ sector: 'test' }] } }
  } })
  await state.loadSector()
  assert.match(state.readErrors.value['行业统计'], /HTTP 500/)
  fail = false
  await state.loadSector()
  assert.equal(state.readErrors.value['行业统计'], undefined)
  assert.equal(state.sectorRows.value.length, 1)
})
test('review network failure is different from no retrospect', async () => {
  const state = harness({ getLatestRetrospect: async () => { throw new Error('network') } })
  await state.loadRetrospect()
  assert.match(state.readErrors.value['收盘复盘'], /读取失败/)
  assert.equal(state.retrospect.value, null)
})
