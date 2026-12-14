/* 习题页内置教练前端测试 (node --test): 只加载 coach.js, 验证 practice
 * 前缀的上下文同步、会话恢复与发送冻结。用最小 DOM 替身, 不加载 ai.js
 * (题目状态由 app 桩提供)。 */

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
    const api = async (route, body) => {
        calls.push({route, body});
        if (route === "/coach/resolve") {
            const sid = (body.context_ref && body.context_ref.practice_session_id)
                || (body.context_ref && body.context_ref.question_id) || "local";
            return {thread: {thread_id: "thr-" + sid, title: "独立训练"},
                context: body.context_ref || {}, label: "习题 " + sid};
        }
        if (route.startsWith("/coach/threads/")) {
            if (route.endsWith("/read")) return {};
            return {messages: [], runs: [], has_more: false, latest_seq: 0, first_seq: 0};
        }
        if (route === "/coach/runs") return {run_id: "run-practice", thread_id: "thr-practice"};
        if (route.startsWith("/coach/runs/")) return {run: {task_id: ""}};
        return {};
    };
    const context = {
        console, setTimeout, clearTimeout, setInterval, clearInterval,
        Date, Math, JSON, URLSearchParams, Promise, Error,
        location: {hash: "#practice"},
        document: {
            getElementById: get,
            createElement: tag => makeElement(tag),
            querySelector: () => null,
            querySelectorAll: () => []
        },
        window: {addEventListener() {}},
        app: {overview: {model_config: {model: "deepseek:flash", effort: "max"}},
            view: "practice",
            question: {id: "q1", topic: "提子"},
            selection: "D4", solution: null, answerFeedback: null,
            answerLocked: false, exerciseNo: 3, questionRequest: 7},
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
            addEventListener() {}
            close() {}
        }
    };
    context.globalThis = context;
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(path.join(WEB, "coach.js"), "utf8"), context,
        {filename: "coach.js"});
    return {context, registry, calls, get};
}

const panelOf = context => vm.runInContext("coachPanel", context);

test("practiceAgentContext 冻结当前题/选点/作答状态, 每道题是独立会话", async () => {
    const h = harness();
    const {context, calls} = h;
    assert.deepEqual({...context.practiceAgentContext()}, {
        practice_session_id: "q1", question_id: "q1",
        practice_state: "answering", selected_coord: "D4", selected_coords: ["D4"]});

    await context.ensurePracticeAgent(7);
    const resolveCalls = () => calls.filter(c => c.route === "/coach/resolve");
    assert.equal(resolveCalls().length, 1);
    assert.equal(resolveCalls()[0].body.kind, "practice");
    assert.equal(resolveCalls()[0].body.context_ref.question_id, "q1");
    assert.equal(resolveCalls()[0].body.context_ref.practice_session_id, "q1");
    assert.equal(panelOf(context).prefix, "practice");
    assert.equal(panelOf(context).thread.thread_id, "thr-q1");

    // 切到下一题: 存档旧会话并 resolve 新题自己的会话, Thread 与上一题不同。
    context.app.question = {id: "q2", topic: "打吃"};
    context.app.selection = "E5";
    context.app.exerciseNo = 4;
    context.app.questionRequest = 8;
    await context.ensurePracticeAgent(8);
    assert.equal(resolveCalls().length, 2);
    assert.equal(resolveCalls()[1].body.context_ref.practice_session_id, "q2");
    assert.equal(panelOf(context).thread.thread_id, "thr-q2");
    assert.equal(panelOf(context).context.question_id, "q2");
    assert.equal(panelOf(context).context.selected_coord, "E5");

    // 回到第一题: 恢复第一题会话 (同一 Thread), 不是沿用第二题的会话。
    context.app.question = {id: "q1", topic: "提子"};
    context.app.selection = null;
    context.app.questionRequest = 9;
    await context.ensurePracticeAgent(9);
    assert.equal(panelOf(context).thread.thread_id, "thr-q1");
    assert.equal(panelOf(context).context.question_id, "q1");
    assert.equal(panelOf(context).context.practice_session_id, "q1");

    // 已在该题会话上时重复进入不再重新 resolve。
    const before = resolveCalls().length;
    await context.ensurePracticeAgent(9);
    assert.equal(resolveCalls().length, before);
});

test("practiceStateOf 随判分与看解答切换, 标签与选点芯片同步", () => {
    const h = harness();
    const {context, get} = h;
    assert.equal(context.practiceStateOf(), "answering");
    context.app.solution = {state: {size: 9}};
    assert.equal(context.practiceStateOf(), "solution_shown");
    context.app.answerFeedback = {id: "q1", status: "wrong"};
    assert.equal(context.practiceStateOf(), "submitted");

    context.syncPracticeAgentContext();
    assert.equal(get("practice-context-label").textContent, "提子 · 第3题");
    assert.equal(get("practice-context-label").hidden, false);
    const chips = get("practice-context-chips").children;
    assert.equal(chips.length, 2);
    assert.match(chips[0].textContent, /已提交/);
    assert.match(chips[1].textContent, /已选 D4/);

    // 清掉已选点芯片: 选点回到空, 芯片随之消失。
    const clear = chips[1].children.find(child => child.tagName === "button");
    assert.ok(clear);
    clear.onclick();
    assert.equal(context.app.selection, null);
    assert.equal(get("practice-context-chips").children.length, 1);
});

test("发送时冻结本题上下文快照, 发送后切题不影响已发请求", async () => {
    const h = harness();
    const {context, calls} = h;
    await context.ensurePracticeAgent(7);
    await context.coachSend("这一步为什么不行？");
    const post = calls.find(c => c.route === "/coach/runs");
    assert.ok(post);
    assert.equal(post.body.context_ref.question_id, "q1");
    assert.equal(post.body.context_ref.selected_coord, "D4");
    assert.equal(post.body.context_ref.practice_state, "answering");

    context.app.question = {id: "q2", topic: "打吃"};
    context.app.selection = null;
    context.syncPracticeAgentContext();
    assert.equal(panelOf(context).context.question_id, "q2");
    assert.equal(post.body.context_ref.question_id, "q1");
    panelOf(context).sending = false;
});
