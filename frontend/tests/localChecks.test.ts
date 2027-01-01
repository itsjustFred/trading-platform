import assert from 'node:assert/strict'
import { execSync } from 'node:child_process'
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, utimesSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'

// `npm run typecheck` and `npm run lint` keep results between runs. A kept result may
// only be used for the same file content. `tsc -b` with an incremental tsconfig goes by
// timestamps instead: it called broken code fine when the file carried an old date, or
// when another worktree sharing this node_modules had just been built.

const root = join(import.meta.dirname, '..')
const { scripts } = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'))

function project(t: { after: (fn: () => void) => void }): string {
  const dir = mkdtempSync(join(tmpdir(), 'local-checks-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  symlinkSync(join(root, 'node_modules'), join(dir, 'node_modules'))
  cpSync(join(root, 'eslint.config.js'), join(dir, 'eslint.config.js'))
  mkdirSync(join(dir, 'src'))
  writeFileSync(join(dir, 'package.json'), '{"type": "module"}')
  const config = { compilerOptions: { strict: true, noEmit: true, types: [] }, include: ['src'] }
  for (const name of ['app', 'node']) {
    writeFileSync(join(dir, `tsconfig.${name}.json`), JSON.stringify(config))
  }
  return dir
}

function passes(dir: string, script: string): boolean {
  const PATH = `${join(root, 'node_modules', '.bin')}:${process.env.PATH}`
  try {
    execSync(scripts[script], { cwd: dir, env: { ...process.env, PATH }, stdio: 'pipe' })
    return true
  } catch {
    return false
  }
}

const cases = [
  { script: 'typecheck', cache: 'app.tsbuildinfo', broken: "export const n: number = 'x'\n" },
  { script: 'lint', cache: 'eslint.json', broken: "export const n = 1\nwindow.confirm('x')\n" },
]

for (const { script, cache, broken } of cases) {
  test(`${script} with kept results still sees an edit behind an old timestamp`, (t) => {
    const dir = project(t)
    const file = join(dir, 'src', 'a.ts')
    writeFileSync(file, 'export const n = 1\n')
    assert.ok(passes(dir, script))
    assert.ok(existsSync(join(dir, '.cache', cache)), 'the run kept no results')

    writeFileSync(file, broken)
    utimesSync(file, new Date(0), new Date(0))
    assert.equal(passes(dir, script), false)
    assert.equal(passes(dir, script), false, 'a repeated run forgot the error')
  })
}

test('the build type-checks through the script that compares content', () => {
  assert.match(scripts.build, /^npm run typecheck && /)
  assert.doesNotMatch(scripts.typecheck, /tsc (-b|--build)/)
  for (const name of ['tsconfig.json', 'tsconfig.app.json', 'tsconfig.node.json']) {
    assert.doesNotMatch(readFileSync(join(root, name), 'utf8'), /"(incremental|composite)"/)
  }
})
