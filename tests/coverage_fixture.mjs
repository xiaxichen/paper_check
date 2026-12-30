// Minimal local preflight contract for offline UI tests. Real inventory is covered by HTTP/desktop tests.
import assert from "node:assert/strict";

export function scopeReply(tasks, body, op) {
  const first = tasks.find(t => t.taskId === body.taskId && t.projectId === body.projectId);
  assert(first && first.status === "queued" && first.modelCallLimit === "all");
  const group = tasks.filter(t => t === first || first.materials?.groupId && t.materials?.groupId === first.materials.groupId);
  const fingerprint = "scope-" + body.taskId;
  if (op === "authorize") {
    assert.equal(body.fingerprint,fingerprint);
    group.forEach(task => task.fullReview = true);
    return {fullReview:true};
  }
  assert.equal(op,"scope");
  const files = group.flatMap(task => task.materials?.files.map(({path}) => ({
    path,role:path === task.materials.main ? "main" : "material",report:task.originalName
  })) || [{path:task.originalName,role:"main"}]);
  return {known:true,fingerprint,includeHidden:false,files,gaps:[],excluded:[]};
}
