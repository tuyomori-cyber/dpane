// Reuse only the DOM harness, not the previously executed UI test cases.
const fs = require('fs');
const vm = require('vm');
const harness = fs.readFileSync('tests/test_path_completion_ui.cjs', 'utf8')
  .split('\n').slice(0, 88).join('\n');
const cases = String.raw`
ids["#open-trash"].events.click.at(-1)();
const oldRequest = trashCalls.at(-1);
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
const buttons = () => find(panel, node => node.tag === "button");
buttons().find(button => button.textContent === "更新").fire("click");
const listRequest = trashCalls.at(-1);
const entries = Array.from({length:1000}, (_, i) => ({id:String(i), name:"item-"+i, original:"/"+i, deleted:""}));
window.dirGroup.receiveTrash({type:"listing", requestId:listRequest.requestId, generation:17, entries, more:true});
window.dirGroup.receiveTrash({type:"listing", requestId:oldRequest.requestId, generation:16,
  entries:[{id:"stale",name:"stale",original:"/stale"}], more:false});
assert.ok(!find(panel, node => String(node.textContent || "").includes("stale")).length);
assert.ok(find(panel, node => String(node.textContent || "").includes("1,000件まで表示")).length);
assert.equal(find(panel, node => node.tag === "input").length, 1000);
assert.ok(!find(panel, node => String(node.textContent || "").includes("item-1000")).length);
buttons().find(button => button.textContent === "表示中を全選択").fire("click");
buttons().find(button => button.textContent === "選択を元の場所に戻す").fire("click");
buttons().find(button => button.textContent === "復元する").fire("click");
const restore = trashCalls.at(-1);
assert.equal(restore.ids.length, 1000);
assert.equal(new Set(restore.ids).size, 1000);
assert.ok(!restore.ids.includes("1000"));
window.dirGroup.receiveTrash({type:"started", id:1});
const closeCountBefore = closeCalls.length;
ids["#toggle-external-sidebar"].events.click.at(-1)();
assert.equal(trashCalls.at(-1).action, "invalidate");
assert.equal(panel.hidden, false);
assert.equal(ids["#external-sidebar"].hidden, false);
assert.equal(closeCalls.length, closeCountBefore);
const results = [{id:1,items:[
  {name:"ok",original:"/a",status:"success",reason:""},
  {name:"collision",original:"/b",status:"failed",reason:"collision"},
  {name:"uncertain",original:"/c",status:"unknown",reason:"cannot verify"},
  {name:"later",original:"/d",status:"unstarted",reason:""}]},
  {id:2,items:[{name:"other",original:"/e",status:"success",reason:""}]}];
window.dirGroup.receiveTrash({type:"results", results, running:false});
const resultArea = find(ids[".pane-bar-row"], node => node.className === "trash-results")[0];
assert.ok(find(resultArea, node => String(node.textContent || "").includes("collision")).length);
assert.ok(find(resultArea, node => String(node.textContent || "").includes("結果不明")).length);
assert.ok(find(resultArea, node => String(node.textContent || "").includes("未着手")).length);
window.dirGroup.externalAccepted(2);
window.dirGroup.openExternalRequest({sequence:1, generation:1, path:"/first", listing:{path:"/first", entries:[]}});
window.dirGroup.openExternalRequest({sequence:2, generation:1, path:"/second", listing:{path:"/second", entries:[]}});
assert.deepEqual(externalCompleteCalls.slice(-2).map(call => call.sequence), [1, 2]);
assert.equal(panel.hidden, true);
window.dirGroup.receiveTrash({type:"listing", requestId:listRequest.requestId, generation:17, entries});
assert.equal(panel.hidden, true);
assert.ok(find(resultArea, node => String(node.textContent || "").includes("collision")).length);
const acks = find(resultArea, node => node.tag === "button" && node.textContent === "確認済み");
assert.equal(acks.length, 2);
acks[0].fire("click");
assert.equal(trashCalls.at(-1).id, 1);
// Backend response acknowledges just the chosen result.
window.dirGroup.receiveTrash({type:"results", results:[results[1]], running:false});
assert.ok(find(resultArea, node => String(node.textContent || "").includes("other")).length);
assert.ok(!find(resultArea, node => String(node.textContent || "").includes("collision")).length);
console.log("Q4 remaining UI checks passed.");
`;
vm.runInNewContext(harness + '\n' + cases, {require, process, performance, console});
const pendingCases = String.raw`
window.dirGroup.externalAccepted(1);
window.dirGroup.openExternalRequest({sequence:1,generation:1,path:"/a",listing:{path:"/a",entries:[]}});
const sidebar = ids["#external-sidebar"].children[0];
const normal = find(workspace, node => node.className === "pane")[0];
normal.querySelector(".path").value = "/normal-edit";
sidebar.querySelector(".path").focus();
sidebar.querySelector(".path").value = "/unfinished";
const before = trashCalls.length;
ids["#open-trash"].events.click.at(-1)();
window.dirGroup.externalAccepted(3);
window.dirGroup.openExternalRequest({sequence:2,generation:1,path:"/b",listing:{path:"/b",entries:[]}});
assert.equal(trashCalls.length, before);
assert.equal(sidebar.querySelector(".path").value, "/unfinished");
sidebar.querySelector(".path").fire("keydown", {key:"Escape"});
flush();
assert.equal(sidebar.querySelector(".path").value, "/b");
assert.equal(trashCalls.length, before);
window.dirGroup.openExternalRequest({sequence:3,generation:1,path:"/c",listing:{path:"/c",entries:[]}});
flush();
assert.deepEqual(externalCompleteCalls.slice(-3).map(call => call.sequence), [1,2,3]);
assert.equal(trashCalls.at(-1).action, "list");
assert.equal(normal.querySelector(".path").value, "/normal-edit");
console.log("Q4 pending requests checks passed.");
`;
vm.runInNewContext(harness + '\n' + pendingCases, {require, process, performance, console});
const orderingCases = String.raw`
ids["#open-trash"].events.click.at(-1)();
let request = trashCalls.at(-1);
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
const buttons = () => find(panel, node => node.tag === "button");
window.dirGroup.externalAccepted(1);
window.dirGroup.receiveTrash({type:"listing",requestId:request.requestId,generation:1,
  entries:[{id:"stale",name:"stale",original:"/stale"}]});
assert.equal(find(panel, node => node.tag === "input").length, 0);
window.dirGroup.openExternalRequest({sequence:1,generation:1,path:"/a",listing:{path:"/a",entries:[]}});
ids["#open-trash"].events.click.at(-1)();
request = trashCalls.at(-1);
window.dirGroup.receiveTrash({type:"listing",requestId:request.requestId,generation:2,
  entries:[{id:"x",name:"x",original:"/x"}]});
buttons().find(button => button.textContent === "表示中を全選択").fire("click");
window.dirGroup.externalAccepted(2);
assert.equal(find(panel, node => node.tag === "input").length, 0);
window.dirGroup.openExternalRequest({sequence:2,generation:1,path:"/b",listing:{path:"/b",entries:[]}});
ids["#open-trash"].events.click.at(-1)();
request = trashCalls.at(-1);
window.dirGroup.receiveTrash({type:"listing",requestId:request.requestId,generation:3,
  entries:[{id:"x",name:"x",original:"/x"}]});
buttons().find(button => button.textContent === "表示中を全選択").fire("click");
buttons().find(button => button.textContent === "選択を元の場所に戻す").fire("click");
buttons().find(button => button.textContent === "復元する").fire("click");
assert.equal(trashCalls.at(-1).action, "restore");
window.dirGroup.receiveTrash({type:"started",id:1});
window.dirGroup.externalAccepted(3);
window.dirGroup.openExternalRequest({sequence:3,generation:1,path:"/c",listing:{path:"/c",entries:[]}});
assert.equal(panel.hidden, false);
window.dirGroup.receiveTrash({type:"results",results:[],running:false});
assert.equal(panel.hidden, true);
assert.deepEqual(externalCompleteCalls.map(call => call.sequence), [1,2,3]);
console.log("Q4 ordering checks passed.");
`;
vm.runInNewContext(harness + '\n' + orderingCases, {require, process, performance, console});
const returnCases = String.raw`
assert.equal(ids["#external-sidebar"].hidden, true);
ids["#open-trash"].events.click.at(-1)();
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
const buttons = () => find(panel, node => node.tag === "button");
buttons().find(button => button.textContent === "戻る／閉じる").fire("click");
assert.equal(ids["#external-sidebar"].hidden, true);
window.dirGroup.externalAccepted(1);
window.dirGroup.openExternalRequest({sequence:1,generation:1,path:"/a",listing:{path:"/a",entries:[]}});
window.dirGroup.externalAccepted(2);
window.dirGroup.openExternalRequest({sequence:2,generation:1,path:"/b",listing:{path:"/b",entries:[]}});
const sidebar = ids["#external-sidebar"].children[0];
assert.equal(sidebar.querySelector(".path").value, "/b");
ids["#open-trash"].events.click.at(-1)();
buttons().find(button => button.textContent === "戻る／閉じる").fire("click");
assert.equal(sidebar.querySelector(".path").value, "/b");
sidebar.querySelector(".back").fire("click");
assert.equal(directoryCalls.at(-1).path, "/a");
console.log("Q4 return/history checks passed.");
`;
vm.runInNewContext(harness + '\n' + returnCases, {require, process, performance, console});
const restrictedCases = String.raw`
ids["#open-trash"].events.click.at(-1)();
let request = trashCalls.at(-1);
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
const buttons = () => find(panel, node => node.tag === "button");
window.dirGroup.receiveTrash({type:"listing",requestId:request.requestId,generation:1,
  entries:[{id:"x",name:"x",original:"/x"}]});
const checkbox = find(panel, node => node.tag === "input")[0];
checkbox.focus();
const beforeOps = operationCalls.length, beforeOpen = openCalls.length;
for (const key of ["Delete", "Enter", "c", "x", "v"]) {
  for (const handler of document.events.keydown || []) handler({target:checkbox,key,ctrlKey:true,preventDefault(){},stopImmediatePropagation(){}});
}
assert.equal(operationCalls.length, beforeOps);
assert.equal(openCalls.length, beforeOpen);
assert.equal((checkbox.events.dragstart || []).length, 0);
assert.equal((checkbox.events.contextmenu || []).length, 0);
buttons().find(button => button.textContent === "表示中を全選択").fire("click");
buttons().find(button => button.textContent === "選択を元の場所に戻す").fire("click");
const cancel = buttons().find(button => button.textContent === "キャンセル");
cancel.fire("click");
assert.equal(trashCalls.at(-2).action, "invalidate");
assert.equal(trashCalls.at(-1).action, "list");
assert.ok(!buttons().some(button => button.textContent === "復元する"));
console.log("Q4 restricted operations and cancellation checks passed.");
`;
vm.runInNewContext(harness + '\n' + restrictedCases, {require, process, performance, console});
const identityCases = String.raw`
ids["#open-trash"].events.click.at(-1)();
const request = trashCalls.at(-1);
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
window.dirGroup.receiveTrash({type:"listing",requestId:request.requestId,generation:5,
  entries:[{id:"id-a",name:"name-\\udcfe",original:"/tmp/name-\\udcff"},
           {id:"id-b",name:"name-\\udcfe",original:"/tmp/name-\\udcff"}]});
assert.equal(find(panel, node => node.tag === "input").length, 2);
assert.equal(find(panel, node => String(node.textContent || "").includes("name-\\udcfe")).length, 2);
const buttons = () => find(panel, node => node.tag === "button");
buttons().find(button => button.textContent === "表示中を全選択").fire("click");
buttons().find(button => button.textContent === "選択を元の場所に戻す").fire("click");
buttons().find(button => button.textContent === "復元する").fire("click");
assert.deepEqual(Array.from(trashCalls.at(-1).ids), ["id-a", "id-b"]);
console.log("Q4 same-name identity checks passed.");
`;
vm.runInNewContext(harness + '\n' + identityCases, {require, process, performance, console});
