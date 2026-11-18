"""Click coordinates follow the displayed native raster, including letterboxing."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which('node') is None, reason='Node is not installed')


def test_native_depth_clicks_ignore_letterboxes_and_map_subpixel_display_coordinates():
    script = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const code = readFileSync(process.argv[1], 'utf8');
const {nativeDepthPixel} = await import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'));
const wideBox = {left:10, top:20, width:400, height:200};
assert.deepEqual(nativeDepthPixel(wideBox,512,512,210,120), {x:256,y:256});
assert.deepEqual(nativeDepthPixel(wideBox,512,512,110,20), {x:0,y:0});
assert.equal(nativeDepthPixel(wideBox,512,512,109.9,120), null);
assert.equal(nativeDepthPixel(wideBox,512,512,310,120), null);
const tallBox = {left:10, top:20, width:200, height:400};
assert.deepEqual(nativeDepthPixel(tallBox,640,576,110,220), {x:320,y:288});
assert.equal(nativeDepthPixel(tallBox,640,576,110,129.9), null);
assert.equal(nativeDepthPixel(tallBox,640,576,110,310), null);
assert.deepEqual(nativeDepthPixel(tallBox,640,576,10.1,130.1), {x:0,y:0});
assert.equal(nativeDepthPixel(tallBox,0,576,110,220), null);
assert.equal(nativeDepthPixel(tallBox,640,NaN,110,220), null);
assert.equal(nativeDepthPixel({...tallBox,width:0},640,576,110,220), null);
assert.equal(nativeDepthPixel(tallBox,640,576,NaN,220), null);
console.log('12 display-coordinate checks passed');
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script,
                             str(ROOT / 'frontend' / 'src' / 'femto-camera-panel.js')],
                            cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '12 display-coordinate checks passed' in result.stdout


def test_deck_review_renders_units_and_clears_old_evidence_on_new_run_or_camera_switch():
    script = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const elements = [];
class Element {
  constructor(tag) { this.tag=tag; this.children=[]; this.listeners={}; this.attributes={}; this.style={}; this._text=''; this.value=''; elements.push(this); }
  set textContent(value) { this._text=String(value); this.children=[]; }
  get textContent() { return this._text + this.children.map(child=>child.textContent).join(' '); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this._text=''; this.children=[...nodes]; }
  setAttribute(key,value) { this.attributes[key]=value; }
  removeAttribute(key) { delete this.attributes[key]; }
  addEventListener(name,handler) { this.listeners[name]=handler; }
  getBoundingClientRect() { return {left:0,top:0,width:640,height:480}; }
}
globalThis.document = {hidden:false,createElement:tag=>new Element(tag)};
globalThis.setTimeout = ()=>1;
globalThis.clearTimeout = ()=>{};
const code = readFileSync(process.argv[1], 'utf8');
const {createFemtoCameraPanel} = await import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'));
const report = {
  factory_geometry:{serial:'TEST',mode:'wfov-binned'},frame_count:16,status:'limited',
  summary:{calibration_conclusion:'old-result-only',edge_measurements:[]},
  position_holdouts:[{position:3,passed:false,rms_px:2.75}],
  positions:[{position:3,status:'measured',median_range_mm:401.25,deck_height_error_mm:-2.5,
    temporal_axial_std_median_mm:.75,fraction_below_specified_minimum_range:.42}]
};
const calls=[];
const fetcher=async(url,options)=>{
  calls.push({url,method:options.method||'GET'});
  let body;
  if(url.endsWith('/status')) body={live:false,depth_mode:'wfov-binned'};
  else if(options.method==='POST') body={status:'running',summary:'New measurement running'};
  else body={status:'complete',run_id:'saved-check',report,runs:[{run_id:'saved-check'}]};
  return {ok:true,json:async()=>body};
};
const container=new Element('section');
const panel=createFemtoCameraPanel(container,{apiBase:'',fetcher});
panel.setCamera({id:'back',kind:'femto_bridge'});
await new Promise(resolve=>setImmediate(resolve));
assert.match(container.textContent,/401\.25 mm/);
assert.match(container.textContent,/-2\.50 mm · pose unresolved/);
assert.match(container.textContent,/0\.75 mm/);
assert.match(container.textContent,/42% of surface/);
assert.match(container.textContent,/old-result-only/);
const previous=elements.find(element=>element.attributes['aria-label']==='Saved calibration check');
previous.value='saved-check';
await elements.find(element=>element.tag==='button'&&element.textContent==='Check deck calibration').listeners.click();
assert.equal(previous.value,'');
assert.doesNotMatch(container.textContent,/old-result-only/);
assert.equal(elements.find(element=>element.tag==='pre').textContent,'');
assert.match(container.textContent,/New measurement running/);
assert.ok(calls.some(call=>call.method==='POST'&&call.url.endsWith('/femto/calibration')));
panel.setCamera({id:'side',kind:'uvc'});
assert.equal(container.hidden,true);
assert.doesNotMatch(container.textContent,/New measurement running|old-result-only/);
assert.equal(previous.children.length,0);
panel.dispose();
assert.equal(container.children.length,0);
console.log('review rendering and reset checks passed');
"""
    result = subprocess.run(['node', '--input-type=module', '-e', script,
                             str(ROOT / 'frontend' / 'src' / 'femto-camera-panel.js')],
                            cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'review rendering and reset checks passed' in result.stdout
