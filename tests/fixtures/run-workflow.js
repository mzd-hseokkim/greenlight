// auto.workflow.js를 가짜 단계 보고로 한 번 돌린다. stdin {args, replies: {<단계>: [보고, …]}} → stdout {result, calls: [{step, prompt}]}
const fs = require('fs')
const path = require('path')

const { args, replies } = JSON.parse(fs.readFileSync(0, 'utf8'))
const src = fs.readFileSync(path.join(__dirname, '..', '..', 'scripts', 'auto.workflow.js'), 'utf8').replace(/^export const meta/m, 'const meta')
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor
const calls = []
const agent = async (prompt, opts) => {
  const step = opts.label.split(':')[0]
  calls.push({ step, prompt })
  const next = (replies[step] || []).shift()
  if (!next) throw new Error(`예상하지 못한 단계 호출: ${step}`)
  return { step, result: 'success', cwdVerified: true, completedStepsAfter: [step], ...next }
}
new AsyncFunction('args', 'agent', 'log', 'phase', src)(args, agent, () => {}, () => {})
  .then((result) => process.stdout.write(JSON.stringify({ result, calls })))
