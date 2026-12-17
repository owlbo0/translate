// Real Chromium extension transport test using two generated, local media tabs.
const {spawn} = require('child_process');
const {createServer} = require('http');
const {createInterface} = require('readline');
const fs = require('fs');
const path = require('path');
const assert = require('assert/strict');
const root = path.resolve(__dirname, '..');
process.env.PLAYWRIGHT_BROWSERS_PATH = path.join(root, '.browser-test');
const {chromium} = require(process.env.TRANLATE_PLAYWRIGHT || 'C:/Users/ACER/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const child = spawn(path.join(root, '.venv/Scripts/python.exe'), [path.join(__dirname, 'browser_receiver.py')], {cwd: root, stdio: ['pipe', 'pipe', 'inherit']});
let lines = [], waiters = [];
const rl = createInterface({input: child.stdout});
rl.on('line', line => { const value = JSON.parse(line); if (waiters.length) waiters.shift()(value); else lines.push(value); });
function read() { return lines.length ? Promise.resolve(lines.shift()) : new Promise(resolve => waiters.push(resolve)); }
async function stats() { child.stdin.write('stats\n'); return read(); }
const html = `<!doctype html><html><meta charset="utf-8"><body><video controls width="640" height="360"></video><script>
window.playFixture = async frequency => {
 const canvas = document.createElement('canvas'); canvas.width=640; canvas.height=360;
 const ctx=canvas.getContext('2d');
 setInterval(()=>{ctx.fillStyle='black';ctx.fillRect(0,0,640,360);ctx.fillStyle='white';ctx.font='32px sans-serif';ctx.fillText('测试字幕 '+Math.floor(performance.now()/1000),170,300);},100);
 const ac=new AudioContext();await ac.resume();const osc=ac.createOscillator();osc.frequency.value=frequency;
 const gain=ac.createGain();gain.gain.value=.1;const dst=ac.createMediaStreamDestination();osc.connect(gain).connect(dst);osc.start();
 const stream=canvas.captureStream(8);stream.addTrack(dst.stream.getAudioTracks()[0]);
 const chunks=[];const recorder=new MediaRecorder(stream,{mimeType:'video/webm;codecs=vp8,opus'});recorder.ondataavailable=e=>chunks.push(e.data);
 const done=new Promise(r=>recorder.onstop=r);recorder.start();await new Promise(r=>setTimeout(r,2000));recorder.stop();await done;
 osc.stop();await ac.close();stream.getTracks().forEach(t=>t.stop());
 const video=document.querySelector('video');video.src=URL.createObjectURL(new Blob(chunks,{type:'video/webm'}));video.loop=true;
 const track=video.addTextTrack('subtitles','Chinese','zh');track.addCue(new VTTCue(0,10,'测试原生字幕'));track.mode='showing';await video.play();
};</script></body></html>`;
const server = createServer((req,res)=>{res.setHeader('Content-Type','text/html; charset=utf-8');res.end(html);});
let context;
(async()=>{
 const pairing = await read();
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 const base=`http://127.0.0.1:${server.address().port}`;
 const extension=path.join(root,'tab-extension');
 context=await chromium.launchPersistentContext(path.join(root,'.browser-profile-test'), {channel:'chromium',headless:true,ignoreDefaultArgs:['--mute-audio'],
 args:[`--disable-extensions-except=${extension}`,`--load-extension=${extension}`,'--enable-unsafe-extension-debugging','--autoplay-policy=no-user-gesture-required','--disable-background-timer-throttling','--disable-renderer-backgrounding'],viewport:{width:900,height:650}});
 const worker=context.serviceWorkers()[0] || await context.waitForEvent('serviceworker');
 const id=new URL(worker.url()).host;
 const other=await context.newPage();await other.goto(base+'/other');await other.evaluate(()=>playFixture(1100));
 const target=await context.newPage();await target.goto(base+'/target');await target.evaluate(()=>playFixture(440));await target.bringToFront();
 const cdp=await context.newCDPSession(target);const {targetInfo}=await cdp.send('Target.getTargetInfo');
 const browserCDP = await context.browser().newBrowserCDPSession();
 const targets = await browserCDP.send('Target.getTargets', {filter: [{type: 'tab', exclude: false}, {}]});
 const tabTarget = targets.targetInfos.find(t => t.type === 'tab' && t.url === target.url());
 await browserCDP.send('Extensions.triggerAction',{id,targetId:tabTarget?.targetId || targetInfo.targetId});
 // triggerAction grants activeTab on the target; run the same service-worker start handler.
 await worker.evaluate(token => start(token), pairing.token);
 await new Promise(r=>setTimeout(r,4000));
 const first=await stats();assert(first.states>3,JSON.stringify(first));assert(first.frames>0,JSON.stringify(first));assert(first.samples>1600,JSON.stringify(first));
 assert(first.captions.includes('测试原生字幕'));assert(Math.abs(first.peak_hz-440)<10,JSON.stringify(first));assert(first.other_to_target_ratio<.05,JSON.stringify(first));
 await target.evaluate(()=>document.querySelector('video').pause());await new Promise(r=>setTimeout(r,400));assert((await stats()).paused);
 await target.evaluate(()=>{const v=document.querySelector('video');v.currentTime=.6;v.play();});await new Promise(r=>setTimeout(r,600));
 const last=await stats();assert(last.revisions.length>=2,JSON.stringify(last));
 child.stdin.end('stop\n');
 for(let i=0;i<30;i++){
   const connected=await worker.evaluate(async()=> (await chrome.storage.session.get('tabId')).tabId !== undefined);
   if(!connected){last.stopped_on_desktop_disconnect=true;break;}
   await new Promise(r=>setTimeout(r,100));
 }
 assert(last.stopped_on_desktop_disconnect, 'Capture must stop when desktop receiver closes');
 fs.writeFileSync(path.join(__dirname,'browser-capture-report.json'),JSON.stringify({fixture:'Two generated local tabs, 440 Hz target / 1100 Hz excluded',...last},null,2));
 console.log('REAL_CHROMIUM_TAB_CAPTURE_PASS',JSON.stringify(last));
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{if(context)await context.close();server.close();if(!child.stdin.writableEnded)child.stdin.end('stop\n');rl.close();});
