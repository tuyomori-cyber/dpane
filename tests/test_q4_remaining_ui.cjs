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
const resultDetail = find(resultArea, node => node.tag === "details")[0];
resultDetail.open = true;
const beforeCloseResult = trashCalls.length;
find(resultDetail, node => node.tag === "button" && node.textContent === "閉じる")[0].fire("click");
assert.equal(resultDetail.open, false);
assert.equal(trashCalls.length, beforeCloseResult);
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
const normal = find(workspace, node => node.className === "pane")[0];
const normalId = normal.dataset.paneId;
window.dirGroup.receiveDirectory({paneId:normalId,path:"/normal",entries:[{name:"selected",directory:false}]});
normal.fire("pointerdown");
normal.querySelector(".entry-list").children[0].fire("click");
const executeCalls = [];
window.webkit.messageHandlers.fileExecute = {postMessage: value => executeCalls.push(value)};
ids["#open-trash"].events.click.at(-1)();
let request = trashCalls.at(-1);
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
const buttons = () => find(panel, node => node.tag === "button");
window.dirGroup.receiveTrash({type:"listing",requestId:request.requestId,generation:1,
  entries:[{id:"x",name:"x",original:"/x"}]});
const checkbox = find(panel, node => node.tag === "input")[0];
checkbox.focus();
const beforeOps = operationCalls.length, beforeOpen = openCalls.length;
const beforeDirectories = directoryCalls.length;
for (const [key, ctrlKey, shiftKey] of [["Delete",false,false],["Enter",false,false],
  ["Backspace",false,false],["F2",false,false],["F5",false,false],
  ["c",true,false],["x",true,false],["v",true,false],["o",true,true],["e",true,true]]) {
  for (const handler of document.events.keydown || []) handler({target:checkbox,key,ctrlKey,shiftKey,preventDefault(){},stopImmediatePropagation(){}});
}
assert.equal(operationCalls.length, beforeOps);
assert.equal(openCalls.length, beforeOpen);
assert.equal(executeCalls.length, 0);
assert.equal(directoryCalls.length, beforeDirectories);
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
const listingFailureCases = String.raw`
ids["#open-trash"].events.click.at(-1)();
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
const buttons = () => find(panel, node => node.tag === "button");
const old = trashCalls.at(-1);
buttons().find(button => button.textContent === "更新").fire("click");
const current = trashCalls.at(-1);
window.dirGroup.receiveTrash({type:"listing",requestId:current.requestId,error:"current failure"});
assert.ok(find(panel, node => String(node.textContent || "").includes("current failure")).length);
window.dirGroup.receiveTrash({type:"listing",requestId:old.requestId,generation:1,
  entries:[{id:"stale",name:"stale",original:"/stale"}]});
assert.ok(find(panel, node => String(node.textContent || "").includes("current failure")).length);
assert.equal(find(panel, node => node.tag === "input").length, 0);
buttons().find(button => button.textContent === "更新").fire("click");
const cancelled = trashCalls.at(-1);
buttons().find(button => button.textContent === "戻る／閉じる").fire("click");
window.dirGroup.receiveTrash({type:"listing",requestId:cancelled.requestId,error:"late failure"});
assert.equal(panel.hidden, true);
ids["#open-trash"].events.click.at(-1)();
const reopened = trashCalls.at(-1);
window.dirGroup.receiveTrash({type:"listing",requestId:reopened.requestId,generation:3,
  entries:[{id:"new",name:"new",original:"/new"}]});
window.dirGroup.receiveTrash({type:"listing",requestId:cancelled.requestId,error:"late failure"});
assert.equal(find(panel, node => node.tag === "input").length, 1);
assert.ok(!find(panel, node => String(node.textContent || "").includes("late failure")).length);
console.log("Q4 listing failure and cancellation checks passed.");
`;
vm.runInNewContext(harness + '\n' + listingFailureCases, {require, process, performance, console});
const noNormalPaneCases = String.raw`
ids["#open-trash"].events.click.at(-1)();
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
const normal = find(workspace, node => node.className === "pane");
const closeCount = closeCalls.length;
normal.forEach(pane => pane.querySelector(".close-pane").fire("click"));
assert.equal(find(workspace, node => node.className === "pane").length, 0);
assert.equal(closeCalls.length, closeCount);
assert.equal(panel.hidden, false);
find(panel, node => node.tag === "button" && node.textContent === "戻る／閉じる")[0].fire("click");
assert.equal(ids["#external-sidebar"].hidden, true);
assert.equal(closeCalls.length, closeCount);
console.log("Q4 return without normal panes checks passed.");
`;
vm.runInNewContext(harness + '\n' + noNormalPaneCases, {require, process, performance, console});
const layoutReturnCases = String.raw`
const normal = find(workspace, node => node.className === "pane")[0];
const panes = () => find(workspace, node => node.className === "pane");
const count = panes().length;
assert.ok(count > 1);
normal.querySelector(".maximize-pane").fire("click");
assert.equal(panes().length, 1);
ids["#open-trash"].events.click.at(-1)();
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
find(panel, node => node.tag === "button" && node.textContent === "戻る／閉じる")[0].fire("click");
assert.equal(panes().length, 1);
normal.querySelector(".maximize-pane").fire("click");
assert.equal(panes().length, count);
normal.querySelector(".minimize-pane").fire("click");
assert.equal(panes().length, count - 1);
ids["#open-trash"].events.click.at(-1)();
find(panel, node => node.tag === "button" && node.textContent === "戻る／閉じる")[0].fire("click");
assert.equal(panes().length, count - 1);
ids["#pane-bar"].children[0].fire("click");
assert.equal(panes().length, count);
console.log("Q4 return with maximized and minimized panes checks passed.");
`;
vm.runInNewContext(harness + '\n' + layoutReturnCases, {require, process, performance, console});
const reloadResultCases = String.raw`
const results = [{id:21,items:[{name:"first",original:"/first",status:"failed",reason:"denied"}]},
  {id:22,items:[{name:"second",original:"/second",status:"unknown",reason:"uncertain"}]}];
window.dirGroup.receiveTrash({type:"results",results,running:false});
window.dirGroup.externalAccepted(1);
window.dirGroup.openExternalRequest({sequence:1,generation:1,path:"/outside",listing:{path:"/outside",entries:[]}});
assert.equal(externalCompleteCalls.at(-1).sequence, 1);
const before = trashCalls.length;
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), {window,document,performance,setTimeout,clearTimeout,requestAnimationFrame: fn => fn()});
assert.ok(trashCalls.slice(before).some(call => call.action === "results"));
window.dirGroup.receiveTrash({type:"results",results,running:false});
const area = find(ids[".pane-bar-row"], node => node.className === "trash-results").at(-1);
assert.ok(find(area, node => String(node.textContent || "").includes("first (/first) — 失敗: denied")).length);
assert.ok(find(area, node => String(node.textContent || "").includes("second (/second) — 結果不明: uncertain")).length);
find(area, node => node.tag === "button" && node.textContent === "確認済み")[0].fire("click");
assert.equal(trashCalls.at(-1).id, 21);
window.dirGroup.receiveTrash({type:"results",results:[results[1]],running:false});
assert.ok(!find(area, node => String(node.textContent || "").includes("first (/first)")).length);
assert.ok(find(area, node => String(node.textContent || "").includes("second (/second)")).length);
console.log("Q4 results after external switch and reload checks passed.");
`;
vm.runInNewContext(harness + '\n' + reloadResultCases, {require, process, performance, console});
for (const action of ["back", "sidebar"]) {
  const hundredCases = String.raw`
ids["#open-trash"].events.click.at(-1)();
const panel = ids["#external-sidebar"].children.find(node => node.className === "trash-panel");
const buttons = () => find(panel, node => node.tag === "button");
const request = trashCalls.at(-1);
window.dirGroup.receiveTrash({type:"listing",requestId:request.requestId,generation:1,
  entries:Array.from({length:100},(_,i)=>({id:String(i),name:"item"+i,original:"/"+i}))});
buttons().find(button => button.textContent === "表示中を全選択").fire("click");
buttons().find(button => button.textContent === "選択を元の場所に戻す").fire("click");
buttons().find(button => button.textContent === "復元する").fire("click");
window.dirGroup.receiveTrash({type:"started",id:1});
const beforeClose = closeCalls.length;
if (ACTION === "back") buttons().find(button => button.textContent === "戻る／閉じる").fire("click");
else ids["#toggle-external-sidebar"].events.click.at(-1)();
assert.equal(trashCalls.at(-1).action, "invalidate");
window.dirGroup.receiveTrash({type:"results",running:false,results:[{id:1,items:
  Array.from({length:100},(_,i)=>({name:"item"+i,original:"/"+i,status:i ? "unstarted" : "success",reason:""}))}]});
assert.equal(panel.hidden, false);
assert.equal(ids["#external-sidebar"].hidden, false);
assert.equal(closeCalls.length, beforeClose);
const area = find(ids[".pane-bar-row"], node => node.className === "trash-results")[0];
assert.ok(find(area, node => String(node.textContent || "").includes("未着手 99")).length);
assert.ok(find(area, node => String(node.textContent || "").includes("item99 (/99) — 未着手")).length);
`;
  vm.runInNewContext(harness + '\n' + hundredCases, {require, process, performance, console, ACTION: action});
}
console.log("Q4 hundred-item return and sidebar close checks passed.");
const pendingOperationCases = String.raw`
window.dirGroup.externalAccepted(1);
window.dirGroup.openExternalRequest({sequence:1,path:"/a",listing:{path:"/a",entries:[{name:"file",directory:false}]}});
const sidebar = ids["#external-sidebar"].children[0];
const normal = find(workspace, node => node.className === "pane")[0];
normal.querySelector(".path").value = "/normal-edit";
sidebar.fire("pointerdown");
sidebar.querySelector(".entry-list").children[0].fire("click");
for (const handler of document.events.keydown) handler({target:sidebar,key:"c",ctrlKey:true,preventDefault(){}});
assert.equal(operationCalls.at(-1).action, "copy");
const before = trashCalls.length;
ids["#open-trash"].events.click.at(-1)();
window.dirGroup.externalAccepted(3);
window.dirGroup.openExternalRequest({sequence:2,path:"/b",listing:{path:"/b",entries:[]}});
assert.equal(trashCalls.length, before);
assert.equal(sidebar.querySelector(".path").value, "/a");
window.dirGroup.receiveFileOperation({paneId:sidebar.dataset.paneId,message:"done"});
flush();
assert.equal(externalCompleteCalls.at(-1).sequence, 2);
assert.equal(trashCalls.length, before);
window.dirGroup.openExternalRequest({sequence:3,path:"/c",listing:{path:"/c",entries:[]}});
flush();
assert.deepEqual(externalCompleteCalls.slice(-3).map(call => call.sequence), [1,2,3]);
assert.equal(trashCalls.at(-1).action, "list");
assert.equal(normal.querySelector(".path").value, "/normal-edit");
console.log("Q4 pending operation and external requests checks passed.");
`;
vm.runInNewContext(harness + '\n' + pendingOperationCases, {require, process, performance, console});
const pendingDialogCases = String.raw`
window.dirGroup.externalAccepted(1);
window.dirGroup.openExternalRequest({sequence:1,path:"/a",listing:{path:"/a",entries:[]}});
const sidebar = ids["#external-sidebar"].children[0];
ids["#max-visible-panes"].value = "1";
ids["#max-visible-panes"].fire("change");
const minimized = ids["#pane-bar"].children.find(button => button.className === "pane-bar-minimized");
assert.ok(minimized);
minimized.fire("click");
const dialog = find(document.body, node => node.className === "pane-replacement")[0];
assert.ok(dialog);
const before = trashCalls.length;
ids["#open-trash"].events.click.at(-1)();
window.dirGroup.externalAccepted(3);
window.dirGroup.openExternalRequest({sequence:2,path:"/b",listing:{path:"/b",entries:[]}});
assert.equal(trashCalls.length, before);
assert.equal(sidebar.querySelector(".path").value, "/a");
assert.equal(find(document.body, node => node.className === "pane-replacement").length, 1);
find(dialog, node => node.tag === "button" && node.textContent === "キャンセル")[0].fire("click");
flush();
assert.equal(externalCompleteCalls.at(-1).sequence, 2);
assert.equal(trashCalls.length, before);
window.dirGroup.openExternalRequest({sequence:3,path:"/c",listing:{path:"/c",entries:[]}});
flush();
assert.deepEqual(externalCompleteCalls.slice(-3).map(call => call.sequence), [1,2,3]);
assert.equal(trashCalls.at(-1).action, "list");
console.log("Q4 pending confirmation dialog and external requests checks passed.");
`;
vm.runInNewContext(harness + '\n' + pendingDialogCases, {require, process, performance, console});
