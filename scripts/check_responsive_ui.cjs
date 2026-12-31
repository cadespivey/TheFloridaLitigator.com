/*
 * Browser regression against the normal published site build.
 * Run with node scripts/check_responsive_ui.cjs http://127.0.0.1:8000/ /tmp/flwu-ui
 * Install Playwright separately (Chromium and WebKit), or set PLAYWRIGHT_MODULE
 * to an existing playwright/playwright-core package. No external clicks/sends.
 */
const {chromium,webkit,devices}=require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const base=new URL(process.argv[2]), out=process.argv[3];
fs.mkdirSync(out,{recursive:true});
const widths=[320,375,600,768,850,851,1024,1280,1536];
const tolerance=0.5;
function noOverlap(a,b,label){
  const x=Math.min(a.right,b.right)-Math.max(a.x,b.x);
  const y=Math.min(a.bottom,b.bottom)-Math.max(a.y,b.y);
  assert.ok(x<=tolerance || y<=tolerance,label+': rectangles overlap '+JSON.stringify({a,b}));
}
function contains(parent,child,label){
  assert.ok(child.x>=parent.x-tolerance && child.right<=parent.right+tolerance,label+': outside horizontal bounds');
  assert.ok(child.y>=parent.y-tolerance && child.bottom<=parent.bottom+tolerance,label+': outside vertical bounds');
}
const rect=el=>{const r=el.getBoundingClientRect();return {x:r.x,y:r.y,right:r.right,bottom:r.bottom,width:r.width,height:r.height};};
async function updatesReady(page,url=base.href){
  await page.goto(url,{waitUntil:'domcontentloaded'});
  await page.locator('#period-form input').first().waitFor();
  await page.waitForFunction(()=>!document.querySelector('#from').disabled);
}
async function geometry(page,width,engine){
  const data=await page.evaluate(()=>{
    const rect=el=>{const r=el.getBoundingClientRect();return {x:r.x,y:r.y,right:r.right,bottom:r.bottom,width:r.width,height:r.height};};
    const date=document.querySelector('.date-fields'),fields=[...date.querySelectorAll('input,button')];
    const search=document.querySelector('.quick-search>div');
    return {date:rect(date),fields:fields.map(rect),labels:[...date.querySelectorAll('label')].map(rect),
      dropdowns:fields.slice(0,2).map(e=>({type:e.type,appearance:getComputedStyle(e).appearance,fontSize:parseFloat(getComputedStyle(e).fontSize)})),
      search:rect(search),searchFields:[...search.children].map(rect),ranges:[...document.querySelectorAll('.quick-ranges button')].map(rect),
      form:rect(document.querySelector('#period-form')),viewport:innerWidth,scroll:document.documentElement.scrollWidth};
  });
  assert.equal(data.scroll,width,engine+' '+width+': horizontal document overflow');
  assert.equal(data.viewport,width);
  for(const [i,field] of data.fields.entries()){
    contains(data.date,field,'date grid field '+i);
    assert.ok(field.height>=44 && field.width>=44);
    if(i<2) contains(data.labels[i],field,'native date in label '+i);
    for(const prior of data.fields.slice(0,i)) noOverlap(prior,field,'date fields');
  }
  for(const d of data.dropdowns){assert.equal(d.type,'date');assert.equal(d.appearance,'none');assert.ok(d.fontSize>=16);}
  for(const [i,field] of data.searchFields.entries()){
    contains(data.search,field,'search field '+i);
    assert.ok(field.height>=44);
    for(const prior of data.searchFields.slice(0,i)) noOverlap(prior,field,'search fields');
  }
  assert.ok(Math.abs(data.searchFields[0].y-data.searchFields[1].y)<=tolerance);
  assert.ok(Math.abs(data.searchFields[0].bottom-data.searchFields[1].bottom)<=tolerance);
  for(const [i,range] of data.ranges.entries()){
    contains(data.form,range,'quick range '+i);
    assert.ok(range.height>=44);
    for(const prior of data.ranges.slice(0,i)) noOverlap(prior,range,'quick range');
  }
  const rows=width<=374?[[0],[1],[2],[3]]:width<=850?[[0,1],[2,3]]:[[0,1,2,3]];
  for(const row of rows){for(const i of row){
    assert.ok(Math.abs(data.fields[i].y-data.fields[row[0]].y)<=tolerance,'same-row top alignment');
    assert.ok(Math.abs(data.fields[i].bottom-data.fields[row[0]].bottom)<=tolerance,'same-row bottom alignment');
  }}
  return data;
}
async function menu(page,width,outFile){
  const court=page.locator('.site-nav>.court-menu');
  await court.locator(':scope>summary').click();
  assert.equal(await court.getAttribute('open'),'');
  const panel=court.locator(':scope>.court-links');
  const r=await panel.evaluate(rect);
  const nav=await page.locator('.site-nav').evaluate(rect);
  assert.ok(r.y>=nav.bottom-tolerance,'menu overlays wrapped navigation');
  assert.ok(r.x>=0 && r.right<=width+tolerance,'menu contained');
  if(outFile) await page.screenshot({path:outFile});
  await page.keyboard.press('Escape');assert.equal(await court.getAttribute('open'),null);
  assert.ok(await court.locator(':scope>summary').evaluate(e=>document.activeElement===e));
}
async function interactions(page){
  const original=[await page.locator('#from').inputValue(),await page.locator('#to').inputValue()];
  await page.locator('#from').fill(original[1]); await page.locator('#to').fill(original[0]);
  await page.getByRole('button',{name:'Find updates',exact:true}).click();
  assert.ok(await page.locator('#date-error').isVisible());
  assert.equal(await page.locator('#from').getAttribute('aria-invalid'),'true');
  await page.locator('#from').fill(original[0]);await page.locator('#to').fill(original[1]);
  await page.getByRole('button',{name:'Find updates',exact:true}).click();
  assert.equal(new URL(page.url()).searchParams.get('from'),original[0]);
  assert.equal(new URL(page.url()).searchParams.get('to'),original[1]);
  assert.ok(!(await page.locator('#date-error').isVisible()));
  await page.getByRole('button',{name:'30 days',exact:true}).click();
  const q=new URL(page.url()).searchParams, span=(Date.parse(q.get('to'))-Date.parse(q.get('from')))/86400000;
  assert.equal(span,29);
  await page.getByRole('button',{name:'Latest update',exact:true}).click();
  assert.deepEqual([await page.locator('#from').inputValue(),await page.locator('#to').inputValue()],original);
  assert.equal(new URL(page.url()).search,'');
  const section=page.locator('#report .update-section').first(),was=await section.getAttribute('open');
  await section.locator(':scope>summary').click();
  assert.notEqual(await section.getAttribute('open'),was);
  await page.locator('#site-query').fill('Florida');
  await page.getByRole('button',{name:'Search',exact:true}).click();
  await page.getByRole('heading',{name:'Search results',exact:true}).waitFor();
  assert.equal(new URL(page.url()).searchParams.get('q'),'Florida');
}
(async()=>{
 for(const [name,engine] of [['webkit',webkit],['chromium',chromium]]){
  const browser=await engine.launch();
  try{
   for(const width of widths){
    const mobile=width<=600, context=await browser.newContext({
      ...(name==='webkit'?(mobile?devices['iPhone 15']:devices['iPad Pro 11 landscape']):{}),
      viewport:{width,height:900},deviceScaleFactor:1,locale:'en-US',
      isMobile:mobile||name==='webkit',hasTouch:mobile||name==='webkit'
    });
    const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
    await updatesReady(page); const data=await geometry(page,width,name);
    if([375,768,1536].includes(width)){
      await page.locator('#period-form').scrollIntoViewIfNeeded();
      await page.screenshot({path:path.join(out,name+'-'+width+'-date.png')});
      await page.evaluate(()=>scrollTo(0,0));
      await page.screenshot({path:path.join(out,name+'-'+width+'-home.png')});
      await menu(page,width,path.join(out,name+'-'+width+'-menu.png'));
      await interactions(page);
      await updatesReady(page,new URL('directory.html',base).href);
      await page.locator('.personnel-table').first().waitFor();
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),width,'directory overflow');
      await geometry(page,width,name);
      await page.screenshot({path:path.join(out,name+'-'+width+'-directory.png')});
      await page.goto(new URL('about.html',base).href,{waitUntil:'domcontentloaded'});
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),width,'about overflow');
      await page.screenshot({path:path.join(out,name+'-'+width+'-about.png')});
    }
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({engine:name,width,passed:true,measurements:data}));
    await context.close();
   }
  }finally{await browser.close();}
 }
})().catch(e=>{console.error(e);process.exitCode=1;});
