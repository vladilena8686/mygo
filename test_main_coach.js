/* 主教练工作区前端测试 (node --test): 只加载 coach.js, 验证每视图状态快照、
 * general 种类解析与发送时上下文冻结 (main-coach-workspace-plan MC-12)。
 * 不加载 course.js/ai.js: 课程侧栏的既有行为由 test_course_frontend.js 覆盖,
 * 这里只验证共享面板对两个视图的隔离接口。
 */

const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const WEB = path.join(__dirname, "web");

function makeElement(tag) {
    const element = {
        tagName: tag, children: [], textContent: "", value: "", hidden: false,
        className: "", dataset: {}, style: {}, scrollTop: 0, scrollHeight: 0, clientHeight: 0,
        classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
        append(...nodes) { this.children.push(...nodes); },
        replaceChildren(...nodes) { this.children = nodes; },
        addEventListener() {}, removeEventListener() {}, focus() {}, click() {},
        setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
        querySelector() { return null; }, querySelectorAll() { return []; },
        closest() { return null; }, remove() {}, insertBefore() {}, scrollIntoView() {}
    };
    Object.defineProperty(element, "childNodes", {get: () => element.children});
    return element;
}

function harness() {
    const registry = new Map();
    const calls = [];
    const get = id => {
        if (!registry.has(id)) registry.set(id, makeElement("div"));
        return registry.get(id);
    };
    const delays = {};
    const harnessState = {created: 0};
    const api = async (route, body) => {
        calls.push({route, body});
        if (route === "/coach/resolve") {
            const threadId = body.thread_id || "thr-ws";
            return {thread: {thread_id: threadId, title: "综合学习"},
                context: body.context_ref || {}, label: "综合学习"};
        }
        if (route === "/coach/threads") {
            const id = "thr-created-" + ((harnessState.created = (harnessState.created || 0) + 1));
            return {thread: {thread_id: id, title: ""}, created: true};
        }
        if (route.startsWith("/coach/threads/")) {
            if (route.endsWith("/read")) return {};
            const id = decodeURIComponent(route.split("/")[3] || "");
            if (delays[id]) await new Promise(r => setTimeout(r, delays[id]));
            return {messages: [{role: "user", seq: 1, content: "消息-" + id}],
                runs: [], has_more: false, latest_seq: 1, first_seq: 1};
        }
        if (route === "/coach/runs") return {run_id: "run-1", thread_id: "thr-ws"};
        if (route.startsWith("/coach/runs/")) return {run: {task_id: ""}};
        if (route.startsWith("/coach/tasks/")) {
            return {task: {task_id: "task-1", status: "succeeded", revision: 1}};
        }
        return {};
    };
    const context = {
        console, setTimeout, clearTimeout, setInterval, clearInterval,
        Date, Math, JSON, URLSearchParams, Promise, Error,
        location: {hash: "#coach"},
        document: {
            getElementById: get,
            createElement: tag => makeElement(tag),
            querySelector: () => null,
            querySelectorAll: () => []
        },
        window: {addEventListener() {}},
        app: {overview: null, view: "coach"},
        node: (tag, contents, className) => {
            const element = makeElement(tag);
            if (contents != null) element.textContent = String(contents);
            if (className) element.className = className;
            return element;
        },
        api, notice() {},
        $: id => get(id),
        all: () => [],
        EventSource: class {
            constructor() { this.listeners = {}; }
            addEventListener(type, handler) { this.listeners[type] = handler; }
            close() {}
        }
    };
    context.globalThis = context;
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(path.join(WEB, "coach.js"), "utf8"), context,
        {filename: "coach.js"});
    return {context, registry, calls, get, delays, harnessState};
}

function panelOf(context) {
    return vm.runInContext("coachPanel", context);
}

test("ws 视图以 general 种类解析并保留草稿与任务跟随", async () => {
    const h = harness();
    const {context, calls} = h;
    const panel = () => panelOf(context);
    context.coachBind("ws", "general");
    await context.coachResolve({});
    const resolveCall = calls.find(c => c.route === "/coach/resolve");
    assert.equal(resolveCall.body.kind, "general");
    assert.equal(panel().thread.thread_id, "thr-ws");

    // 排队问题与任务跟随是视图状态: 切到 learn 不应清空 ws 的存档。
    panel().queue.push("排队的问题");
    panel().taskId = "task-1";
    context.coachBind("learn");
    assert.equal(panel().taskId, "");
    assert.deepEqual(panel().queue, []);
    context.coachBind("ws", "general");
    assert.equal(panel().taskId, "task-1");
    assert.deepEqual(panel().queue, ["排队的问题"]);
    context.coachStopWatch();
});

test("同前缀重复绑定不重复绑表单 (dataset.bound 只绑一次)", () => {
    const h = harness();
    const {context, get} = h;
    context.coachBind("ws", "general");
    const first = get("ws-coach-form").onsubmit;
    assert.equal(typeof first, "function");
    context.coachBind("ws", "general");
    assert.equal(get("ws-coach-form").onsubmit, first);
});

test("发送时冻结上下文快照, 之后改面板不影响已发请求", async () => {
    const h = harness();
    const {context, calls} = h;
    context.coachBind("ws", "general");
    await context.coachResolve({});
    panelOf(context).context = {course_id: "capture-1", course_version: 1};
    await context.coachSend("教我吃子");
    const runCall = calls.find(c => c.route === "/coach/runs");
    assert.deepEqual(runCall.body.context_ref, {course_id: "capture-1", course_version: 1});
    panelOf(context).context.course_id = "changed";
    assert.equal(runCall.body.context_ref.course_id, "capture-1");
    context.coachStopStream();
});

test("新会话首发幂等创建: 两次发送只建一条会话", async () => {
    const h = harness();
    const {context, calls} = h;
    context.coachBind("ws", "general");
    context.coachNewSession();
    const key = panelOf(context).clientKey;
    assert.ok(key.startsWith("ck-"));
    await context.coachSend("第一句");
    const createdPanel = panelOf(context);
    assert.equal(createdPanel.clientKey, "");
    assert.ok(createdPanel.thread.thread_id.startsWith("thr-created-"));
    const createCalls = calls.filter(c => c.route === "/coach/threads");
    assert.equal(createCalls.length, 1);
    assert.equal(createCalls[0].body.client_key, key);
    createdPanel.sending = false;   // 模拟流已结束
    await context.coachSend("第二句");
    assert.equal(calls.filter(c => c.route === "/coach/threads").length, 1);
    context.coachStopStream();
});

test("按会话保存草稿: 切到 A 留草稿, 打开 B 再回来恢复", async () => {
    const h = harness();
    const {context, get} = h;
    context.coachBind("ws", "general");
    await context.coachOpenThread("thr-a");
    get("ws-coach-question").value = "A 的草稿";
    await context.coachOpenThread("thr-b");
    assert.equal(get("ws-coach-question").value, "");
    get("ws-coach-question").value = "B 的草稿";
    await context.coachOpenThread("thr-a");
    assert.equal(get("ws-coach-question").value, "A 的草稿");
    await context.coachOpenThread("thr-b");
    assert.equal(get("ws-coach-question").value, "B 的草稿");
});

test("迟到的历史响应不重绘新详情 (viewSeq 守卫)", async () => {
    const h = harness();
    const {context} = h;
    h.delays["thr-slow"] = 60;
    context.coachBind("ws", "general");
    await context.coachOpenThread("thr-fast");
    const slow = context.coachLoadHistory("thr-slow");
    await context.coachOpenThread("thr-fast2");
    await slow;
    const panel = panelOf(context);
    assert.equal(panel.thread.thread_id, "thr-fast2");
    assert.equal(panel.historyLoadedFor, "thr-fast2");
});

test("工作区的工具记录可折叠，最终回答留在正文，未完成调用仍有提示", () => {
    const {context, get} = harness();
    context.coachBind("ws", "general");
    context.coachRenderMessages([
        {role: "assistant", run_id: "r", tool_calls: [{id: "a", name: "lesson"}]},
        {role: "tool", run_id: "r", tool_call_id: "a", content: '{"status":"error"}'},
        {role: "assistant", run_id: "r", content: "先做数气练习。"}
    ], []);
    const [steps, answer] = get("ws-coach-thread").children[0].children;
    assert.equal(steps.tagName, "details");
    assert.equal(steps.children[0].tagName, "summary");
    assert.match(steps.children[0].textContent, /1 次未完成/);
    assert.equal(answer.textContent, "先做数气练习。");
});

test("已恢复过草稿后，再打开未访问的会话仍应为空", async () => {
    const {context, get} = harness();
    await context.coachOpenThread("thread-A");
    get("ws-coach-question").value = "只属于 A";
    await context.coachOpenThread("thread-B");
    await context.coachOpenThread("thread-A");
    assert.equal(get("ws-coach-question").value, "只属于 A");
    await context.coachOpenThread("thread-C");
    assert.equal(get("ws-coach-question").value, "");
});

test("切换会话后迟到的 Run 不接管当前订阅", async () => {
    const {context} = harness();
    const original = context.api;
    let resolve;
    context.api = (url, body) => url === "/coach/runs"
        ? new Promise(done => { resolve = done; }) : original(url, body);
    await context.coachOpenThread("thread-A");
    const pending = context.coachSend("复盘");
    await context.coachOpenThread("thread-B");
    resolve({run_id: "run-A", task_id: "task-A"});
    await pending;
    const panel = panelOf(context);
    assert.equal(panel.thread.thread_id, "thread-B");
    assert.equal(panel.stream, null);
    assert.equal(panel.taskId, "");
});
