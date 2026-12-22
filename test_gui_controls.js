'use strict';
// Run with: node test_gui_controls.js
// Source-level DOM stub checks; real browser click/lifecycle checks run separately.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, 'gui_assets/app.js'), 'utf8');
const bootstrap = source.indexOf("document.querySelectorAll('[data-page]')");
assert(bootstrap > 0, 'UI bootstrap boundary must exist');
let replacements = 0, nextTimer = 0;
const timers = new Map(), elements = new Map();
const document = {activeElement:null};

function element(id) {
  if (elements.has(id)) return elements.get(id);
  let html = '', buttons = [];
  const node = {
    value:'', hidden:false, disabled:false,
    showModal() { this.open = true; },
    close() { this.open = false; },
    contains:target => buttons.includes(target) && target.isConnected,
    querySelectorAll:selector => selector === 'button' ? buttons : [],
  };
  Object.defineProperty(node, 'innerHTML', {
    get:() => html,
    set:value => {
      html = value;
      if (id !== 'jobs-list') return;
      replacements++;
      buttons.forEach(button => {button.isConnected = false;});
      buttons = [...value.matchAll(/<button\b([^>]*)>/g)].map(match => {
        const attrs = Object.fromEntries([...match[1].matchAll(/([\w:-]+)="([^"]*)"/g)].map(x => [x[1], x[2]]));
        return {
          tagName:'BUTTON', isConnected:true, disabled:/(?:^|\s)disabled(?:\s|$)/.test(match[1]),
          hasAttribute:name => name in attrs, getAttribute:name => attrs[name] ?? null,
          closest() { return this; },
          focus() { document.activeElement = this; },
          click(callback) { if (this.isConnected && !this.disabled) callback(); },
        };
      });
    },
  });
  elements.set(id, node);
  return node;
}
document.getElementById = element;
const context = vm.createContext({
  document, console,
  setTimeout:callback => { const id = ++nextTimer; timers.set(id, callback); return id; },
  clearTimeout:id => timers.delete(id),
});
const run = code => vm.runInContext(code, context);
function flushTimers() {
  for (const [id, callback] of [...timers]) { timers.delete(id); callback(); }
}
function button(attribute) {
  return element('jobs-list').querySelectorAll('button').find(x => x.getAttribute(attribute) === 'job');
}
run(source.slice(0, bootstrap));
run("state.connected=true;state.jobs=[{id:'job',name:'Test run',status:'paused',settings:{script:'depth_maker',symbols:['aaa_usdt'],bands:[],depth_model:'every_tick_bands_v2'},depth:{},cycles:1,message:'Paused'}];renderJobs()");

// Polling an identical snapshot must retain the actual control node.
const original = button('data-resume-job');
run('renderJobs();renderJobs()');
assert.equal(replacements, 1);
assert.equal(button('data-resume-job'), original);

// Reproduce the lost-click race: a fresh poll arrives between pointerdown and
// pointerup. A detached original node cannot dispatch its click in this stub.
context.event = {type:'pointerdown', target:original};
run("beginJobInteraction(event);state.jobs[0].message='Updated during press';renderJobs()");
assert.equal(replacements, 1);
context.event = {type:'pointerup', target:original};
run('endJobInteraction(event)');
assert.equal(replacements, 1, 'pointerup precedes click; the target must remain attached');
let clicks = 0;
original.click(() => { clicks++; run("state.jobs[0].cycles=2;renderJobs()"); });
assert.equal(clicks, 1, 'The original Resume target must receive exactly one click');
assert.equal(replacements, 1, 'Click-handler updates also wait until dispatch finishes');
flushTimers();
assert.equal(replacements, 2);
assert(element('jobs-list').innerHTML.includes('Updated during press'));
assert(!original.isConnected);

// Space activates on keyup; Enter activates on keydown. Both retain their
// control while a changing snapshot arrives, then apply the newest snapshot.
for (const key of [' ', 'Enter']) {
  const target = button('data-resume-job'), before = replacements;
  context.event = {type:'keydown', key, target};
  run('beginJobInteraction(event);state.jobs[0].cycles++;renderJobs()');
  if (key === 'Enter') target.click(() => { clicks++; });
  context.event = {type:'keyup', key, target};
  run('endJobInteraction(event)');
  if (key === ' ') target.click(() => { clicks++; });
  assert.equal(replacements, before);
  flushTimers();
  assert.equal(replacements, before + 1);
}
assert.equal(clicks, 3);

// Necessary updates preserve focus on the same still-enabled action.
document.activeElement = button('data-resume-job');
const oldFocused = document.activeElement;
run('state.jobs[0].cycles++;renderJobs()');
assert(!oldFocused.isConnected);
assert.equal(document.activeElement, button('data-resume-job'));
assert(document.activeElement.isConnected);

// Ended maker controls stay discoverable; transition actions are locked, and
// a read-only monitor never exposes maker mass-cancellation controls.
for (const status of ['stopped', 'failed']) {
  const html = run(`jobControls({id:'job',status:'${status}',settings:{script:'depth_maker',depth_model:'every_tick_bands_v2'}})`);
  for (const action of ['pause-job','resume-job','mass-cancel-job','mass-restart-job','run-again-job']) assert(html.includes('data-' + action));
  assert.equal((html.match(/disabled/g) || []).length, 4);
}
for (const status of ['pausing','cancelling','mass_cancelling','stopping']) {
  const html = run(`jobControls({id:'job',status:'${status}',settings:{script:'depth_maker',depth_model:'every_tick_bands_v2'}})`);
  assert.equal((html.match(/disabled/g) || []).length, 6);
}
assert(!run("jobControls({id:'monitor',status:'running',settings:{script:'market_monitor'}})").includes('mass-cancel'));

// Local lifecycle intent remains usable while FIX is disconnected. Only actions
// that need an immediate exchange cancellation preview stay network-dependent.
run('state.connected=false');
for (const status of ['running', 'waiting', 'paused']) {
  const html = run(`jobControls({id:'job',status:'${status}',settings:{script:'depth_maker',depth_model:'every_tick_bands_v2'}})`);
  const disabled = action => {
    const tag = html.match(new RegExp('<button\\b[^>]*data-' + action + '="job"[^>]*>'))?.[0];
    assert(tag, action + ' must be visible');
    return /\sdisabled(?:\s|>)/.test(tag);
  };
  assert.equal(disabled('stop-job'), false);
  assert.equal(disabled('pause-job'), status === 'paused');
  assert.equal(disabled('resume-job'), status !== 'paused');
  for (const action of ['mass-cancel-job', 'mass-restart-job', 'cancel-job-orders']) assert(disabled(action));
}
run('state.connected=true');

// Failed partial mass cancellation remains actionable for reconciliation.
element('activity-filter').value = 'all';
run("state.operations=[{id:'partial',kind:'script_mass_cancel',status:'failed',phase:'partial',mass_cancel:{requires_reconciliation:true},payload:{}},{id:'resolved',kind:'script_mass_cancel',status:'failed',phase:'partial',mass_cancel:{requires_reconciliation:false},payload:{}},{id:'unknown',kind:'order',status:'unknown',payload:{}}];renderActivity()");
const activity = element('activity-body').innerHTML;
assert(activity.includes('data-reconcile="partial"'));
assert(!activity.includes('data-reconcile="resolved"'));
assert(activity.includes('data-reconcile="unknown"'));

// In-flight flow control persists independently from total resting orders.
const pageSource = fs.readFileSync(path.join(__dirname, 'gui_assets/index.html'), 'utf8');
for (const field of ['fill-limit', 'run-duration', 'max-move']) {
  assert(!pageSource.includes('id="' + field + '"'), 'Automatic stop thresholds must not appear in the form');
}
for (const legacyLimit of [0, 100, 'invalid']) {
  context.legacyLimit = legacyLimit;
  assert(run("loadSettings({script:'depth_maker',reference_mode:'external',bands:[],symbols:['aaa_usdt'],max_filled_quote:legacyLimit,duration_seconds:legacyLimit,max_mid_move_bps:legacyLimit,refresh_seconds:15,max_in_flight:64})"));
  for (const field of ['max_filled_quote', 'duration_seconds', 'max_mid_move_bps']) {
    assert(!run(JSON.stringify(field) + ' in settings()'), 'Obsolete profile stop thresholds must not be resubmitted');
  }
  assert.equal(run('settings().refresh_seconds'), 15, 'Reference-review interval is unchanged');
  assert.equal(run('settings().max_in_flight'), 64, 'Concurrency control is unchanged');
}
const inFlightInput = pageSource.match(/<input\b[^>]*id="max-in-flight"[^>]*>/)?.[0];
assert(inFlightInput, 'Concurrency setting is visible');
assert(inFlightInput.includes('value="32"'));
assert(inFlightInput.includes('min="1"'));
assert(inFlightInput.includes('step="1"'));
assert(!/\bmax=/.test(inFlightInput), 'There must be no hidden local concurrency ceiling');
assert(run("loadSettings({script:'depth_maker',reference_mode:'external',bands:[],symbols:['aaa_usdt'],max_in_flight:128})"));
assert.equal(run('settings().max_in_flight'), 128);
assert(run("loadSettings({script:'depth_maker',reference_mode:'external',bands:[],symbols:['aaa_usdt'],max_open_orders:2})"));
assert.equal(run('settings().max_in_flight'), 32, 'Old profiles receive the default instead of retaining another profile\'s window');
assert(!run("'max_open_orders' in settings()"), 'Legacy open-order caps are ignored');
element('max-in-flight').value = '1000000';
assert.equal(run('settings().max_in_flight'), 1000000);
const requestStats = run("jobRequestStats({settings:{script:'depth_maker',max_in_flight:32},in_flight_count:7,peak_in_flight:21})");
assert(requestStats.includes('<strong>7 / 32</strong>'));
assert(requestStats.includes('<strong>21</strong>'));
assert.equal(run("jobRequestStats({settings:{script:'market_monitor'}})"), '');
const filledDepth = run("marketDepthCard({status:'running'},'aaa_usdt',{filled_quote:'1234567.89',quote_currency:'USDT',reference:'10',bands:[]})");
assert(filledDepth.includes('Cumulative fills (buy + sell):'));
assert(filledDepth.includes('1,234,567.89 USDT'));
assert(filledDepth.includes('reporting only'));
assert(!filledDepth.includes('limit'), 'Reported fills must not imply a stopping threshold');
assert(!run("marketDepthCard({status:'stopped'},'aaa_usdt',{quote_currency:'USDT',bands:[]})").includes('Cumulative fills'), 'Legacy history must not invent missing fill totals');

// No pacing means no count/rate build-time estimate. Preview is informational:
// temporarily unfunded or unavailable markets can wait in a continuous run.
run("renderDepthPreview({markets:[],ready_count:0,total_orders:1000000,max_in_flight:32,application_messages_per_second:0,estimated_build_seconds:250000,all_funded:true})");
const preview = element('strategy-preview').innerHTML;
assert(preview.includes('No local send-rate cap · up to 32 requests awaiting responses. Venue rate limits still apply.'));
assert(preview.includes('<strong>1,000,000</strong>'));
assert(!preview.includes('Minimum initial placement time'));
assert.equal(element('run-script').disabled, false);
assert(run("previewSendPolicy({max_in_flight:32,application_messages_per_second:4,estimated_build_seconds:250000})").includes('Minimum initial placement time'));
run("renderDepthPreview({markets:[],ready_count:0,total_orders:1,max_in_flight:32,application_messages_per_second:0,all_funded:false})");
assert.equal(element('run-script').disabled, false, 'Insufficient funding must not prevent starting a waiting job');
assert(element('strategy-preview').innerHTML.includes('affected markets wait for funding'));
assert(!source.includes('previewGate'), 'No stale preview result may gate submission');

async function testControlOutcomes() {
  run('request=async ()=>controlResult');
  context.controlResult = {result:{status:'cleanup_required'}};
  await run("runJobAction('script_stop','job')");
  assert(element('toast').textContent.includes('order cleanup still requires attention'));
  assert(!element('toast').textContent.includes('owned orders cleaned up'));
  assert.equal(element('toast').className, 'error');
  context.controlResult = {result:{status:'waiting'}};
  await run("runJobAction('script_resume','job')");
  assert(element('toast').textContent.includes('Waiting for connection recovery or reconciliation'));
  context.controlResult = {result:{status:'stopped'}};
  await run("runJobAction('script_stop','job')");
  assert.equal(element('toast').textContent, 'Script stopped; owned orders cleaned up.');
}

async function testMassRestart() {
  context.requestLog = [];
  context.previewResult = {ticket:'restart-ticket',after:'restart',markets:['aaa_usdt'],total_orders:12,script_orders:10,other_orders:2,expires_in_seconds:90};
  run("request=async (kind,payload)=>{requestLog.push({kind,payload});return {result:kind==='script_mass_cancel_preview'?previewResult:confirmResult};}");
  await run("previewMassCancel('job','restart')");
  assert.equal(JSON.stringify(context.requestLog[0]), JSON.stringify({kind:'script_mass_cancel_preview',payload:{job_id:'job',after:'restart'}}));
  assert.equal(element('mass-cancel-title').textContent, 'Review mass cancel & run again');
  const modal = element('mass-cancel-body').innerHTML;
  assert(modal.includes('manual orders and orders from other scripts or clients'));
  assert(modal.includes('Only after the server verifies'));
  assert(modal.includes('same saved settings'));
  assert(modal.includes('It will place new orders.'));
  context.confirmResult = {new_job_id:'new-run'};
  await run('confirmMassCancel()');
  assert.equal(JSON.stringify(context.requestLog[1]), JSON.stringify({kind:'script_mass_cancel',payload:{ticket:'restart-ticket'}}));
  assert.equal(element('log-job').value, 'new-run');
  assert.equal(element('mass-cancel-dialog').open, false);
  assert(element('toast').textContent.includes('new run started'));

  await run("previewMassCancel('job','restart')");
  context.confirmResult = {restart_error:'Insufficient funding'};
  await run('confirmMassCancel()');
  assert.equal(element('mass-cancel-dialog').open, true);
  assert(element('mass-cancel-status').textContent.includes('Mass cancellation was verified, but the new run could not start: Insufficient funding'));
  assert.equal(element('toast').className, 'error');
  assert.equal(element('confirm-mass-cancel').disabled, true);

  context.previewResult = {...context.previewResult,after:'stop'};
  await assert.rejects(run("previewMassCancel('job','restart')"), /did not confirm the requested action/);
  await run("previewMassCancel('job')");
  assert.equal(element('mass-cancel-title').textContent, 'Review stop & mass cancel');
  assert(!element('mass-cancel-body').innerHTML.includes('It will place new orders.'));
  context.confirmResult = {};
  await run('confirmMassCancel()');
  assert.equal(element('toast').textContent, 'Script stopped; mass cancellation completed in the reviewed markets.');
}
testControlOutcomes().then(testMassRestart).then(() => {
  console.log('GUI regressions passed: stable controls, continuous runs, offline lifecycle, informational previews, scoped mass cancel/restart, and partial reconciliation.');
}).catch(error => { console.error(error); process.exitCode = 1; });
