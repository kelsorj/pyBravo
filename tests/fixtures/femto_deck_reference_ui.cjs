const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const {test} = require('node:test');

// Exercise the shipped validation and serialization functions. Expose their
// closure only in this VM and omit DOM startup; no logic is copied into tests.
const page = path.resolve(__dirname, '../../experimental/femto_macos/deck_reference.html');
const html = fs.readFileSync(page, 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
assert.equal(scripts.length, 1, 'The review page must have one application script');
const source = scripts[0][1];
const startup = '\n  try {\n    data = validateData(JSON.parse(el(\'review-data\').textContent));';
assert.equal(source.split(startup).length, 2, 'Locate DOM startup exactly once');
const exposed = source.slice(0, source.indexOf(startup)) + `
  globalThis.reviewTest = {validateData, validateDraft, makeDraft, initializeAutomatic, drawAutomatic, initializeMetric,
    initialize(value) {
      data = validateData(value);
      points = new Map(data.scene.points.map(point => [point.id, point]));
      views = new Map(data.views.map(view => [view.index, view]));
    },
    setObservations(value) { observations = value; }
  };
})();`;
function createApi(document = {getElementById(){return null;}}) {
  const scope = {document};
  vm.createContext(scope);
  vm.runInContext(exposed, scope, {filename: page, timeout: 1000});
  return scope.reviewTest;
}
const api = createApi();
const data = {
  schema_version:1, kind:'femto_deck_reference_review',
  capture:{serial:'synthetic',manifest_sha256:'a'.repeat(64),frame_sha256:'b'.repeat(64),frame_index:0,width:640,height:576,host_wall_ns:'1794966816788041789',preview_layout:'synthetic_candidate'},
  scene:{frame:'machine_xyz_z_up_mm',sha256:'c'.repeat(64),profile_sha256:'d'.repeat(64),points:[{id:'deck/1/back-left',location:1,label:'Position 1 pad, top back-left corner',world:[1.125,-2.75,3.5]}],boxes:[]},
  views:[{index:0,label:'Slice 1',png_data_url:'data:image/png;base64,iVBORw0KGgo='}], limitations:[]
};
api.initialize(data);
function draft() {
  return {schema_version:1,kind:'femto_deck_correspondence_draft',status:'experimental_unvalidated',calibrated_depth_available:false,phase_samples_decoded:false,
    capture:structuredClone(data.capture),scene:structuredClone(data.scene), observations:[{point_id:'deck/1/back-left',world_mm:[1.125,-2.75,3.5],pixel_xy:[100.25,55.75],view_index:0,purpose:'validation'}]};
}
test('valid observations retain exact image, world and purpose values',()=>{
  const valid = api.validateDraft(draft());
  assert.equal(JSON.stringify(valid),JSON.stringify(draft().observations));
});
test('legacy absent purpose defaults to fit',()=>{
  const candidate=draft(); delete candidate.observations[0].purpose;
  assert.equal(api.validateDraft(candidate)[0].purpose,'fit');
});
for (const [name,change] of Object.entries({
  'another camera': d=>{d.capture.serial='other';},
  'another frame': d=>{d.capture.frame_index=1;},
  'another scene hash': d=>{d.scene.sha256='e'.repeat(64);},
  'another profile': d=>{d.scene.profile_sha256='e'.repeat(64);},
  'changed geometry': d=>{d.scene.points[0].world[2]+=1;},
  'edited observation geometry': d=>{d.observations[0].world_mm[2]+=0.01;},
  'unknown point': d=>{d.observations[0].point_id='deck/2/back-left';},
  'duplicate point': d=>{d.observations.push(structuredClone(d.observations[0]));},
  'outside right edge': d=>{d.observations[0].pixel_xy[0]=640;},
  'outside bottom edge': d=>{d.observations[0].pixel_xy[1]=576;},
  'negative pixel': d=>{d.observations[0].pixel_xy[0]=-0.1;},
  'nonfinite pixel': d=>{d.observations[0].pixel_xy[0]=Infinity;},
  'coerced pixel string': d=>{d.observations[0].pixel_xy[0]='100';},
  'unknown view': d=>{d.observations[0].view_index=8;},
  'unknown purpose': d=>{d.observations[0].purpose='accepted';},
  'depth claim': d=>{d.calibrated_depth_available=true;},
  'decoded sample claim': d=>{d.phase_samples_decoded=true;},
  'published status': d=>{d.status='calibrated';}
})) test('refuses '+name,()=>{const candidate=draft();change(candidate);assert.throws(()=>api.validateDraft(candidate));});
test('export preserves nanosecond string and never claims calibration',()=>{
  api.setObservations(api.validateDraft(draft()));
  const exported=api.makeDraft();
  assert.equal(exported.capture.host_wall_ns,data.capture.host_wall_ns);
  assert.equal(typeof exported.capture.host_wall_ns,'string');
  assert.equal(exported.calibrated_depth_available,false);
  assert.equal(exported.phase_samples_decoded,false);
  assert.equal(exported.status,'experimental_unvalidated');
  assert.equal(JSON.stringify(exported.scene),JSON.stringify(data.scene));
});
test('review bundle cannot load a remote image',()=>{
  const foreign=structuredClone(data); foreign.views[0].png_data_url='https://example.invalid/image.png';
  assert.throws(()=>api.validateData(foreign));
});

function reviewDom() {
  const elements = new Map(), labels = [], strokes = [];
  const context = {
    beginPath(){}, moveTo(){}, lineTo(){}, closePath(){}, setLineDash(){}, fillRect(){},
    stroke(){strokes.push(this.strokeStyle);}, fillText(text){labels.push(text);}
  };
  function element() {
    return {hidden:false, checked:false, style:{}, dataset:{}, listeners:{}, children:[],
      append(...items){this.children.push(...items);}, setAttribute(){}, getContext(){return context;},
      addEventListener(name, callback){this.listeners[name] = callback;}};
  }
  const document = {
    getElementById(id){if (!elements.has(id)) elements.set(id, element()); return elements.get(id);},
    createElement(){return element();}
  };
  document.getElementById('automatic-panel').hidden = true;
  document.getElementById('metric-panel').hidden = true;
  document.getElementById('auto-overlays').checked = true;
  return {document, elements, labels, strokes};
}

function automaticBundle() {
  const bundle = structuredClone(data);
  const corners = [[100,100],[120,100],[120,120],[100,120]];
  bundle.automatic_alignment = {
    markers:[
      {id:1,position:1,accepted:true,corners_px:corners},
      {id:2,position:2,accepted:false,corners_px:corners},
      {id:3,position:3,accepted:'true',corners_px:corners}
    ],
    projected_cards:[{position:1,pixels:corners,measured:false}],
    fit:{rms_px:0.75},validation:{passed:false,results:[{marker:1,rms_px:4.25}]},messages:[]
  };
  return bundle;
}

test('a review without automatic evidence retains its manual workflow',()=>{
  const dom = reviewDom(), isolated = createApi(dom.document);
  isolated.initialize(structuredClone(data));
  isolated.initializeAutomatic();
  assert.equal(dom.elements.get('automatic-panel').hidden,true);
  assert.equal(dom.document.getElementById('manual-reference').hidden,false);
});

test('automatic evidence hides manual controls without creating manual observations',()=>{
  const dom = reviewDom(), isolated = createApi(dom.document);
  isolated.initialize(automaticBundle());
  isolated.initializeAutomatic();
  assert.equal(dom.elements.get('automatic-panel').hidden,false);
  for (const id of ['manual-reference','manual-draft','manual-observations']) {
    assert.equal(dom.elements.get(id).hidden,true);
  }
  assert.equal(dom.elements.get('image').style.cursor,'default');
  assert.equal(JSON.stringify(isolated.makeDraft().observations),'[]');
  assert.equal(isolated.makeDraft().calibrated_depth_available,false);
});

test('automatic summary and overlays include only explicitly accepted markers',()=>{
  const dom = reviewDom(), isolated = createApi(dom.document);
  isolated.initialize(automaticBundle());
  isolated.initializeAutomatic();
  assert.equal(dom.elements.get('auto-summary').textContent,'1 stable markers · visible positions 1.');
  assert.deepEqual(dom.labels,['Position 1 · ID 1']);
  assert.deepEqual(dom.strokes,['#f2bb70','#63d9ca']);
  assert.equal(dom.elements.get('auto-heldout').textContent,'4.25');
  assert.match(dom.elements.get('auto-status').textContent,/do not yet establish reliable accuracy/);
});

test('insufficient automatic evidence does not appear as an estimated alignment',()=>{
  const dom = reviewDom(), isolated = createApi(dom.document), bundle = automaticBundle();
  bundle.automatic_alignment.markers[0].accepted = false;
  bundle.automatic_alignment.fit.rms_px = null;
  bundle.automatic_alignment.projected_cards = [];
  isolated.initialize(bundle);
  isolated.initializeAutomatic();
  assert.equal(dom.elements.get('auto-summary').textContent,'0 stable markers · visible positions unresolved.');
  assert.match(dom.elements.get('auto-status').textContent,/did not establish an alignment/);
  assert.deepEqual(dom.labels,[]);
});

test('metric estimates show ranges and sensitivity while sensor calibration stays pending',()=>{
  const dom = reviewDom(), isolated = createApi(dom.document), bundle = automaticBundle();
  bundle.metric_reference = {sensor_calibrated:false,references:[
    {marker:2,position:2,range_mm:244.23,range_min_mm:230.3,range_max_mm:250.2,is_confidence_interval:false}
  ],messages:['Geometry-derived only.']};
  isolated.initialize(bundle);
  isolated.initializeMetric();
  assert.equal(dom.elements.get('metric-panel').hidden,false);
  assert.equal(dom.elements.get('metric-status').textContent,'Geometry estimates · Sensor calibration pending');
  assert.deepEqual(dom.elements.get('metric-rows').children.map(row=>row.children.map(cell=>cell.textContent)),
    [['P2 · ID 2','244.2','230.3–250.2']]);
  assert.equal(dom.elements.get('metric-messages').children[0].textContent,'Geometry-derived only.');
  assert.match(html,/not a confidence interval or a measured accuracy specification/);
  assert.equal(isolated.makeDraft().calibrated_depth_available,false);
});

test('unavailable metric references show no distance rows and preserve the pending status',()=>{
  const dom = reviewDom(), isolated = createApi(dom.document), bundle = automaticBundle();
  bundle.metric_reference = {sensor_calibrated:false,references:[],messages:['Insufficient evidence.']};
  isolated.initialize(bundle);
  isolated.initializeMetric();
  assert.equal(dom.elements.get('metric-panel').hidden,false);
  assert.equal(dom.elements.get('metric-status').textContent,'Distance references unavailable · Sensor calibration pending');
  assert.equal(dom.document.getElementById('metric-rows').children.length,0);
});

test('a bundle without metric estimates keeps the metric panel hidden',()=>{
  const dom = reviewDom(), isolated = createApi(dom.document);
  isolated.initialize(automaticBundle());
  isolated.initializeMetric();
  assert.equal(dom.elements.get('metric-panel').hidden,true);
});
