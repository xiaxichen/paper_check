// Additional guide_paths.mjs scenarios. Reuse its offline browser, route guard and geometry checks.
import assert from "node:assert/strict";

const main = "汇总-Z8.docx", report = "明细-Z8.docx", book = "统计-Z8.xlsx";
const projectId = "docs";
function task(group,index) {
  const name = index ? report : main, taskId = group+"-"+index;
  return {projectId,taskId,documentVersion:"ver-"+taskId,resultId:"result-"+taskId,
    originalName:name,format:"docx",status:"completed",createdAt:"2026-12-29T01:00:00Z",comparisonId:group,
    materials:{kind:"files",main:name,index:index+1,count:2,groupId:group,fingerprint:taskId,
      files:[name,book].map(path => ({path,size:4}))}};
}
const history = ["prior","latest"].flatMap(g => [task(g,0),task(g,1)]);
const [prior,,latest,other] = history;
const ids = ({projectId,taskId,documentVersion,resultId}) => ({projectId,taskId,documentVersion,resultId});
const ref = t => ({...ids(t),locationId:"loc-"+t.taskId,reportPath:t.originalName,
  positionText:"第 1 段",excerpt:"复核-Z8 人数记录。"});
const issue = {id:"01",category:"人数",severity:"Error",reason:"核对-Z8 统计人数。",source:ref(latest),related:[ref(other)]};
const comparison = {projectId,comparisonId:"latest",resultId:"group-latest",status:"completed",limitations:[],
  members:[latest,other].map(t => ({...ids(t),path:t.originalName,reportPath:t.originalName,status:t.status})),
  findings:[issue],agreements:[],pending:[]};
const workbook = {sheets:[{index:0,name:"统计-Z8"},{index:1,name:"备份-Z8"}],sheetIndex:0,cell:"B2",
  firstRow:1,lastRow:2,maxRow:2,firstColumn:1,lastColumn:2,maxColumn:2,
  columns:[{index:1,label:"A"},{index:2,label:"B"}],
  rows:[1,2].map(index => ({index,cells:["A","B"].map(c => ({address:c+index,text:"行-Z8-"+index}))}))};

// File selection creates an in-memory preview. Only explicit test clicks update the synthetic catalogue.
function materialServer(project) {
  const catalog = [], batches = [], previews = new Map();
  function preview(files,stored=false) {
    const previewId = "preview-"+(previews.size+1);
    const data = {previewId,fingerprint:"fp-"+previewId,kind:stored ? "folder" : "files",files,skipped:[],
      reports:files.filter(f => f.role==="report").map(f => ({path:f.path,references:
        files.filter(r => r.role==="support").map(r => ({path:r.path,reason:"同一统计表"}))})),
      ...(stored ? {catalog:true,revision:project.revision,materialCount:catalog.length} : {})};
    previews.set(previewId,data);
    return data;
  }
  async function respond({req,path,route,reply}) {
    if (path==="/api/materials/preview") {
      assert.equal(req.headers()["x-papercheck-project"],projectId);
      const bytes = req.postDataBuffer();
      const header = JSON.parse(bytes.subarray(4,4+bytes.readUInt32BE(0)).toString());
      assert.equal(header.kind,"files");
      return reply(preview(header.files.map(f => ({...f,
        role:f.path===book ? "support" : f.path===report ? "uncertain" : "report"}))));
    }
    const body = req.postDataJSON();
    if (path==="/api/materials/release") {
      assert.ok(previews.has(body.previewId));
      return reply({released:true});
    }
    if (path==="/api/projects/docs/materials/current") {
      assert.deepEqual(body,{});
      return reply(preview(catalog,true));
    }
    assert.equal(path,"/api/projects/docs/materials/commit");
    const source = previews.get(body.previewId);
    assert.equal(body.fingerprint,source.fingerprint);
    assert.ok(!source.catalog);
    batches.push(body.included);
    if (body.included.includes("过期-Z8.docx"))
      return route.fulfill({status:409,json:{error:{message:"本批材料已过期，请重新选择。"}}});
    for (const name of body.included) {
      const file = source.files.find(f => f.path===name);
      assert.ok(file);
      const path = "项目资料/"+name;
      catalog.push({...file,path,archivedPath:path,role:body.roles[name] || file.role});
    }
    project.materialCount = catalog.length;
    project.revision++;
    return reply(preview(catalog,true));
  }
  return {respond,batches};
}

export async function documentGuides({page,el,click,hidden,escape,focusIn,walk,shot,wide,compact,narrow,install}) {
  const calls = [], project = {projectId,name:"合成-Z8",directory:"/模拟/工作目录-Z8",archiveEnabled:true,
    materialCount:0,revision:0};
  let badOffice = false, comparisonMode = "completed";
  const materials = materialServer(project);
  install(async ({req,path,q,reply,route}) => {
    if (req.method()==="GET") {
      if (path==="/api/projects") return reply({projects:[project]});
      if (path==="/api/projects/docs/history") return reply({history});
      assert.equal(q.get("projectId"),projectId);
      if (path==="/api/reviews/latest-0/results/result-latest-0") {
        calls.push("result");
        return reply({...latest,header:{tier:q.get("tier"),originalName:main,checkedScope:{}},findings:[]});
      }
      assert.equal(path,"/api/comparisons/latest");
      calls.push(comparisonMode);
      return reply(comparisonMode==="completed" ? comparison : {...comparison,status:"interrupted",resultId:null});
    }
    assert.equal(req.method(),"POST");
    if (path.includes("/materials/")) return materials.respond({req,path,route,reply});
    const body = req.postDataJSON();
    if (path==="/api/round-diff") {
      const group = body.kind==="comparison";
      const beforeId = group ? "prior" : prior.taskId, afterId = group ? "latest" : latest.taskId;
      assert.deepEqual(body,{projectId,kind:group ? "comparison" : "report",beforeId,afterId});
      calls.push(body.kind);
      return reply({...body,before:{...prior,id:beforeId},after:{...latest,id:afterId},limitations:[],
        items:[{id:"change",state:"新增",reason:"数字-Z8 发生变化。",before:null,
          after:group ? issue : {...issue,related:[]}}]});
    }
    assert.equal(path,"/api/office/preview");
    assert.ok([0,1].includes(body.fileIndex));
    assert.deepEqual(body,{...ids(latest),fileIndex:body.fileIndex});
    calls.push(badOffice ? "missing" : body.fileIndex ? "xlsx" : "docx");
    if (badOffice) return route.fulfill({status:409,json:{error:{message:"模拟快照缺失"}}});
    const excel = body.fileIndex===1;
    return reply({...body,fileName:excel ? book : main,fileType:excel ? "xlsx" : "docx",
      ...(excel ? {workbook} : {document:{page:1,pageCount:1,paragraphCount:2,blocks:[1,2].map(paragraphNo =>
        ({paragraphNo,kind:"paragraph",text:"正文-Z8 第 "+paragraphNo+" 段。"}))}})});
  });

  const has = (id,text) => el(id).filter({hasText:text}).waitFor();
  const protectedActions = new Set(["comparison-xlsx","round-diff-run","office-retry","btn-commit-materials",
    "comparison-enable","btn-start-review","catalog-more","btn-material-more","btn-material-suggest",
    "suggest-confirm","suggest-apply","suggest-all-label"]);
  async function guide(scope,expected,omit=[],capture="") {
    const owner = {office:"office-dialog",comparison:"comparison-dialog",rounds:"round-diff-dialog",
      suggest:"material-suggest-dialog"}[scope];
    const button = owner ? "btn-tour-"+scope : "btn-tour";
    const copy = {};
    await click(button);
    const seen = await walk(scope,async s => {
      assert.equal(s.owner,owner,s.name);
      copy[s.name] = s.copy;
      if (s.name===capture) await shot(scope+"-"+capture);
      if (protectedActions.has(s.name)) {
        assert.equal(s.direct,false,s.name);
        await page.mouse.click(...s.center);
        assert.equal(await el("tour-layer").getAttribute("data-target"),s.name);
      }
    });
    for (const id of expected) assert.ok(seen.includes(id),scope+" missing "+id+" in "+seen);
    for (const id of omit) assert.ok(!seen.includes(id),scope+" unexpected "+id);
    await focusIn("#"+button);
    return copy;
  }

  await page.addInitScript(() => {
    window.directoryCalls = [];
    window.webkit = {messageHandlers:{papercheckWorkspace:{postMessage:async ({action}) => {
      window.directoryCalls.push(action);
      return {available:true};
    }}}};
  });
  await page.setViewportSize(wide);
  await page.reload();
  await page.evaluate(() => document.documentElement.style.setProperty("--window-inset","32px"));
  await click("btn-history-home");
  await has("history-source-note","4 条");
  await guide("history",["history-comparison","history-rounds"]);
  await page.locator('.history-item[data-task="latest-0"] > button').click();
  await has("results-file",main);
  await guide("results",["results-materials","results-office","results-comparison","results-round-diff"],
    ["round-select","inspect-open"]);
  const rounds = async kind => {
    const pair = ["round-diff-before","round-diff-after","round-diff-run","round-diff-versions"];
    await has("round-diff-title",kind==="comparison" ? "跨轮互查" : "跨轮问题");
    const text = await guide("rounds",pair,["round-diff-search"],"round-diff-run");
    assert.match(text["round-diff-after"],/严格档/);
    assert.match(text["round-diff-run"],/未核实/);
    assert.ok(await el("round-diff-results").isHidden());
    await click("round-diff-run");
    await has("round-diff-list","新增");
    await el("round-diff-search").fill("数字");
    await guide("rounds",[...pair,"round-diff-search"]);
    assert.equal(await el("round-diff-search").inputValue(),"数字");
    await escape();
    await hidden("round-diff-dialog");
  };

  await click("results-comparison");
  await el("comparison-results").waitFor();
  await el("comparison-search").fill("统计");
  await page.setViewportSize(compact);
  const group = await guide("comparison",["comparison-status","comparison-members","comparison-filters",
    "comparison-round-diff","comparison-xlsx"],["comparison-refresh"],"comparison-filters");
  assert.match(group["comparison-status"],/AI.*主稿/);
  assert.match(group["comparison-members"],/佐证/);
  assert.equal(await el("comparison-search").inputValue(),"统计");
  await click("comparison-round-diff");
  await rounds("comparison");
  await focusIn("#comparison-round-diff");
  await escape();
  await hidden("comparison-dialog");
  await page.setViewportSize(wide);
  await click("results-round-diff");
  await rounds("report");
  comparisonMode = "interrupted";
  await click("results-comparison");
  await has("comparison-status","已暂停");
  await guide("comparison",["comparison-status","comparison-members"],["comparison-xlsx","comparison-filters","comparison-round-diff"]);
  await escape();
  await hidden("comparison-dialog");

  for (const [i,size] of [wide,narrow,compact].entries()) {
    badOffice = i===2;
    const excel = i===1;
    await page.setViewportSize(wide);
    await el("results-office-file").selectOption(excel ? "1" : "0");
    await click("results-office");
    await el(badOffice ? "office-retry" : "office-viewer").waitFor();
    await page.setViewportSize(size);
    if (badOffice) {
      await guide("office",["office-file","office-retry"],["office-sheet","office-address"],"office-retry");
    } else {
      const value = excel ? "A2" : "2";
      await el("office-address").fill(value);
      const copy = await guide("office",["office-file","office-address",...(excel ? ["office-sheet"] : [])],
        ["office-target","office-retry",...(excel ? [] : ["office-sheet"])],excel ? "office-sheet" : "office-address");
      assert.match(copy["office-address"],excel ? /格址|单元格/ : /段号/);
      if (excel) assert.match(copy["office-sheet"],/公式/);
      assert.equal(await el("office-address").inputValue(),value);
    }
    await escape();
    await hidden("office-dialog");
    await focusIn("#results-office");
  }
  assert.deepEqual(calls,["result","completed","comparison","report","interrupted","docx","xlsx","missing"]);
  await page.setViewportSize(wide);
  await click("btn-home");
  await guide("home",["btn-choose-file","btn-import-directory"],["btn-current-materials"]);
  const files = (...names) => el("file-input").setInputFiles(names.map(name =>
    ({name,mimeType:"application/octet-stream",buffer:Buffer.from("TEST")})));
  const commit = "btn-commit-materials", match = "btn-material-match", start = "btn-start-review";
  await files(book);
  await has(commit,"提交材料");
  const first = await guide("pending",["material-step",commit],[match,start,"btn-material-suggest"],"btn-commit-materials");
  assert.match(first[commit],/佐证/);
  assert.deepEqual(materials.batches,[]);
  await click(commit);
  await has("btn-current-materials","1 份");
  await has("btn-replace-file","继续补交");
  const catalog = ["material-step","catalog-more","btn-replace-file","archive-paths"];
  const onlySupport = await guide("pending",catalog,[match,commit,start],"btn-replace-file");
  assert.match(onlySupport["btn-replace-file"],/补交/);
  assert.match(onlySupport["archive-paths"],/工作目录|归档/);
  await files(main,report,"忽略-Z8.pdf","无效-Z8.txt");
  await has(commit,"提交本批");
  const roles = page.locator("#material-roles select");
  await roles.nth(2).selectOption("ignore");
  await has(commit,"2 份");
  const append = await guide("pending",["material-step","material-skipped",commit],[match,start]);
  assert.match(append[commit],/忽略/);
  assert.match(append[commit],/待确认/);
  assert.deepEqual(materials.batches,[[book]]);
  await click(commit);
  await has("btn-current-materials","3 份");
  assert.deepEqual(materials.batches,[[book],[main,report]]);
  assert.equal(await roles.nth(2).inputValue(),"uncertain");
  const classified = await guide("pending",[...catalog,match,"material-classify-hint","btn-material-suggest"],[commit,"comparison-enable"]);
  assert.match(classified["btn-material-suggest"],/勾选.*费用.*正式审查/);
  await click("btn-material-suggest");
  const identify = await guide("suggest",["suggest-model","suggest-notice","suggest-all-label","suggest-count"],
    ["suggest-apply","suggest-confirm"]);
  assert.match(identify["suggest-notice"],/1 次.*600 字/);
  assert.equal(await page.locator("#suggest-files input:checked").count(),0);
  await click("suggest-cancel");
  assert.match(classified["material-classify-hint"],/补交/);
  await roles.nth(2).selectOption("report");
  await click(match);
  await el("comparison-choice").waitFor();
  const matching = ["material-main","material-overview","material-selected","comparison-enable",
    "archive-paths","btn-replace-file","reading-scope"];
  const selected = await guide("pending",[...matching,start],[commit,"catalog-more"],"comparison-enable");
  assert.match(selected["comparison-enable"],/2[–-]10/);
  assert.match(selected["material-selected"],/Excel/);
  assert.ok(!(await el("comparison-enable").isChecked()));
  await has("material-selected","已选 0 / 1");
  assert.ok(await el("btn-material-reset").isHidden());
  await el("material-all").check();
  await click("btn-material-next");
  await has("material-selected","已选 0 / 1");
  await el("material-all").check();
  await el("comparison-enable").check();
  const options = page.locator("#comparison-options input");
  await options.first().check();
  assert.ok(await el(start).isDisabled());
  await guide("pending",matching,[start,commit]);
  await options.nth(1).check();
  await page.setViewportSize(compact);
  await guide("pending",[...matching,start],[commit],"material-overview");
  assert.equal(await page.locator("#comparison-options input:checked").count(),2);
  assert.equal(await el("material-main").inputValue(),"项目资料/"+report);
  assert.ok(await el("material-all").isChecked());
  await page.setViewportSize(wide);
  await click("btn-remove-file");
  await guide("home",["btn-current-materials","btn-import-directory"]);
  await click("btn-current-materials");
  await has("pending-size","已提交 3 份");
  await files("过期-Z8.docx");
  await has(commit,"提交本批");
  await click(commit);
  await has("material-expired","过期");
  await guide("pending",["material-expired","btn-replace-file"],[commit,start,match,"catalog-more"]);
  assert.deepEqual(materials.batches,[[book],[main,report],["过期-Z8.docx"]]);
  assert.deepEqual(await page.evaluate(() => window.directoryCalls),["use"]);

  // An unbound project has no material catalogue. Multiple spreadsheets need a main report.
  await click("btn-remove-file");
  Object.assign(project,{archiveEnabled:false,directory:"",materialCount:0,revision:0});
  await page.reload();
  await el("btn-pick-directory").waitFor();
  await guide("home",["btn-pick-directory"],["btn-current-materials","btn-import-directory"]);
  await files(book,"台账-Z8.xlsx");
  await has("material-count","佐证 2");
  const unbound = await guide("pending",["material-step","material-classify-hint"],
    [match,commit,start,"archive-paths","catalog-more"],"material-classify-hint");
  assert.match(unbound["material-classify-hint"],/报告.*重新选/);
  assert.doesNotMatch(unbound["material-classify-hint"],/补交|先保留|先提交/);
  assert.deepEqual(await page.evaluate(() => window.directoryCalls),["use"]);
}
